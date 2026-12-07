#!/usr/bin/env python3
"""WLED discovery for the desktop manager.

The manager runs unprivileged, so this deliberately mirrors what
lib/settings.sh does at install time: try the address already in the
config, then mDNS, then a bounded scan of the local /24, and accept
nothing without an HTTP probe of /json/info.

Kept free of Tk so it can be tested headlessly.
"""

import json
import os
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PROBE_TIMEOUT = 0.8
PROBE_WORKERS = 64


def probe_wled(host, timeout=PROBE_TIMEOUT, opener=None):
    """True when host answers /json/info like a WLED controller."""
    opener = opener or urllib.request.urlopen
    try:
        with opener("http://%s/json/info" % host, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = response.read(8192)
    except Exception:
        return False
    try:
        info = json.loads(payload.decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return False
    if not isinstance(info, dict) or "ver" not in info:
        return False
    return any(key in info for key in ("leds", "udpport", "wifi"))


def _is_ipv4(text):
    parts = text.split(".")
    return len(parts) == 4 and all(
        part.isdigit() and 0 <= int(part) <= 255 for part in parts)


def local_ipv4(runner=subprocess.run):
    """Local address used for outbound traffic, if the host has one."""
    try:
        result = runner(
            ["ip", "-4", "route", "get", "1.1.1.1"],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    tokens = (result.stdout or "").split()
    if "src" in tokens:
        index = tokens.index("src")
        if index + 1 < len(tokens) and _is_ipv4(tokens[index + 1]):
            return tokens[index + 1]
    return None


def subnet_candidates(local):
    """Every other address in the local /24, or an empty list."""
    if not local:
        return []
    parts = local.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return []
    base = ".".join(parts[:3])
    return ["%s.%d" % (base, index) for index in range(1, 255)
            if "%s.%d" % (base, index) != local]


def mdns_candidates(runner=subprocess.run):
    """Hosts advertised over mDNS whose name or TXT mentions WLED."""
    try:
        result = runner(
            ["avahi-browse", "-rpt", "_http._tcp"],
            check=False, capture_output=True, text=True, timeout=8,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    hosts = []
    for line in (result.stdout or "").splitlines():
        if not line.startswith("=;"):
            continue
        fields = line.split(";")
        if len(fields) < 8:
            continue
        name = fields[3]
        address = fields[7]
        txt = fields[8] if len(fields) > 8 else ""
        if address.count(".") != 3:
            continue
        if "wled" in name.lower() or "wled" in txt.lower():
            hosts.append(address)
    return hosts


def discover(current=None, scan_subnet=True, probe=None, runner=None):
    """Return validated WLED hosts, best candidate first."""
    probe = probe or probe_wled
    ordered = []

    def add(host):
        if host and host not in ordered:
            ordered.append(host)

    add((current or "").strip())
    for host in mdns_candidates(runner or subprocess.run):
        add(host)

    found = _probe_all(ordered, probe)
    if found or not scan_subnet:
        return found

    if runner is not None:
        try:
            local = local_ipv4(runner)
        except TypeError:
            local = local_ipv4()
    else:
        local = local_ipv4()
    return _probe_all(subnet_candidates(local), probe)


def _probe_all(hosts, probe):
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(hosts))) as pool:
        results = list(pool.map(lambda host: _safe_probe(probe, host), hosts))
    return [host for host, ok in zip(hosts, results) if ok]


def _safe_probe(probe, host):
    try:
        return bool(probe(host))
    except Exception:
        return False
