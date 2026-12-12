# SPDX-License-Identifier: GPL-2.0+
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from windows import common


class TestCommon(unittest.TestCase):
    def test_state_and_install_dirs_follow_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            env = {
                "STEAMOS_WLED_STATE_DIR": os.path.join(temp, "state"),
                "STEAMOS_WLED_INSTALL_DIR": os.path.join(temp, "app"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(common.state_dir(), Path(env["STEAMOS_WLED_STATE_DIR"]))
                self.assertEqual(common.install_dir(), Path(env["STEAMOS_WLED_INSTALL_DIR"]))
                self.assertEqual(common.pid_path(),
                                 common.state_dir() / "bridge.pid")

    def test_config_path_override(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "custom.conf"
            with mock.patch.dict(os.environ,
                                 {"STEAMOS_WLED_CONFIG": str(target)},
                                 clear=False):
                self.assertEqual(common.config_path(), target)

    def test_atomic_write_creates_parent_and_replaces(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "nested" / "file.txt"
            common.atomic_write_text(target, "one")
            common.atomic_write_text(target, "two")
            self.assertEqual(target.read_text(encoding="utf-8"), "two")

    def test_bootstrap_paths_is_idempotent(self):
        import sys
        common.bootstrap_paths()
        before = list(sys.path)
        common.bootstrap_paths()
        self.assertEqual(before, list(sys.path))
        self.assertIn(str(common.BRIDGE_DIR), sys.path)


if __name__ == "__main__":
    unittest.main()
