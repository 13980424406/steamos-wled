#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""The desktop manager and the bridge must agree on every setting.

Adding one setting used to mean touching the bridge defaults, the runtime
key table, the manager defaults, its form and the greying matrix. These
tests are the guard: a key that exists on one side and not the other, a
default that drifted, or a runtime attribute that is spelled differently
fails here instead of quietly doing nothing on the strip.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT))

import overlays  # noqa: E402
from manager.admin_helper import validate_settings  # noqa: E402
from manager.steamos_wled_manager import (  # noqa: E402
    AUDIO_MODE_CODES,
    DEFAULTS,
    EXTRA_SETTINGS,
    audio_control_states,
)
from steamos_wled_bridge import OVERLAY_DEFAULTS  # noqa: E402

# The bridge leaves `overlay_mode` empty to mean "not configured"; the
# manager has to show something, so it shows the effective default.
KNOWN_DEFAULT_DIFFERENCES = {"overlay_mode"}


class SettingsParityTests(unittest.TestCase):
    def test_the_manager_only_exposes_settings_the_bridge_reads(self):
        self.assertEqual(sorted(set(EXTRA_SETTINGS) - set(OVERLAY_DEFAULTS)),
                         [])

    def test_defaults_match(self):
        for key in sorted(EXTRA_SETTINGS):
            if key in KNOWN_DEFAULT_DIFFERENCES:
                continue
            with self.subTest(key=key):
                self.assertEqual(
                    str(DEFAULTS[key]).lower(),
                    str(OVERLAY_DEFAULTS[key]).lower())

    def test_audio_defaults_exist_for_every_runtime_key(self):
        for key in overlays.AUDIO_RUNTIME_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, OVERLAY_DEFAULTS)

    def test_every_runtime_key_maps_to_a_real_config_attribute(self):
        config = overlays.OverlayConfig()
        for key in overlays.AUDIO_RUNTIME_KEYS:
            with self.subTest(key=key):
                self.assertTrue(
                    hasattr(config, overlays.AUDIO_ATTRIBUTES[key]), key)

    def test_the_key_kinds_are_not_empty(self):
        for table in (overlays.AUDIO_NUMBER_KEYS, overlays.AUDIO_BOOLEAN_KEYS,
                      overlays.AUDIO_COLOR_KEYS, overlays.AUDIO_CHOICE_KEYS):
            self.assertTrue(table)

    def test_the_defaults_this_gui_ships_are_accepted_by_the_helper(self):
        # A default the privileged helper rejects would break every save.
        raw = dict(
            DEFAULTS,
            output_mode="wled",
            wled_host="192.168.1.50",
            wled_port="21324",
            num_leds="17",
            usb_device=DEFAULTS["usb_serial_device"],
            usb_baud=DEFAULTS["usb_serial_baud"],
            usb_protocol=DEFAULTS["usb_serial_protocol"],
            overlay_blend="0",
            notify_duration="3.5",
            achievement_duration="5.0",
        )
        validated = validate_settings(raw, language="en")
        for key in ("audio_threshold", "spectrum_gain", "spectrum_gamma",
                    "audio_level_floor", "audio_level_ceiling",
                    "audio_noise_guard", "audio_bass_threshold",
                    "audio_bass_adapt", "audio_bass_release",
                    "temp_hysteresis", "temp_release"):
            with self.subTest(key=key):
                self.assertAlmostEqual(validated[key], float(DEFAULTS[key]))

    def test_the_greying_matrix_only_names_known_controls(self):
        # The manager greys user-visible keys; a typo here would leave a
        # control enabled that does nothing in the selected mode.
        manager_keys = set(EXTRA_SETTINGS) | {"audio_mode", "audio_overlay"}
        for mode in AUDIO_MODE_CODES:
            for beat_flash in (True, False):
                for palette in ("spectrum", "hue", "ratio"):
                    with self.subTest(mode=mode, beat_flash=beat_flash,
                                      palette=palette):
                        unknown = set(audio_control_states(
                            mode, beat_flash, palette))
                        unknown -= manager_keys
                        self.assertEqual(sorted(unknown), [])

    def test_every_colour_the_bridge_reads_is_editable(self):
        # A colour the bridge honours but the manager cannot reach would be
        # a file-only knob again.
        for key in overlays.AUDIO_COLOR_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, DEFAULTS)
                self.assertIn(key, EXTRA_SETTINGS)
                self.assertIn(key, audio_control_states("gradient"))

    def test_the_ramp_colours_follow_the_frequency_palette(self):
        # `spectrum` only reads the two ramp colours with the default
        # palette; with `hue` or `ratio` they do nothing.
        self.assertTrue(audio_control_states("spectrum", True,
                                             "spectrum")["audio_color_low"])
        for palette in ("hue", "ratio"):
            with self.subTest(palette=palette):
                states = audio_control_states("spectrum", True, palette)
                self.assertFalse(states["audio_color_low"])
                self.assertFalse(states["audio_color_high"])

    def test_the_single_colour_covers_every_mode_that_uses_it(self):
        for mode in ("solid", "pulse", "bass"):
            with self.subTest(mode=mode):
                self.assertTrue(audio_control_states(mode)["audio_solid_color"])
        for mode in ("gradient", "spectrum"):
            with self.subTest(mode=mode):
                self.assertFalse(
                    audio_control_states(mode)["audio_solid_color"])

    def test_the_hide_switches_are_known_on_every_side(self):
        for key in ("hide_steam_effect", "hide_download_progress"):
            with self.subTest(key=key):
                self.assertIn(key, DEFAULTS)
                self.assertIn(key, EXTRA_SETTINGS)
                self.assertIn(key, OVERLAY_DEFAULTS)
                self.assertIn(key, overlays.AUDIO_RUNTIME_KEYS)
                self.assertIn(key, audio_control_states("gradient"))

    def test_the_hide_switches_follow_the_audio_master(self):
        # They only make sense while the audio layer is the thing covering
        # Steam's picture, so the manager greys them out with it.
        for key in ("hide_steam_effect", "hide_download_progress"):
            with self.subTest(key=key):
                self.assertTrue(audio_control_states(
                    "gradient", audio_enabled=True)[key])
                self.assertFalse(audio_control_states(
                    "gradient", audio_enabled=False)[key])
                # ... whatever the display mode is.
                for mode in AUDIO_MODE_CODES:
                    self.assertFalse(audio_control_states(
                        mode, audio_enabled=False)[key])


if __name__ == "__main__":
    unittest.main()
