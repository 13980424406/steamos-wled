# SPDX-License-Identifier: GPL-2.0+
"""WLED discovery for Windows.

The original module shells out to ``ip`` and ``avahi-browse``; neither
exists on Windows.  The validated HTTP probe, subnet candidate generation
and mDNS parser are reused unchanged.
"""

import socket
import subprocess

from windows.common import bootstrap_paths

bootstrap_paths()

from manager import discovery as core_discovery  # noqa: E402


def local_ipv4(runner=None):
    """Local address used for outbound traffic, without sending a packet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("1.1.1.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def discover(current=None, scan_subnet=True, probe=None, runner=None):
    probe = probe or core_discovery.probe_wled
    ordered = []

    def add(host):
        if host and host not in ordered:
            ordered.append(host)

    add((current or "").strip())
    for host in core_discovery.mdns_candidates(runner or subprocess.run):
        add(host)

    found = core_discovery._probe_all(ordered, probe)
    if found or not scan_subnet:
        return found

    return core_discovery._probe_all(
        core_discovery.subnet_candidates(local_ipv4(runner)), probe)
