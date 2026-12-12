# SPDX-License-Identifier: GPL-2.0+
import unittest

from windows.manager import win_admin

BASE = {
    "output_mode": "wled",
    "wled_host": "192.168.1.50",
    "wled_port": "21324",
    "num_leds": "17",
    "usb_device": "COM3",
    "usb_baud": "115200",
    "usb_protocol": "adalight",
}


class TestWindowsValidation(unittest.TestCase):
    def test_com_port_is_accepted(self):
        result = win_admin.validate_settings(dict(BASE))
        self.assertEqual(result["usb_device"], "COM3")
        self.assertEqual(result["wled_host"], "192.168.1.50")

    def test_missing_device_is_rejected(self):
        settings = dict(BASE, usb_device="")
        with self.assertRaises(ValueError):
            win_admin.validate_settings(settings)

    def test_device_with_space_is_rejected(self):
        settings = dict(BASE, usb_device="COM 3")
        with self.assertRaises(ValueError):
            win_admin.validate_settings(settings)

    def test_numeric_validation_is_still_the_original(self):
        settings = dict(BASE, wled_port="70000")
        with self.assertRaises(ValueError):
            win_admin.validate_settings(settings)


if __name__ == "__main__":
    unittest.main()
