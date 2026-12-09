#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Tests for the live audio preview the manager pushes to the bridge.

Editing an audio setting in the manager has to reach the running service
as one socket line, before anything is written to disk.
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from manager.steamos_wled_manager import (  # noqa: E402
    PreviewStrip,
    audio_control_states,
    audio_preview_command,
    preview_colors,
)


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


class PreviewColorTests(unittest.TestCase):
    """The strip widget is fed by a socket reply, so it must tolerate junk."""

    def test_bridge_frame_becomes_tuples(self):
        colors = preview_colors(
            {"leds": 3, "frame": [[255, 0, 0], [0, 128, 255], [1, 2, 3]]})
        self.assertEqual(colors, [(255, 0, 0), (0, 128, 255), (1, 2, 3)])

    def test_channels_are_clamped(self):
        colors = preview_colors({"frame": [[300, -5, 12]]})
        self.assertEqual(colors, [(255, 0, 12)])

    def test_missing_frame_uses_the_reported_length(self):
        self.assertEqual(preview_colors({"leds": 8, "frame": None}),
                         [(0, 0, 0)] * 8)
        self.assertEqual(preview_colors({"ok": True}), [(0, 0, 0)] * 17)

    def test_junk_falls_back_to_a_dark_strip(self):
        self.assertEqual(preview_colors(None), [(0, 0, 0)] * 17)
        self.assertEqual(preview_colors({"leds": "many"}), [(0, 0, 0)] * 17)
        self.assertEqual(preview_colors({"frame": [["a", 1, 2]]}),
                         [(0, 0, 0)])


class PreviewStripTests(unittest.TestCase):
    def setUp(self):
        try:
            import tkinter as tk
            self.root = tk.Tk()
        except Exception as exc:            # no display in CI
            self.skipTest("tkinter unavailable: %s" % exc)
        self.addCleanup(self.root.destroy)
        self.root.withdraw()

    def test_draws_one_rectangle_per_led(self):
        strip = PreviewStrip(self.root, leds=8)
        self.assertEqual(len(strip._items), 8)
        strip.show_frame([(255, 0, 0)] * 8)
        self.assertEqual(strip.itemcget(strip._items[0], "fill"), "#ff0000")

    def test_rebuilds_when_the_led_count_changes(self):
        strip = PreviewStrip(self.root, leds=8)
        strip.show_frame([(0, 0, 255)] * 4)
        self.assertEqual(len(strip._items), 4)
        self.assertEqual(strip.itemcget(strip._items[-1], "fill"), "#0000ff")

    def test_empty_frame_goes_dark(self):
        strip = PreviewStrip(self.root, leds=4)
        strip.show_frame([(9, 9, 9)] * 4)
        strip.show_frame([])
        self.assertEqual(strip.itemcget(strip._items[0], "fill"), "#000000")


