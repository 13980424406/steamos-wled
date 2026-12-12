# SPDX-License-Identifier: GPL-2.0+
"""CLI for the Windows event channel (mirrors tools/led_event.py)."""

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from windows.common import event_address  # noqa: E402
from windows.bridge import win_events  # noqa: E402

EVENTS = ("notification", "achievement", "boot", "shutdown", "suspend",
          "resume", "clear", "status", "preview", "ping", "config")


def main(argv=None):
    host, port = event_address()
    parser = argparse.ArgumentParser(
        description="Send commands to the Windows steamos-wled bridge")
    parser.add_argument("event", choices=EVENTS)
    parser.add_argument("values", nargs="*", metavar="ARG",
                        help="R,G,B and/or seconds, or key=value for config")
    parser.add_argument("--color", default=None, metavar="R,G,B")
    parser.add_argument("--host", default=host)
    parser.add_argument("--port", type=int, default=port)
    args = parser.parse_args(argv)

    if args.event == "config":
        if not args.values or any("=" not in value for value in args.values):
            parser.error("config needs at least one KEY=VALUE setting")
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

    reply = win_events.send_command(
        message,
        expect_reply=args.event in ("status", "ping", "config", "preview"),
        timeout=1.5,
        host=args.host,
        port=args.port,
    )
    if args.event in ("status", "ping", "config", "preview"):
        if reply is None:
            print("no reply from the bridge", file=sys.stderr)
            return 1
        print(json.dumps(reply, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
