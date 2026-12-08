#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Sampled system levels that drive the state overlay layers.

Temperature and audio are not events: they are continuously sampled
levels, so they get their own small monitors rather than being mixed into
the frame loop. Both are optional and both are best-effort - a missing
thermal zone, a missing ``pw-record``, or a session bus the service cannot
reach only disables that one layer.
"""

import glob
import logging
import os
import re
import select
import subprocess
import threading

log = logging.getLogger("steamos_wled_state")

TEMP_PREFIX = "/sys/class/thermal"
DRM_PREFIX = "/sys/class/drm"
TEMP_SAMPLE_INTERVAL = 2.0
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHUNK_SECONDS = 0.02
AUDIO_RETRY_INTERVAL = 5.0


def _read_int(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def read_max_temperature(temp_root=TEMP_PREFIX, drm_root=DRM_PREFIX,
                         run=None):
    """Highest CPU/GPU temperature in Celsius, or None if unavailable."""
    readings = []
    for path in glob.glob(os.path.join(temp_root, "thermal_zone*", "temp")):
        value = _read_int(path)
        if value is not None:
            readings.append(value / 1000.0)
    for path in glob.glob(os.path.join(
            drm_root, "card*", "device", "hwmon", "hwmon*", "temp1_input")):
        value = _read_int(path)
        if value is not None:
            readings.append(value / 1000.0)

    runner = run or subprocess.run
    try:
        result = runner(
            ["nvidia-smi", "--query-gpu=temperature.gpu",
             "--format=csv,noheader,nounits"],
            timeout=2, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=False,
        )
        output = result.stdout
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        for line in (output or "").splitlines():
            line = line.strip()
            if line:
                readings.append(float(line))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    return max(readings) if readings else None


def level_from_samples(samples):
    """Map a block of signed 16-bit samples to a 0..1 VU level."""
    if not samples:
        return 0.0
    total = 0
    for sample in samples:
        total += sample * sample
    rms = (total / len(samples)) ** 0.5
    return min((rms / 32768.0) * 6.0, 1.0)


class TemperatureMonitor(object):
    """Polls the sensors and feeds the temperature overlay."""

    def __init__(self, overlays, interval=TEMP_SAMPLE_INTERVAL, reader=None):
        self.overlays = overlays
        self.interval = interval
        self.reader = reader or read_max_temperature
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="led-temperature", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=1.0):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout)

    def thread_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def _run(self):
        while not self._stop.is_set():
            try:
                celsius = self.reader()
                self.overlays.update_temperature(celsius)
            except Exception as exc:
                log.debug("Temperature sample failed: %s", exc)
            if self._stop.wait(self.interval):
                return


SINK_ALIAS = "@DEFAULT_AUDIO_SINK@"


def _audio_command(target=None):
    return [
        "pw-record",
        "--target", target or SINK_ALIAS,
        "-P", "{ stream.capture.sink = true }",
        "--rate", str(AUDIO_SAMPLE_RATE),
        "--channels", "1",
        "--format", "s16",
        "-",
    ]


def resolve_default_sink(prefix=(), runner=None, timeout=2.0):
    """Resolve ``@DEFAULT_AUDIO_SINK@`` to a node id via ``wpctl``.

    ``pw-record --target`` accepts a numeric node id on every PipeWire
    version, while the ``@DEFAULT_AUDIO_SINK@`` alias is only understood
    by some of them. Returns None when wpctl is missing or prints
    something unexpected, in which case the caller keeps the alias.
    """
    runner = runner or subprocess.run
    try:
        result = runner(
            list(prefix) + ["wpctl", "inspect", SINK_ALIAS],
            check=False, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"^\s*id\s+(\d+)", result.stdout or "", re.MULTILINE)
    return match.group(1) if match else None


def _run_as(user):
    """Prefix a command so it runs inside the desktop user's session."""
    if not user:
        return []
    try:
        import pwd
    except ImportError:
        return []
    try:
        entry = pwd.getpwnam(user)
    except KeyError:
        log.debug("Audio capture user '%s' does not exist", user)
        return None
    if not _is_root():
        return []
    runtime = "/run/user/%d" % entry.pw_uid
    return [
        "runuser", "-u", user, "--",
        "env", "XDG_RUNTIME_DIR=%s" % runtime,
        "PULSE_SERVER=unix:%s/pulse/native" % runtime,
    ]


def _is_root():
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def _username_for_uid(uid):
    try:
        import pwd
    except ImportError:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


