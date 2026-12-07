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
import select
import subprocess
import threading
import time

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


def _audio_command():
    return [
        "pw-record",
        "--target", "@DEFAULT_AUDIO_SINK@",
        "-P", "{ stream.capture.sink = true }",
        "--rate", str(AUDIO_SAMPLE_RATE),
        "--channels", "1",
        "--format", "s16",
        "-",
    ]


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
        log.warning("Audio capture user '%s' does not exist", user)
        return None
    if os.geteuid() != 0:
        return []
    runtime = "/run/user/%d" % entry.pw_uid
    return [
        "runuser", "-u", user, "--",
        "env", "XDG_RUNTIME_DIR=%s" % runtime,
        "PULSE_SERVER=unix:%s/pulse/native" % runtime,
    ]


class AudioMonitor(object):
    """Captures the default sink and feeds the audio VU overlay.

    The capture command runs as the configured desktop user when the
    bridge is a root service, because ``pw-record`` needs that user's
    PipeWire session. Failures are retried, never fatal.
    """

    def __init__(self, overlays, user="", retry_interval=AUDIO_RETRY_INTERVAL,
                 command=None, popen=None):
        self.overlays = overlays
        self.user = user
        self.retry_interval = retry_interval
        self.command = command or _audio_command()
        self._popen = popen or subprocess.Popen
        self._stop = threading.Event()
        self._thread = None
        self.level = 0.0
        self.peak = 0.0
        self._reported_missing = False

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

    def _build_command(self):
        prefix = _run_as(self.user)
        if prefix is None:
            return None
        return prefix + list(self.command)

    def _run(self):
        while not self._stop.is_set():
            command = self._build_command()
            if command is None:
                return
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
            log.info("Audio overlay: capturing the default sink")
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
