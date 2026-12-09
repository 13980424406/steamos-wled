#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Tests for the event socket client used by scripts and shortcuts.

The bridge answers to the address the datagram came from, so the client has
to own one: an unbound socket waits for a reply that can never arrive and
prints nothing at all.
"""

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import led_event  # noqa: E402


@unittest.skipUnless(hasattr(socket, "AF_UNIX"),
                     "AF_UNIX datagrams are not available here")
class StatusReplyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.path = os.path.join(self.directory, "events.sock")
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.server.bind(self.path)
        self.server.settimeout(3.0)
        self.addCleanup(self.server.close)
        self.command = None

    def _serve(self):
        payload, address = self.server.recvfrom(4096)
        self.command = payload.decode("utf-8", "replace")
        try:
            self.server.sendto(
                json.dumps({"governing": "steam", "mode": "preempt"})
                .encode("utf-8"), address)
        except OSError:
            pass

    def test_status_prints_the_bridge_answer(self):
        thread = threading.Thread(target=self._serve)
        thread.daemon = True
        thread.start()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = led_event.main(["--socket", self.path, "status"])
        thread.join(3.0)
        self.assertEqual(code, 0)
        self.assertEqual(self.command, "status")
        self.assertIn('"governing": "steam"', output.getvalue())


if __name__ == "__main__":
    unittest.main()
