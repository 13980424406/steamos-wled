# SPDX-License-Identifier: GPL-2.0+
import os
import tempfile
import unittest
from unittest import mock

from windows.manager import win_service


class TestService(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(
            os.environ,
            {"STEAMOS_WLED_STATE_DIR": self.temp.name,
             "STEAMOS_WLED_EVENT_PORT": "29876"},
            clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_current_process_is_alive(self):
        self.assertTrue(win_service.process_alive(os.getpid()))

    def test_bogus_pid_is_not_alive(self):
        self.assertFalse(win_service.process_alive(999_999_999))

    def test_status_is_inactive_without_a_bridge(self):
        self.assertEqual(win_service.status(), "inactive")

    def test_read_pid_tolerates_missing_file(self):
        self.assertIsNone(win_service.read_pid())


if __name__ == "__main__":
    unittest.main()