class PreviewPollTests(unittest.TestCase):
    """The poll loop must turn a bridge reply into pixels, and stay quiet
    when the service is not running."""

    class FakeBox(object):
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    class FakeSocket(object):
        def __init__(self, reply=None, error=None):
            self.reply = (b'{"ok": true, "leds": 1, "frame": [[0, 0, 0]]}'
                          if reply is None else reply)
            self.error = error
            self.sent = []
            self.closed = False

        def sendto(self, payload, path):
            if self.error is not None:
                raise self.error
            self.sent.append((payload, path))

        def recvfrom(self, size):
            return self.reply, "/run/steamos-wled/events.sock"

        def close(self):
            self.closed = True

    def setUp(self):
        import tkinter
        from unittest import mock
        from manager import steamos_wled_manager as manager_module

        try:
            tkinter.Tk().destroy()
        except Exception as exc:
            self.skipTest("tkinter unavailable: %s" % exc)
        patches = (
            mock.patch.object(manager_module, "messagebox", self.FakeBox()),
            mock.patch.object(manager_module.Manager, "_load_current",
                              lambda self: None),
            mock.patch.object(manager_module.Manager, "_refresh_status",
                              lambda self: None),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.window = manager_module.Manager()
        self.addCleanup(self.window.destroy)
        self.addCleanup(self.window._preview_stop)

    def test_a_reply_becomes_the_strip(self):
        self.window._preview_socket = self.FakeSocket(json.dumps({
            "ok": True, "leds": 3,
            "frame": [[255, 0, 0], [0, 255, 0], [0, 0, 255]],
        }).encode("utf-8"))
        self.window._preview_poll()
        strip = self.window.preview_strip
        self.assertEqual(len(strip._items), 3)
        fills = [strip.itemcget(item, "fill") for item in strip._items]
        self.assertEqual(fills, ["#ff0000", "#00ff00", "#0000ff"])
        self.assertEqual(self.window._preview_socket.sent[0][0], b"preview")

    def test_a_dead_service_leaves_a_dark_strip(self):
        self.window.preview_strip.show_frame([(255, 255, 255)] * 4)
        self.window._preview_socket = self.FakeSocket(
            error=OSError("no such file"))
        self.window._preview_poll()
        strip = self.window.preview_strip
        self.assertEqual(strip.itemcget(strip._items[0], "fill"), "#000000")

    def test_stop_cancels_the_timer_and_closes_the_socket(self):
        sock = self.FakeSocket()
        self.window._preview_socket = sock
        self.window._preview_poll()
        self.window._preview_stop()
        self.assertIsNone(self.window._preview_socket)
        self.assertIsNone(self.window._preview_job)
        self.assertTrue(sock.closed)

    def _state(self, widget):
        return str(widget.cget("state"))

    def test_the_two_number_rows_share_one_aligned_grid(self):
        window = self.window
        window.notebook.select(window.levels_tab)
        window.update()
        attack = window.audio_attack_entry
        release = window.audio_fall_entry
        hold = window.audio_peak_hold_entry
        fall = window.audio_peak_fall_entry
        # Both rows keep the same label/entry columns ...
        self.assertEqual(attack.winfo_x(), hold.winfo_x())
        self.assertEqual(release.winfo_x(), fall.winfo_x())
        self.assertLess(attack.winfo_x(), release.winfo_x())
        # ... and the last entry ends where the single-value rows end.
        single = window.beat_sensitivity_entry
        self.assertEqual(fall.winfo_rootx() + fall.winfo_width(),
                         single.winfo_rootx() + single.winfo_width())

    def test_greying_follows_the_selected_mode(self):
        from manager.i18n import translate

        window = self.window
        window.audio_mode.set(translate(window.language, "audio_gradient"))
        window._audio_mode_changed()
        self.assertEqual(self._state(window.audio_peak_hold_entry), "normal")
        self.assertEqual(self._state(window.audio_peak_fall_entry), "normal")
        self.assertEqual(self._state(window.audio_attack_entry), "disabled")
        self.assertEqual(self._state(window.audio_agc_combo), "disabled")

        window.audio_mode.set(translate(window.language, "audio_spectrum"))
        window._audio_mode_changed()
        self.assertEqual(self._state(window.audio_peak_hold_entry), "disabled")
        self.assertEqual(self._state(window.audio_peak_fall_entry), "disabled")
        self.assertEqual(self._state(window.audio_attack_entry), "normal")
        self.assertEqual(self._state(window.audio_agc_combo), "readonly")

    def test_greying_follows_the_beat_flash_switch(self):
        from manager.i18n import translate

        window = self.window
        window.audio_mode.set(translate(window.language, "audio_gradient"))
        window.beat_enabled.set(True)
        window._beat_flash_toggled()
        self.assertEqual(self._state(window.beat_sensitivity_entry), "normal")
        window.beat_enabled.set(False)
        window._beat_flash_toggled()
        self.assertEqual(self._state(window.beat_sensitivity_entry),
                         "disabled")
        # The switch itself stays usable.
        self.assertEqual(self._state(window.beat_flash_check), "normal")


class AudioControlStateTests(unittest.TestCase):
    """Greyed-out controls must match what the renderer actually reads."""

    def test_gradient_and_solid_use_direction_and_the_peak_knobs(self):
        for mode in ("gradient", "solid"):
            with self.subTest(mode=mode):
                states = audio_control_states(mode)
                self.assertTrue(states["audio_direction"])
                self.assertTrue(states["beat_flash"])
                self.assertTrue(states["audio_peak_hold"])
                self.assertTrue(states["audio_peak_fall"])
                for key in ("audio_palette", "spectrum_agc",
                            "spectrum_attack", "spectrum_release"):
                    self.assertFalse(states[key], key)

    def test_pulse_has_no_direction_and_no_peak(self):
        states = audio_control_states("pulse")
        self.assertFalse(states["audio_direction"])
        self.assertTrue(states["beat_flash"])
        self.assertFalse(states["audio_palette"])
        self.assertFalse(states["audio_peak_hold"])
        self.assertFalse(states["audio_peak_fall"])

    def test_spectrum_enables_its_own_knobs_only(self):
        states = audio_control_states("spectrum")
        for key in ("audio_direction", "audio_palette", "spectrum_agc",
                    "spectrum_attack", "spectrum_release", "beat_flash"):
            self.assertTrue(states[key], key)
        # No peak marker is drawn in spectrum mode.
        self.assertFalse(states["audio_peak_hold"])
        self.assertFalse(states["audio_peak_fall"])

    def test_bass_only_keeps_the_hold_time_and_direction(self):
        states = audio_control_states("bass")
        self.assertTrue(states["audio_mode"])
        self.assertTrue(states["audio_release"])
        # The bass bar fills from one end, so the direction matters again.
        self.assertTrue(states["audio_direction"])
        self.assertFalse(states["beat_flash"])
        self.assertFalse(states["beat_sensitivity"])
        self.assertFalse(states["audio_palette"])
        self.assertFalse(states["audio_peak_hold"])

    def test_beat_sensitivity_follows_the_flash_switch(self):
        for mode in ("gradient", "solid", "pulse", "spectrum"):
            with self.subTest(mode=mode):
                self.assertTrue(
                    audio_control_states(mode, beat_flash=True)
                    ["beat_sensitivity"])
                self.assertFalse(
                    audio_control_states(mode, beat_flash=False)
                    ["beat_sensitivity"])
                # The switch itself stays usable in those modes.
                self.assertTrue(
                    audio_control_states(mode, beat_flash=False)
                    ["beat_flash"])

    def test_hold_time_always_applies(self):
        for mode in ("gradient", "solid", "pulse", "spectrum", "bass"):
            with self.subTest(mode=mode):
                self.assertTrue(audio_control_states(mode)["audio_release"])


if __name__ == "__main__":
    unittest.main()
