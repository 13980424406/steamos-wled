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
    python3 tools/led_event.py preview
    python3 tools/led_event.py config audio_mode=spectrum beat_sensitivity=1.6

``config`` applies audio settings to a running bridge immediately, which
is what the desktop manager uses while a setting is being auditioned; it
never touches /etc/steamos-wled.conf. ``preview`` prints the frame the
bridge last sent to the strip, as JSON (this is what the manager's live
strip widget polls).
"""

import argparse
import os
import socket
import sys

DEFAULT_SOCKET = "/run/steamos-wled/events.sock"
EVENTS = ("boot", "shutdown", "suspend", "resume", "achievement",
          "notification", "clear", "status", "config", "preview")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Send an overlay event to the steamos-wled bridge")
    parser.add_argument(
        "event", choices=EVENTS,
        help="event to trigger, clear/status, or 'config' with key=value pairs",
    )
    parser.add_argument(
        "values", nargs="*", metavar="ARG",
        help="colour R,G,B and/or seconds for an event; key=value pairs "
             "for 'config'",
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

    if args.event == "config":
        if not args.values:
            parser.error("config needs at least one KEY=VALUE setting")
        if any("=" not in value for value in args.values):
            parser.error("every setting must look like key=value")
        message = "config " + " ".join(args.values)
    else:
        message = args.event
        extras = ([args.color] if args.color else []) + list(args.values)
        for value in extras:
            if "," in value:
                parts = value.split(",")
                if len(parts) != 3 or not all(
                        part.strip().isdigit() for part in parts):
                    parser.error("colour must be R,G,B")
                message += " " + value.strip()
            else:
                try:
                    message += " %g" % float(value)
                except ValueError:
                    parser.error("duration must be a number of seconds")

    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    except (OSError, AttributeError) as exc:
        print("AF_UNIX sockets are unavailable: %s" % exc, file=sys.stderr)
        return 1
    try:
        client.settimeout(1.5)
        # An unbound datagram socket has no address for the bridge to answer
        # to, so `status`/`config`/`preview` would silently print nothing.
        try:
            client.bind("\0steamos-wled-cli-%d" % os.getpid())
        except (OSError, ValueError):
            pass
        client.sendto(message.encode("utf-8"), args.socket)
        if args.event in ("status", "ping", "config", "preview"):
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
