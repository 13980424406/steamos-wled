# SPDX-License-Identifier: GPL-2.0+
import time
import unittest

from windows.bridge import win_events


class FakeConfig:
    mode = "preempt"


class FakeOverlays:
    def __init__(self):
        self.config = FakeConfig()
        self.events = []
        self.cleared = 0

    def trigger(self, name, color=None, duration=None):
        self.events.append((name, color, duration))
        return True

    def cancel_all_events(self):
        self.cleared += 1

    def governing(self):
        return "notification"

    def preview(self):
        return {"pixels": [[1, 2, 3], [4, 5, 6]], "db": -12.5}


class TestEventChannel(unittest.TestCase):
    def setUp(self):
        self.overlays = FakeOverlays()
        self.server = win_events.WindowsEventSocketServer(
            self.overlays, port=0)
        self.assertTrue(self.server.start())

    def tearDown(self):
        self.server.stop()

    def test_ping_status_and_preview(self):
        self.assertTrue(win_events.ping(port=self.server.port))
        status = win_events.send_command(
            "status", expect_reply=True, port=self.server.port)
        self.assertEqual(status, {"governing": "notification",
                                  "mode": "preempt"})
        preview = win_events.preview(port=self.server.port)
        self.assertEqual(preview["pixels"][0], [1, 2, 3])

    def test_trigger_and_clear_reach_the_overlay_manager(self):
        win_events.trigger("notification", duration=2.5,
                           host="127.0.0.1", port=self.server.port)
        win_events.send_command("clear", host="127.0.0.1",
                                port=self.server.port)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (
                not self.overlays.events or not self.overlays.cleared):
            time.sleep(0.01)
        self.assertEqual(self.overlays.events,
                         [("notification", None, 2.5)])
        self.assertEqual(self.overlays.cleared, 1)

    def test_runtime_config_is_replied_to(self):
        applied = {}

        def on_config(settings):
            applied.update(settings)
            return {"audio_mode": settings.get("audio_mode")}

        server = win_events.WindowsEventSocketServer(
            self.overlays, port=0, on_config=on_config)
        self.assertTrue(server.start())
        try:
            reply = win_events.send_command(
                "config audio_mode=spectrum", expect_reply=True,
                port=server.port)
        finally:
            server.stop()
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["applied"], {"audio_mode": "spectrum"})
        self.assertEqual(applied, {"audio_mode": "spectrum"})


if __name__ == "__main__":
    unittest.main()
