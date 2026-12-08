#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Tests for the live audio preview the manager pushes to the bridge.

Editing an audio setting in the manager has to reach the running service
as one socket line, before anything is written to disk.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from manager.steamos_wled_manager import audio_preview_command  # noqa: E402


class AudioPreviewCommandTests(unittest.TestCase):
    def test_formats_sorted_key_value_pairs(self):
        line = audio_preview_command({
            "audio_mode": "spectrum",
            "beat_flash": "false",
            "spectrum_attack": 0.55,
        })
        self.assertEqual(
            line,
            "config audio_mode=spectrum beat_flash=false spectrum_attack=0.55")

    def test_single_setting(self):
        self.assertEqual(audio_preview_command({"audio_palette": "hue"}),
                         "config audio_palette=hue")

    def test_rejects_values_with_whitespace(self):
        with self.assertRaises(ValueError):
            audio_preview_command({"audio_mode": "spec trum"})

    def test_empty_settings_is_rejected(self):
        with self.assertRaises(ValueError):
            audio_preview_command({"audio_mode": ""})


if __name__ == "__main__":
    unittest.main()
