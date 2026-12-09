#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Unit tests for the sampled level sources.

Sensor paths and subprocess results are injected, so these run anywhere
without thermal hardware, a GPU, or a PipeWire session.
"""

import os
import random
import tempfile
import threading
import time
import unittest

import overlays
import system_state
from system_state import (
    AudioMonitor,
    TemperatureMonitor,
    level_from_samples,
    read_max_temperature,
)


class FakeRunner(object):
    def __init__(self, stdout=b"", error=None):
        self.stdout = stdout
        self.error = error
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)

        class Result(object):
            pass

        if self.error is not None:
            raise self.error
        result = Result()
        result.stdout = self.stdout
        return result


def write_sensor(root, relative, value):
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("%s\n" % value)


class TestReadMaxTemperature(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.thermal = os.path.join(self.root, "thermal")
        self.drm = os.path.join(self.root, "drm")

    def test_reads_thermal_and_hwmon_and_picks_the_hottest(self):
        write_sensor(self.thermal, "thermal_zone0/temp", "52000")
        write_sensor(self.thermal, "thermal_zone1/temp", "61000")
        write_sensor(
            self.drm, "card0/device/hwmon/hwmon0/temp1_input", "70000")
        self.assertAlmostEqual(
            read_max_temperature(self.thermal, self.drm,
                                 run=FakeRunner(self.root.encode())),
            70.0)

    def test_nvidia_reading_is_used_when_it_is_hotter(self):
        write_sensor(self.thermal, "thermal_zone0/temp", "30000")
        runner = FakeRunner(b"82\n")
        self.assertAlmostEqual(
            read_max_temperature(self.thermal, self.drm, run=runner), 82.0)

    def test_missing_everything_returns_none(self):
        runner = FakeRunner(error=OSError("no nvidia-smi"))
        self.assertIsNone(
            read_max_temperature(self.thermal, self.drm, run=runner))

    def test_garbage_files_are_skipped(self):
        write_sensor(self.thermal, "thermal_zone0/temp", "not-a-number")
        write_sensor(self.thermal, "thermal_zone1/temp", "45000")
        self.assertAlmostEqual(
            read_max_temperature(self.thermal, self.drm,
                                 run=FakeRunner(b"")),
            45.0)


class TestLevelFromSamples(unittest.TestCase):
    def test_silence_is_zero(self):
        self.assertEqual(level_from_samples((0, 0, 0, 0)), 0.0)

    def test_loud_signal_saturates_at_one(self):
        self.assertEqual(level_from_samples((32767, -32768)), 1.0)

    def test_quiet_signal_is_between(self):
        level = level_from_samples((1000, -1000, 1000, -1000))
        self.assertTrue(0.0 < level < 1.0)

    def test_loud_mix_keeps_headroom(self):
        """A club-level mix must not pin the bar at full scale.

        Linear RMS mapped almost all music to 1.0, which is why the strip
        only ever looked like a brightness flicker.
        """
        import math
        # -12 dBFS RMS, roughly a loud master.
        samples = [int(0.25 * 32767 * math.sin(2 * math.pi * 220 * index / 48000))
                   for index in range(960)]
        level = level_from_samples(samples)
        self.assertGreater(level, 0.7)
        self.assertLess(level, 0.95)

    def test_quiet_passage_stays_visible(self):
        import math
        samples = [int(0.02 * 32767 * math.sin(2 * math.pi * 220 * index / 48000))
                   for index in range(960)]
        level = level_from_samples(samples)
        self.assertGreater(level, 0.1)
        self.assertLess(level, 0.4)


class FakeOverlays(object):
    def __init__(self):
        self.temperatures = []
        self.audio = []
        self.beats = []
        self.bass = []
        self.bass_levels = []
        self.config = overlays.OverlayConfig()

    def update_temperature(self, celsius, now=None):
        self.temperatures.append(celsius)

    def update_audio(self, level, peak=0.0, now=None, spectrum=None,
                     beat=0.0, bass=None, bass_level=None, clarity=None,
                     input_db=None):
        self.audio.append((level, peak, spectrum))
        self.beats.append(beat)
        self.bass.append(bass)
        self.bass_levels.append(bass_level)
        self.input_db = input_db


class TestMonitors(unittest.TestCase):
    def test_temperature_monitor_feeds_the_manager(self):
        fake = FakeOverlays()
        monitor = TemperatureMonitor(fake, interval=0.01, reader=lambda: 71.0)
        monitor.start()
        time.sleep(0.05)
        monitor.stop()
        self.assertIn(71.0, fake.temperatures)

    def test_temperature_monitor_survives_reader_errors(self):
        fake = FakeOverlays()
        calls = {"count": 0}

        def reader():
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("sensor went away")
            return 55.0

        monitor = TemperatureMonitor(fake, interval=0.01, reader=reader)
        monitor.start()
        time.sleep(0.06)
        monitor.stop()
        self.assertIn(55.0, fake.temperatures)

    def test_audio_command_runs_as_the_service_user_by_default(self):
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None)
        command = monitor._build_command()
        if command is None:
            self.skipTest("root without a session user waits instead")
        self.assertEqual(command[0], "pw-record")
        self.assertIn("--target", command)

class TestUserDetection(unittest.TestCase):
    def test_detection_is_the_only_source_of_the_account(self):
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: "deck")
        self.assertEqual(monitor._effective_user(), "deck")
        self.assertEqual(monitor.effective_user, "deck")

    def test_account_is_redetected_on_every_attempt(self):
        users = iter(["deck", "player"])
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: next(users))
        self.assertEqual(monitor._effective_user(), "deck")
        self.assertEqual(monitor._effective_user(), "player")

    def test_monitor_keeps_retrying_without_any_user(self):
        monitor = AudioMonitor(
            FakeOverlays(), retry_interval=0.01, detect=lambda: None)
        monitor.start()
        time.sleep(0.05)
        self.assertTrue(monitor.thread_alive(),
                        "monitor thread stopped instead of retrying")
        monitor.stop()
        self.assertFalse(monitor.thread_alive())

    def test_default_sink_alias_is_resolved_to_a_node_id(self):
        calls = []

        def runner(command, **kwargs):
            calls.append(command)

            class Result(object):
                stdout = "id 63, type PipeWire:Interface:Node\n"
                returncode = 0
            return Result()

        monitor = AudioMonitor(FakeOverlays(), runner=runner)
        command = monitor._build_command()
        self.assertEqual(calls[0][-2:], ["inspect", "@DEFAULT_AUDIO_SINK@"])
        self.assertNotIn("@DEFAULT_AUDIO_SINK@", command)
        self.assertEqual(command[command.index("--target") + 1], "63")
        self.assertEqual(monitor.resolved_target, "63")

    def test_alias_is_kept_when_wpctl_is_unavailable(self):
        def runner(command, **kwargs):
            raise FileNotFoundError("wpctl")

        monitor = AudioMonitor(FakeOverlays(), runner=runner)
        command = monitor._build_command()
        self.assertEqual(
            command[command.index("--target") + 1], "@DEFAULT_AUDIO_SINK@")
        self.assertIsNone(monitor.resolved_target)

    def test_alias_is_kept_when_wpctl_output_is_unexpected(self):
        def runner(command, **kwargs):
            class Result(object):
                stdout = "nothing useful here"
            return Result()

        monitor = AudioMonitor(FakeOverlays(), runner=runner)
        command = monitor._build_command()
        self.assertEqual(
            command[command.index("--target") + 1], "@DEFAULT_AUDIO_SINK@")

    def test_audio_command_needs_no_configured_user(self):
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None)
        self.assertEqual(system_state._run_as(""), [])
        # Non-root runs capture directly; a root service with no detected
        # session waits instead of capturing as root.
        command = monitor._build_command()
        self.assertTrue(command is None or command[0] == "pw-record")

    def test_audio_monitor_reports_missing_capture_without_raising(self):
        def failing_popen(command, **kwargs):
            raise OSError("pw-record missing")

        fake = FakeOverlays()
        monitor = AudioMonitor(fake, retry_interval=0.01, popen=failing_popen)
        monitor.start()
        time.sleep(0.05)
        monitor.stop()
        self.assertFalse(monitor.thread_alive())


class TestSessionUserDetection(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def _make_session(self, uid, kind="pipewire-0"):
        base = os.path.join(self.root, str(uid))
        if kind == "pipewire-0":
            os.makedirs(base, exist_ok=True)
            open(os.path.join(base, kind), "w").close()
        else:
            os.makedirs(os.path.join(base, "pulse"), exist_ok=True)
            open(os.path.join(base, "pulse", "native"), "w").close()

    def test_detects_the_only_live_session(self):
        self._make_session(1000)
        names = {"1000": "deck"}
        original = system_state._username_for_uid
        system_state._username_for_uid = lambda uid: names.get(str(uid))
        self.addCleanup(setattr, system_state, "_username_for_uid", original)
        self.assertEqual(
            system_state.detect_session_user(self.root, runner=None), "deck")

    def test_pulse_socket_also_counts(self):
        self._make_session(1001, kind="pulse")
        original = system_state._username_for_uid
        system_state._username_for_uid = lambda uid: {1001: "player"}.get(uid)
        self.addCleanup(setattr, system_state, "_username_for_uid", original)
        self.assertEqual(
            system_state.detect_session_user(self.root, runner=None), "player")

    def test_empty_runtime_dir_returns_none(self):
        self.assertIsNone(
            system_state.detect_session_user(self.root, runner=lambda *a, **k: (
                type("R", (), {"stdout": ""})())))

    def test_multiple_sessions_prefer_logind_graphical_user(self):
        self._make_session(1000)
        self._make_session(1002)
        original = system_state._username_for_uid
        system_state._username_for_uid = lambda uid: {
            1000: "deck", 1002: "guest"}.get(uid)
        self.addCleanup(setattr, system_state, "_username_for_uid", original)

        def runner(command, **kwargs):
            class Result(object):
                pass

            output = Result()
            if command[:2] == ["loginctl", "list-sessions"]:
                output.stdout = "2 1002 guest seat0 tty2\n3 1000 deck seat0 tty3"
            else:
                output.stdout = "Type=wayland\nActive=yes\nClass=user"
            return output

        self.assertEqual(
            system_state.detect_session_user(self.root, runner=runner), "guest")

    def test_no_session_socket_falls_back_to_logind(self):
        def runner(command, **kwargs):
            class Result(object):
                pass

            output = Result()
            if command[:2] == ["loginctl", "list-sessions"]:
                output.stdout = "5 1000 deck seat0 tty2"
            else:
                output.stdout = "Type=x11\nActive=yes\nClass=user"
            return output

        original = system_state._username_for_uid
        system_state._username_for_uid = lambda uid: {1000: "deck"}.get(uid)
        self.addCleanup(setattr, system_state, "_username_for_uid", original)
        self.assertEqual(
            system_state.detect_session_user(self.root, runner=runner), "deck")


class TestSpectrumAnalyser(unittest.TestCase):
    RATE = 48000

    def tone(self, frequency=1000, amplitude=12000, samples=960):
        import math
        return [int(amplitude * math.sin(
            2 * math.pi * frequency * index / self.RATE))
            for index in range(samples)]

    def test_agc_lifts_quiet_music_to_full_scale(self):
        quiet = self.tone(amplitude=400)
        raw_peak = max(system_state.spectrum_levels(quiet))
        analyser = system_state.SpectrumAnalyser(agc="normal")
        levels = analyser.update(quiet)
        self.assertLess(raw_peak, 0.4)
        self.assertGreater(max(levels), 0.5)

    def test_agc_off_passes_the_raw_level_through(self):
        quiet = self.tone(amplitude=400)
        raw = system_state.spectrum_levels(quiet)
        analyser = system_state.SpectrumAnalyser(agc="off", attack=1.0)
        self.assertAlmostEqual(max(analyser.update(quiet)), max(raw), places=6)

    def test_release_is_slower_than_attack(self):
        analyser = system_state.SpectrumAnalyser(
            agc="off", attack=1.0, release=0.2)
        loud = analyser.update(self.tone())
        self.assertGreater(max(loud), 0.5)
        after = analyser.update([0] * 960)
        self.assertLess(max(after), max(loud))
        self.assertGreater(max(after), 0.0)

    def test_reset_clears_history(self):
        analyser = system_state.SpectrumAnalyser()
        analyser.update(self.tone())
        analyser.reset()
        self.assertEqual(analyser.update([0] * 960), [0.0] * 16)

    def test_runtime_settings_reach_the_analyser(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        monitor.update_settings(agc="vivid", attack=0.9, release=0.4,
                                beat_sensitivity=9.0, beat_flash=False,
                                floor_db=-30.0, ceiling_db=-6.0)
        self.assertEqual(monitor.analyser.agc, "vivid")
        self.assertAlmostEqual(monitor.analyser.attack, 0.9)
        self.assertAlmostEqual(monitor.analyser.release, 0.4)
        self.assertAlmostEqual(monitor.beat_sensitivity, 3.0)  # clamped
        self.assertFalse(monitor.beat_flash)
        self.assertAlmostEqual(monitor.floor_db, -30.0)

    def test_spectrum_can_be_switched_on_and_off(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=False,
                               detect=lambda: None)
        self.assertIsNone(monitor.analyser)
        monitor.update_settings(spectrum=True)
        self.assertIsNotNone(monitor.analyser)
        monitor.update_settings(spectrum=False)
        self.assertIsNone(monitor.analyser)
        monitor._process(self.tone())
        self.assertIsNone(monitor.overlays.audio[-1][2])

    def test_unknown_agc_name_falls_back_to_off(self):
        analyser = system_state.SpectrumAnalyser(agc="turbo")
        self.assertEqual(analyser.agc, "off")


class TestBeatDetection(unittest.TestCase):
    RATE = 48000

    def quiet(self):
        return [0] * 960

    def loud(self):
        import math
        return [int(28000 * math.sin(2 * math.pi * 120 * index / self.RATE))
                for index in range(960)]

    def test_silence_never_beats(self):
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                               clock=lambda: clock[0])
        for _ in range(10):
            monitor._process(self.quiet())
            clock[0] += 0.02
        self.assertTrue(all(beat == 0.0 for beat in monitor.overlays.beats))

    def test_sudden_loud_chunk_is_a_beat(self):
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                               clock=lambda: clock[0])
        monitor._process(self.quiet())
        clock[0] = 1.0
        monitor._process(self.loud())
        self.assertGreater(monitor.overlays.beats[-1], 0.0)

    def test_refractory_period_blocks_double_hits(self):
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                               clock=lambda: clock[0])
        monitor._process(self.quiet())
        clock[0] = 1.0
        monitor._process(self.loud())
        first = monitor.overlays.beats[-1]
        clock[0] = 1.05
        monitor._process(self.loud())
        self.assertGreater(first, 0.0)
        self.assertEqual(monitor.overlays.beats[-1], 0.0)

    def test_flash_can_be_disabled(self):
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                               beat_flash=False, clock=lambda: clock[0])
        monitor._process(self.quiet())
        clock[0] = 1.0
        monitor._process(self.loud())
        self.assertEqual(monitor.overlays.beats[-1], 0.0)

    def bass(self, amplitude, frequency=55.0, start=0):
        """One 20 ms chunk of a tone; ``start`` keeps the phase continuous."""
        import math
        offset = start * 960
        return [int(amplitude * math.sin(
            2 * math.pi * frequency * (offset + index) / self.RATE))
            for index in range(960)]

    def stream(self, monitor, chunks, amplitude, frequency=55.0, start=0):
        for index in range(chunks):
            monitor._process(self.bass(amplitude, frequency, start + index))

    def kick_pattern(self, gain, chunks=120):
        """Two kicks per second: one loud chunk, silence in between."""
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, clock=lambda: clock[0])
        gates = []
        for index in range(chunks):
            clock[0] = index * system_state.AUDIO_CHUNK_SECONDS
            if index % 25 == 0:
                chunk = self.bass(28000 * gain, start=index)
            else:
                chunk = self.quiet()
            monitor._process(chunk)
            gates.append(monitor.bass)
        return gates

    def test_bass_gate_ignores_the_capture_volume(self):
        """The mixer's record slider must not change the look.

        The capture stream appears in the desktop volume mixer as an
        ordinary application; at 16 % everything the analysis sees is 16 dB
        quieter, which used to close the gate completely.
        """
        loud = self.kick_pattern(1.0)
        quiet = self.kick_pattern(0.16)
        self.assertGreater(max(loud), 0.8)
        self.assertGreater(max(quiet), 0.8)
        for index, (one, other) in enumerate(zip(loud, quiet)):
            self.assertAlmostEqual(one, other, delta=0.05,
                                   msg="chunk %d" % index)

    def test_peak_holds_then_falls_slowly(self):
        """A hit has to stay readable instead of shooting down the bar."""
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                               clock=lambda: clock[0])
        loud = self.bass(28000, frequency=120.0)
        clock[0] = 0.0
        monitor._process(loud)
        hit = monitor.peak
        self.assertGreater(hit, 0.9)
        clock[0] = 0.2                     # inside the hold window
        for _ in range(10):
            monitor._process(self.quiet())
        self.assertAlmostEqual(monitor.peak, hit, delta=0.02)
        clock[0] = 1.0
        for _ in range(25):                # 0.5 s of silence
            monitor._process(self.quiet())
        self.assertLess(monitor.peak, hit - 0.1)
        self.assertGreater(monitor.peak, 0.6)

    def test_peak_hold_and_fall_come_from_the_settings(self):
        def peak_after(fall_seconds, hold_seconds=0.0):
            clock = [0.0]
            monitor = AudioMonitor(FakeOverlays(), detect=lambda: None,
                                   peak_hold=hold_seconds,
                                   peak_fall=fall_seconds,
                                   clock=lambda: clock[0])
            clock[0] = 0.0
            monitor._process(self.bass(28000, frequency=120.0))
            clock[0] = 1.0
            for _ in range(50):            # 1 s of silence
                monitor._process(self.quiet())
            return monitor.peak

        slow = peak_after(10.0)
        fast = peak_after(0.5)
        self.assertGreater(slow, 0.8)
        self.assertLess(fast, 0.2)
        # A longer hold keeps the peak at the hit for that long.
        held = peak_after(10.0, hold_seconds=2.0)
        self.assertGreater(held, 0.95)

    def test_bass_gate_is_dark_in_silence(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        for _ in range(25):
            monitor._process(self.quiet())
        self.assertEqual(monitor.bass, 0.0)
        self.assertEqual(monitor.overlays.bass[-1], 0.0)

    def test_bass_gate_lights_up_on_a_loud_low_end(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        for _ in range(5):              # the floor learns the quiet room
            monitor._process(self.quiet())
        self.stream(monitor, 3, 28000, start=5)
        self.assertGreater(monitor.bass, 0.8)

    def test_high_frequency_does_not_light_the_bass_gate(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        self.stream(monitor, 5, 28000, frequency=4000.0)
        self.assertLess(monitor.bass, 0.2)

    def test_sustained_bass_fades_out_instead_of_staying_lit(self):
        """The whole point of the adaptive floor: no endless full brightness."""
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, bass_adapt=2.0)
        self.stream(monitor, 5, 28000)
        bright = monitor.bass
        # Five "seconds" of the same note, at 20 ms per chunk.
        self.stream(monitor, 250, 28000, start=5)
        self.assertGreater(bright, 0.8)
        self.assertLess(monitor.bass, 0.2)

    def test_bass_gate_returns_after_the_drone_stops(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, bass_adapt=2.0)
        self.stream(monitor, 250, 28000)
        self.assertLess(monitor.bass, 0.3)
        for _ in range(50):        # a short silent gap, then the next hit
            monitor._process(self.quiet())
        self.stream(monitor, 1, 28000, start=300)
        self.assertGreater(monitor.bass, 0.6)

    def test_adapt_zero_keeps_an_absolute_gate(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, bass_adapt=0.0)
        self.stream(monitor, 250, 28000)
        self.assertGreater(monitor.bass, 0.8)

    def test_noise_guard_can_be_disabled(self):
        """Escape hatch for a DJ set played over a loud noise bed."""
        rng = random.Random(3)
        pink = [0.0]

        def chunks():
            for _ in range(60):
                chunk = []
                for _ in range(960):
                    pink[0] = 0.98 * pink[0] + 0.20 * rng.uniform(-1, 1)
                    chunk.append(int(max(-1.0, min(1.0, pink[0] * 2.5)) * 32767))
                yield chunk

        guarded = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        for chunk in chunks():
            guarded._process(chunk)
        self.assertLess(max(guarded.overlays.beats), 0.01)

        rng = random.Random(3)
        pink = [0.0]
        open_monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                                    detect=lambda: None, noise_guard=0.0)
        for chunk in chunks():
            open_monitor._process(chunk)
        self.assertGreater(max(open_monitor.overlays.beats), 0.0)

    def test_noise_does_not_open_the_bass_gate(self):
        """Rain, a fan, a white-noise app: broadband, so nothing may light.

        These signals carry plenty of low-end energy, which is why a level
        gate alone made them flash like a drum track.
        """
        rng = random.Random(3)
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        pink = [0.0]
        for _ in range(150):
            chunk = []
            for _ in range(960):
                pink[0] = 0.98 * pink[0] + 0.20 * rng.uniform(-1, 1)
                chunk.append(int(max(-1.0, min(1.0, pink[0] * 2.5)) * 32767))
            monitor._process(chunk)
        self.assertLess(max(monitor.overlays.bass), 0.2)

    def test_a_dense_loud_mix_still_beats_at_the_music_rate(self):
        """A saturated, always-busy mix must not turn into machine-gun beats.

        This is the case the dB-mapped bands could not handle: their flux
        becomes jitter, so the detector fired at its refractory ceiling for
        every song.
        """
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        clock = [0.0]
        monitor._clock = lambda: clock[0]
        for index in range(300):
            clock[0] = index * 0.02
            start = index * 960
            monitor._process(self.loud_mix(start))
        times = [index * 0.02 for index, beat
                 in enumerate(monitor.overlays.beats) if beat > 0.0]
        rate = len(times) / (300 * 0.02)
        self.assertGreater(rate, 1.0)
        self.assertLess(rate, 3.0)
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        self.assertLess(max(gaps), 1.2)

    def test_slow_pads_do_not_produce_beats(self):
        """No drums, no beats: a slow swell is not a rhythm."""
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        clock = [0.0]
        monitor._clock = lambda: clock[0]
        for index in range(300):
            clock[0] = index * 0.02
            start = index * 960
            monitor._process(self.pad_track(start))
        self.assertEqual(sum(1 for beat in monitor.overlays.beats if beat > 0),
                         0)

    def loud_mix(self, start):
        import math
        samples = []
        for index in range(960):
            moment = (start + index) / self.RATE
            value = 0.40 * math.sin(2 * math.pi * 50 * moment)
            value += 0.25 * math.sin(2 * math.pi * 100 * moment)
            value += 0.15 * math.sin(2 * math.pi * 440 * moment)
            kick = moment % 0.469
            if kick < 0.14:
                value += 0.55 * math.exp(-kick / 0.05) * math.sin(
                    2 * math.pi * 58 * moment)
            samples.append(int(max(-1.0, min(1.0, value)) * 32767))
        return samples

    def pad_track(self, start):
        import math
        samples = []
        for index in range(960):
            moment = (start + index) / self.RATE
            swell = 0.5 + 0.5 * math.sin(2 * math.pi * moment / 6.0)
            value = 0.10 * swell * math.sin(2 * math.pi * 220 * moment)
            value += 0.08 * swell * math.sin(2 * math.pi * 330 * moment)
            samples.append(int(value * 0.35 * 32767))
        return samples

    def test_a_kick_pattern_still_opens_the_bass_gate(self):
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None)
        for index in range(150):
            monitor._process(self.kick_track(index * 960))
        self.assertGreater(max(monitor.overlays.bass), 0.8)
        self.assertLess(min(monitor.overlays.bass[20:]), 0.2)

    def kick_track(self, start):
        """One kick per 0.5 s over a sustained bassline."""
        import math
        samples = []
        for index in range(960):
            moment = (start + index) / self.RATE
            value = 0.15 * math.sin(2 * math.pi * 110 * moment)
            beat = moment % 0.5
            if beat < 0.12:
                value += 0.8 * math.exp(-beat / 0.045) * math.sin(
                    2 * math.pi * 55 * moment)
            samples.append(int(value * 32767))
        return samples

    def test_kick_grid_produces_regular_beats(self):
        """A kick on a sustained bassline must still register as a beat.

        Comparing the level with its own moving average missed every kick
        that sat on top of a bass note, so the strip flashed at random.
        """
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, clock=lambda: clock[0])
        for index in range(150):
            clock[0] = index * 0.02 + 0.02
            monitor._process(self.kick_track(index * 960))

        times = [index * 0.02 for index, beat
                 in enumerate(monitor.overlays.beats) if beat > 0.0]
        # Six kicks fit in the 3 s of audio this test feeds.
        self.assertGreaterEqual(len(times), 5)
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        self.assertLess(max(gaps), 0.6)

    def test_beat_strength_varies(self):
        clock = [0.0]
        monitor = AudioMonitor(FakeOverlays(), spectrum=True,
                               detect=lambda: None, clock=lambda: clock[0])
        for index in range(150):
            clock[0] = index * 0.02 + 0.02
            sample = self.kick_track(index * 960)
            if index % 2:      # a softer second hit
                sample = [int(value * 0.35) for value in sample]
            monitor._process(sample)

        strengths = [beat for beat in monitor.overlays.beats if beat > 0.0]
        self.assertGreaterEqual(len(strengths), 4)
        self.assertGreater(max(strengths) - min(strengths), 0.01)
        self.assertLessEqual(max(strengths), 1.0)

    def _period(self, renderer):
        """One 0.5 s period (25 chunks) of a periodic synthetic pattern."""
        return [renderer(index * 960) for index in range(25)]

    def _count_beats(self, pattern, sensitivity, chunks=400):
        overlay = FakeOverlays()
        clock = [0.0]
        monitor = AudioMonitor(overlay, spectrum=True, detect=lambda: None,
                               beat_sensitivity=sensitivity,
                               clock=lambda: clock[0])
        for index in range(chunks):
            clock[0] = index * 0.02 + 0.02
            monitor._process(pattern[index % len(pattern)])
        return sum(1 for beat in overlay.beats if beat > 0.0)

    def test_a_held_note_never_flashes(self):
        """A drone ripples ±5 %; the permissive end of the knob must not
        turn that ripple into a strobe."""
        import math

        def held(start):
            return [int(32767 * (
                0.55 * math.sin(2 * math.pi * 55 * (start + index) / self.RATE)
                + 0.20 * math.sin(
                    2 * math.pi * 1200 * (start + index) / self.RATE)))
                for index in range(960)]

        pattern = self._period(held)
        for sensitivity in (1.05, 1.35, 3.0):
            with self.subTest(sensitivity=sensitivity):
                self.assertEqual(
                    self._count_beats(pattern, sensitivity), 0)

    def test_the_sensitivity_knob_decides_how_small_a_rise_counts(self):
        """The rise gate used to be a fixed 1.25, which a compressed mix
        never reaches, and the knob only scaled the flux threshold — so it
        did nothing. It now opens the gate itself."""
        import math

        def stepped(start):
            samples = []
            for index in range(960):
                moment = (start + index) / self.RATE
                amplitude = 0.62 if (moment % 0.5) < 0.06 else 0.58
                samples.append(int(32767 * (
                    amplitude * math.sin(2 * math.pi * 60 * moment)
                    + 0.20 * math.sin(2 * math.pi * 1200 * moment))))
            return samples

        pattern = self._period(stepped)
        permissive = self._count_beats(pattern, 1.05)
        strict = self._count_beats(pattern, 3.0)
        self.assertGreater(permissive, 0)
        self.assertEqual(strict, 0)

    def test_hi_hats_and_hiss_do_not_flash(self):
        """Only the low end counts: a hat leaks a few percent into it."""
        import math

        def hat(start):
            samples = []
            for index in range(960):
                moment = (start + index) / self.RATE
                phase = moment % 0.5
                value = 0.02 * math.sin(2 * math.pi * 55 * moment)
                if phase < 0.03:
                    value += (0.25 * math.exp(-phase / 0.01)
                              * math.sin(2 * math.pi * 6000 * moment))
                samples.append(int(32767 * value))
            return samples

        pattern = self._period(hat)
        self.assertEqual(self._count_beats(pattern, 1.05), 0)
    """Pure-python band analyser: no numpy, no FFT tables."""

    RATE = 48000

    def tone(self, frequency, amplitude=12000, samples=960):
        import math
        return [int(amplitude * math.sin(
            2 * math.pi * frequency * index / self.RATE))
            for index in range(samples)]

    def peak_band(self, levels):
        return max(range(len(levels)), key=lambda index: levels[index])

    def test_silence_is_all_zero(self):
        levels = system_state.spectrum_levels([0] * 960)
        self.assertEqual(len(levels), system_state.SPECTRUM_BANDS)
        self.assertTrue(all(level == 0.0 for level in levels))

    def test_low_tone_lands_in_a_low_band(self):
        low = system_state.spectrum_levels(self.tone(110))
        high = system_state.spectrum_levels(self.tone(4400))
        self.assertLess(self.peak_band(low), self.peak_band(high))
        self.assertGreater(low[self.peak_band(low)], 0.4)
        self.assertGreater(high[self.peak_band(high)], 0.4)

    def test_band_centres_are_log_spaced_and_ordered(self):
        centres = system_state.spectrum_centres()
        self.assertEqual(len(centres), system_state.SPECTRUM_BANDS)
        self.assertEqual(centres, sorted(centres))
        ratios = [b / a for a, b in zip(centres, centres[1:])]
        self.assertAlmostEqual(min(ratios), max(ratios), places=6)

    def test_band_edges_bracket_every_centre(self):
        edges = system_state.spectrum_edges()
        centres = system_state.spectrum_centres()
        self.assertEqual(len(edges), len(centres) + 1)
        for lower, centre, upper in zip(edges, centres, edges[1:]):
            # The first band starts at its own centre (40 Hz), so this is
            # <=, not <.
            self.assertLessEqual(lower, centre)
            self.assertLessEqual(centre, upper)

    def test_probes_cover_every_band(self):
        edges = system_state.spectrum_edges()
        probes = system_state.spectrum_probes()
        self.assertEqual(probes, sorted(probes))
        for lower, upper in zip(edges, edges[1:]):
            inside = [p for p in probes if lower <= p < upper]
            self.assertTrue(inside, "band %.0f-%.0f has no probe"
                            % (lower, upper))

    def test_probe_spacing_stays_dense(self):
        edges = system_state.spectrum_edges()
        probes = system_state.spectrum_probes()
        for lower, upper in zip(edges, edges[1:]):
            if upper - lower <= system_state.SPECTRUM_HIGH_PROBE_SPACING_HZ:
                continue
            inside = [p for p in probes if lower <= p < upper]
            if len(inside) < 2:
                continue
            gaps = [b - a for a, b in zip(inside, inside[1:])]
            self.assertLessEqual(
                max(gaps), system_state.SPECTRUM_HIGH_PROBE_SPACING_HZ * 1.01)

    def test_every_audible_tone_reaches_some_band(self):
        """A pure tone must never fall between probes and vanish."""
        for frequency in (60, 150, 330, 700, 1100, 1900, 2900, 4100, 5200):
            with self.subTest(frequency=frequency):
                levels = system_state.spectrum_levels(self.tone(frequency))
                self.assertGreater(max(levels), 0.5)

    def test_bass_lands_in_the_first_bands(self):
        # The old linear probe grid left bands 1-2 with no probe at all,
        # so a kick lit a band in the middle of the strip instead.
        levels = system_state.spectrum_levels(self.tone(55, samples=1920))
        peak = self.peak_band(levels)
        self.assertLessEqual(peak, 3)
        self.assertGreater(levels[peak], 0.8)

    def test_mid_band_tone_is_not_lost_between_centres(self):
        """A tone sitting between two band centres must still show up."""
        centres = system_state.spectrum_centres()
        between = (centres[13] + centres[14]) / 2.0
        levels = system_state.spectrum_levels(self.tone(between))
        self.assertGreater(max(levels), 0.3)

    def test_quiet_tone_is_below_a_loud_one(self):
        quiet = system_state.spectrum_levels(self.tone(1000, amplitude=200))
        loud = system_state.spectrum_levels(self.tone(1000, amplitude=20000))
        self.assertLess(max(quiet), max(loud))

    def test_empty_input_is_safe(self):
        self.assertEqual(len(system_state.spectrum_levels([])), 16)
        self.assertEqual(system_state.spectrum_levels([], bands=0), [])

    def test_monitor_feeds_bands_only_when_asked(self):
        fake = FakeOverlays()
        monitor = AudioMonitor(fake, spectrum=True, detect=lambda: None)
        monitor._process(self.tone(440))
        self.assertEqual(len(fake.audio[-1][2]), system_state.SPECTRUM_BANDS)

        plain = AudioMonitor(FakeOverlays(), spectrum=False, detect=lambda: None)
        plain._process(self.tone(440))
        self.assertIsNone(plain.overlays.audio[-1][2])


class TestPcmBuffering(unittest.TestCase):
    """pw-record hands over whatever the pipe holds, not neat 20 ms chunks.

    Feeding fragments straight into the analysis made the level dip on
    every short read and made the spectrum window jump, which is what a
    "stuttering" strip looked like.
    """

    RATE = 48000

    def raw(self, chunks=1):
        import math
        import struct
        samples = []
        for index in range(960 * chunks):
            samples.append(int(8000 * math.sin(
                2 * math.pi * 220 * index / self.RATE)))
        return struct.pack("<%dh" % len(samples), *samples)

    def monitor(self):
        return AudioMonitor(FakeOverlays(), detect=lambda: None)

    def test_fragments_are_joined_into_whole_chunks(self):
        monitor = self.monitor()
        raw = self.raw(3) + b"\x00" * 100
        processed = 0
        for start in range(0, len(raw), 1000):
            processed += monitor.feed(raw[start:start + 1000])
        self.assertEqual(processed, 3)
        self.assertEqual(len(monitor.overlays.audio), 3)

    def test_a_partial_chunk_is_never_analysed(self):
        monitor = self.monitor()
        raw = self.raw(1)
        self.assertEqual(monitor.feed(raw[:100]), 0)
        self.assertEqual(monitor.overlays.audio, [])
        self.assertEqual(monitor.feed(raw[100:]), 1)
        self.assertEqual(len(monitor.overlays.audio), 1)

    def test_level_does_not_depend_on_the_write_size(self):
        def run(block):
            monitor = self.monitor()
            raw = self.raw(5)
            for start in range(0, len(raw), block):
                monitor.feed(raw[start:start + block])
            return [round(level, 4) for level, _, _ in monitor.overlays.audio]

        reference = run(1920)
        self.assertEqual(len(reference), 5)
        self.assertEqual(run(4096), reference)
        self.assertEqual(run(1000), reference)

    def test_stale_backlog_is_dropped_instead_of_replayed(self):
        monitor = self.monitor()
        monitor.max_backlog_chunks = 2
        processed = monitor.feed(self.raw(10))
        self.assertLessEqual(processed, 2)
        self.assertGreaterEqual(processed, 1)


class TestManagerThreadSafety(unittest.TestCase):
    def test_update_and_compose_from_different_threads(self):
        manager = overlays.OverlayManager(8, overlays.OverlayConfig())
        manager.config.temp_enabled = True
        manager.set_base([(5, 5, 5)] * 8)
        errors = []

        def feed():
            try:
                for _ in range(200):
                    manager.update_temperature(75.0)
                    manager.update_audio(0.5, 0.6)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=feed)
        worker.start()
        for _ in range(200):
            manager.compose()
        worker.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
