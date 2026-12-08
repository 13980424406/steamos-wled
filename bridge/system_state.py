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
import math
import os
import re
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

# Spectrum analyser settings. Bands are log-spaced across the range that
# actually carries musical detail; the signal is decimated first so the
# Goertzel filter bank stays cheap in pure Python (no numpy needed).
SPECTRUM_BANDS = 16
SPECTRUM_DECIMATION = 4
SPECTRUM_LOW_HZ = 40.0
SPECTRUM_HIGH_HZ = 5500.0
SPECTRUM_STEP_HZ = 100.0
SPECTRUM_FLOOR_DB = -55.0
SPECTRUM_CEILING_DB = -12.0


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


def spectrum_centres(bands=SPECTRUM_BANDS, low=SPECTRUM_LOW_HZ,
                     high=SPECTRUM_HIGH_HZ):
    """Log-spaced band centre frequencies, lowest first."""
    if bands <= 0:
        return []
    if bands == 1:
        return [low]
    ratio = (high / low) ** (1.0 / (bands - 1))
    return [low * ratio ** index for index in range(bands)]


def spectrum_edges(bands=SPECTRUM_BANDS, low=SPECTRUM_LOW_HZ,
                   high=SPECTRUM_HIGH_HZ):
    """Lower/upper frequency of each band, ``bands + 1`` values."""
    centres = spectrum_centres(bands, low, high)
    if not centres:
        return []
    edges = [low]
    for left, right in zip(centres, centres[1:]):
        edges.append((left * right) ** 0.5)
    # Float rounding can push the last centre a hair past the ceiling.
    edges.append(max(high, centres[-1]))
    return edges


def spectrum_probes(low=SPECTRUM_LOW_HZ, high=SPECTRUM_HIGH_HZ,
                    step=SPECTRUM_STEP_HZ):
    """Frequencies sampled inside the bands.

    A single probe per log band leaves 40 % gaps between centres, so a
    pure tone can fall between them and vanish. Probing on a fixed grid
    keeps every tone within half a step, and taking the strongest probe
    per band keeps a narrow tone visible instead of averaging it away.
    """
    probes = []
    if low > 0:
        probes.append(low)
    index = 1
    while step * index <= high:
        if step * index > low:
            probes.append(step * index)
        index += 1
    return probes


def _decimate(samples, factor):
    """Average groups of ``factor`` samples (crude but adequate low pass)."""
    if factor <= 1:
        return list(samples)
    usable = len(samples) - (len(samples) % factor)
    return [sum(samples[index:index + factor]) / factor
            for index in range(0, usable, factor)]


def _goertzel_power(block, frequency, rate):
    """Power of one frequency in ``block`` (Goertzel, no FFT table)."""
    coefficient = 2.0 * math.cos(2.0 * math.pi * frequency / rate)
    s1 = s2 = 0.0
    for sample in block:
        s0 = sample + coefficient * s1 - s2
        s2, s1 = s1, s0
    return s1 * s1 + s2 * s2 - coefficient * s1 * s2


def _hann(count):
    if count < 2:
        return [1.0] * max(count, 0)
    denominator = count - 1
    return [0.5 - 0.5 * math.cos(2.0 * math.pi * index / denominator)
            for index in range(count)]


def spectrum_levels(samples, rate=AUDIO_SAMPLE_RATE, bands=SPECTRUM_BANDS,
                    low=SPECTRUM_LOW_HZ, high=SPECTRUM_HIGH_HZ,
                    floor_db=SPECTRUM_FLOOR_DB,
                    ceiling_db=SPECTRUM_CEILING_DB,
                    decimation=SPECTRUM_DECIMATION):
    """Per-band energy of one chunk, each mapped to 0..1.

    Silence returns all zeros. Band 0 is the lowest frequency, so the
    caller can lay the result across the strip left to right.
    """
    if not samples or bands <= 0:
        return [0.0] * max(bands, 0)

    block = _decimate(samples, decimation)
    if not block:
        return [0.0] * bands
    effective_rate = rate / float(max(decimation, 1))

    window = _hann(len(block))
    windowed = [sample * weight for sample, weight in zip(block, window)]
    # Hann halves the coherent gain; compensate so a full-scale sine is
    # close to full scale again.
    normaliser = 2.0 / (len(block) * 0.5 * 32768.0)

    ceiling = min(high, effective_rate / 2.0)
    edges = spectrum_edges(bands, low, ceiling)
    levels = [0.0] * bands
    if not edges:
        return levels

    span = max(ceiling_db - floor_db, 1.0)
    band = 0
    for frequency in spectrum_probes(low, ceiling):
        while band < bands - 1 and frequency >= edges[band + 1]:
            band += 1
        power = _goertzel_power(windowed, frequency, effective_rate)
        if power <= 0:
            continue
        amplitude = normaliser * math.sqrt(power)
        if amplitude <= 0:
            continue
        decibels = 20.0 * math.log10(amplitude)
        level = _clamp((decibels - floor_db) / span, 0.0, 1.0)
        if level > levels[band]:
            levels[band] = level
    return levels


