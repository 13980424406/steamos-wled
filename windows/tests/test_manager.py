# SPDX-License-Identifier: GPL-2.0+
import os
import tempfile
import unittest
from unittest import mock

try:
    import tkinter  # noqa: F401
except ImportError:  # pragma: no cover - CI installs python3-tk
    tkinter = None


@unittest.skipIf(tkinter is None, "tkinter is not installed")
class TestManagerConfiguration(unittest.TestCase):
    def test_module_patches_windows_state(self):
        from windows.manager import win_manager

        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.dict(
                    os.environ,
                    {"STEAMOS_WLED_STATE_DIR": temp,
                     "STEAMOS_WLED_EVENT_PORT": "22325"},
                    clear=False):
                win_manager.configure()
                from windows.common import config_path, event_address
                self.assertEqual(win_manager.mgr.CONFIG_PATH, config_path())
                self.assertEqual(win_manager.mgr.EVENT_SOCKET,
                                 event_address())
                self.assertEqual(
                    win_manager.mgr.DEFAULTS["usb_serial_device"], "COM3")
                self.assertFalse(win_manager.mgr._is_steamos())
                self.assertEqual(
                    win_manager.mgr.load_settings.__defaults__[0],
                    config_path())


if __name__ == "__main__":
    unittest.main()
