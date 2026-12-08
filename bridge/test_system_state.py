#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Unit tests for the sampled level sources.

Sensor paths and subprocess results are injected, so these run anywhere
without thermal hardware, a GPU, or a PipeWire session.
"""

import os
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


class FakeOverlays(object):
    def __init__(self):
        self.temperatures = []
        self.audio = []
        self.config = overlays.OverlayConfig()

    def update_temperature(self, celsius, now=None):
        self.temperatures.append(celsius)

    def update_audio(self, level, peak=0.0, now=None):
        self.audio.append((level, peak))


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
