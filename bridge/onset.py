#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
"""Onset detection and beat tracking for the audio overlay.

The renderer needs one number per audio frame: how strongly a drum just hit.
Getting that number right is the whole problem, and it is a solved one, so
this module implements three published algorithms rather than a hand-tuned
heuristic. (The previous version compared the low-end level with its own
running mean, which a compressed mix never satisfies: its low end is pinned
at full scale, so the ratio never reaches the gate.)

1. **Onset detection function** - SuperFlux (Boeck & Widmer, DAFx-13). Band
   magnitudes are already log-domain, so the function is the half-wave
   rectified difference against the previous frame after a maximum filter
   across adjacent bands. The filter is what makes it robust against vibrato
   and reverb tails: a partial that widens is not a new hit.

2. **Peak picking** - (Boeck, Krebs & Widmer, ISMIR-12). A frame is an onset
   when it is the local maximum of a short neighbourhood and clears a
   threshold built from the mean and median of a longer one, so one loud
   frame cannot drag the threshold up and silence the next hit.

3. **Beat tracking** - dynamic programming (Ellis, JNMR 2007). Over a rolling
   window, the most plausible beat sequence maximises onset strength plus a
   log-tempo consistency prior. Its period and phase predict when the next
   beats fall, so the flash can stay on the grid instead of following every
   cymbal.

Only the third layer is optional at runtime: while the grid has not converged
(the first couple of seconds, or material without a pulse) the detector
behaves like a plain onset detector.
"""

import math

# SuperFlux: maximum filter width in bands. Three bands is what the paper
# uses to collapse a partial that jumps between neighbours (vibrato).
MAX_FILTER_BANDS = 3

# Smoothed level a rise is measured against: 0.8 is a ~90 ms average at
# 50 frames/s. Long enough to flatten the wobble of a held note, short enough
# that consecutive fast hits still stand out.
BAND_DECAY = 0.8

# A rise below this many dB is the ripple of a held note, not a hit.
RISE_FLOOR = 1.0
# The onset function is reported in units of this many dB of weighted rise,
# so a strong kick lands near 1.0.
DB_SCALE = 6.0


# Peak picking windows, in seconds, from Boeck et al. 2012. Their post-max
# window needs a frame of look-ahead; ours is dropped so a hit that lands on
# the last frame of a buffer is still reported (the refractory period and the
# beat grid already stop one hit from being counted twice).
PRE_MAX = 0.02
POST_MAX = 0.0
PRE_AVG = 0.10
# Threshold = delta + BLEND * mean + (1 - BLEND) * median of the averaging
# window. Mixing both is what keeps a single loud frame from raising the
# threshold for the hit that follows it.
BLEND = 0.5

# delta is the threshold offset added to the window statistics, in units of
# the onset function (DB_SCALE dB of weighted rise). 0.08 is about half a
# dB of rise, 0.33 about 2 dB.
DELTA_SENSITIVE = 0.08
DELTA_STRICT = 0.33
# How fast the reference peak forgets, used by the returned confidence.
PEAK_DECAY = 0.999

# Beat grid (Ellis 2007). The grid is used for a tempo-adaptive refractory
# period and for the BPM the desktop probe prints. Onsets away from the grid
# are NOT suppressed: measured on the scoring harness, gating them cost up to
# 25 % of the hits on real grooves, because an off-beat bass note is a hit
# the strip should show.
GRID_HISTORY = 8.0          # seconds of onset function kept for the DP pass
GRID_REFRESH = 0.5          # seconds between DP passes
GRID_MIN_HISTORY = 3.0      # do not trust a grid built from less than this
TEMPO_MIN = 60.0
TEMPO_MAX = 200.0
TIGHTNESS = 100.0           # weight of the log-tempo prior in the DP score
GRID_CONFIDENT = 1.45       # onset strength on the grid vs. overall mean
GRID_REFRACTORY = 0.30      # refractory period, in beat periods
GRID_MIN_REFRACTORY = 0.06
GRID_MAX_REFRACTORY = 0.15

# Fallback refractory while there is no grid yet (the first seconds).
REFACTORY_SECONDS = 0.12