def _clamp(value, low, high):
    return max(low, min(high, value))


# How fast a band's reference peak decays per chunk. This is the whole
# difference between WLED's AGC presets: a fast decay reacts to every
# change in loudness, a slow one keeps quiet passages looking full.
AGC_DECAY = {
    "normal": 0.998,
    "vivid": 0.990,
    "lazy": 0.9995,
}
AGC_FLOOR = 0.05


class SpectrumAnalyser(object):
    """Turns raw band energy into display levels across chunks.

    Three things happen here, in order:

    1. **AGC** - divide each band by its own slowly decaying peak, so a
       quiet song still fills the strip (WLED's automatic gain control).
    2. **Asymmetric smoothing** - rise fast, fall slow, which is what
       stops bars from twitching on every frame.
    3. **Nothing else** - the renderer decides colors and beat flashes.
    """

    def __init__(self, bands=SPECTRUM_BANDS, agc="normal",
                 attack=0.7, release=0.25):
        self.bands = bands
        self.agc = agc if agc in AGC_DECAY else "off"
        self.attack = _clamp(attack, 0.05, 1.0)
        self.release = _clamp(release, 0.05, 1.0)
        self.peaks = [0.0] * bands
        self.smoothed = [0.0] * bands

    def update(self, samples):
        raw = spectrum_levels(samples, bands=self.bands)
        decay = AGC_DECAY.get(self.agc, 0.0)
        levels = []
        for index, value in enumerate(raw):
            if decay:
                peak = max(value, self.peaks[index] * decay)
                self.peaks[index] = peak
                level = min(1.0, value / peak) if peak > AGC_FLOOR else 0.0
            else:
                level = value
            previous = self.smoothed[index]
            factor = self.attack if level > previous else self.release
            current = previous + (level - previous) * factor
            self.smoothed[index] = current
            levels.append(current)
        return levels

    def reset(self):
        self.peaks = [0.0] * self.bands
        self.smoothed = [0.0] * self.bands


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
                 command=None, popen=None, runner=None, detect=None,
                 spectrum=False, agc="normal", attack=0.7, release=0.25,
                 beat_flash=True, beat_sensitivity=1.35, clock=None):
        self.overlays = overlays
        self.retry_interval = retry_interval
        self.command = command or _audio_command()
        self._popen = popen or subprocess.Popen
        self._runner = runner
        self._detect = detect or detect_session_user
        # Only pay for the filter bank when the renderer will use it.
        self.spectrum = spectrum
        self.analyser = (SpectrumAnalyser(agc=agc, attack=attack,
                                         release=release)
                         if spectrum else None)
        self.beat_flash = beat_flash
        self.beat_sensitivity = _clamp(beat_sensitivity, 1.05, 3.0)
        self._clock = clock or time.monotonic
        self._energy = 0.0
        self._last_beat = 0.0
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
            self._process(_unpack_s16(data))

    def _process(self, samples):
        """Turn one chunk into level/peak (and bands) for the overlay."""
        immediate = level_from_samples(samples)
        self.level = self.level * 0.3 + immediate * 0.7
        if immediate > self.peak:
            self.peak = immediate
        else:
            self.peak = max(0.0, self.peak - 0.03)
        bands = self.analyser.update(samples) if self.analyser else None
        beat = self._detect_beat(self.level)
        self.overlays.update_audio(self.level, self.peak, spectrum=bands,
                                   beat=beat)

    def _detect_beat(self, level):
        """Energy-based beat detector with a refractory period.

        Compares the current level against a slow moving average; a jump
        well above it is a beat. The ratio also becomes the flash
        strength, so a kick drum hits harder than a hi-hat.
        """
        if not self.beat_flash:
            self._energy = self._energy * 0.92 + level * 0.08
            return 0.0

        now = self._clock()
        self._energy = self._energy * 0.92 + level * 0.08
        if self._energy <= 0.01:
            return 0.0
        if level <= self._energy * self.beat_sensitivity:
            return 0.0
        if now - self._last_beat < 0.22:
            return 0.0
        self._last_beat = now
        return _clamp((level / self._energy - 1.0) * 0.8, 0.0, 1.0)


def _unpack_s16(data):
    import struct
    count = len(data) // 2
    return struct.unpack("<%dh" % count, data[:count * 2])