def _logind_graphical_user(runner=None):
    """User owning an active graphical session, according to logind."""
    runner = runner or subprocess.run
    try:
        listing = runner(
            ["loginctl", "list-sessions", "--no-legend"],
            check=False, capture_output=True, text=True, timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (listing.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[1].isdigit():
            continue
        session, uid = fields[0], int(fields[1])
        try:
            details = runner(
                ["loginctl", "show-session", session,
                 "-p", "Type", "-p", "Active", "-p", "Class"],
                check=False, capture_output=True, text=True, timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        properties = {}
        for detail in (details.stdout or "").splitlines():
            key, _, value = detail.partition("=")
            properties[key.strip()] = value.strip()
        if properties.get("Active") != "yes":
            continue
        if properties.get("Class") not in (None, "", "user"):
            continue
        if properties.get("Type") in ("wayland", "x11", "mir", "tty"):
            name = _username_for_uid(uid)
            if name:
                return name
    return None


def detect_session_user(run_root="/run/user", runner=None):
    """Best guess at the desktop user that owns the audio session.

    A live PipeWire/PulseAudio socket in ``/run/user/<uid>`` is the
    strongest signal, since that is exactly what capture needs. Several
    candidates are disambiguated with logind's active graphical session;
    failing that the lowest uid wins, which is the account created at
    install time on a single-user machine.
    """
    candidates = []
    try:
        entries = os.listdir(run_root)
    except OSError:
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        base = os.path.join(run_root, entry)
        if os.path.exists(os.path.join(base, "pipewire-0")) or \
                os.path.exists(os.path.join(base, "pulse", "native")):
            candidates.append(int(entry))

    if not candidates:
        # No audio socket visible (not running as root?): logind can
        # still name the graphical session owner.
        return _logind_graphical_user(runner)

    names = [name for name in
             (_username_for_uid(uid) for uid in sorted(candidates)) if name]
    if not names:
        return _logind_graphical_user(runner)
    if len(names) == 1:
        return names[0]

    graphical = _logind_graphical_user(runner)
    return graphical if graphical in names else names[0]


class AudioMonitor(object):
    """Captures the default sink and feeds the audio VU overlay.

    The capture command runs as the configured desktop user when the
    bridge is a root service, because ``pw-record`` needs that user's
    PipeWire session. Failures are retried, never fatal.

    ``user`` is never configured: the desktop session owner is detected
    automatically, and detection runs again on every retry so a late
    login or a user switch is picked up without a service restart.
    """

    def __init__(self, overlays, retry_interval=AUDIO_RETRY_INTERVAL,
                 command=None, popen=None, runner=None, detect=None):
        self.overlays = overlays
        self.retry_interval = retry_interval
        self.command = command or _audio_command()
        self._popen = popen or subprocess.Popen
        self._runner = runner
        self._detect = detect or detect_session_user
        self._stop = threading.Event()
        self._thread = None
        self.level = 0.0
        self.peak = 0.0
        self._reported_missing = False
        self._announced_user = None
        self.effective_user = None
        self.resolved_target = None

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="led-audio", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=1.0):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout)

    def thread_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def _effective_user(self):
        """The desktop session owner, re-detected on every attempt.

        There is no configuration knob for this on purpose: the account
        that owns the audio session is a property of the running system,
        not of the installation, and it changes when someone else logs
        in.
        """
        detected = self._detect()
        if detected and detected != self._announced_user:
            log.info("Audio overlay: using the desktop session of '%s'",
                     detected)
            self._announced_user = detected
        self.effective_user = detected
        return detected

    def _build_command(self):
        user = self._effective_user()
        if user is None and _is_root():
            # Root with no detectible session: capture would run as root
            # and fail, so wait instead of spamming retries.
            return None
        prefix = _run_as(user)
        if prefix is None:
            return None
        # Resolve the default sink to a node id when possible; the
        # alias only works on newer PipeWire builds.
        sink = resolve_default_sink(prefix, self._runner)
        self.resolved_target = sink
        if sink:
            return [sink if part == SINK_ALIAS else part
                    for part in prefix + list(self.command)]
        return prefix + list(self.command)

    def _run(self):
        while not self._stop.is_set():
            command = self._build_command()
            if command is None:
                # No usable account yet (misspelled name, nobody logged
                # in). Keep retrying: fixing the config or logging in
                # recovers without a service restart.
                if not self._reported_missing:
                    log.info("Audio overlay: no desktop session user yet; "
                             "retrying every %gs", self.retry_interval)
                    self._reported_missing = True
                if self._stop.wait(self.retry_interval):
                    return
                continue
            try:
                process = self._popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except (OSError, ValueError) as exc:
                if not self._reported_missing:
                    log.info("Audio overlay unavailable (%s); audio VU "
                             "disabled until it appears", exc)
                    self._reported_missing = True
                if self._stop.wait(self.retry_interval):
                    return
                continue

            self._reported_missing = False
            log.info("Audio overlay: capturing the default sink%s as %s",
                     "" if self.resolved_target is None
                     else " (node %s)" % self.resolved_target,
                     self.effective_user or "the current user")
            try:
                self._pump(process)
            finally:
                try:
                    process.terminate()
                except Exception:
                    pass
                self.level = 0.0
                self.peak = 0.0
            if not self._stop.is_set():
                self._stop.wait(self.retry_interval)

    def _pump(self, process):
        chunk_bytes = int(AUDIO_SAMPLE_RATE * AUDIO_CHUNK_SECONDS) * 2
        stream = process.stdout
        if stream is None:
            return
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([stream], [], [], 0.5)
            except (OSError, ValueError):
                return
            if not ready:
                if process.poll() is not None:
                    return
                continue
            data = os.read(stream.fileno(), chunk_bytes)
            if not data:
                return
            samples = _unpack_s16(data)
            immediate = level_from_samples(samples)
            self.level = self.level * 0.3 + immediate * 0.7
            if immediate > self.peak:
                self.peak = immediate
            else:
                self.peak = max(0.0, self.peak - 0.03)
            self.overlays.update_audio(self.level, self.peak)


def _unpack_s16(data):
    import struct
    count = len(data) // 2
    return struct.unpack("<%dh" % count, data[:count * 2])
