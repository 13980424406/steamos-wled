# SPDX-License-Identifier: GPL-2.0+
import sys
import types
import unittest
from unittest import mock

from windows.common import bootstrap_paths

bootstrap_paths()

import usb_serial as core_usb  # noqa: E402

from windows.bridge import win_serial  # noqa: E402


class FakePort:
    def __init__(self, device, **kwargs):
        self.port = device
        self.kwargs = kwargs
        self.writes = []
        self.closed = False
        self.flushes = 0

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def flush(self):
        self.flushes += 1

    def close(self):
        self.closed = True


class TestWindowsSerialSender(unittest.TestCase):
    def setUp(self):
        self.port = None

        def factory(device, **kwargs):
            self.port = FakePort(device, **kwargs)
            return self.port

        module = types.SimpleNamespace(Serial=factory)
        self.patcher = mock.patch.dict(sys.modules, {"serial": module})
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_adalight_bytes_match_the_original_encoder(self):
        pixels = [(1, 2, 3), (4, 5, 6)]
        sender = win_serial.WindowsSerialSender("COM3", protocol="adalight")
        sender.send_pixels(pixels)
        self.assertEqual(self.port.writes,
                         [core_usb.encode_adalight_frame(pixels)])
        self.assertFalse(self.port.closed)
        sender.close()
        self.assertTrue(self.port.closed)

    def test_json_protocol_initialises_once(self):
        pixels = [(9, 8, 7)]
        sender = win_serial.WindowsSerialSender("COM3", protocol="json")
        sender.send_pixels(pixels)
        sender.send_pixels(pixels)
        self.assertEqual(self.port.writes[0], b'{"on":true}\n')
        self.assertEqual(self.port.writes.count(b'{"on":true}\n'), 1)
        self.assertEqual(self.port.writes[1],
                         core_usb.encode_json_serial_frame(pixels))

    def test_unsupported_baud_is_rejected_before_opening(self):
        with self.assertRaises(ValueError):
            win_serial.WindowsSerialSender("COM3", baud=1234)


if __name__ == "__main__":
    unittest.main()
