# SPDX-License-Identifier: GPL-2.0+
"""Loopback UDP event channel for the Windows bridge.

The original bridge exposes its event protocol on an ``AF_UNIX`` datagram
socket, which Windows does not support for datagrams.  This module keeps
the protocol and command handling by subclassing the original server and
replacing only the transport: bind ``127.0.0.1``, receive datagrams, reply
to the sender's address.
"""

import json
import logging
import socket
import threading

from windows.common import bootstrap_paths, event_host, event_port

bootstrap_paths()

import events as core_events  # noqa: E402  (path bootstrap first)

log = logging.getLogger("steamos_wled_events")


class WindowsEventSocketServer(core_events.EventSocketServer):
    """UDP variant of :class:`events.EventSocketServer`.

    ``core_events.EventSocketServer._run`` and ``_handle`` only use
    ``recvfrom``/``sendto`` with the peer address, so the inherited code is
    transport-agnostic once the socket exists.
    """

    def __init__(self, overlays, host=None, port=None, on_config=None):
        self.host = host or event_host()
        self.port = event_port() if port is None else int(port)
        super().__init__(
            overlays, path="%s:%d" % (self.host, self.port),
            on_config=on_config)

    def start(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind((self.host, self.port))
            # Port 0 asks the OS for a free port; record it so tests and
            # embedders can find the endpoint.
            self.port = sock.getsockname()[1]
            sock.setblocking(False)
        except OSError as exc:
            log.warning("Event channel %s:%s unavailable: %s",
                        self.host, self.port, exc)
            return False
        self._sock = sock
        self._thread = threading.Thread(
            target=self._run, name="led-event-udp", daemon=True)
        self._thread.start()
        log.info("Event channel listening on %s:%d", self.host, self.port)
        return True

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


def send_command(text, expect_reply=False, timeout=0.25,
                 host=None, port=None):
    """Send one command to the bridge, optionally returning its reply."""
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        client.bind(("127.0.0.1", 0))
        client.settimeout(timeout)
        client.sendto(text.encode("utf-8"),
                      (host or event_host(),
                       event_port() if port is None else int(port)))
        if not expect_reply:
            return None
        try:
            payload = client.recvfrom(65536)[0]
        except (OSError, socket.timeout):
            return None
        try:
            return json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            return None
    finally:
        client.close()


def ping(timeout=0.25, host=None, port=None):
    reply = send_command("ping", expect_reply=True, timeout=timeout,
                         host=host, port=port)
    return bool(reply and reply.get("ok"))


def trigger(name, color=None, duration=None, host=None, port=None):
    parts = [name]
    if color is not None:
        parts.append("%d,%d,%d" % tuple(color))
    if duration is not None:
        parts.append("%g" % float(duration))
    return send_command(" ".join(parts), host=host, port=port)


def preview(host=None, port=None, timeout=0.25):
    return send_command("preview", expect_reply=True, timeout=timeout,
                        host=host, port=port)
