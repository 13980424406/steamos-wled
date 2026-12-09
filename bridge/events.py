#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""External event sources for the overlay layers.

Three independent sources feed the same OverlayManager:

* A local UNIX datagram socket. This is the primary path: it needs no
  third-party packages, works in Game Mode where no desktop notification
  daemon exists, and gives a Decky plugin or a shell one-liner the same
  power as the built-in listeners.
* The session D-Bus ``org.freedesktop.Notifications`` signal, when
  ``dbus-python`` and PyGObject are installed. Without them the bridge
  logs one line and keeps running - desktop notifications are a bonus,
  never a startup requirement.
* The system D-Bus ``org.freedesktop.login1`` ``PrepareForSleep`` signal,
  with the same graceful degradation.

Notification classification is deliberately not keyword-only in English:
Steam reports achievements through a handful of localized strings, so a
fixed word list covering the shipped languages is used instead of an
English-only match.
"""

import json
import logging
import os
import select
import socket
import stat
import threading
import time
import urllib.request

from overlays import (
    EVENT_ACHIEVEMENT,
    EVENT_BOOT,
    EVENT_NOTIFICATION,
    EVENT_RESUME,
    EVENT_SHUTDOWN,
    EVENT_SUSPEND,
)

log = logging.getLogger("steamos_wled_events")

DEFAULT_SOCKET = "/run/steamos-wled/events.sock"
SOCKET_MODE = 0o666

TRIGGER_EVENTS = (
    EVENT_BOOT, EVENT_SHUTDOWN, EVENT_SUSPEND, EVENT_RESUME,
    EVENT_ACHIEVEMENT, EVENT_NOTIFICATION,
)

# Achievement wording across the languages Steam ships. Matching on the
# translated noun is far more reliable than assuming English.
ACHIEVEMENT_WORDS = (
    "achievement", "achievements",
    "成就", "実績", "업적", "성취",
    "conquista", "conquistas",
    "erfolg", "errungenschaft",
    "succès", "trophée", "trophées",
    "logro", "logros",
    "obiettivo", "obiettivi",
    "достижение", "достижения",
    "osiągnięcie", "başarım", "thành tựu",
)


def parse_command(text):
    """Parse one socket command.

    Returns a dict with ``action`` and optional ``event``/``color``/
    ``duration``/``settings``, or None when the line is not valid.
    """
    if not isinstance(text, str):
        return None
    parts = text.strip().split()
    if not parts:
        return None
    action = parts[0].lower()

    if action in ("clear", "status", "ping", "preview"):
        return {"action": action}

    if action == "config":
        settings = {}
        for argument in parts[1:]:
            key, separator, value = argument.partition("=")
            if not separator or not key.strip():
                return None
            settings[key.strip()] = value.strip()
        if not settings:
            return None
        return {"action": "config", "settings": settings}

    if action not in TRIGGER_EVENTS:
        return None

    color = None
    duration = None
    for argument in parts[1:]:
        if "," in argument:
            color = _parse_color(argument)
            if color is None:
                return None
        else:
            try:
                duration = float(argument)
            except ValueError:
                return None
            if not 0.05 <= duration <= 120.0:
                return None

    return {
        "action": "trigger",
        "event": action,
        "color": color,
        "duration": duration,
    }


def _parse_color(text):
    parts = text.split(",")
    if len(parts) != 3:
        return None
    try:
        channels = [int(part) for part in parts]
    except ValueError:
        return None
    if any(channel < 0 or channel > 255 for channel in channels):
        return None
    return tuple(channels)


def classify_notification(summary, body, app_name="", desktop_entry="",
                          only_steam=True, manager=None):
    """Decide whether a freedesktop notification deserves a flash.

    Returns ``achievement``, ``notification``, or None to ignore it.
    """
    text = "%s %s" % (summary or "", body or "")
    lowered = text.lower()
    source = "%s %s" % (app_name or "", desktop_entry or "")
    source = source.lower()

    if only_steam and "steam" not in source:
        return None
    for word in ACHIEVEMENT_WORDS:
        if word in lowered:
            return EVENT_ACHIEVEMENT
    return EVENT_NOTIFICATION


class EventSocketServer(object):
    """Datagram socket accepting overlay commands from local processes."""

    def __init__(self, overlays, path=DEFAULT_SOCKET, mode=SOCKET_MODE,
                 on_config=None):
        self.overlays = overlays
        self.path = path
        self.mode = mode
        # Called with a {config_key: value} dict; returns what was applied.
        # The bridge wires this to the live audio runtime so the manager can
        # show a change without writing the config or restarting.
        self._on_config = on_config
        self._stop = threading.Event()
        self._sock = None
        self._thread = None
        self._lock = threading.Lock()

    def start(self):
        """Bind and serve. Returns False when the socket cannot be used."""
        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            self._remove_stale_socket()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            sock.bind(self.path)
            try:
                os.chmod(self.path, self.mode)
            except OSError:
                pass
            sock.setblocking(False)
        except (OSError, AttributeError, ValueError) as exc:
            log.warning("Event socket %s unavailable: %s", self.path, exc)
            return False

        self._sock = sock
        self._thread = threading.Thread(
            target=self._run, name="led-event-socket", daemon=True)
        self._thread.start()
        log.info("Event socket listening on %s", self.path)
        return True

    def _remove_stale_socket(self):
        try:
            info = os.lstat(self.path)
        except OSError:
            return
        if stat.S_ISSOCK(info.st_mode):
            os.unlink(self.path)

    def stop(self, timeout=1.0):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout)
        with self._lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _run(self):
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                readable, _, _ = select.select([sock], [], [], 0.5)
            except (OSError, ValueError):
                return
            if not readable:
                continue
            try:
                payload, address = sock.recvfrom(4096)
            except OSError:
                continue
            self._handle(payload, address)

    def _handle(self, payload, address):
        try:
            text = payload.decode("utf-8", "replace").strip()
        except Exception:
            return
        command = parse_command(text)
        if command is None:
            log.debug("Ignoring malformed event command: %r", text)
            return

        action = command["action"]
        if action == "trigger":
            started = self.overlays.trigger(
                command["event"],
                color=command["color"],
                duration=command["duration"],
            )
            log.info(
                "External event %s%s", command["event"],
                "" if started else " (ignored: disabled or overlays off)")
            return
        if action == "clear":
            self.overlays.cancel_all_events()
            log.info("External event: all event overlays cleared")
            return
        if action == "status":
            self._reply(address, {
                "governing": self.overlays.governing(),
                "mode": self.overlays.config.mode,
            })
            return
        if action == "ping":
            self._reply(address, {"ok": True})
            return
        if action == "preview":
            # The desktop manager polls this to draw the strip it cannot
            # see; the frame is the one the frame loop last sent, so the
            # preview cannot drift away from the LEDs.
            self._reply(address, self.overlays.preview())
            return
        if action == "config":
            if self._on_config is None:
                self._reply(address, {"ok": False, "error": "disabled"})
                return
            try:
                applied = self._on_config(command["settings"])
            except Exception as exc:
                log.info("Runtime config rejected (%s)", exc)
                self._reply(address, {"ok": False, "error": str(exc)})
                return
            if not applied:
                self._reply(address, {"ok": False,
                                      "error": "no setting accepted"})
                return
            log.info("Runtime config applied: %s", ", ".join(
                "%s=%s" % item for item in sorted(applied.items())))
            self._reply(address, {"ok": True, "applied": applied})
            return

    def _reply(self, address, payload):
        sock = self._sock
        if sock is None or not address:
            return
        try:
            sock.sendto(json.dumps(payload).encode("utf-8"), address)
        except OSError as exc:
            log.debug("Could not reply to event socket client: %s", exc)


class WledPower(object):
    """Optional HTTP power control, same on/off calls as HyperHDR."""

    def __init__(self, host, timeout=2.0):
        self.base_url = "http://%s" % host
        self.timeout = timeout
        self._lock = threading.Lock()

    def _request(self, on):
        with self._lock:
            try:
                urllib.request.urlopen(
                    "%s/win&T=%d" % (self.base_url, 1 if on else 0),
                    timeout=self.timeout,
                ).read()
            except Exception as exc:
                log.info("WLED power %s failed: %s",
                         "on" if on else "off", exc)

    def power_on_async(self):
        threading.Thread(target=self._request, args=(True,),
                         name="wled-power-on", daemon=True).start()

    def power_off(self):
        self._request(False)


class _DbusListener(object):
    """Wraps one D-Bus signal listener thread."""

    def __init__(self, name, target):
        self.name = name
        self.thread = threading.Thread(target=target, name=name, daemon=True)

    def start(self):
        self.thread.start()
        return self


def _import_dbus():
    try:
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib
    except ImportError:
        return None
    return dbus, DBusGMainLoop, GLib


def start_notification_listener(overlays, only_steam=True):
    """Listen for freedesktop notifications on the session bus."""
    modules = _import_dbus()
    if modules is None:
        log.info("python-dbus/GLib not available - desktop notification "
                 "overlay disabled (the event socket still works)")
        return None
    dbus, DBusGMainLoop, GLib = modules

    def on_notify(app_name, _replaces_id, _app_icon, summary, body,
                  _actions, hints, _expire_timeout):
        try:
            desktop_entry = str(hints.get("desktop-entry", ""))
        except Exception:
            desktop_entry = ""
        event = classify_notification(
            summary, body, str(app_name), desktop_entry, only_steam)
        if event is None:
            return
        if overlays.trigger(event):
            log.info("Notification overlay: %s (%s)", event, summary)

    def run():
        DBusGMainLoop(set_as_default=True)
        announced = False
        while True:
            try:
                bus = dbus.SessionBus()
                bus.add_signal_receiver(
                    on_notify,
                    signal_name="Notify",
                    dbus_interface="org.freedesktop.Notifications",
                    bus_name="org.freedesktop.Notifications",
                    path="/org/freedesktop/Notifications",
                )
                if not announced:
                    log.info("Notification overlay: connected to the "
                             "session bus")
                    announced = True
                GLib.MainLoop().run()
                return
            except Exception as exc:
                if not announced:
                    log.info("Notification overlay waiting for a desktop "
                             "session bus (%s)", exc)
                time.sleep(5)

    return _DbusListener("led-notifications", run).start()


def start_logind_listener(overlays):
    """Listen for suspend/resume on the system bus."""
    modules = _import_dbus()
    if modules is None:
        log.info("python-dbus/GLib not available - suspend/resume "
                 "animations disabled (send them to the event socket)")
        return None
    dbus, DBusGMainLoop, GLib = modules

    def on_prepare(going_to_sleep):
        event = EVENT_SUSPEND if going_to_sleep else EVENT_RESUME
        if overlays.trigger(event):
            log.info("Power event: %s", event)

    def run():
        DBusGMainLoop(set_as_default=True)
        try:
            bus = dbus.SystemBus()
            bus.add_signal_receiver(
                on_prepare,
                signal_name="PrepareForSleep",
                dbus_interface="org.freedesktop.login1.Manager",
                bus_name="org.freedesktop.login1",
                path="/org/freedesktop/login1",
            )
            log.info("Power events: connected to systemd-logind")
            GLib.MainLoop().run()
        except Exception as exc:
            log.info("Power events unavailable (%s)", exc)

    return _DbusListener("led-logind", run).start()
