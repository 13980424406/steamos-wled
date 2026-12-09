#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Unit tests for the event sources (socket commands, notification rules).

The D-Bus listeners themselves need a real session/system bus and are not
started here; what is tested is everything that decides *what* they do,
which is where the bugs live.
"""

import itertools
import json
import os
import socket
import tempfile
import time
import unittest

from events import (
    EventSocketServer,
    classify_notification,
    parse_command,
)
from overlays import (
    EVENT_ACHIEVEMENT,
    EVENT_NOTIFICATION,
    EVENT_RESUME,
    EVENT_SUSPEND,
    OverlayConfig,
    OverlayManager,
)


class TestParseCommand(unittest.TestCase):
    def test_plain_events(self):
        self.assertEqual(parse_command("suspend"),
                         {"action": "trigger", "event": EVENT_SUSPEND,
                          "color": None, "duration": None})
        self.assertEqual(parse_command("  RESUME  ")["event"], EVENT_RESUME)

    def test_color_and_duration(self):
        command = parse_command("notification 0,120,255 2.5")
        self.assertEqual(command["event"], EVENT_NOTIFICATION)
        self.assertEqual(command["color"], (0, 120, 255))
        self.assertEqual(command["duration"], 2.5)

    def test_control_commands(self):
        self.assertEqual(parse_command("clear"), {"action": "clear"})
        self.assertEqual(parse_command("status"), {"action": "status"})
        self.assertEqual(parse_command("preview"), {"action": "preview"})

    def test_rejects_malformed_input(self):
        for text in ("", "   ", "explode", "notification 300,0,0",
                     "notification 1,2", "achievement soon",
                     "suspend 0.001", "suspend 1000",
                     "config", "config broken", "config =value"):
            self.assertIsNone(parse_command(text), text)

    def test_config_command_carries_settings(self):
        command = parse_command("config audio_mode=spectrum beat_flash=false")
        self.assertEqual(command["action"], "config")
        self.assertEqual(command["settings"],
                         {"audio_mode": "spectrum", "beat_flash": "false"})


class TestClassifyNotification(unittest.TestCase):
    def test_english_achievement(self):
        self.assertEqual(
            classify_notification("Achievement unlocked", "Nice work",
                                  "Steam", "steam"),
            EVENT_ACHIEVEMENT)

    def test_localized_achievements(self):
        cases = (
            ("成就已解锁", "Steam"),
            ("実績を解除しました", "Steam"),
            ("Conquista desbloqueada", "Steam"),
            ("Erfolg freigeschaltet", "Steam"),
            ("Succès débloqué", "Steam"),
            ("Logro desbloqueado", "Steam"),
            ("Достижение получено", "Steam"),
        )
        for summary, app in cases:
            self.assertEqual(
                classify_notification(summary, "", app, "steam"),
                EVENT_ACHIEVEMENT, summary)

    def test_plain_steam_notification(self):
        self.assertEqual(
            classify_notification("Friend online", "player joined",
                                  "Steam", "steam"),
            EVENT_NOTIFICATION)

    def test_non_steam_is_ignored_by_default(self):
        self.assertIsNone(
            classify_notification("Achievement", "", "Slack", "slack"))

    def test_non_steam_can_be_allowed(self):
        self.assertEqual(
            classify_notification("Build finished", "", "CI", "ci",
                                  only_steam=False),
            EVENT_NOTIFICATION)


_CLIENT_COUNTER = itertools.count()


def bound_client(directory):
    """A datagram client with an address of its own.

    The bridge answers by sending back to the address ``recvfrom`` reported,
    so a client that was never bound cannot receive anything and every reply
    silently times out.
    """
    client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    client.bind(os.path.join(
        directory, "client-%d.sock" % next(_CLIENT_COUNTER)))
    client.settimeout(2.0)
    return client


@unittest.skipIf(os.name == "nt", "AF_UNIX datagrams are not available here")
class TestEventSocketServer(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.path = os.path.join(self.directory, "events.sock")
        self.manager = OverlayManager(8, OverlayConfig())
        self.manager.set_base([(10, 10, 10)] * 8)
        self.server = EventSocketServer(self.manager, path=self.path)
        self.addCleanup(self.server.stop)
        if not self.server.start():
            self.skipTest("UNIX datagram socket unavailable")

    def _client(self):
        # An unbound datagram socket has no address the bridge could answer
        # to, so the reply is dropped: give the client one of its own.
        return bound_client(self.directory)

    def _send(self, text, expect_reply=False):
        client = self._client()
        self.addCleanup(client.close)
        client.sendto(text.encode("utf-8"), self.path)
        if expect_reply:
            return client.recvfrom(4096)[0].decode("utf-8")
        return None

    def test_trigger_command_starts_the_layer(self):
        self._send("achievement")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self.manager.governing() == EVENT_ACHIEVEMENT:
                return
            time.sleep(0.02)
        self.fail("achievement overlay never became active")

    def test_malformed_command_is_ignored(self):
        self._send("nonsense")
        time.sleep(0.1)
        self.assertEqual(self.manager.governing(), "steam")

    def test_clear_command_cancels_events(self):
        self._send("notification")
        time.sleep(0.1)
        self._send("clear")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if self.manager.governing() == "steam":
                return
            time.sleep(0.02)
        self.fail("clear did not release the overlay")

    def test_status_replies_with_governing_layer(self):
        reply = self._send("status", expect_reply=True)
        self.assertIn('"governing"', reply)
        self.assertIn('"mode"', reply)

    def test_preview_replies_with_the_last_frame(self):
        # The desktop manager draws this, so the answer has to come back.
        self.manager.compose()
        client = self._client()
        self.addCleanup(client.close)
        client.sendto(b"preview", self.path)
        reply = json.loads(client.recvfrom(65536)[0].decode("utf-8"))
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["leds"], 8)
        self.assertEqual(reply["frame"], [[10, 10, 10]] * 8)
        self.assertIn("audio", reply)


class TestRuntimeConfig(unittest.TestCase):
    """The manager pushes audio settings here; nothing may be written."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.path = os.path.join(self.directory, "events.sock")
        self.config = OverlayConfig()
        self.config.audio_enabled = True
        self.manager = OverlayManager(8, self.config)
        self.applied = []

        def on_config(settings):
            self.applied.append(settings)
            return self.manager.apply_audio_settings(settings)

        self.server = EventSocketServer(
            self.manager, path=self.path, on_config=on_config)
        self.addCleanup(self.server.stop)
        if not self.server.start():
            self.skipTest("UNIX datagram socket unavailable")

    def test_config_command_reaches_the_overlay(self):
        client = bound_client(self.directory)
        self.addCleanup(client.close)
        client.sendto(b"config audio_mode=spectrum audio_palette=hue",
                      self.path)
        reply = client.recvfrom(4096)[0].decode("utf-8")
        self.assertIn('"ok": true', reply)
        self.assertEqual(self.manager.config.audio_mode, "spectrum")
        self.assertEqual(self.manager.config.audio_palette, "hue")

    def test_config_without_handler_is_refused(self):
        server = EventSocketServer(self.manager, path=self.path + "2")
        self.addCleanup(server.stop)
        if not server.start():
            self.skipTest("UNIX datagram socket unavailable")
        client = bound_client(self.directory)
        self.addCleanup(client.close)
        client.sendto(b"config audio_mode=spectrum", self.path + "2")
        reply = client.recvfrom(4096)[0].decode("utf-8")
        self.assertIn('"ok": false', reply)


if __name__ == "__main__":
    unittest.main()
