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


class ColourDialogTests(unittest.TestCase):
    """tkinter's own colour chooser is English; ours must not be."""

    def setUp(self):
        import tkinter as tk
        from manager.steamos_wled_manager import ColourDialog

        try:
            self.root = tk.Tk()
        except Exception as exc:            # no display in CI
            self.skipTest("tkinter unavailable: %s" % exc)
        self.addCleanup(self._destroy)
        self.root.withdraw()
        self.Dialog = ColourDialog

    def _destroy(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _dialog(self, language="zh", colour=(10, 200, 30)):
        from manager.i18n import translate

        dialog = self.Dialog(
            self.root,
            translate(language, "color_pick_title",
                      label=translate(language, "audio_color_low")),
            colour, language)
        self.addCleanup(self._close, dialog)
        return dialog

    def _close(self, dialog):
        try:
            dialog.destroy()
        except Exception:
            pass

    def _texts(self, widget):
        found = []
        for child in widget.winfo_children():
            try:
                if "text" in child.keys() and child.cget("text"):
                    found.append(child.cget("text"))
            except Exception:
                pass
            found.extend(self._texts(child))
        return found

    def test_every_label_is_in_the_selected_language(self):
        from manager.i18n import translate

        for language in ("zh", "en"):
            with self.subTest(language=language):
                dialog = self._dialog(language)
                texts = self._texts(dialog)
                for key in ("color_preview", "color_red", "color_green",
                            "color_blue", "color_hue", "color_saturation",
                            "color_value", "color_presets"):
                    self.assertIn(translate(language, key), texts)
                # The buttons carry their own text: a label parked inside
                # one would leave the button blank on screen.
                self.assertEqual(dialog.ok_button.cget("text"),
                                 translate(language, "color_ok"))
                self.assertEqual(dialog.cancel_button.cget("text"),
                                 translate(language, "color_cancel"))

    def test_the_dialog_opens_on_the_current_colour(self):
        dialog = self._dialog(colour=(10, 200, 30))
        self.assertEqual([var.get() for var in dialog.channel_vars],
                         [10, 200, 30])
        self.assertEqual(dialog.hex_label.cget("text"), "#0AC81E")

    def test_the_hue_slider_reaches_the_rgb_channels(self):
        dialog = self._dialog(colour=(10, 200, 30))
        for scale, value in zip(dialog.hsv_scales, (0, 100, 100)):
            scale.set(value)
        dialog._scale_moved()
        self.assertEqual(dialog._rgb, [255, 0, 0])
        self.assertEqual([var.get() for var in dialog.channel_vars],
                         [255, 0, 0])

    def test_a_new_colour_moves_the_sliders(self):
        dialog = self._dialog()
        dialog.set_rgb((0, 0, 255))
        hue = float(dialog.hsv_scales[0].get())
        self.assertAlmostEqual(hue, 240, delta=2)
        self.assertAlmostEqual(float(dialog.hsv_scales[1].get()), 100)

    def test_ok_returns_the_colour_and_cancel_returns_nothing(self):
        dialog = self._dialog()
        dialog.set_rgb((1, 2, 3))
        dialog._ok()
        self.assertEqual(dialog.result, (1, 2, 3))

        cancelled = self._dialog()
        cancelled._cancel()
        self.assertIsNone(cancelled.result)

    def test_out_of_range_channels_are_clamped(self):
        from manager.steamos_wled_manager import clamp_channel

        self.assertEqual(clamp_channel(-4), 0)
        self.assertEqual(clamp_channel(300), 255)
        self.assertEqual(clamp_channel("128"), 128)
        self.assertEqual(clamp_channel("nonsense"), 0)


class ServiceStatusTests(unittest.TestCase):
    """The status line combines a translated template with systemd's word."""

    class FakeBox(object):
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    def setUp(self):
        import tkinter
        import subprocess
        from unittest import mock
        from manager import steamos_wled_manager as manager_module

        try:
            tkinter.Tk().destroy()
        except Exception as exc:
            self.skipTest("tkinter unavailable: %s" % exc)
        self.manager_module = manager_module
        self.answer = subprocess.CompletedProcess(
            ["systemctl"], 0, stdout="active\n", stderr="")
        patches = (
            mock.patch.object(manager_module, "messagebox", self.FakeBox()),
            mock.patch.object(manager_module.Manager, "_load_current",
                              lambda self: None),
            mock.patch.object(manager_module, "load_language_preference",
                              return_value="zh"),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.window = manager_module.Manager()
        self.addCleanup(self.window.destroy)

    def _poll(self):
        from unittest import mock

        with mock.patch.object(self.manager_module.subprocess, "run",
                               return_value=self.answer):
            self.window._refresh_status()

    def test_the_state_word_is_translated_and_retranslated(self):
        window = self.window
        self._poll()
        self.assertIn("运行中", window.status.get())
        self.assertNotIn("active", window.status.get())

        window.language = "en"
        window._apply_language()
        self.assertIn("running", window.status.get())
        self.assertNotIn("运行中", window.status.get())

    def test_an_empty_answer_is_not_shown_as_blank(self):
        from types import SimpleNamespace

        self.answer = SimpleNamespace(stdout="", stderr="")
        self._poll()
        self.assertIn("未知", self.window.status.get())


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

    def test_the_blend_factor_only_applies_to_the_blend_policy(self):
        from manager.i18n import translate

        window = self.window
        window.notebook.select(window.events_tab)
        window.update()
        # A fresh window is on "preempt", so the factor starts greyed.
        self.assertEqual(self._state(window.overlay_blend_entry), "disabled")
        for code in ("preempt", "idle_only", "off"):
            window.overlay_mode.set(translate(window.language, "policy_" + code))
            window._overlay_mode_changed()
            self.assertEqual(self._state(window.overlay_blend_entry),
                             "disabled")
        window.overlay_mode.set(translate(window.language, "policy_blend"))
        window._overlay_mode_changed()
        self.assertEqual(self._state(window.overlay_blend_entry), "normal")
        # The value stays readable so switching back does not lose it.
        self.assertEqual(str(window.overlay_blend_entry.cget("textvariable")),
                         str(window.overlay_blend))

    def test_the_blend_factor_ends_where_the_policy_combo_does(self):
        from manager.i18n import translate

        window = self.window
        window.notebook.select(window.events_tab)
        window.overlay_mode.set(translate(window.language, "policy_blend"))
        window._overlay_mode_changed()
        window.update()
        combo = window.overlay_mode_combo
        entry = window.overlay_blend_entry
        # Same left edge (the policy combo starts after the label) and the
        # same right edge, so the factor reads as the policy's parameter.
        self.assertEqual(entry.winfo_rootx(), combo.winfo_rootx())
        self.assertEqual(entry.winfo_rootx() + entry.winfo_width(),
                         combo.winfo_rootx() + combo.winfo_width())
        self.assertGreater(entry.winfo_width(), 300)

    def test_the_live_status_is_re_translated_on_a_language_switch(self):
        from manager.i18n import translate

        window = self.window
        window.language = "zh"
        window._apply_language()
        window._set_live_status("live_preview_sent")
        self.assertEqual(window.live_status.get(),
                         translate("zh", "live_preview_sent"))

        window.language = "en"
        window._apply_language()
        self.assertEqual(window.live_status.get(),
                         translate("en", "live_preview_sent"))
        self.assertNotIn("实时", window.live_status.get())

    def test_the_display_mode_hint_is_re_translated_too(self):
        window = self.window
        window.language = "zh"
        window._apply_language()
        self.assertIn("当前显示模式", window.advanced_mode_hint.get())
        window.language = "en"
        window._apply_language()
        self.assertIn("Current display mode", window.advanced_mode_hint.get())

    def test_the_service_state_follows_the_language(self):
        """``systemctl`` answers in English: the word must be retranslated."""
        window = self.window
        window.language = "zh"
        window._status_state = "active"
        window._status_key = "status"
        window._status_values = {}
        window._apply_language()
        self.assertIn("运行中", window.status.get())
        # The raw word must not leak into the Chinese UI.
        self.assertNotIn("active", window.status.get())

        # Switching language must not leave the Chinese word behind.
        window.language = "en"
        window._apply_language()
        self.assertIn("running", window.status.get())
        self.assertNotIn("运行中", window.status.get())

    def test_a_window_first_built_in_english_is_fully_translated(self):
        """Constructor-time strings must follow the saved preference too."""
        from unittest import mock
        from manager import steamos_wled_manager as manager_module
        from manager.i18n import translate

        with mock.patch.object(manager_module, "load_language_preference",
                               return_value="en"):
            window = manager_module.Manager()
        self.addCleanup(window.destroy)
        self.assertEqual(window.language, "en")
        self.assertEqual(window.title(), translate("en", "title"))
        self.assertEqual(window.color_low_button.cget("text"),
                         translate("en", "pick_color"))
        self.assertEqual(window.notebook.tab(window.audio_tab, "text"),
                         translate("en", "tab_audio"))
        self.assertIn(translate("en", "policy_blend"),
                      window.overlay_mode_combo.cget("values"))

    def test_the_window_can_be_resized_in_both_languages(self):
        from manager import steamos_wled_manager as manager_module

        window = self.window
        self.assertEqual(window.resizable(), (True, True))
        window.update()
        available_width = max(1, window.winfo_screenwidth() - 48)
        available_height = max(1, window.winfo_screenheight() - 80)
        expected_width = min(
            max(manager_module.WINDOW_WIDTH, window.winfo_reqwidth()),
            available_width)
        expected_height = min(
            max(manager_module.WINDOW_HEIGHT, window.winfo_reqheight()),
            available_height)
        self.assertEqual(
            window.geometry().split("+")[0],
            "%dx%d" % (expected_width, expected_height))
        resized = "%dx%d" % (manager_module.WINDOW_WIDTH + 40,
                             manager_module.WINDOW_HEIGHT + 40)
        window.geometry(resized)
        window.update()
        self.assertEqual(window.geometry().split("+")[0], resized)
        for language in ("zh", "en"):
            window.language = language
            window._apply_language()
            window.update()
            self.assertEqual(window.geometry().split("+")[0], resized)

    def test_no_combo_clips_its_longest_option(self):
        """A width that fits "Gradient" clips "低音炮（低频全亮）"."""
        from tkinter import font as tkfont
        from manager import steamos_wled_manager as manager_module

        window = self.window
        default = tkfont.nametofont("TkDefaultFont")
        text = tkfont.nametofont("TkTextFont")
        unit = max(default.measure("0"), text.measure("0"), 1)

        def combos(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TCombobox":
                    yield child
                yield from combos(child)

        for language in ("zh", "en"):
            window.language = language
            window._apply_language()
            window.update()
            for combo in combos(window):
                values = combo.cget("values")
                if not values:
                    continue
                widest = max(
                    max(default.measure(str(value)),
                        text.measure(str(value))) for value in values)
                available = int(combo.cget("width")) * unit
                with self.subTest(language=language,
                                  values=values[0]):
                    self.assertGreaterEqual(
                        available, widest + manager_module.COMBO_CHROME_PX)

    def test_the_display_mode_list_is_fully_readable(self):
        from manager.i18n import translate

        window = self.window
        for language in ("zh", "en"):
            window.language = language
            window._apply_language()
            window.update()
            self.assertEqual(
                window.audio_mode_combo.cget("values")[4],
                translate(language, "audio_bass"))
            # The longest option must be wider than the field, not clipped.
            self.assertGreater(window.audio_mode_combo.winfo_reqwidth(), 120)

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
        with mock.patch.object(
                manager_module.ColourDialog, "show",
                return_value=(12, 34, 56)) as show:
            window._pick_colour("audio_color_low")
        self.assertTrue(show.called)
        self.assertEqual(window.color_low.get(), "12,34,56")
        self.assertEqual(
            window._audio_live_payload()["audio_color_low"], "12,34,56")

    def test_a_cancelled_picker_keeps_the_colour(self):
        from unittest import mock
        from manager import steamos_wled_manager as manager_module

        window = self.window
        window.color_solid.set("1,2,3")
        with mock.patch.object(
                manager_module.ColourDialog, "show", return_value=None):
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
