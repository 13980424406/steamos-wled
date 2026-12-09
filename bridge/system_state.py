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

import collections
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
SPECTRUM_PROBES_PER_BAND = 20
# Bass is analysed on the long window, everything above the split on a
# dense grid over the short tail of the chunk.
SPECTRUM_SPLIT_HZ = 250.0
SPECTRUM_SHORT_WINDOW_SECONDS = 0.02
SPECTRUM_LOW_PROBE_SPACING_HZ = 25.0
SPECTRUM_HIGH_PROBE_SPACING_HZ = 75.0
# 20 ms is too short to resolve bass: a 55 Hz kick spreads over a whole
# octave and lights bands it does not belong to. Two chunks of history
# double the resolution for one extra Goertzel pass, which is what makes
# the low end of the strip (where the beat lives) behave.
SPECTRUM_WINDOW_SECONDS = 0.04
SPECTRUM_FLOOR_DB = -55.0
SPECTRUM_CEILING_DB = -12.0
# Reported for a band with no energy at all (never a real measurement).
SPECTRUM_SILENT_DB = -200.0

# Loudness window for the VU level. A club-level mix lands around -14 dBFS
# RMS and quiet dialogue around -35 dBFS, so this window keeps both
# readable without pinning the meter at full scale.
AUDIO_FLOOR_DB = -46.0
AUDIO_CEILING_DB = -6.0

# Level smoothing per chunk: rise fast, fall slow. Symmetric smoothing
# turns a drum pattern into a blurred average, which is exactly what makes
# a VU overlay look like random flicker instead of rhythm.
LEVEL_ATTACK = 0.85
LEVEL_RELEASE = 0.28
# The peak marker (gradient/solid) holds the hit for a moment and then
# slides down the bar over ~3 s. At the old 1 s per full scale it crossed
# 17 LEDs in a third of a second and read as a single stray pixel rather
# than a peak that is falling back.
LEVEL_PEAK_HOLD = 0.35
LEVEL_PEAK_FALL_SECONDS = 3.0

# Beat detection looks for a *rise* in the low end (an onset), measured on
# the linear time-domain level: the dB-mapped spectrum saturates on any
# loud mix, and then its chunk-to-chunk "flux" is jitter, which makes the
# detector fire at its maximum rate for every song.
BEAT_RELATIVE_FLOOR = 0.02
BEAT_MIN_FLUX = 0.002
BEAT_REFRACTORY = 0.18
BEAT_DECAY = 0.90
# A new hit only counts once the low end has risen clearly above its own
# recent mean. A sustained note is not a drum: the 20 ms chunk RMS of a held
# sine ripples by up to ~18 % (60 Hz is 1.2 cycles per chunk, so every chunk
# integrates a different phase) and without this the detector fires at the
# refractory limit, ~5.5 "beats" per second on a drone. Measured peak-to-mean
# over 100 ms: held tones 40-110 Hz stay at 1.03-1.09, real hits never drop
# below 1.41 (sparse kick over a continuous sub), so 1.25 separates them at
# the strict end of the sensitivity range.
BEAT_RISE_RATIO = 1.25
BEAT_MEAN_CHUNKS = 5
# The rise gate above is what actually refused compressed material: its low
# end is pinned, so the ratio to the running mean never reaches 1.25 and no
# beat fires at all. The gate therefore follows the sensitivity knob (which
# is a threshold multiplier: 1.05 catches the most, 3.0 the least) between
# a permissive 1.05 and the 1.25 above. 1.05 is also the ripple of a held
# note, so the permissive end still does not flash on a drone.
BEAT_MIN_RISE_RATIO = 1.05
BEAT_MIN_SENSITIVITY = 1.05
BEAT_MAX_SENSITIVITY = 3.0
# A rise in a low end that is barely there is not a drum: hi-hats and hiss
# leak a few percent into the low band, and with the permissive gate above
# they would flash on every bar. 0.05 of the linear low-band level keeps a
# quiet master working (a gain of 0.12 still reaches it) while hiss does not.
BEAT_MIN_LEVEL = 0.05

