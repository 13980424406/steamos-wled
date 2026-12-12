# SPDX-License-Identifier: GPL-2.0+
import sys
import time
import types
import unittest
from unittest import mock

from windows.common import bootstrap_paths

bootstrap_paths()

import overlays  # noqa: E402

from windows.bridge import win_audio  # noqa: E402


class TestLoopbackLookup(unittest.TestCase):
    def test_loopback_is_matched_by_id_without_reading_names(self):
        class Speaker:
            id = "speaker-id"

            @property
            def name(self):
                raise RuntimeError("Error 0xe000020b")

        class Loopback:
            id = "speaker-id"
            isloopback = True

            @property
            def name(self):
                raise RuntimeError("Error 0xe000020b")

        class Soundcard:
            def default_speaker(self):
                return Speaker()

            def all_microphones(self, include_loopback=False):
                self.asked_loopback = include_loopback
                return [Loopback()]

            def get_microphone(self, identifier, include_loopback=False):
                raise AssertionError("the name index must not be used")

        fake = Soundcard()
        microphone = win_audio._resolve_loopback_microphone(fake)
        self.assertTrue(fake.asked_loopback)
        self.assertEqual(microphone.id, "speaker-id")

    def test_unreadable_names_do_not_break_the_log_label(self):
        class Loopback:
            id = "speaker-id"

            @property
            def name(self):
                raise RuntimeError("Error 0xe000020b")

        self.assertEqual(win_audio._device_label(Loopback()), "speaker-id")

    def test_explicit_device_id_wins(self):
        class Loopback:
            id = "device-id"
            isloopback = True

        class Soundcard:
            def all_microphones(self, include_loopback=False):
                return [Loopback()]

            def get_microphone(self, identifier, include_loopback=False):
                raise AssertionError("the id match must win")

        self.assertEqual(
            win_audio._resolve_loopback_microphone(Soundcard(), "device-id").id,
            "device-id")

    def test_explicit_device_name_is_matched_when_it_is_not_an_id(self):
        class Loopback:
            id = "device-id"
            isloopback = True
            name = "Speakers (High Definition Audio)"

        class Soundcard:
            def all_microphones(self, include_loopback=False):
                return [Loopback()]

            def get_microphone(self, identifier, include_loopback=False):
                raise AssertionError("the name match must win")

        self.assertEqual(
            win_audio._resolve_loopback_microphone(
                Soundcard(), "high definition").id,
            "device-id")

    def test_unknown_device_falls_back_to_soundcard_lookup(self):
        class Soundcard:
            def __init__(self):
                self.requested = None

            def all_microphones(self, include_loopback=False):
                return []

            def get_microphone(self, identifier, include_loopback=False):
                self.requested = (identifier, include_loopback)
                return "microphone"

        fake = Soundcard()
        self.assertEqual(
            win_audio._resolve_loopback_microphone(fake, "Line 1"),
            "microphone")
        self.assertEqual(fake.requested, ("Line 1", True))

    def test_default_speaker_fallback_uses_soundcard_lookup(self):
        class Speaker:
            id = "speaker-id"

        class Soundcard:
            def __init__(self):
                self.requested = None

            def default_speaker(self):
                return Speaker()

            def all_microphones(self, include_loopback=False):
                return []

            def get_microphone(self, identifier, include_loopback=False):
                self.requested = (identifier, include_loopback)
                return "microphone"

        fake = Soundcard()
        self.assertEqual(
            win_audio._resolve_loopback_microphone(fake), "microphone")
        self.assertEqual(fake.requested, ("speaker-id", True))


class TestAudioConversion(unittest.TestCase):
    def test_mono_and_stereo_frames_become_s16(self):
        self.assertEqual(win_audio.frames_to_pcm16([0.0, 1.0, -1.0]),
                         b"\x00\x00\xff\x7f\x01\x80")
        self.assertEqual(
            win_audio.frames_to_pcm16([(0.0, 0.0), (1.0, 1.0)]),
            b"\x00\x00\xff\x7f")

    def test_values_are_clamped(self):
        data = win_audio.frames_to_pcm16([2.0, -2.0])
        self.assertEqual(data, b"\xff\x7f\x01\x80")


class TestAudioCaptureThread(unittest.TestCase):
    """The capture thread must survive being stopped and started again."""

    @staticmethod
    def _wait_for_level(monitor, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if monitor.level > 0:
                return True
            time.sleep(0.01)
        return False

    @staticmethod
    def _fake_soundcard(recorder_cls):
        class Microphone:
            id = "speaker"
            isloopback = True

            def recorder(self, samplerate, channels, blocksize):
                return recorder_cls()

        class Soundcard:
            def default_speaker(self):
                return types.SimpleNamespace(id="speaker")

            def all_microphones(self, include_loopback=False):
                return [Microphone()]

        return Soundcard()

    def test_monitor_feeds_the_original_analyser(self):
        class Recorder:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def record(self, numframes):
                return [(0.25, 0.25)] * numframes

        manager = overlays.OverlayManager(17, overlays.OverlayConfig())
        monitor = win_audio.WindowsAudioMonitor(
            manager, spectrum=False, retry_interval=0.01,
            com_init=lambda: False, com_uninit=lambda: None)
        with mock.patch.dict(
                sys.modules, {"soundcard": self._fake_soundcard(Recorder)}):
            monitor.start()
            try:
                self.assertTrue(self._wait_for_level(monitor))
            finally:
                monitor.stop()

    def test_each_capture_thread_initializes_com(self):
        calls = []

        class Recorder:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def record(self, numframes):
                return [(0.1, 0.1)] * numframes

        manager = overlays.OverlayManager(17, overlays.OverlayConfig())
        monitor = win_audio.WindowsAudioMonitor(
            manager, spectrum=False, retry_interval=0.01,
            com_init=lambda: calls.append("init") or True,
            com_uninit=lambda: calls.append("uninit"))
        with mock.patch.dict(
                sys.modules, {"soundcard": self._fake_soundcard(Recorder)}):
            for _ in range(2):
                monitor.start()
                try:
                    self.assertTrue(self._wait_for_level(monitor))
                finally:
                    monitor.stop()
        self.assertEqual(calls, ["init", "uninit", "init", "uninit"])

    def test_close_errors_do_not_stop_the_capture(self):
        class Recorder:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                raise RuntimeError("Error 0x100000001")

            def record(self, numframes):
                return [(0.2, 0.2)] * numframes

        manager = overlays.OverlayManager(17, overlays.OverlayConfig())
        monitor = win_audio.WindowsAudioMonitor(
            manager, spectrum=False, retry_interval=0.01,
            com_init=lambda: False, com_uninit=lambda: None)
        with mock.patch.dict(
                sys.modules, {"soundcard": self._fake_soundcard(Recorder)}):
            monitor.start()
            try:
                self.assertTrue(self._wait_for_level(monitor))
            finally:
                monitor.stop()
        self.assertIsNone(monitor._last_error)


if __name__ == "__main__":
    unittest.main()