# The onset function only listens to the low end. A snare or a hat does lift
# every band a little, and with a broadband onset function those leaks add up
# to a flash on every cymbal; bands above ~180 Hz are what separates "a drum
# hit" from "the drum kit is playing".
LOW_BANDS = 5          # fully weighted
TAPER = 0.5            # the band just above them


def band_weights(bands):
    """Per-band weight of the onset function: the low end only.

    The kick is what the strip should react to. Including the rest of the
    spectrum makes the detector fire on snare and hi-hat leaks, which the
    scoring harness counts as false positives on drum & bass and dubstep.
    """
    weights = []
    for index in range(bands):
        if index < LOW_BANDS:
            weights.append(1.0)
        elif index == LOW_BANDS:
            weights.append(TAPER)
        else:
            weights.append(0.0)
    total = sum(weights) or 1.0
    return [weight / total for weight in weights]


def max_filter(values, width=MAX_FILTER_BANDS):
    """Sliding maximum over ``width`` neighbours (SuperFlux vibrato filter)."""
    half = width // 2
    out = []
    for index in range(len(values)):
        low = max(0, index - half)
        high = min(len(values), index + half + 1)
        out.append(max(values[low:high]))
    return out


def onset_function(bands, previous, weights):
    """SuperFlux onset strength for one frame, in decibels.

    ``bands`` are the per-band levels in dBFS and ``previous`` holds the
    exponentially smoothed version, updated in place.

    Two details matter more than the formula:

    * Working in decibels is what makes a hit visible on top of a loud mix.
      The 0..1 band levels clamp at the top of the analyser's window, so a
      kick on a saturated low end cannot raise them at all; decibels keep
      going.
    * The rise is measured against a ~90 ms average of the same band rather
      than against the previous frame. A held note's levels wobble by a few
      tenths of a dB from frame to frame (its phase drifts through each
      analysis window), and differencing consecutive frames turns that
      wobble into a steady stream of false onsets.
    """
    filtered = max_filter(bands)
    strength = 0.0
    for index, weight in enumerate(weights):
        if not weight:
            continue
        baseline = previous[index]
        rise = filtered[index] - baseline
        if rise > RISE_FLOOR:
            strength += weight * rise
    for index, value in enumerate(filtered):
        previous[index] = previous[index] * BAND_DECAY + value * (
            1.0 - BAND_DECAY)
    return strength / DB_SCALE


def _median(values):
    ordered = sorted(values)
    count = len(ordered)
    if not count:
        return 0.0
    middle = count // 2
    if count % 2:
        return ordered[middle]
    return 0.5 * (ordered[middle - 1] + ordered[middle])


class PeakPicker(object):
    """Adaptive onset peak picking over a sliding window (ISMIR-12)."""

    def __init__(self, frame_seconds, frame_capacity=256):
        self.frame_seconds = frame_seconds
        self.pre_max = max(1, int(round(PRE_MAX / frame_seconds)))
        self.post_max = max(0, int(round(POST_MAX / frame_seconds)))
        self.pre_avg = max(1, int(round(PRE_AVG / frame_seconds)))
        self.values = []
        self.frame_capacity = frame_capacity
        self.peak = 0.0

    def reset(self):
        self.values = []
        self.peak = 0.0

    def push(self, value):
        """Add one ODF frame; return the confidence of a peak, or 0.0.

        The peak is reported for the frame ``post_max`` frames back, so the
        caller gets a decision that has already looked at what follows it.
        """
        self.peak = max(self.peak * PEAK_DECAY, value)
        self.values.append(value)
        if len(self.values) > self.frame_capacity:
            del self.values[:len(self.values) - self.frame_capacity]

        index = len(self.values) - 1 - self.post_max
        if index < 1:
            return 0.0
        candidate = self.values[index]
        if candidate <= 0.0:
            return 0.0

        # Local maximum of the short neighbourhood.
        low = max(0, index - self.pre_max)
        high = min(len(self.values), index + self.post_max + 1)
        if candidate < max(self.values[low:high]):
            return 0.0

        # Adaptive threshold from the longer window.
        window = self.values[max(0, index - self.pre_avg):index + 1]
        threshold = self.delta()
        threshold += BLEND * (sum(window) / len(window))
        threshold += (1.0 - BLEND) * _median(window)
        if candidate < threshold:
            return 0.0

        # How far above the threshold the peak is, relative to the strongest
        # onset seen recently: a soft hit gives a dimmer flash instead of
        # every hit saturating at full brightness.
        excess = (candidate - threshold) / max(self.peak, 1e-6)
        return min(1.0, max(0.35, excess * 1.5))

    def delta(self):
        raise NotImplementedError