# The "bass" mode lights the whole strip on a loud low end. It measures the
# low end in the time domain (two cascaded one-pole low passes, linear RMS)
# instead of from the dB-mapped spectrum, because a dB curve saturates as
# soon as the bass is loud, leaving no headroom for a kick to stand out
# over a drone.
#
# Clarity is the share of a chunk's energy below the cutoff: a kick is
# 0.7-0.95 of the total, white noise 0.03-0.10, pink noise ~0.1, and a pad
# with no bass 0.19-0.22. It is measured on the onset chunk, so the
# broadband click of a kick attack does not disqualify it (spectral
# flatness did exactly that, which is why real drum hits were rejected).
# The floor follows a slow envelope of that level so a sustained note
# cannot hold the strip at full brightness: it climbs one full-scale unit
# per ``audio_bass_adapt`` seconds and falls BASS_BASELINE_FALL times
# faster. BASS_SILENCE_FLOOR keeps hiss and rumble from lighting anything.
BASS_BASELINE_FALL = 0.25
BASS_SILENCE_FLOOR = 0.25
BASS_CUTOFF_HZ = 120.0
BASS_GAIN = 3.0
BASS_CLARITY_LOW = 0.30
BASS_CLARITY_HIGH = 0.42
# The gate must react to the shape of the low end, not to how loud the
# capture happens to be: the same track looked different at 15 % and 100 %
# capture volume, which is why bass mode needed its own, much higher, system
# volume than the VU modes. A slow peak follower divides the level, so a kick
# that doubles the low end fills the strip at any gain (measured: identical
# frames at 0, 6 and 16 dB of attenuation).
BASS_AGC_DECAY = math.exp(-AUDIO_CHUNK_SECONDS / 3.0)
BASS_AGC_FLOOR = 0.02
# The floor sits this far above the sustained level. Without the margin a
# held note keeps the gate ~16 % open forever: the level ripples a few per
# cent around the floor that tracks it, and every ripple peak counts as
# headroom. A kick rises far above the margin (measured: 5x the bed), so it
# is untouched.
BASS_FLOOR_MARGIN = 0.08
# Second, independent check: a smoothed "tonality" of the spectrum (how far
# the loudest band sits above the average). Measured over 6 s of audio:
# kick tracks 0.56-0.78, dense loud mixes 0.35-0.39, brown noise 0.27-0.30,
# pink noise 0.18, white noise 0.15. Noise fails both checks, music passes.
TONALITY_LOW = 0.45
TONALITY_HIGH = 0.58
TONALITY_WINDOW = 0.25
# Take the *strongest* contrast in the window, not an average or a
# percentile: between two kicks most chunks are noise-floor and pull any
# averaged statistic down, while noise itself never reaches the contrast a
# drum tail does (measured peaks: white 0.22, pink 0.30, brown 0.40,
# grooves 0.62-0.78).
TONALITY_PERCENTILE = 1.0
TONALITY_ACTIVE_LEVEL = 0.02
# The band levels are clamped at 0 and 1, so at a lower input level the
# bands of a quiet capture sink towards 0 and the contrast between them
# shrinks: quiet music started to look like brown noise, and turning the
# capture stream down in the system mixer weakened beat detection. The
# bands are therefore shifted by the slow input peak first, as if the
# capture were always at this RMS (-14 dBFS, a normal loud master), which
# makes the check gain-invariant while keeping the measured thresholds.
TONALITY_REFERENCE_RMS = 0.4
TONALITY_MAX_BOOST_DB = 30.0
TONALITY_MAX_CUT_DB = 6.0
# When the gate starts from silence, the floor is seeded at half of what is
# playing right now: the first hit still slams on, but a drone does not sit
# at full brightness while the floor climbs to it.
BASS_SEED_RATIO = 0.5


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


def block_db(samples):
    """RMS of one block in dBFS, or None when the block carries no signal."""
    if not samples:
        return None
    total = 0
    for sample in samples:
        total += sample * sample
    rms = (total / len(samples)) ** 0.5
    if rms <= 0.0:
        return None
    return 20.0 * math.log10(rms / 32768.0)


def level_from_db(decibels, floor_db=AUDIO_FLOOR_DB,
                  ceiling_db=AUDIO_CEILING_DB):
    if decibels is None:
        return 0.0
    span = max(ceiling_db - floor_db, 1.0)
    return _clamp((decibels - floor_db) / span, 0.0, 1.0)


