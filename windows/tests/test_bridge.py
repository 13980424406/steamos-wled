# SPDX-License-Identifier: GPL-2.0+
import os
import tempfile
import time
import unittest
from unittest import mock

from windows.common import bootstrap_paths, pid_path

bootstrap_paths()

import steamos_wled_bridge as core  # noqa: E402

from windows.bridge import win_bridge  # noqa: E402


class FakeOutput:
    def __init__(self):
        self.frames = []
        self.closed = False

    def send_rgb(self, rgb):
        self.frames.append(list(rgb))

    def close(self):
        self.closed = True


class TestOutputAssembly(unittest.TestCase):
    def test_wled_only_builds_one_leg(self):
        config = {
            "output_mode": "wled",
            "wled_host": "127.0.0.1",
            "wled_port": 21324,
        }
        outputs = win_bridge.build_outputs(config)
        try:
            self.assertEqual([name for name, _ in outputs], ["wled"])
        finally:
            for _, output in outputs:
                output.close()

    def test_missing_host_is_an_error(self):
        with self.assertRaises(ValueError):
            win_bridge.build_outputs(
                {"output_mode": "wled", "wled_host": ""})

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            win_bridge.build_outputs({"output_mode": "dmx"})


class TestBridgeLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ, {"STEAMOS_WLED_STATE_DIR": self.temp.name},
            clear=False)
        self.env.start()
        self.config = core.load_config("/nonexistent/config")
        self.config["overlay"]["audio_overlay"] = "false"
        self.config["overlay"]["temp_overlay"] = "false"
        self.output = FakeOutput()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_start_writes_pid_and_stop_cleans_up(self):
        service = win_bridge.BridgeService(
            self.config, outputs=[("fake", self.output)],
            start_sources=False)
        service.start()
        try:
            self.assertTrue(pid_path().is_file())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not self.output.frames:
                time.sleep(0.01)
            self.assertTrue(self.output.frames)
        finally:
            service.stop()
        self.assertFalse(pid_path().exists())
        self.assertTrue(self.output.closed)
        self.assertTrue(all(pixel == (0, 0, 0)
                            for pixel in self.output.frames[-1]))


if __name__ == "__main__":
    unittest.main()
