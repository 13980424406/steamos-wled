# SPDX-License-Identifier: GPL-2.0+
import os
import tempfile
import unittest
from unittest import mock

from windows.manager import win_admin

BASE_ARGS = [
    "apply", "--language", "en",
    "--output-mode", "wled",
    "--wled-host", "192.168.1.50",
    "--wled-port", "21324",
    "--num-leds", "17",
    "--usb-device", "COM3",
    "--usb-baud", "115200",
    "--usb-protocol", "adalight",
]


class TestAdminApply(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = os.path.join(self.temp.name, "steamos-wled.conf")
        self.env = mock.patch.dict(
            os.environ,
            {"STEAMOS_WLED_CONFIG": self.config,
             "STEAMOS_WLED_STATE_DIR": self.temp.name},
            clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_apply_reuses_the_original_cli_and_writes_com3(self):
        with mock.patch(
                "windows.manager.win_service.restart") as restart:
            code = win_admin.main(list(BASE_ARGS))
        self.assertEqual(code, 0)
        restart.assert_called_once()
        with open(self.config, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("usb_serial_device = COM3", text)
        self.assertIn("wled_host = 192.168.1.50", text)

    def test_failed_restart_rolls_the_old_config_back(self):
        with open(self.config, "w", encoding="utf-8") as handle:
            handle.write("[steamos-wled]\nwled_host = old\n")
        with mock.patch(
                "windows.manager.win_service.restart",
                side_effect=RuntimeError("boom")):
            code = win_admin.main(list(BASE_ARGS))
        self.assertEqual(code, 1)
        with open(self.config, encoding="utf-8") as handle:
            self.assertIn("wled_host = old", handle.read())


if __name__ == "__main__":
    unittest.main()