def level_from_samples(samples, floor_db=AUDIO_FLOOR_DB,
                       ceiling_db=AUDIO_CEILING_DB):
    """Map a block of signed 16-bit samples to a 0..1 VU level.

    A linear RMS scale saturates on ordinary music (a full mix sits well
    above half of full scale), which flattens away the loud/quiet
    contrast that makes the strip feel rhythmic. Decibels keep it.
    """
    return level_from_db(block_db(samples), floor_db, ceiling_db)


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


def spectrum_probes(bands=SPECTRUM_BANDS, low=None, high=None,
                    spacing=SPECTRUM_HIGH_PROBE_SPACING_HZ,
                    per_band=SPECTRUM_PROBES_PER_BAND):
    """Frequencies sampled inside the bands.

    The probe grid used to be linear across the whole range, so the first
    bands (where kick and bass live) contained no probe at all: they
    stayed dark while a neighbouring band lit up for a tone it did not
    contain. Each band now gets probes of its own, spaced tightly enough
    that a tone cannot slip between them and capped so the filter bank
    stays cheap.

    ``low``/``high`` restrict the probes to part of the range but the band
    boundaries stay the global ones, so a probe always belongs to the band
    it is scored into.
    """
    edges = spectrum_edges(bands, SPECTRUM_LOW_HZ, SPECTRUM_HIGH_HZ)
    lower_limit = SPECTRUM_LOW_HZ if low is None else low
    upper_limit = SPECTRUM_HIGH_HZ if high is None else high
    probes = []
    for lower, upper in zip(edges, edges[1:]):
        start = max(lower, lower_limit)
        stop = min(upper, upper_limit)
        if stop <= start:
            continue
        span = stop - start
        # Round up: the step must stay at or below the target spacing, or
        # a tone can end up between two probes and its band stays dark.
        count = int(math.ceil(span / max(spacing, 1.0)))
        count = max(1, min(count, max(per_band, 1)))
        step = span / count
        for index in range(count):
            probes.append(start + (index + 0.5) * step)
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
                    decimation=SPECTRUM_DECIMATION,
                    split_hz=SPECTRUM_SPLIT_HZ, with_db=False):
    """Per-band energy of one chunk, each mapped to 0..1.

    Silence returns all zeros. Band 0 is the lowest frequency, so the
    caller can lay the result across the strip left to right.

    With ``with_db`` the per-band decibels are returned as well
    (``(levels, decibels)``). The tonality check needs them: the mapped
    values clamp at both ends, so a quieter capture shrinks the contrast
    between bands, while decibels simply shift down as a whole.

    Two resolutions are used on purpose. Bass needs the long window (a
    40 Hz bin is what separates a kick from a bassline), but a long window
    is also a very narrow filter: with probes 75 Hz apart a tone would
    fall between two probes and its band stays dark. So everything above
    ``split_hz`` is analysed on the short tail of the chunk with a dense
    probe grid, where the ear cares about presence rather than pitch.
    """
    if not samples or bands <= 0:
        if with_db:
            return [0.0] * max(bands, 0), [SPECTRUM_SILENT_DB] * max(bands, 0)
        return [0.0] * max(bands, 0)

    effective_rate = rate / float(max(decimation, 1))
    ceiling = min(high, effective_rate / 2.0)
    edges = spectrum_edges(bands, low, ceiling)
    if not edges:
        if with_db:
            return [0.0] * bands, [SPECTRUM_SILENT_DB] * bands
        return [0.0] * bands

    levels = [0.0] * bands
    band_db = [SPECTRUM_SILENT_DB] * bands
    span = max(ceiling_db - floor_db, 1.0)
    split = min(max(split_hz, low), ceiling)
    short_length = int(round(rate * SPECTRUM_SHORT_WINDOW_SECONDS))
    windows = (
        (samples, low, split, SPECTRUM_LOW_PROBE_SPACING_HZ),
        (samples[-short_length:] if short_length else samples,
         split, ceiling, SPECTRUM_HIGH_PROBE_SPACING_HZ),
    )
    for chunk, probe_low, probe_high, spacing in windows:
        if probe_high <= probe_low:
            continue
        block = _decimate(chunk, decimation)
        if not block:
            continue
        # Remove the mean first: a low-frequency probe behaves almost like
        # an integrator, so any offset in the window shows up as a phantom
        # bass hit on a band that has no energy at all.
        mean = sum(block) / len(block)
        window = _hann(len(block))
        windowed = [(sample - mean) * weight
                    for sample, weight in zip(block, window)]
        # Hann halves the coherent gain; compensate so a full-scale sine
        # is close to full scale again.
        normaliser = 2.0 / (len(block) * 0.5 * 32768.0)

        band = 0
        for frequency in spectrum_probes(bands, probe_low, probe_high,
                                         spacing=spacing):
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
            if decibels > band_db[band]:
                band_db[band] = decibels
    if with_db:
        return levels, band_db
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
                 attack=0.7, release=0.25, window_samples=None):
        self.bands = bands
        self.agc = agc if agc in AGC_DECAY else "off"
        self.attack = _clamp(attack, 0.05, 1.0)
        self.release = _clamp(release, 0.05, 1.0)
        self.peaks = [0.0] * bands
        self.smoothed = [0.0] * bands
        # Pre-AGC levels of the last chunk. Beat detection needs these:
        # AGC exists to flatten the bands, which is the opposite of what
        # an onset detector wants.
        self.raw = [0.0] * bands
        self.raw_db = [SPECTRUM_SILENT_DB] * bands
        self.window = window_samples or int(
            AUDIO_SAMPLE_RATE * SPECTRUM_WINDOW_SECONDS)
        self._history = []

    def update(self, samples):
        self._history.extend(samples)
        if len(self._history) > self.window:
            del self._history[:len(self._history) - self.window]
        raw, raw_db = spectrum_levels(self._history, bands=self.bands,
                                      with_db=True)
        self.raw = raw
        self.raw_db = raw_db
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
        self.raw = [0.0] * self.bands
        self.raw_db = [SPECTRUM_SILENT_DB] * self.bands
        self._history = []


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


