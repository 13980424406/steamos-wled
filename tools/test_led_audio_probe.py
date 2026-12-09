#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Tests for the audio tuning probe.

The probe is the tool you reach for when the strip "only flickers", so it
has to stay honest: it must show the beats the bridge would act on and
draw the strip the bridge would send.
"""

import io
import math
import re
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(TOOLS))

import led_audio_probe as probe  # noqa: E402
import overlays  # noqa: E402
import system_state  # noqa: E402


class MeterTests(unittest.TestCase):
    def test_level_meter_fills_proportionally(self):
        self.assertEqual(probe.level_meter(0.0, width=4), "[----]")
        self.assertEqual(probe.level_meter(1.0, width=4), "[####]")
        self.assertEqual(probe.level_meter(0.5, width=4), "[##--]")

    def test_strip_meter_is_blank_for_a_dark_frame(self):
        self.assertEqual(probe.strip_meter([(0, 0, 0)] * 4), "    ")
        self.assertEqual(probe.strip_meter([(255, 255, 255)] * 2), "@@")
        self.assertEqual(probe.strip_meter([]), "")

    def test_band_meter_shows_every_band(self):
        line = probe.band_meter([0.0] * system_state.SPECTRUM_BANDS)
        self.assertEqual(len(line), system_state.SPECTRUM_BANDS)
        self.assertEqual(probe.band_meter([1.0] * 16), "@" * 16)
        self.assertEqual(probe.band_meter(None),
                         "-" * system_state.SPECTRUM_BANDS)


class DemoStreamTests(unittest.TestCase):
    def test_demo_reports_beats_on_the_grid(self):
        config = probe.OverlayConfig()
        config.audio_mode = "spectrum"
        beats = []
        tempo = [0.0]
        monitor = probe.build_monitor(config, clock=lambda: tempo[0])
        for index in range(150):
            tempo[0] = index * system_state.AUDIO_CHUNK_SECONDS
            monitor._process(probe.demo_chunk(index * probe.CHUNK_SAMPLES))
            if monitor.last_beat > 0:
                beats.append(round(tempo[0], 2))

        self.assertGreaterEqual(len(beats), 10)
        gaps = [later - earlier for earlier, later in zip(beats, beats[1:])]
        self.assertLess(max(gaps), 0.3)

    def test_demo_strip_lights_up(self):
        config = probe.OverlayConfig()
        monitor = probe.build_monitor(config, clock=lambda: 0.0)
        monitor._process(probe.demo_chunk(0))
        line = probe.describe(monitor, config, 8)
        self.assertIn("#", line)

    def test_frames_limit_stops_the_run(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = probe.main(["--demo", "--frames", "4"])
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        frames = [line for line in lines
                  if re.match(r"^\s*\d+\.\d\ds ", line)]
        self.assertEqual(len(frames), 4)
        self.assertIn("synthesised click track", lines[0])

    def test_header_shows_the_bass_knobs(self):
        config = probe.OverlayConfig()
        config.audio_mode = "bass"
        text = probe.header(config, demo=True)
        self.assertIn("threshold", text)
        self.assertIn("adapt", text)
        self.assertIn("synthesised", text)

    def test_header_shows_the_vu_window_otherwise(self):
        config = probe.OverlayConfig()
        text = probe.header(config, demo=False)
        self.assertIn("default sink", text)
        self.assertIn("window", text)


class SummaryTests(unittest.TestCase):
    def test_reports_level_bands_and_bass(self):
        config = probe.OverlayConfig()
        monitor = probe.build_monitor(config, clock=lambda: 0.0)
        summary = probe.Summary()
        for index in range(50):
            monitor._process(probe.demo_chunk(index * probe.CHUNK_SAMPLES))
            summary.add(monitor)
        text = summary.report()
        self.assertIn("audio 1.0 s", text)
        self.assertIn("level mean", text)
        self.assertIn("bands mean", text)
        self.assertIn("bass gate", text)

    def test_quiet_and_loud_tracks_report_differently(self):
        config = probe.OverlayConfig()

        def measure(scale):
            monitor = probe.build_monitor(config, clock=lambda: 0.0)
            summary = probe.Summary()
            for index in range(50):
                chunk = [int(sample * scale) for sample in
                         probe.demo_chunk(index * probe.CHUNK_SAMPLES)]
                monitor._process(chunk)
                summary.add(monitor)
            return summary

        loud = measure(1.0)
        quiet = measure(0.05)
        self.assertGreater(loud.level_sum, quiet.level_sum)
        # The bass gate normalises against the input peak, so it no longer
        # reports loudness - that is exactly what makes bass mode usable at
        # any system volume.
        self.assertAlmostEqual(loud.bass_max, quiet.bass_max, delta=0.05)

    def test_empty_summary_is_explicit(self):
        self.assertEqual(probe.Summary().report(), "no audio received")


class RecorderTests(unittest.TestCase):
    def test_writes_a_playable_wav(self):
        import tempfile
        import wave
        path = tempfile.mktemp(suffix=".wav")
        recorder = probe.Recorder(path)
        recorder.write(b"\x00\x00" * probe.CHUNK_SAMPLES)
        recorder.write(b"\x00\x00" * probe.CHUNK_SAMPLES)
        recorder.close()
        with wave.open(path, "rb") as handle:
            self.assertEqual(handle.getnchannels(), 1)
            self.assertEqual(handle.getsampwidth(), 2)
            self.assertEqual(handle.getframerate(),
                             system_state.AUDIO_SAMPLE_RATE)
            self.assertEqual(handle.getnframes(), probe.CHUNK_SAMPLES * 2)

    def test_wav_path_is_removed_after_the_test(self):
        import os
        import tempfile
        path = tempfile.mktemp(suffix=".wav")
        recorder = probe.Recorder(path)
        recorder.write(b"\x01\x00" * 10)
        recorder.close()
        self.assertGreater(os.path.getsize(path), 44)
        os.unlink(path)


class DiagnosisTests(unittest.TestCase):
    def _summary(self, sampler, frames=150):
        config = probe.OverlayConfig()
        clock = [0.0]
        monitor = probe.build_monitor(config, clock=lambda: clock[0])
        summary = probe.Summary()
        for index in range(frames):
            clock[0] = index * system_state.AUDIO_CHUNK_SECONDS
            monitor._process(sampler(index))
            summary.add(monitor)
        return summary.report()

    def test_flat_noise_is_called_out(self):
        import random
        rng = random.Random(1)
        text = self._summary(
            lambda index: [int(rng.uniform(-0.2, 0.2) * 32767)
                           for _ in range(960)])
        self.assertIn("flat across every band", text)

    def test_silence_is_called_out(self):
        text = self._summary(lambda index: [0] * 960)
        self.assertIn("input is silent", text)

    def test_demo_track_is_called_music(self):
        text = self._summary(
            lambda index: probe.demo_chunk(index * probe.CHUNK_SAMPLES),
            frames=60)
        self.assertIn("looks like real music", text)


class PreviewFidelityTests(unittest.TestCase):
    """What the probe draws must be the frame the bridge renders.

    Each mode had its own way of drifting away from the strip (pre-AGC bands
    for the spectrum, a hue phase stuck at zero, the raw beat value instead
    of the decaying flash). Tuning against a lookalike teaches the wrong
    reflexes, so the preview is pinned to the real renderer per mode.
    """

    MODES = ("gradient", "solid", "pulse", "spectrum", "bass")

    def _run(self, mode, palette=None, frames=30, palette_sampler=None):
        config = probe.OverlayConfig()
        config.audio_mode = mode
        if palette:
            config.audio_palette = palette
        clock = [0.0]
        monitor = probe.build_monitor(config, clock=lambda: clock[0],
                                      num_leds=17)
        sampler = palette_sampler or (
            lambda index: probe.demo_chunk(index * probe.CHUNK_SAMPLES))
        pairs = []
        for index in range(frames):
            clock[0] = index * system_state.AUDIO_CHUNK_SECONDS
            monitor._process(sampler(index))
            # Snapshot both now: the layer keeps moving with every chunk.
            pairs.append((probe.strip_frame(monitor, config, 17),
                          self._expected(monitor, config)))
        return config, monitor, clock, pairs

    @staticmethod
    def _expected(monitor, config, num_leds=17):
        layer = monitor.overlays._states[overlays.STATE_AUDIO]
        beat = 0.0
        if layer.beat and layer.beat_at is not None:
            elapsed = monitor.overlays.now() - layer.beat_at
            if 0.0 <= elapsed <= 1.0:
                beat = layer.beat * math.exp(-elapsed / 0.18)
        if config.audio_mode == "spectrum":
            frame = overlays.render_spectrum(
                num_leds, config, monitor.analyser.smoothed, layer.hue_phase)
        elif config.audio_mode == "bass":
            return overlays.render_bass(num_leds, config, layer.bass)
        else:
            frame = overlays.render_vu(num_leds, config, layer.level,
                                       layer.peak)
        return overlays.apply_beat(frame, beat)

    def test_every_mode_previews_the_bridge_frame(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                for palette in (None, "hue", "ratio"):
                    if palette and mode != "spectrum":
                        continue
                    config, monitor, clock, pairs = self._run(mode, palette)
                    # The bass gate closes between hits, so only the
                    # equality below applies to every chunk.
                    self.assertTrue(
                        any(frame != [(0, 0, 0)] * 17
                            for frame, _ in pairs[3:]),
                        "%s/%s never lit the strip" % (mode, palette))
                    for index, (frame, expected) in enumerate(pairs[3:], 3):
                        self.assertEqual(
                            frame, expected,
                            "%s/%s drifted at chunk %d"
                            % (mode, palette, index))

    def test_silence_is_black_in_every_mode(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                _, _, _, pairs = self._run(
                    mode, frames=20, palette_sampler=lambda index: [0] * 960)
                self.assertEqual(pairs[-1][0], [(0, 0, 0)] * 17)

    def test_hue_palette_keeps_rotating_on_a_steady_tone(self):
        # A constant tone keeps every band static, so any colour change has
        # to come from the hue phase the bridge advances itself.
        def tone(index):
            return [int(0.25 * 32767 * math.sin(
                2 * math.pi * 220 * (index * 960 + sample)
                / system_state.AUDIO_SAMPLE_RATE)) for sample in range(960)]

        _, _, _, pairs = self._run("spectrum", "hue", frames=12,
                                   palette_sampler=tone)
        self.assertNotEqual(pairs[4][0], pairs[10][0])


if __name__ == "__main__":
    unittest.main()
