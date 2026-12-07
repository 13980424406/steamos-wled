#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""led_event.py - trigger an LED overlay on the running bridge

The bridge listens on a local UNIX datagram socket; this is the smallest
possible client for it, useful for testing animations and for wiring a
Decky plugin or a desktop shortcut to an achievement flash.

    python3 tools/led_event.py achievement
    python3 tools/led_event.py notification 0,120,255 2.5
    python3 tools/led_event.py suspend
    python3 tools/led_event.py status
    python3 tools/led_event.py clear
"""

import argparse
import socket
import sys

DEFAULT_SOCKET = "/run/steamos-wled/events.sock"
EVENTS = ("boot", "shutdown", "suspend", "resume", "achievement",
          "notification", "clear", "status")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Send an overlay event to the steamos-wled bridge")
    parser.add_argument(
        "event", choices=EVENTS,
        help="event to trigger, or clear/status",
    )
    parser.add_argument(
        "duration", nargs="?", type=float, default=None,
        help="optional duration override in seconds",
    )
    parser.add_argument(
        "--color", default=None, metavar="R,G,B",
        help="optional color for achievement/notification",
    )
    parser.add_argument(
        "--socket", default=DEFAULT_SOCKET, metavar="PATH",
        help=f"bridge event socket (default {DEFAULT_SOCKET})",
    )
    args = parser.parse_args(argv)

    message = args.event
    if args.color:
        message += " " + args.color
    if args.duration is not None:
        message += " %g" % args.duration

    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    except (OSError, AttributeError) as exc:
        print("AF_UNIX sockets are unavailable: %s" % exc, file=sys.stderr)
        return 1
    try:
        client.settimeout(1.5)
        client.sendto(message.encode("utf-8"), args.socket)
        if args.event in ("status", "ping"):
            try:
                print(client.recvfrom(4096)[0].decode("utf-8", "replace"))
            except socket.timeout:
                pass
    except OSError as exc:
        print("Cannot reach %s: %s" % (args.socket, exc), file=sys.stderr)
        print("Is steamos-wled.service running?", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