AUDIO_STREAM_PROPERTIES = (
    "{ stream.capture.sink = true "
    "application.name = steamos-wled "
    "node.name = steamos-wled-capture "
    "node.nick = steamos-wled "
    "node.description = steamos-wled-audio "
    # Mixers that label a capture stream by its media name showed the
    # filename we pass as "-" (rendered as a stray "._"), so name that too.
    "media.name = steamos-wled-audio }"
)


def _audio_command(target=None):
    return [
        "pw-record",
        "--target", target or SINK_ALIAS,
        # Without these the stream shows up in the desktop mixer as
        # "pw-cat._" (pw-record is a pw-cat symlink and PipeWire falls back
        # to the binary name), and its capture-volume slider silently scales
        # everything the analysis sees. Values must stay free of spaces:
        # this is one SPA-JSON object parsed by pw-cat, not a shell word.
        "-P", AUDIO_STREAM_PROPERTIES,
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
                 beat_flash=True, beat_sensitivity=1.35,
                 floor_db=AUDIO_FLOOR_DB, ceiling_db=AUDIO_CEILING_DB,
                 bass_threshold=0.25, bass_adapt=5.0, bass_release=0.12,
                 noise_guard=1.0, peak_hold=LEVEL_PEAK_HOLD,
                 peak_fall=LEVEL_PEAK_FALL_SECONDS, clock=None):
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
        self.floor_db = floor_db
        self.ceiling_db = ceiling_db
        self.bass_threshold = _clamp(bass_threshold, 0.0, 0.9)
        self.bass_adapt = max(bass_adapt, 0.0)
        self.bass_release = max(bass_release, 0.02)
        self.noise_guard = _clamp(noise_guard, 0.0, 1.0)
        self.peak_hold = max(0.0, float(peak_hold))
        self.peak_fall = max(0.05, float(peak_fall))
        # Up to this many chunks of unprocessed audio are kept; anything
        # older is dropped rather than replayed in a burst.
        self.max_backlog_chunks = 5
        self.bass = 0.0
        self._bass_baseline = None
        self._bass_agc = BASS_AGC_FLOOR
        self._rms_peak = 0.0
        self._tonality_window = collections.deque(
            maxlen=max(1, int(round(TONALITY_WINDOW / AUDIO_CHUNK_SECONDS))))
        self._bass_state = 0.0
        self._bass_state2 = 0.0
        self._bass_alpha = 1.0 - math.exp(
            -2.0 * math.pi * BASS_CUTOFF_HZ / AUDIO_SAMPLE_RATE)
        self._buffer = bytearray()
        self._clock = clock or time.monotonic
        self._flux = 0.0
        self._bass_previous = 0.0
        self._bass_slow = 0.0
        # Last 100 ms of low-band level, the reference a hit must rise above.
        self._bass_history = collections.deque(maxlen=BEAT_MEAN_CHUNKS)
        # Negative start: the first 20 ms of audio must be able to be a
        # beat, otherwise every track loses its opening hit.
        self._last_beat = -BEAT_REFRACTORY
        self._stop = threading.Event()
        self._thread = None
        self.level = 0.0
        self.peak = 0.0
        self._peak_hold = 0.0
        self._peak_fall_step = AUDIO_CHUNK_SECONDS / self.peak_fall
        # dBFS of the last chunk, for the desktop tool: this is the number
        # that tells a quiet capture (mixer slider) from quiet music.
        self.input_db = None
        self.last_beat = 0.0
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
                self.bass = 0.0
                self._bass_baseline = None
                self._tonality_window.clear()
                self._bass_state = 0.0
                self._bass_state2 = 0.0
                self._buffer.clear()
            if not self._stop.is_set():
                self._stop.wait(self.retry_interval)

    def _pump(self, process):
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
            try:
                # Ask for several chunks at once: one syscall per 20 ms of
                # audio burns CPU for nothing, and the extra data is what
                # lets feed() keep whole chunks even when pw-record writes
                # in its own block size.
                data = os.read(stream.fileno(), self.chunk_bytes * 8)
            except OSError:
                return
            if not data:
                return
            self.feed(data)

    @property
    def chunk_bytes(self):
        return int(AUDIO_SAMPLE_RATE * AUDIO_CHUNK_SECONDS) * 2

    def feed(self, data):
        """Buffer raw PCM and analyse whole chunks only.

        ``os.read`` returns whatever the pipe happens to hold, so one read
        can carry half a chunk or three. Pushing those fragments straight
        into the analysis made the level dip on every short read and made
        the spectrum window jump, which is what "the lights stutter" looks
        like. Only complete 20 ms chunks are analysed, and a backlog older
        than a few chunks is dropped so the strip stays in sync with the
        music instead of replaying stale audio in a burst.
        """
        self._buffer.extend(data)
        chunk_bytes = self.chunk_bytes
        backlog = chunk_bytes * self.max_backlog_chunks
        if len(self._buffer) > backlog:
            stale = len(self._buffer) - chunk_bytes
            del self._buffer[:stale]
            log.debug("Audio capture is behind: dropped %d ms of stale audio",
                      int(stale * 500.0 / AUDIO_SAMPLE_RATE))
        processed = 0
        while len(self._buffer) >= chunk_bytes:
            chunk = bytes(self._buffer[:chunk_bytes])
            del self._buffer[:chunk_bytes]
            self._process(_unpack_s16(chunk))
            processed += 1
        return processed

    def _process(self, samples):
        """Turn one chunk into level/peak (and bands) for the overlay."""
        decibels = block_db(samples)
        self.input_db = decibels
        immediate = level_from_db(decibels, self.floor_db, self.ceiling_db)
        if immediate > self.level:
            self.level += (immediate - self.level) * LEVEL_ATTACK
        else:
            self.level += (immediate - self.level) * LEVEL_RELEASE
        if immediate > self.peak:
            self.peak = immediate
            self._peak_hold = self._clock() + self.peak_hold
        elif self._clock() >= self._peak_hold:
            self.peak = max(0.0, self.peak - self._peak_fall_step)
        analyser = self.analyser
        bands = analyser.update(samples) if analyser is not None else None
        bass_level, ratio = self._bass_level(samples)
        # Slow peak of the low end, shared by everything downstream so the
        # analysis does not depend on the system mixer's capture volume (the
        # capture stream appears there as an ordinary application slider).
        self._bass_agc = max(BASS_AGC_FLOOR, bass_level,
                             self._bass_agc * BASS_AGC_DECAY)
        rms = self._chunk_rms(samples)
        self._rms_peak = max(rms, self._rms_peak * BASS_AGC_DECAY)
        # Tonality must look at the *pre-AGC* bands: the automatic gain
        # control exists to make quiet material fill the strip, which also
        # lifts a noise floor until every band looks loud and the contrast
        # of real music vanishes.
        raw_bands = None
        if analyser is not None:
            raw_bands = self._gain_shifted_bands(analyser.raw_db)
        tonality = self._tonality(raw_bands, rms, self._rms_peak)
        # Both checks must agree: the time-domain share rejects white and
        # pink noise, the smoothed tonality rejects brown noise (which is
        # nothing but sub-bass and would otherwise look like a kick track).
        clarity = min(self._clarity(ratio),
                      self._tonality_clarity(tonality))
        if self.noise_guard < 1.0:
            # 0 disables the rejection entirely (for DJ sets played over a
            # loud noise bed, where the gate would keep the strip dark).
            clarity = 1.0 - (1.0 - clarity) * self.noise_guard
        beat = self._detect_beat(bass_level, clarity)
        self.last_beat = beat
        self._bass_gate(bass_level, clarity)
        self.overlays.update_audio(self.level, self.peak, spectrum=bands,
                                   beat=beat, bass=self.bass,
                                   bass_level=bass_level, clarity=clarity,
                                   input_db=decibels)

    @staticmethod
    def _chunk_rms(samples):
        """Unweighted RMS of one chunk, 0..1 (used to ignore silence)."""
        if not samples:
            return 0.0
        total = 0.0
        for sample in samples:
            total += sample * sample
        return (total / len(samples)) ** 0.5 / 32768.0

    def _gain_shifted_bands(self, band_db):
        """Band levels mapped as if the capture were at the reference RMS.

        The 0..1 band mapping clamps at both ends, so the same track at two
        capture volumes produces two different contrasts. Shifting the
        decibels by the slow input peak first keeps the comparison in the
        space the thresholds were measured in.
        """
        if self._rms_peak <= 0.0:
            return []
        shift = _clamp(-20.0 * math.log10(self._rms_peak
                                          / TONALITY_REFERENCE_RMS),
                       -TONALITY_MAX_CUT_DB, TONALITY_MAX_BOOST_DB)
        span = max(SPECTRUM_CEILING_DB - SPECTRUM_FLOOR_DB, 1.0)
        return [_clamp((value + shift - SPECTRUM_FLOOR_DB) / span, 0.0, 1.0)
                for value in band_db]

    def _bass_level(self, samples):
        """Low end of one chunk: ``(level, clarity)``.

        Two cascaded one-pole low passes (12 dB/octave; a single pole
        leaked pad and vocal energy into the "low end"). ``level`` is the
        linear, unclamped RMS scaled by BASS_GAIN: not clamped because the
        *change* from chunk to chunk is what a kick lives on. ``clarity``
        is the share of the chunk's energy below the cutoff, which is what
        tells a kick (0.7-0.95) from noise (0.03-0.10).
        """
        alpha = self._bass_alpha
        first = self._bass_state
        second = self._bass_state2
        low_total = 0.0
        full_total = 0.0
        for sample in samples:
            first += (sample - first) * alpha
            second += (first - second) * alpha
            low_total += second * second
            full_total += sample * sample
        self._bass_state = first
        self._bass_state2 = second
        if not samples:
            return 0.0, 0.0
        count = float(len(samples))
        low = (low_total / count) ** 0.5
        full = (full_total / count) ** 0.5
        clarity = 0.0 if full <= 0.0 else low / full
        return low / 32768.0 * BASS_GAIN, clarity

    @staticmethod
    def _clarity(ratio):
        """Map the low-band energy share to 0..1.

        White noise sits near 0.1, a pad with no bass near 0.2 and a kick
        near 0.8, so fading in between 0.30 and 0.50 keeps noise out
        without touching real drums.
        """
        span = BASS_CLARITY_HIGH - BASS_CLARITY_LOW
        return _clamp((ratio - BASS_CLARITY_LOW) / span, 0.0, 1.0)

    def _tonality(self, bands, level, reference=None):
        """Spectral tonality over the last quarter second, 0..1.

        A drum concentrates its energy in a few bands; noise spreads it.
        The value is the 80th percentile of the last 0.25 s rather than a
        smoothed average, because a kick's *attack* is momentarily
        broadband: an average dips exactly on the frames that matter, while
        a percentile keeps the tonal decay of the previous hit in view. It
        also survives a noise bed far better (measured: grooves 0.62-0.72,
        lo-fi over pink noise 0.51, brown noise 0.38, pink 0.26, white
        0.20), which is what separates music from rain at a useful margin.

        ``bands`` are pre-AGC band levels **already shifted by the input
        peak** (see TONALITY_REFERENCE_RMS): the 0..1 mapping clamps at
        both ends, so without the shift a quieter capture compresses the
        contrast and quiet music starts to look like noise.

        ``level`` is only a silence gate, and it is compared against
        ``reference`` (a slow peak) rather than against full scale, so a
        capture stream turned down in the system mixer is not mistaken for
        silence.
        """
        if not bands:
            # No spectrum available (the analyser is off): do not claim the
            # material is noise, or beats and the bass gate go dead.
            return TONALITY_HIGH
        threshold = TONALITY_ACTIVE_LEVEL
        if reference:
            threshold *= reference
        if level >= threshold and level > 0.0:
            contrast = max(bands) - sum(bands) / len(bands)
            self._tonality_window.append(contrast)
        if not self._tonality_window:
            return 0.0
        values = sorted(self._tonality_window)
        index = min(len(values) - 1,
                    int(round(len(values) * TONALITY_PERCENTILE)) - 1)
        return values[index]

    @staticmethod
    def _tonality_clarity(value):
        span = TONALITY_HIGH - TONALITY_LOW
        return _clamp((value - TONALITY_LOW) / span, 0.0, 1.0)

    def _bass_gate(self, level, clarity=1.0):
        """Whole-strip brightness for the ``bass`` mode.

        Loud low end lights every LED, quiet low end blacks the strip out.
        The floor follows a slow envelope of the bass, so a sustained note
        cannot hold the strip at full brightness: the envelope climbs one
        full-scale unit every ``bass_adapt`` seconds, which means a drone
        fades the strip out in that time while the kicks on top of it keep
        slamming it back on. A flat spectrum (white noise, rain, a fan) is
        rejected outright, however loud it is.
        """
        if level < 0.0:
            level = 0.0
        if clarity <= 0.0:
            self._bass_baseline = None
            self.bass = 0.0
            self._bass_agc = max(BASS_AGC_FLOOR,
                                 self._bass_agc * BASS_AGC_DECAY)
            return self.bass
        # Normalise against a slow peak so the mode is independent of the
        # system mixer's capture volume (see BASS_AGC_DECAY): a quiet kick
        # track and a loud one then look the same.
        self._bass_agc = max(BASS_AGC_FLOOR, level,
                             self._bass_agc * BASS_AGC_DECAY)
        level = level / self._bass_agc
        # The floor follows the *mean* of the last 100 ms, not the level of
        # this chunk: the chunk RMS of a held note ripples with its phase,
        # and a floor built from the instantaneous value parks just under
        # the ripple peaks, leaving the gate ~18 % open on a drone forever.
        # The gate target below still uses the level of this chunk, so a
        # kick's attack is not averaged away.
        reference = level
        if self._bass_history:
            reference = (sum(self._bass_history)
                         / len(self._bass_history) / self._bass_agc)
        interval = AUDIO_CHUNK_SECONDS
        if self.bass_adapt > 0:
            rise = interval / self.bass_adapt
            fall = rise / BASS_BASELINE_FALL
            if self._bass_baseline is None:
                # Start below what is playing right now: seeding with the
                # full level would never open the gate for the first hit,
                # and seeding with zero would leave the strip fully lit
                # while the floor climbs.
                self._bass_baseline = reference * BASS_SEED_RATIO
            elif reference > self._bass_baseline:
                self._bass_baseline = min(
                    reference, self._bass_baseline + rise)
            else:
                self._bass_baseline = max(
                    reference, self._bass_baseline - fall)
        else:
            self._bass_baseline = 0.0

        floor = max(BASS_SILENCE_FLOOR,
                    self._bass_baseline * (1.0 + BASS_FLOOR_MARGIN))
        span = max(self.bass_threshold, 0.05)
        target = _clamp((level - floor) / span, 0.0, 1.0) * clarity
        if target > self.bass:
            self.bass = target
        else:
            self.bass += (target - self.bass) * min(
                1.0, interval / self.bass_release)
        return self.bass

    def update_settings(self, spectrum=None, agc=None, attack=None,
                        release=None, beat_flash=None, beat_sensitivity=None,
                        floor_db=None, ceiling_db=None,
                        bass_threshold=None, bass_adapt=None,
                        bass_release=None, noise_guard=None,
                        peak_hold=None, peak_fall=None):
        """Reconfigure the analysis without restarting the capture.

        The desktop manager pushes settings here as they are edited, so a
        change is visible on the strip before anything is written to disk.
        """
        if beat_sensitivity is not None:
            self.beat_sensitivity = _clamp(beat_sensitivity, 1.05, 3.0)
        if beat_flash is not None:
            self.beat_flash = bool(beat_flash)
        if floor_db is not None:
            self.floor_db = float(floor_db)
        if ceiling_db is not None:
            self.ceiling_db = float(ceiling_db)
        if bass_threshold is not None:
            self.bass_threshold = _clamp(float(bass_threshold), 0.0, 0.9)
        if bass_adapt is not None:
            self.bass_adapt = max(float(bass_adapt), 0.0)
        if bass_release is not None:
            self.bass_release = max(float(bass_release), 0.02)
        if noise_guard is not None:
            self.noise_guard = _clamp(float(noise_guard), 0.0, 1.0)
        if peak_hold is not None:
            self.peak_hold = max(float(peak_hold), 0.0)
        if peak_fall is not None:
            self.peak_fall = max(float(peak_fall), 0.05)
            self._peak_fall_step = AUDIO_CHUNK_SECONDS / self.peak_fall

        if spectrum is None:
            spectrum = self.analyser is not None
        if not spectrum:
            self.analyser = None
            self.spectrum = False
            return
        if self.analyser is None:
            self.analyser = SpectrumAnalyser(
                agc=agc or "normal",
                attack=0.7 if attack is None else attack,
                release=0.25 if release is None else release,
            )
        else:
            if agc is not None:
                self.analyser.agc = agc if agc in AGC_DECAY else "off"
            if attack is not None:
                self.analyser.attack = _clamp(attack, 0.05, 1.0)
            if release is not None:
                self.analyser.release = _clamp(release, 0.05, 1.0)
        self.spectrum = True

    def _detect_beat(self, bass_level, clarity=1.0):
        """Onset detection on the low end, in the time domain.

        The driver is the linear, unclamped low-band level: the dB-mapped
        spectrum saturates on any loud mix, so its chunk-to-chunk "flux"
        is mostly jitter and the detector ends up firing at its maximum
        rate no matter what is playing. A flat spectrum (noise, a fan, a
        microphone) is refused, because its fluctuations are not beats.

        A hit also has to stand out from the last 100 ms, so a held note -
        whose chunk RMS ripples as the phase of the note drifts through
        each 20 ms window - cannot be counted as a drum roll. How far it
        has to stand out follows ``beat_sensitivity``: the knob is a
        threshold multiplier, so 1.05 lets the smallest rise through and
        3.0 keeps the original, strict gate.
        """
        previous = self._bass_previous
        self._bass_previous = bass_level
        flux = bass_level - previous
        if flux < 0.0:
            flux = 0.0
        self._bass_slow = self._bass_slow * 0.98 + bass_level * 0.02
        self._flux = self._flux * BEAT_DECAY + flux * (1.0 - BEAT_DECAY)
        self._bass_history.append(bass_level)
        recent = sum(self._bass_history) / len(self._bass_history)

        if not self.beat_flash or clarity <= 0.2:
            return 0.0
        if bass_level < BEAT_MIN_LEVEL:
            return 0.0
        span = BEAT_MAX_SENSITIVITY - BEAT_MIN_SENSITIVITY
        rise = BEAT_MIN_RISE_RATIO + (
            BEAT_RISE_RATIO - BEAT_MIN_RISE_RATIO) * (
                self.beat_sensitivity - BEAT_MIN_SENSITIVITY) / span
        if bass_level <= recent * rise:
            return 0.0
        threshold = max(self._flux * self.beat_sensitivity,
                        BEAT_RELATIVE_FLOOR * self._bass_slow,
                        BEAT_MIN_FLUX * self._bass_agc
                        * self.beat_sensitivity)
        if flux <= threshold or flux <= 0.0:
            return 0.0
        now = self._clock()
        if now - self._last_beat < BEAT_REFRACTORY:
            return 0.0
        self._last_beat = now
        # Normalised so a soft hit is a dimmer flash than a hard one
        # without ever saturating: 0.4 at the threshold, ~0.8 for a kick.
        return _clamp(flux / (flux + 2.0 * self._flux), 0.0, 1.0)


def _unpack_s16(data):
    import struct
    count = len(data) // 2
    return struct.unpack("<%dh" % count, data[:count * 2])
