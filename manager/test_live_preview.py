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

    class FakeClient(object):
        """Stands in for the AF_UNIX datagram socket the manager opens."""

        def __init__(self, reply):
            self.reply = reply
            self.calls = []

        def settimeout(self, value):
            self.calls.append(("settimeout", value))

        def bind(self, name):
            self.calls.append(("bind", name))

        def sendto(self, payload, path):
            self.calls.append(("sendto", payload))

        def recvfrom(self, size):
            return self.reply, "/tmp/client.sock"

        def close(self):
            self.calls.append(("close",))

    def _push(self, reply):
        from unittest import mock

        from manager import steamos_wled_manager as module

        client = self.FakeClient(reply)
        self.window._ready = True
        with mock.patch.object(module.socket, "socket", lambda *a: client), \
                mock.patch.object(module.socket, "AF_UNIX", 1, create=True):
            self.window._send_live_preview()
        return client

    def test_a_live_push_binds_so_it_can_read_the_answer(self):
        client = self._push(b'{"ok": true, "applied": {"audio_mode": "bass"}}')
        self.assertEqual(client.calls[1][0], "bind")
        self.assertIn("\0steamos-wled-manager-", client.calls[1][1])
        self.assertEqual(client.calls[-1][0], "close")

    def test_a_refused_value_is_reported_instead_of_applied(self):
        self._push(b'{"ok": false, "error": "audio_mode"}')
        self.assertIn("audio_mode", self.window.live_status.get())

    def test_an_accepted_value_says_applied(self):
        from manager.i18n import translate

        self._push(b'{"ok": true, "applied": {"audio_mode": "bass"}}')
        self.assertEqual(
            self.window.live_status.get(),
            translate(self.window.language, "live_preview_sent"))

    def test_every_pushed_setting_is_accepted_by_the_bridge(self):
        import sys

        sys.path.insert(0, str(ROOT / "bridge"))
        import overlays

        pushed = set(self.window._audio_live_payload())
        self.assertEqual(sorted(pushed - set(overlays.AUDIO_RUNTIME_KEYS)), [])

    def test_the_hide_switches_are_pushed_and_saved(self):
        window = self.window
        window.audio_enabled.set(True)
        window.hide_effect.set(True)
        window.hide_download.set(False)
        payload = window._audio_live_payload()
        self.assertEqual(payload["hide_steam_effect"], "true")
        self.assertEqual(payload["hide_download_progress"], "false")
        saved = window._settings()
        self.assertTrue(saved["hide_steam_effect"])
        self.assertFalse(saved["hide_download_progress"])

    def test_advanced_greying_follows_the_mode(self):
        from manager.i18n import translate

        window = self.window
        window.audio_mode.set(translate(window.language, "audio_spectrum"))
        window._audio_mode_changed()
        self.assertEqual(self._state(window.spectrum_gain_entry), "normal")
        self.assertEqual(self._state(window.audio_bass_threshold_entry),
                         "disabled")
        self.assertEqual(self._state(window.audio_level_floor_entry),
                         "normal")

        window.audio_mode.set(translate(window.language, "audio_bass"))
        window._audio_mode_changed()
        self.assertEqual(self._state(window.spectrum_gain_entry), "disabled")
        self.assertEqual(self._state(window.audio_bass_threshold_entry),
                         "normal")
        # The bass gate is what the guard protects in this mode.
        self.assertEqual(self._state(window.audio_noise_guard_entry),
                         "normal")

    def test_the_noise_guard_follows_the_flash_switch(self):
        from manager.i18n import translate

        window = self.window
        window.audio_mode.set(translate(window.language, "audio_gradient"))
        window.beat_enabled.set(False)
        window._beat_flash_toggled()
        self.assertEqual(self._state(window.audio_noise_guard_entry),
                         "disabled")
        window.beat_enabled.set(True)
        window._beat_flash_toggled()
        self.assertEqual(self._state(window.audio_noise_guard_entry),
                         "normal")

    def test_the_audio_tab_keeps_its_masters_above_the_panels(self):
        window = self.window
        self.assertEqual(len(window.notebook.tabs()), 4)
        self.assertEqual(len(window.level_notebook.tabs()), 2)
        # The switch and the mode selector are not inside either panel.
        self.assertIs(window.audio_enabled_check.master, window.audio_tab)
        self.assertIs(window.audio_mode_combo.master.master,
                      window.audio_tab)
        self.assertIs(window.audio_direction_combo.master.master,
                      window.regular_page)
        self.assertIs(window.spectrum_gain_entry.master.master,
                      window.advanced_page)

    def test_the_hide_switches_share_the_display_mode_line(self):
        window = self.window
        self.assertIs(window.hide_effect_check.master,
                      window.audio_mode_combo.master)
        self.assertIs(window.hide_download_check.master,
                      window.audio_mode_combo.master)
        # One row for all three, and it sits between the master switch
        # and the panels, so the block does not grow.
        self.assertEqual(int(window.hide_effect_check.grid_info()["row"]),
                         int(window.audio_mode_combo.grid_info()["row"]))
        self.assertEqual(int(window.hide_download_check.grid_info()["row"]),
                         int(window.audio_mode_combo.grid_info()["row"]))
        self.assertLess(int(window.audio_enabled_check.grid_info()["row"]),
                        int(window.audio_mode_combo.master.grid_info()["row"]))
        self.assertLess(int(window.audio_mode_combo.master.grid_info()["row"]),
                        int(window.level_notebook.grid_info()["row"]))

    def test_the_hide_switches_follow_the_master_switch(self):
        window = self.window
        window.audio_enabled.set(False)
        window._audio_overlay_toggled()
        self.assertEqual(self._state(window.hide_effect_check), "disabled")
        self.assertEqual(self._state(window.hide_download_check), "disabled")
        window.audio_enabled.set(True)
        window._audio_overlay_toggled()
        self.assertEqual(self._state(window.hide_effect_check), "normal")
        self.assertEqual(self._state(window.hide_download_check), "normal")

    def test_temperature_is_a_tab_of_its_own(self):
        window = self.window
        self.assertIs(window.temp_hysteresis_entry.master.master,
                      window.temperature_tab)
        for key in ("temp_overlay", "temp_threshold_warm",
                    "temp_threshold_hot", "temp_indicator_leds",
                    "temp_hysteresis", "temp_release"):
            self.assertIn(key, window._text_widgets)

    def _state(self, widget):
        return str(widget.cget("state"))

    def test_the_two_number_rows_share_one_aligned_grid(self):
        window = self.window
        window.notebook.select(window.audio_tab)
        window.update()
        attack = window.audio_attack_entry
        release = window.audio_fall_entry
        hold = window.audio_peak_hold_entry
        fall = window.audio_peak_fall_entry
        # Both rows keep the same label/entry columns ...
        self.assertEqual(attack.winfo_x(), hold.winfo_x())
        self.assertEqual(release.winfo_x(), fall.winfo_x())
        self.assertLess(attack.winfo_x(), release.winfo_x())
        # ... and the pairs sit on one line instead of stacking.
        self.assertEqual(attack.winfo_y(), release.winfo_y())
        self.assertEqual(hold.winfo_y(), fall.winfo_y())
        self.assertLess(attack.winfo_y(), hold.winfo_y())

    def test_the_regular_page_pairs_each_setting_with_another(self):
        """One control per row left the right half of the page empty."""
        window = self.window
        window.notebook.select(window.audio_tab)
        window.update()
        for left, right in ((window.audio_direction_combo,
                             window.audio_release_entry),
                            (window.audio_palette_combo,
                             window.audio_agc_combo),
                            (window.beat_flash_check,
                             window.beat_sensitivity_entry)):
            self.assertIs(left.master, right.master)
            self.assertEqual(left.winfo_y(), right.winfo_y())
            self.assertGreater(right.winfo_x(), left.winfo_x())
        # Every control in the table shares one width per column, so a
        # combo and the number next to it line up.
        self.assertEqual(window.audio_release_entry.winfo_width(),
                         window.audio_direction_combo.winfo_width())
        self.assertEqual(window.audio_agc_combo.winfo_width(),
                         window.audio_palette_combo.winfo_width())

    def test_the_colour_row_greys_by_mode_and_palette(self):
        from manager.i18n import translate

        window = self.window
        for mode, ramp, solid in (("gradient", "normal", "disabled"),
                                  ("solid", "disabled", "normal"),
                                  ("pulse", "disabled", "normal"),
                                  ("bass", "disabled", "normal")):
            with self.subTest(mode=mode):
                window.audio_mode.set(
                    translate(window.language, "audio_" + mode))
                window._audio_mode_changed()
                self.assertEqual(self._state(window.color_low_button), ramp)
                self.assertEqual(self._state(window.color_solid_button),
                                 solid)
        window.audio_mode.set(translate(window.language, "audio_spectrum"))
        window._audio_mode_changed()
        window.audio_palette.set(
            translate(window.language, "palette_spectrum"))
        window._audio_palette_changed()
        self.assertEqual(self._state(window.color_low_button), "normal")
        window.audio_palette.set(translate(window.language, "palette_hue"))
        window._audio_palette_changed()
        self.assertEqual(self._state(window.color_low_button), "disabled")
        self.assertEqual(self._state(window.color_high_button), "disabled")

    def test_picking_a_colour_updates_the_value_and_the_push(self):
        from unittest import mock
        from manager import steamos_wled_manager as manager_module

        window = self.window
        with mock.patch.object(manager_module, "colorchooser") as chooser:
            chooser.askcolor.return_value = ((12, 34, 56), "#0c2238")
            window._pick_colour("audio_color_low")
        self.assertEqual(window.color_low.get(), "12,34,56")
        self.assertEqual(
            window._audio_live_payload()["audio_color_low"], "12,34,56")

    def test_a_cancelled_picker_keeps_the_colour(self):
        from unittest import mock
        from manager import steamos_wled_manager as manager_module

        window = self.window
        window.color_solid.set("1,2,3")
        with mock.patch.object(manager_module, "colorchooser") as chooser:
            chooser.askcolor.return_value = (None, None)
            window._pick_colour("audio_solid_color")
        self.assertEqual(window.color_solid.get(), "1,2,3")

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