class BeatGrid(object):
    """One dynamic-programming result: where beats are and how sure we are."""

    __slots__ = ("period", "phase", "confidence")

    def __init__(self, period, phase, confidence):
        self.period = period
        self.phase = phase
        self.confidence = confidence

    def predict_after(self, moment, count=2):
        """Beats that fall at or after ``moment`` within the next periods."""
        if self.period <= 0.0:
            return []
        steps = int((moment - self.phase) // self.period) + 1
        return [self.phase + (steps + index) * self.period
                for index in range(count + 1)]

    def offset(self, moment):
        """Signed distance to the nearest beat, in seconds."""
        if self.period <= 0.0:
            return float("inf")
        nearest = round((moment - self.phase) / self.period)
        return moment - (self.phase + nearest * self.period)


def estimate_period(values, min_period, max_period, near_best=0.85):
    """Best beat period in frames, by autocorrelation of the onset function.

    The dynamic-programming pass needs a tempo to centre its prior on; using
    the middle of the allowed range instead puts the prior too far from a
    real track, and then no link ever beats starting a new chain. The mean is
    removed first so a steady bassline does not swamp the periodicity.

    Autocorrelation peaks again at every multiple of the period, and the
    tallest peak is often two or four beats (a bar). The shortest lag that
    scores within ``near_best`` of the tallest is the beat itself.
    """
    count = len(values)
    if count <= max_period:
        return None
    average = sum(values) / float(count)
    centred = [value - average for value in values]
    scores = {}
    for lag in range(min_period, max_period + 1):
        total = 0.0
        for index in range(count - lag):
            total += centred[index] * centred[index + lag]
        scores[lag] = total
    best = max(scores.values())
    if best <= 0.0:
        return None
    for lag in sorted(scores):
        if scores[lag] >= near_best * best:
            return lag
    return None


def track_beats(times, values, frame_seconds, tempo_min=TEMPO_MIN,
                tempo_max=TEMPO_MAX, tightness=TIGHTNESS):
    """Ellis (2007) dynamic-programming beat tracker.

    ``times`` and ``values`` are the onset function history, oldest first.
    Returns a :class:`BeatGrid` or ``None`` when the material has no usable
    pulse (silence, a drone, or too little history).
    """
    count = len(values)
    if count < 4:
        return None
    peak = max(values)
    if peak <= 0.0:
        return None
    score = [value / peak for value in values]

    min_period = max(2, int(round(60.0 / tempo_max / frame_seconds)))
    max_period = max(min_period + 1, int(round(60.0 / tempo_min / frame_seconds)))
    if count < max_period * 2:
        return None

    hint = estimate_period(score, min_period, max_period)
    if hint is None:
        return None
    penalty = [0.0] * (max_period + 1)
    for lag in range(min_period, max_period + 1):
        penalty[lag] = -tightness * (math.log(lag / float(hint)) ** 2)

    cumulative = [0.0] * count
    backlink = [-1] * count
    for index in range(count):
        low = max(0, index - max_period)
        high = index - min_period
        if high < low:
            cumulative[index] = score[index]
            continue
        best = None
        best_link = -1
        for link in range(low, high + 1):
            candidate = cumulative[link] + penalty[index - link]
            if best is None or candidate > best:
                best = candidate
                best_link = link
        cumulative[index] = score[index] + best
        backlink[index] = best_link

    # The strongest beat near the end of the window is the tail beat.
    tail = max(range(count // 2, count), key=lambda i: cumulative[i])
    beats = []
    node = tail
    while node >= 0:
        beats.append(node)
        node = backlink[node]
        if len(beats) > count:
            break
    beats.reverse()
    if len(beats) < 3:
        return None

    gaps = [later - earlier for earlier, later in zip(beats, beats[1:])]
    period_frames = _median(gaps)
    if period_frames <= 0:
        return None

    # How much better the grid explains the onsets than the average frame.
    average = sum(score) / float(count)
    if average <= 0.0:
        return None
    on_grid = sum(score[index] for index in beats) / float(len(beats))
    confidence = on_grid / average
    if confidence < GRID_CONFIDENT:
        return None

    return BeatGrid(period_frames * frame_seconds,
                    times[beats[-1]], confidence)


class OnsetDetector(object):
    """Turns band magnitudes into beat strengths, with a beat grid on top."""

    def __init__(self, frame_seconds=0.02, bands=16, sensitivity=1.35):
        self.frame_seconds = frame_seconds
        self.weights = band_weights(bands)
        self.sensitivity = sensitivity
        self.grid_seconds = GRID_HISTORY
        self.reset()

    def reset(self):
        self._previous = []
        self._picker = self._make_picker()
        self._times = []
        self._values = []
        self._grid = None
        self._next_grid = 0.0
        self._last_beat = -1e9
        self.last_strength = 0.0
        self.last_grid = None

    def _make_picker(self):
        picker = _SensitivityPicker(self.frame_seconds)
        picker.sensitivity = self.sensitivity
        return picker

    def set_sensitivity(self, value):
        """``1.05`` is the strictest gate, ``3.0`` the most permissive."""
        self.sensitivity = value
        self._picker.sensitivity = value

    def push(self, bands, now, clarity=1.0, enabled=True):
        """Feed one analysis frame; return the beat strength (0 = no hit)."""
        if not enabled or len(bands) != len(self.weights):
            if not enabled:
                self.reset()
            return 0.0

        if len(self._previous) != len(bands):
            # First frame: seed the smoothing, there is nothing to compare
            # against yet.
            self._previous = list(bands)
            return 0.0

        strength = onset_function(bands, self._previous, self.weights)
        self._times.append(now)
        self._values.append(strength)
        keep = int(self.grid_seconds / self.frame_seconds) + 1
        if len(self._times) > keep:
            del self._times[:len(self._times) - keep]
            del self._values[:len(self._values) - keep]

        if now >= self._next_grid:
            self._next_grid = now + GRID_REFRESH
            history = len(self._times) * self.frame_seconds
            if history >= GRID_MIN_HISTORY:
                self._grid = track_beats(self._times, self._values,
                                         self.frame_seconds)
        self.last_grid = self._grid

        confidence = self._picker.push(strength)
        if confidence <= 0.0:
            return 0.0

        detected = now - self._picker.post_max * self.frame_seconds
        if detected - self._last_beat < self._refractory(now):
            return 0.0
        if clarity <= 0.2:
            # Flat spectrum: noise, a fan, or a microphone. Its fluctuations
            # are not drums, whatever the onset function says.
            return 0.0

        self._last_beat = detected
        self.last_strength = max(0.35, min(1.0, confidence))
        return self.last_strength

    def _refractory(self, now):
        grid = self._grid
        if grid is None:
            return REFACTORY_SECONDS
        # Capped: a mis-estimated (too slow) grid must not start eating the
        # off-beat notes a real groove is built on.
        return min(max(GRID_MIN_REFRACTORY, GRID_REFRACTORY * grid.period),
                   GRID_MAX_REFRACTORY)


class _SensitivityPicker(PeakPicker):
    """Peak picker whose strictness follows ``beat_sensitivity``."""

    sensitivity = 1.35

    def delta(self):
        position = _sensitivity_position(self.sensitivity)
        # Bigger sensitivity -> smaller delta -> more onsets accepted.
        return DELTA_STRICT + (DELTA_SENSITIVE - DELTA_STRICT) * position


def _sensitivity_position(sensitivity):
    """``1.05`` -> 0 (strictest), ``3.0`` -> 1 (most permissive).

    The knob is proportional to sensitivity: a bigger number flashes more.
    """
    span = max(3.0 - 1.05, 1e-6)
    return min(1.0, max(0.0, (float(sensitivity) - 1.05) / span))
