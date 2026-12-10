#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""System-event overlay layers for the steamos-wled bridge.

Two kinds of layer, deliberately kept apart:

* **Event layers** are one-shot: boot, shutdown, suspend, resume,
  achievement, notification. They start on an external signal, run a
  bounded animation, then disappear. The strip then returns to the
  newest frame Steam published, not to a stale copy of it.
* **State layers** are level driven: temperature and audio VU. They are
  not signals but continuously sampled levels, so they can stay active
  for a minute or for a whole gaming session. They release with
  hysteresis and a release delay, otherwise a sensor reading that sits on
  its threshold would make the strip flicker on and off.

Neither kind is written back into the base frame. The base frame is
whatever Steam last published; every overlay is composed on top of a
snapshot of it, so releasing an overlay always restores Steam's control.

The module is pure Python with no I/O, threads, or sockets, so the
arbitration rules can be tested without a kernel module or real
hardware. Callers inject the clock through ``now=`` arguments.
"""

import colorsys
import logging
import math
import time

# ---------------------------------------------------------------------------
# Priorities
#
# Higher wins. Events always outrank state layers so a shutdown, a
# suspend, or an achievement can never be delayed by a temperature read.
# ---------------------------------------------------------------------------
log = logging.getLogger("steamos_wled_overlays")

PRIORITY_SHUTDOWN = 100
PRIORITY_SUSPEND = 95
PRIORITY_RESUME = 90
PRIORITY_ACHIEVEMENT = 80
PRIORITY_NOTIFICATION = 70
PRIORITY_USER = 60
# Temperature outranks audio: a hot CPU is rare, short-lived and worth
# acting on, while the audio bars are a decoration that will still be
# there once the machine cools down again.
PRIORITY_TEMPERATURE = 55
PRIORITY_STATE = 50

EVENT_BOOT = "boot"
EVENT_SHUTDOWN = "shutdown"
EVENT_SUSPEND = "suspend"
EVENT_RESUME = "resume"
EVENT_ACHIEVEMENT = "achievement"
EVENT_NOTIFICATION = "notification"

STATE_TEMPERATURE = "temperature"
STATE_AUDIO = "audio"

GOVERNING_STEAM = "steam"

# Settings the running bridge may accept at runtime (the audio tab in the
# desktop manager pushes these so a change is visible before saving), with
# the kind of value each one takes and the OverlayConfig attribute it lands
# in. One table: the key lists below are derived, so a new setting cannot
# be accepted yet ignored, or converted by the wrong branch.
AUDIO_SPEC = {
    "audio_overlay": ("bool", "audio_enabled", None),
    # What the strip shows while the audio layer owns it: Steam's own
    # picture keeps arriving underneath, and these two say whether it may
    # still be seen during the silences. They sit in this table so a
    # toggle in the manager applies live, without a restart.
    "hide_steam_effect": ("bool", "hide_steam_effect", None),
    "hide_download_progress": ("bool", "hide_download_progress", None),
    "audio_threshold": ("number", "audio_threshold", None),
    "audio_release": ("number", "audio_release", None),
    "audio_mode": ("choice", "audio_mode",
                   ("gradient", "solid", "pulse", "spectrum", "bass")),
    "audio_direction": ("choice", "audio_direction", ("ltr", "rtl", "center")),
    "audio_color_low": ("color", "audio_color_low", None),
    "audio_color_high": ("color", "audio_color_high", None),
    "audio_solid_color": ("color", "audio_solid_color", None),
    "audio_palette": ("choice", "audio_palette", ("spectrum", "hue", "ratio")),
    "spectrum_gain": ("number", "spectrum_gain", None),
    "spectrum_gamma": ("number", "spectrum_gamma", None),
    "spectrum_agc": ("choice", "spectrum_agc",
                     ("off", "normal", "vivid", "lazy")),
    "spectrum_attack": ("number", "spectrum_attack", None),
    "spectrum_release": ("number", "spectrum_release", None),
    "beat_flash": ("bool", "beat_flash", None),
    "beat_sensitivity": ("number", "beat_sensitivity", None),
    "audio_level_floor": ("number", "audio_level_floor", None),
    "audio_level_ceiling": ("number", "audio_level_ceiling", None),
    "audio_bass_threshold": ("number", "audio_bass_threshold", None),
    "audio_bass_adapt": ("number", "audio_bass_adapt", None),
    "audio_bass_release": ("number", "audio_bass_release", None),
    "audio_noise_guard": ("number", "audio_noise_guard", None),
    "audio_peak_hold": ("number", "audio_peak_hold", None),
    "audio_peak_fall": ("number", "audio_peak_fall", None),
}
AUDIO_RUNTIME_KEYS = tuple(AUDIO_SPEC)
AUDIO_ATTRIBUTES = {key: spec[1] for key, spec in AUDIO_SPEC.items()}
AUDIO_CHOICE_KEYS = {
    key: spec[2] for key, spec in AUDIO_SPEC.items() if spec[0] == "choice"}
AUDIO_NUMBER_KEYS = tuple(
    key for key, spec in AUDIO_SPEC.items() if spec[0] == "number")
AUDIO_BOOLEAN_KEYS = tuple(
    key for key, spec in AUDIO_SPEC.items() if spec[0] == "bool")
AUDIO_COLOR_KEYS = tuple(
    key for key, spec in AUDIO_SPEC.items() if spec[0] == "color")
_TRUE_WORDS = ("1", "true", "yes", "on")
_FALSE_WORDS = ("0", "false", "no", "off")

LAYER_NAMES = (
    EVENT_SHUTDOWN, EVENT_SUSPEND, EVENT_RESUME, EVENT_ACHIEVEMENT,
    EVENT_NOTIFICATION, EVENT_BOOT, STATE_TEMPERATURE, STATE_AUDIO,
)

# Modes that decide what happens when a state layer and Steam disagree.
# "preempt" is the project default: a state layer takes the whole strip
# while it is active. The other two are the documented escape hatches.
MODE_PREEMPT = "preempt"
MODE_BLEND = "blend"
MODE_IDLE_ONLY = "idle_only"
MODE_OFF = "off"
MODES = (MODE_PREEMPT, MODE_BLEND, MODE_IDLE_ONLY, MODE_OFF)

BLACK = (0, 0, 0)

# Bass mode: the bar never goes darker than this while it is lit, so a
# quiet hit is still a visible slam instead of a barely-there glow.
BASS_BRIGHTNESS_FLOOR = 0.35

# Bands below this level are treated as silence. Without the cut a hiss
# floor keeps every LED dimly lit, so the strip shimmers instead of
# showing separate bars.
SPECTRUM_CUTOFF = 0.02

# A bar tip dimmer than about 2/255 looks black on paper but some strips
# still glow at it, so it is drawn as black instead of "almost black".
# This is what makes "the strip should be dark here" true on real hardware.
MIN_VISIBLE_SCALE = 0.008

# How long after a suspend/shutdown fade Steam may keep publishing
# before those frames are trusted as "the machine is awake again".
BLACKOUT_WAKE_GRACE = 1.5

# The VU layer rests at BEAT_BASELINE all the time and a beat lifts it back
# to full brightness (plus a hint of white). Resting at full brightness left
# the flash with nowhere to go: every channel was already clipped.
BEAT_BASELINE = 0.78
BEAT_WHITE = 0.20


def clamp(value, low, high):
    return max(low, min(high, value))


def _to_bool(value, default):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _to_float(value, default, low=None, high=None):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(number) or math.isinf(number):
        return default
    if low is not None:
        number = max(low, number)
    if high is not None:
        number = min(high, number)
    return number


def _to_int(value, default, low=None, high=None):
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    if low is not None:
        number = max(low, number)
    if high is not None:
        number = min(high, number)
    return number


def _to_choice(value, choices, default):
    text = str(value or "").strip().lower()
    return text if text in choices else default


def parse_color(value, default):
    """Parse an ``R,G,B`` string (the format the config file uses)."""
    if isinstance(value, (tuple, list)) and len(value) == 3:
        try:
            return tuple(clamp(int(channel), 0, 255) for channel in value)
        except (TypeError, ValueError):
            return default
    parts = str(value or "").split(",")
    if len(parts) != 3:
        return default
    try:
        return tuple(clamp(int(part.strip()), 0, 255) for part in parts)
    except ValueError:
        return default


def blend_frames(base, overlay, factor):
    """Mix ``overlay`` over ``base`` with ``factor`` 0..1 (1 = overlay).

    Per LED and per channel: ``out = base + (overlay - base) * factor``.
    This is alpha compositing, not additive light mixing: at 0.5 both
    layers halve, so the strip is dimmer than either alone. Adding the two
    would be brighter, but it washes out to white wherever they overlap.
    """
    factor = clamp(float(factor), 0.0, 1.0)
    result = []
    for index, pixel in enumerate(overlay):
        under = base[index] if index < len(base) else BLACK
        result.append(tuple(
            int(round(under[channel] + (pixel[channel] - under[channel]) * factor))
            for channel in range(3)
        ))
    return result


# ---------------------------------------------------------------------------
# Easing helpers
# ---------------------------------------------------------------------------
def ease_in_out_cubic(t):
    t = clamp(t, 0.0, 1.0)
    if t < 0.5:
        return 4 * t * t * t
    return 1 - ((-2 * t + 2) ** 3) / 2


def smooth_edge(distance, reach, softness=1.0):
    """1.0 fully inside ``reach``, fading to 0.0 across ``softness``."""
    softness = max(softness, 1e-6)
    if distance <= reach - softness:
        return 1.0
    if distance <= reach:
        return 1.0 - (distance - (reach - softness)) / softness
    return 0.0


def _scale(color, factor):
    factor = clamp(factor, 0.0, 1.0)
    return tuple(int(round(channel * factor)) for channel in color)


class Animation(object):
    """A bounded, pure frame generator for an event layer.

    ``frame(elapsed, base_pixels, num_leds)`` must return exactly
    ``num_leds`` pixels; ``elapsed`` is seconds since the layer started.

    ``hold`` keeps the final frame on screen for a moment after the
    animation itself ends. Without it a fade-out would be removed on the
    very frame it reaches black, so the strip could snap back to the
    Steam frame for an instant before the service finishes stopping.
    """

    def __init__(self, duration, hold=0.0):
        self.duration = max(float(duration), 0.01)
        self.hold = max(float(hold), 0.0)

    def progress(self, elapsed):
        return clamp(elapsed / self.duration, 0.0, 1.0)

    def finished(self, elapsed):
        return elapsed >= self.duration + self.hold

    def frame(self, elapsed, base_pixels, num_leds):
        raise NotImplementedError


class SweepAnimation(Animation):
    """Center-out sweep used for boot and resume."""

    def __init__(self, color, duration, softness=1.0):
        Animation.__init__(self, duration)
        self.color = tuple(color)
        self.softness = softness

    def frame(self, elapsed, base_pixels, num_leds):
        if num_leds <= 0:
            return []
        progress = self.progress(elapsed)
        middle = (num_leds - 1) / 2.0
        # Covers the whole strip (including both ends) by progress 0.85;
        # the tail of the animation is a short hold at full brightness.
        reach = clamp(progress / 0.85, 0.0, 1.0) * (middle + 1.0)
        frame = []
        for index in range(num_leds):
            distance = abs(index - middle)
            frame.append(_scale(self.color, smooth_edge(distance, reach, self.softness)))
        return frame


class FadeOutAnimation(Animation):
    """Fade of the captured frame: edge-to-center, or uniformly."""

    def __init__(self, duration, uniform=False, hold=0.15):
        Animation.__init__(self, duration, hold=hold)
        self.uniform = uniform

    def frame(self, elapsed, base_pixels, num_leds):
        if num_leds <= 0:
            return []
        progress = self.progress(elapsed)
        middle = (num_leds - 1) / 2.0
        frame = []
        for index in range(num_leds):
            color = base_pixels[index] if index < len(base_pixels) else BLACK
            if self.uniform:
                factor = 1.0 - ease_in_out_cubic(progress)
            else:
                # Edge LEDs start fading immediately, the center ones
                # only halfway through, so the bar closes in on itself.
                normalized = abs(index - middle) / middle if middle else 0.0
                start = 0.5 * (1.0 - normalized)
                factor = 1.0 - clamp((progress - start) / 0.5, 0.0, 1.0)
            frame.append(_scale(color, factor))
        return frame


class FlashAnimation(Animation):
    """Colored flash with soft edges, used for notifications/achievements."""

    def __init__(self, color, duration, period=0.25, dim=0.35,
                 fade_in=0.12, fade_out=0.35):
        Animation.__init__(self, duration)
        self.color = tuple(color)
        self.period = max(float(period), 0.01)
        self.dim = clamp(dim, 0.0, 1.0)
        self.fade_in = clamp(fade_in, 0.0, 1.0)
        self.fade_out = clamp(fade_out, 0.0, 1.0)

    def frame(self, elapsed, base_pixels, num_leds):
        if num_leds <= 0:
            return []
        progress = self.progress(elapsed)
        # Envelope as a fraction of the whole animation, so very short
        # notifications still get their full fade.
        envelope = 1.0
        if self.fade_in > 0:
            envelope = min(envelope, progress / self.fade_in)
        if self.fade_out > 0:
            envelope = min(envelope, (1.0 - progress) / self.fade_out)
        envelope = clamp(envelope, 0.0, 1.0)
        flash = 1.0 if int(elapsed / self.period) % 2 == 0 else self.dim
        return [_scale(self.color, envelope * flash)] * num_leds


# ---------------------------------------------------------------------------
# State renderers
# ---------------------------------------------------------------------------
def temperature_color(celsius, warm, hot):
    """Return the bar color for a temperature, or None below ``warm``."""
    if celsius is None:
        return None
    if celsius >= hot:
        return (255, 0, 0)
    if celsius < warm:
        return None
    ratio = (celsius - warm) / float(hot - warm)
    return (255, int(round(255 * (1.0 - ratio))), 0)


def render_temperature(num_leds, config, celsius, elapsed):
    color = temperature_color(celsius, config.temp_warm, config.temp_hot)
    if color is None:
        return [BLACK] * max(num_leds, 0)
    if config.temp_hot <= celsius and int(elapsed * 4) % 2:
        # Red and blinking: the sensor is at or above the hot threshold.
        return [BLACK] * max(num_leds, 0)
    lit = num_leds
    if config.temp_indicator_leds > 0:
        lit = min(num_leds, config.temp_indicator_leds)
    frame = [BLACK] * max(num_leds, 0)
    for index in range(min(lit, num_leds)):
        frame[index] = color
    return frame


def _audio_position(index, num_leds, direction):
    """Position along the bar (0 = bottom of the scale) for one LED."""
    if num_leds <= 1:
        return 0.0
    if direction == "rtl":
        return (num_leds - 1 - index) / float(num_leds - 1)
    if direction == "center":
        middle = (num_leds - 1) / 2.0
        return abs(index - middle) / middle
    return index / float(num_leds - 1)


def _audio_peak_indices(peak, num_leds, direction):
    """LEDs that mark the held peak, in the bar's own orientation.

    The peak has to be placed in the *bar*, not in the LED array: with
    ``rtl`` the LED at index ``k`` is at scale position ``1 - k/(n-1)``,
    and with ``center`` the scale runs outward from the middle and both
    halves are mirror images of each other.
    """
    if num_leds <= 0:
        return set()
    if num_leds == 1:
        return {0}
    peak = clamp(peak, 0.0, 1.0)
    span = num_leds - 1
    if direction == "center":
        middle = span / 2.0
        offset = int(round(peak * middle))
        return {int(round(middle)) - offset, int(round(middle)) + offset}
    distance = int(round(peak * span))
    if direction == "rtl":
        return {span - distance}
    return {distance}


def _audio_gradient(position, color_low, color_high):
    return tuple(
        int(round(color_low[channel] + (color_high[channel] - color_low[channel]) * position))
        for channel in range(3)
    )


def _band_mean(spectrum, start, stop):
    if not spectrum:
        return 0.0
    chunk = spectrum[start:stop]
    return sum(chunk) / len(chunk) if chunk else 0.0


def render_spectrum(num_leds, config, spectrum, hue_phase=0.0):
    """Lay per-band levels across the strip.

    The palette decides where the colours come from:

    * ``spectrum`` - fixed gradient by frequency (the original look)
    * ``hue``      - one rotating hue driven by the bass, spread slightly
                     along the strip; the most "alive" of the three
    * ``ratio``    - one colour mixed from bass/mid/treble energy
    """
    if num_leds <= 0:
        return []
    if not spectrum:
        return [BLACK] * num_leds

    palette = config.audio_palette
    last = len(spectrum) - 1
    middle = (num_leds - 1) / 2.0

    if palette == "ratio":
        bass = _band_mean(spectrum, 0, max(2, len(spectrum) // 4))
        mid = _band_mean(spectrum, len(spectrum) // 4,
                         max(3 * len(spectrum) // 4, len(spectrum) // 4 + 1))
        treble = _band_mean(spectrum, max(3 * len(spectrum) // 4, 1),
                            len(spectrum))
        base = (int(round(255 * bass)), int(round(255 * mid)),
                int(round(255 * treble)))

    frame = []
    for index in range(num_leds):
        if num_leds == 1:
            position = 0.0
        elif config.audio_direction == "rtl":
            position = 1.0 - index / (num_leds - 1)
        elif config.audio_direction == "center":
            position = abs(index - middle) / middle if middle else 0.0
        else:
            position = index / (num_leds - 1)

        band = position * last
        lower = int(band)
        upper = min(lower + 1, last)
        fraction = band - lower
        level = spectrum[lower] * (1.0 - fraction) + spectrum[upper] * fraction
        level = clamp(level * config.spectrum_gain, 0.0, 1.0)
        level = level ** config.spectrum_gamma
        # A band that is only hiss would otherwise keep its LED dimly lit
        # and make the whole strip shimmer; silence has to stay silent.
        if level < SPECTRUM_CUTOFF:
            level = 0.0

        if palette == "ratio":
            color = base
        elif palette == "hue":
            hue = (hue_phase + position * 0.22) % 1.0
            red, green, blue = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
            color = (int(round(red * 255)), int(round(green * 255)),
                     int(round(blue * 255)))
        else:
            color = _audio_gradient(position, config.audio_color_low,
                                    config.audio_color_high)
        frame.append(_scale(color, level))
    return frame


def apply_beat(frame, beat):
    """Sit the frame on its baseline and lift it on a beat.

    A plain multiplier could not be seen: the bar is drawn at full colour,
    so every channel already at 255 clipped and stayed 255 — the flash only
    showed in the middle of a gradient and never at the saturated ends. The
    layer therefore rests at ``BEAT_BASELINE`` and a beat pushes it back to
    full brightness, plus a small push towards white so even a pure primary
    colour reacts.
    """
    level = clamp(beat, 0.0, 1.0)
    factor = BEAT_BASELINE + (1.0 - BEAT_BASELINE) * level
    white = BEAT_WHITE * level
    out = []
    for pixel in frame:
        if not any(pixel):
            # Lit-up empty LEDs would read as a second, unrelated effect.
            out.append(pixel)
            continue
        scaled = [min(255, int(round(channel * factor))) for channel in pixel]
        if white:
            scaled = [min(255, int(round(channel + (255 - channel) * white)))
                      for channel in scaled]
        out.append(tuple(scaled))
    return out


def render_vu(num_leds, config, level, peak):
    """Render the audio VU meter for one frame."""
    if num_leds <= 0:
        return []
    level = clamp(level, 0.0, 1.0)
    peak = clamp(peak, 0.0, 1.0)

    mode = config.audio_mode
    if mode == "pulse":
        # The whole bar breathes with the level instead of filling up.
        # Silence must be black, not full brightness: the layer stays
        # latched for audio_release seconds after the last sound, and a
        # full-brightness frame there reads as a solid color flash.
        # No gain on the level: any factor above ~1/0.67 clips at the top
        # of a normal master's range, which froze the bar at full
        # brightness and left the beat flash as the only motion.
        brightness = level
        return [_scale(config.audio_solid_color, brightness)] * num_leds

    lit_count = level * num_leds
    peak_indices = _audio_peak_indices(peak, num_leds, config.audio_direction)
    frame = []
    for index in range(num_leds):
        position = _audio_position(index, num_leds, config.audio_direction)
        # Fractional fill gives the bar tip a moving edge instead of
        # snapping whole LEDs on and off, which is what makes the meter
        # read as motion rather than flicker.
        along = position * (num_leds - 1)
        fill = clamp(lit_count - along, 0.0, 1.0)

        if mode == "solid":
            color = config.audio_solid_color
        else:
            color = _audio_gradient(position, config.audio_color_low,
                                    config.audio_color_high)

        if fill > MIN_VISIBLE_SCALE:
            frame.append(_scale(color, fill))
        elif (index in peak_indices and peak > 0.05
                and level > MIN_VISIBLE_SCALE):
            # Dimmer as it falls. The marker is also suppressed once the bar
            # itself is gone: a lone pixel crawling through a black strip
            # reads as an LED that turned on by itself, not as a peak.
            frame.append(_scale(color, peak))
        else:
            frame.append(BLACK)
    return frame


def render_bass(num_leds, config, level):
    """Whole-strip strobe with a *length* component (the "subwoofer" look).

    Two things change together with the hit, which is what makes it read as
    impact rather than a dimmer:

    * how many LEDs are lit (the bar fills up to ``level``), and
    * how bright they are (35 % at the gate threshold, 100 % at full).

    ``level`` already has the adaptive threshold and the noise guard applied
    by the monitor, so a kick arrives here as a value near 1 and decays
    exponentially between hits.
    """
    if num_leds <= 0:
        return []
    brightness = clamp(level, 0.0, 1.0)
    if brightness <= 0.0:
        return [BLACK] * num_leds
    scale = BASS_BRIGHTNESS_FLOOR + (1.0 - BASS_BRIGHTNESS_FLOOR) * brightness
    color = _scale(config.audio_solid_color, scale)

    lit = brightness * num_leds
    last = num_leds - 1
    frame = []
    for index in range(num_leds):
        position = _audio_position(index, num_leds, config.audio_direction)
        fill = clamp(lit - position * last, 0.0, 1.0)
        frame.append(_scale(color, fill) if fill > MIN_VISIBLE_SCALE else BLACK)
    return frame


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
class OverlayConfig(object):
    """Overlay settings, tolerant of missing or malformed values."""

    def __init__(self, **values):
        self.mode = MODE_PREEMPT
        self.blend = 0.0
        self.base_idle_after = 1.0

        self.notify_enabled = True
        self.notify_duration = 3.5
        self.notify_color = (0, 120, 255)
        self.achievement_enabled = True
        self.achievement_duration = 5.0
        self.achievement_color = (255, 215, 0)

        self.boot_enabled = True
        self.boot_duration = 1.6
        self.boot_color = (0, 174, 239)
        self.shutdown_enabled = True
        self.shutdown_duration = 1.5
        self.suspend_enabled = True
        self.suspend_duration = 1.0
        self.resume_enabled = True
        self.resume_duration = 1.0
        self.resume_color = (0, 174, 239)

        self.temp_enabled = False
        self.temp_warm = 65.0
        self.temp_hot = 80.0
        self.temp_hysteresis = 3.0
        self.temp_release = 2.0
        self.temp_indicator_leds = 0

        self.audio_enabled = False
        # Only meaningful while the audio layer covers the strip, so both
        # default to showing Steam: every existing config keeps its look.
        self.hide_steam_effect = False
        self.hide_download_progress = False
        self.audio_threshold = 0.02
        self.audio_release = 0.8
        self.audio_mode = "gradient"
        self.audio_direction = "ltr"
        self.audio_color_low = (0, 255, 0)
        self.audio_color_high = (255, 0, 0)
        self.audio_solid_color = (0, 174, 239)
        self.spectrum_gain = 1.0
        self.spectrum_gamma = 0.8
        self.audio_palette = "spectrum"
        self.spectrum_agc = "normal"
        self.spectrum_attack = 0.7
        self.spectrum_release = 0.25
        self.beat_flash = True
        self.beat_sensitivity = 1.35
        self.audio_level_floor = -46.0
        self.audio_level_ceiling = -6.0
        self.audio_bass_threshold = 0.25
        self.audio_bass_adapt = 5.0
        self.audio_bass_release = 0.12
        self.audio_noise_guard = 1.0
        # Peak marker of gradient/solid: hold, then how long the dot
        # takes to fall the whole bar.
        self.audio_peak_hold = 0.35
        self.audio_peak_fall = 3.0

        for key, value in values.items():
            if hasattr(self, key):
                setattr(self, key, value)

    @classmethod
    def from_mapping(cls, mapping):
        """Build a config from a plain dict of config-file values.

        ``mapping`` may hold strings straight from configparser or
        already-parsed values; both are accepted.
        """
        mapping = mapping or {}
        config = cls()

        config.blend = _to_float(mapping.get("overlay_blend"), config.blend, 0.0, 1.0)
        config.base_idle_after = _to_float(
            mapping.get("overlay_idle_after"), config.base_idle_after, 0.0)
        over_steam = _to_bool(mapping.get("overlay_over_steam"), True)
        enabled = _to_bool(mapping.get("overlay_enabled"), True)
        mode = _to_choice(mapping.get("overlay_mode"), MODES, "")
        if not enabled:
            config.mode = MODE_OFF
        elif mode:
            config.mode = mode
        elif config.blend > 0:
            config.mode = MODE_BLEND
        elif over_steam:
            config.mode = MODE_PREEMPT
        else:
            config.mode = MODE_IDLE_ONLY
        if config.mode == MODE_BLEND and config.blend <= 0:
            config.blend = 0.5

        config.notify_enabled = _to_bool(
            mapping.get("notify_overlay"), config.notify_enabled)
        config.notify_duration = _to_float(
            mapping.get("notify_duration"), config.notify_duration, 0.2, 60.0)
        config.notify_color = parse_color(
            mapping.get("notify_color"), config.notify_color)

        config.achievement_enabled = _to_bool(
            mapping.get("achievement_overlay"), config.achievement_enabled)
        config.achievement_duration = _to_float(
            mapping.get("achievement_duration"), config.achievement_duration, 0.2, 60.0)
        config.achievement_color = parse_color(
            mapping.get("achievement_color"), config.achievement_color)

        config.boot_enabled = _to_bool(
            mapping.get("boot_animation"), config.boot_enabled)
        config.boot_duration = _to_float(
            mapping.get("boot_duration"), config.boot_duration, 0.2, 30.0)
        config.boot_color = parse_color(
            mapping.get("boot_color"), config.boot_color)
        config.shutdown_enabled = _to_bool(
            mapping.get("shutdown_animation"), config.shutdown_enabled)
        config.shutdown_duration = _to_float(
            mapping.get("shutdown_duration"), config.shutdown_duration, 0.2, 30.0)
        config.suspend_enabled = _to_bool(
            mapping.get("suspend_animation"), config.suspend_enabled)
        config.suspend_duration = _to_float(
            mapping.get("suspend_duration"), config.suspend_duration, 0.2, 30.0)
        config.resume_enabled = _to_bool(
            mapping.get("resume_animation"), config.resume_enabled)
        config.resume_duration = _to_float(
            mapping.get("resume_duration"), config.resume_duration, 0.2, 30.0)
        config.resume_color = parse_color(
            mapping.get("resume_color"), config.resume_color)

        config.temp_enabled = _to_bool(
            mapping.get("temp_overlay"), config.temp_enabled)
        config.temp_warm = _to_float(
            mapping.get("temp_threshold_warm"), config.temp_warm, -40.0, 150.0)
        config.temp_hot = _to_float(
            mapping.get("temp_threshold_hot"), config.temp_hot, -40.0, 150.0)
        if config.temp_hot <= config.temp_warm:
            config.temp_hot = config.temp_warm + 1.0
        config.temp_hysteresis = _to_float(
            mapping.get("temp_hysteresis"), config.temp_hysteresis, 0.0, 40.0)
        config.temp_release = _to_float(
            mapping.get("temp_release"), config.temp_release, 0.0, 60.0)
        config.temp_indicator_leds = _to_int(
            mapping.get("temp_indicator_leds"), config.temp_indicator_leds, 0, 1024)

        config.audio_enabled = _to_bool(
            mapping.get("audio_overlay"), config.audio_enabled)
        config.hide_steam_effect = _to_bool(
            mapping.get("hide_steam_effect"), config.hide_steam_effect)
        config.hide_download_progress = _to_bool(
            mapping.get("hide_download_progress"),
            config.hide_download_progress)
        config.audio_threshold = _to_float(
            mapping.get("audio_threshold"), config.audio_threshold, 0.0, 1.0)
        config.audio_release = _to_float(
            mapping.get("audio_release"), config.audio_release, 0.0, 30.0)
        config.audio_mode = _to_choice(
            mapping.get("audio_mode"),
            ("gradient", "solid", "pulse", "spectrum", "bass"),
            config.audio_mode)
        config.audio_direction = _to_choice(
            mapping.get("audio_direction"), ("ltr", "rtl", "center"),
            config.audio_direction)
        config.audio_color_low = parse_color(
            mapping.get("audio_color_low"), config.audio_color_low)
        config.audio_color_high = parse_color(
            mapping.get("audio_color_high"), config.audio_color_high)
        config.audio_solid_color = parse_color(
            mapping.get("audio_solid_color"), config.audio_solid_color)
        config.spectrum_gain = _to_float(
            mapping.get("spectrum_gain"), config.spectrum_gain, 0.2, 4.0)
        config.spectrum_gamma = _to_float(
            mapping.get("spectrum_gamma"), config.spectrum_gamma, 0.2, 3.0)
        config.audio_palette = _to_choice(
            mapping.get("audio_palette"), ("spectrum", "hue", "ratio"),
            config.audio_palette)
        config.spectrum_agc = _to_choice(
            mapping.get("spectrum_agc"),
            ("off", "normal", "vivid", "lazy"), config.spectrum_agc)
        config.spectrum_attack = _to_float(
            mapping.get("spectrum_attack"), config.spectrum_attack, 0.05, 1.0)
        config.spectrum_release = _to_float(
            mapping.get("spectrum_release"), config.spectrum_release, 0.05, 1.0)
        config.beat_flash = _to_bool(
            mapping.get("beat_flash"), config.beat_flash)
        config.beat_sensitivity = _to_float(
            mapping.get("beat_sensitivity"), config.beat_sensitivity, 1.05, 3.0)
        config.audio_level_floor = _to_float(
            mapping.get("audio_level_floor"), config.audio_level_floor,
            -80.0, -6.0)
        config.audio_level_ceiling = _to_float(
            mapping.get("audio_level_ceiling"), config.audio_level_ceiling,
            -24.0, 0.0)
        if config.audio_level_ceiling <= config.audio_level_floor + 6.0:
            config.audio_level_ceiling = config.audio_level_floor + 6.0
        config.audio_bass_threshold = _to_float(
            mapping.get("audio_bass_threshold"), config.audio_bass_threshold,
            0.0, 0.9)
        config.audio_bass_adapt = _to_float(
            mapping.get("audio_bass_adapt"), config.audio_bass_adapt,
            0.0, 60.0)
        config.audio_bass_release = _to_float(
            mapping.get("audio_bass_release"), config.audio_bass_release,
            0.02, 5.0)
        config.audio_noise_guard = _to_float(
            mapping.get("audio_noise_guard"), config.audio_noise_guard,
            0.0, 1.0)
        config.audio_peak_hold = _to_float(
            mapping.get("audio_peak_hold"), config.audio_peak_hold, 0.0, 10.0)
        config.audio_peak_fall = _to_float(
            mapping.get("audio_peak_fall"), config.audio_peak_fall, 0.05, 30.0)
        return config


# ---------------------------------------------------------------------------
# Layers
# ---------------------------------------------------------------------------
class _Layer(object):
    """One active overlay layer."""

    def __init__(self, name, priority, started, kind):
        self.name = name
        self.priority = priority
        self.started = started
        self.kind = kind
        self.animation = None
        self.base_pixels = ()
        self.duration = None
        self.latched = False
        self.last_active = None
        self.release = 0.0
        self.temperature = None
        self.level = 0.0
        self.peak = 0.0
        self.spectrum = []
        self.bass = 0.0
        self.bass_level = 0.0
        self.clarity = 0.0
        self.input_db = None
        self.beat = 0.0
        self.beat_at = None
        self.hue_phase = 0.0


class OverlayManager(object):
    """Arbitrates event and state layers over the latest Steam frame."""

    def __init__(self, num_leds, config=None, clock=time.monotonic):
        self.num_leds = num_leds
        self.config = config or OverlayConfig()
        self._clock = clock
        self._base = None
        self._base_at = None
        self._events = {}
        self._states = {
            STATE_TEMPERATURE: _Layer(
                STATE_TEMPERATURE, PRIORITY_TEMPERATURE, None, "state"),
            STATE_AUDIO: _Layer(
                STATE_AUDIO, PRIORITY_STATE, None, "state"),
        }
        self._states[STATE_TEMPERATURE].release = self.config.temp_release
        self._states[STATE_AUDIO].release = self.config.audio_release
        self._governing = GOVERNING_STEAM
        # Most recent frame handed to the frame loop: the desktop preview
        # shows this instead of rendering a second time, so the two can
        # never disagree.
        self._last_frame = None
        # Set when a suspend/shutdown animation finishes: the strip must
        # stay dark until something explicitly wakes it. Returning to the
        # cached Steam frame would relight it right as the machine sleeps.
        self._blackout = False
        self._blackout_source = None
        self._blackout_at = None

    # -- clock ---------------------------------------------------------
    def now(self, now=None):
        return self._clock() if now is None else now

    # -- runtime settings ----------------------------------------------
    def apply_audio_settings(self, mapping):
        """Apply audio settings to a running strip, without a restart.

        Only audio keys are touched, each one is checked here, and the
        accepted values still go through the config-file validation. A
        typo from the manager or from ``led_event.py`` therefore leaves
        the previous value in place instead of resetting it to a default.

        Returns ``{key: applied_value}`` for the keys that were used.
        """
        if not isinstance(mapping, dict):
            return {}

        accepted = {}
        for key in AUDIO_RUNTIME_KEYS:
            if key not in mapping:
                continue
            value = mapping[key]
            if key in AUDIO_CHOICE_KEYS:
                if str(value).strip().lower() not in AUDIO_CHOICE_KEYS[key]:
                    continue
            elif key in AUDIO_NUMBER_KEYS:
                try:
                    float(str(value).strip())
                except (TypeError, ValueError):
                    continue
            elif key in AUDIO_BOOLEAN_KEYS:
                if str(value).strip().lower() not in _TRUE_WORDS + _FALSE_WORDS:
                    continue
            elif key in AUDIO_COLOR_KEYS:
                if len(str(value).split(",")) != 3:
                    continue
            accepted[key] = value
        if not accepted:
            return {}

        current = {
            "audio_overlay": "true" if self.config.audio_enabled else "false",
            "hide_steam_effect": (
                "true" if self.config.hide_steam_effect else "false"),
            "hide_download_progress": (
                "true" if self.config.hide_download_progress else "false"),
            "audio_threshold": self.config.audio_threshold,
            "audio_release": self.config.audio_release,
            "audio_mode": self.config.audio_mode,
            "audio_direction": self.config.audio_direction,
            "audio_color_low": self.config.audio_color_low,
            "audio_color_high": self.config.audio_color_high,
            "audio_solid_color": self.config.audio_solid_color,
            "audio_palette": self.config.audio_palette,
            "spectrum_gain": self.config.spectrum_gain,
            "spectrum_gamma": self.config.spectrum_gamma,
            "spectrum_agc": self.config.spectrum_agc,
            "spectrum_attack": self.config.spectrum_attack,
            "spectrum_release": self.config.spectrum_release,
            "beat_flash": "true" if self.config.beat_flash else "false",
            "beat_sensitivity": self.config.beat_sensitivity,
            "audio_level_floor": self.config.audio_level_floor,
            "audio_level_ceiling": self.config.audio_level_ceiling,
            "audio_bass_threshold": self.config.audio_bass_threshold,
            "audio_bass_adapt": self.config.audio_bass_adapt,
            "audio_bass_release": self.config.audio_bass_release,
            "audio_noise_guard": self.config.audio_noise_guard,
            "audio_peak_hold": self.config.audio_peak_hold,
            "audio_peak_fall": self.config.audio_peak_fall,
        }
        current.update(accepted)
        validated = OverlayConfig.from_mapping(current)

        applied = {}
        for key in accepted:
            attribute = AUDIO_ATTRIBUTES[key]
            value = getattr(validated, attribute)
            setattr(self.config, attribute, value)
            applied[key] = value
        self._states[STATE_AUDIO].release = self.config.audio_release
        if not self.config.audio_enabled:
            # The monitor is about to stop, so nothing will call
            # update_audio() again: release the layer here or the last
            # audio frame would stay on the strip forever.
            layer = self._states[STATE_AUDIO]
            layer.latched = False
            layer.last_active = None
            layer.started = None
        return applied

    # -- base frame ----------------------------------------------------
    def set_base(self, pixels, now=None):
        """Record the newest Steam frame. Never cleared by overlays.

        Fresh frames also end a blackout: if the resume signal never
        arrives (no D-Bus listener, missed logind event), Steam coming
        back is the next best proof that the machine is awake again.
        The grace period keeps the last frames Steam emits while going
        to sleep from undoing the fade immediately.
        """
        now = self.now(now)
        if self._blackout and self._blackout_at is not None and \
                now - self._blackout_at >= BLACKOUT_WAKE_GRACE:
            self.release_blackout()
        self._base = list(pixels)
        self._base_at = now

    @property
    def base(self):
        return list(self._base) if self._base is not None else None

    def base_is_live(self, now=None):
        if self._base_at is None:
            return False
        return (self.now(now) - self._base_at) <= self.config.base_idle_after

    # -- events --------------------------------------------------------
    def _event_enabled(self, name):
        config = self.config
        if name == EVENT_BOOT:
            return config.boot_enabled
        if name == EVENT_SHUTDOWN:
            return config.shutdown_enabled
        if name == EVENT_SUSPEND:
            return config.suspend_enabled
        if name == EVENT_RESUME:
            return config.resume_enabled
        if name == EVENT_ACHIEVEMENT:
            return config.achievement_enabled
        if name == EVENT_NOTIFICATION:
            return config.notify_enabled
        return False

    def _event_priority(self, name):
        return {
            EVENT_SHUTDOWN: PRIORITY_SHUTDOWN,
            EVENT_SUSPEND: PRIORITY_SUSPEND,
            EVENT_RESUME: PRIORITY_RESUME,
            EVENT_ACHIEVEMENT: PRIORITY_ACHIEVEMENT,
            EVENT_NOTIFICATION: PRIORITY_NOTIFICATION,
            EVENT_BOOT: PRIORITY_USER,
        }.get(name, PRIORITY_NOTIFICATION)

    def _make_animation(self, name, color, duration):
        config = self.config
        if name == EVENT_SHUTDOWN:
            return FadeOutAnimation(duration or config.shutdown_duration,
                                    hold=0.15)
        if name == EVENT_SUSPEND:
            return FadeOutAnimation(duration or config.suspend_duration,
                                    uniform=True, hold=0.15)
        if name == EVENT_RESUME:
            return SweepAnimation(color or config.resume_color,
                                  duration or config.resume_duration)
        if name == EVENT_BOOT:
            return SweepAnimation(color or config.boot_color,
                                  duration or config.boot_duration)
        if name == EVENT_ACHIEVEMENT:
            return FlashAnimation(color or config.achievement_color,
                                  duration or config.achievement_duration)
        return FlashAnimation(color or config.notify_color,
                              duration or config.notify_duration)

    def trigger(self, name, now=None, color=None, duration=None):
        """Start an event layer. Returns False when it is disabled."""
        if name not in LAYER_NAMES:
            return False
        if self.config.mode == MODE_OFF or not self._event_enabled(name):
            return False
        if name in (EVENT_RESUME, EVENT_BOOT):
            self.release_blackout()
        started = self.now(now)
        animation = self._make_animation(name, color, duration)
        layer = _Layer(name, self._event_priority(name), started, "event")
        layer.animation = animation
        layer.base_pixels = self.base or []
        layer.duration = animation.duration
        self._events[name] = layer
        return True

    def release_blackout(self):
        self._blackout = False
        self._blackout_source = None
        self._blackout_at = None

    @property
    def blackout(self):
        return self._blackout

    def cancel_all_events(self):
        self._events.clear()
        self.release_blackout()

    # -- state layers --------------------------------------------------
    def _state_latch(self, layer, active, now):
        if active:
            layer.latched = True
            layer.last_active = now
            if layer.started is None:
                layer.started = now
        else:
            layer.latched = False

    def _state_is_active(self, layer, now):
        if layer.latched:
            return True
        if layer.last_active is None or layer.started is None:
            return False
        return (now - layer.last_active) < layer.release

    def update_temperature(self, celsius, now=None):
        """Feed one temperature sample; returns True while active."""
        now = self.now(now)
        layer = self._states[STATE_TEMPERATURE]
        if not self.config.temp_enabled:
            layer.latched = False
            layer.last_active = None
            layer.started = None
            return False

        if celsius is None:
            # A missing sensor must not freeze a stale color forever;
            # drop out through the normal release path.
            layer.latched = False
        else:
            layer.temperature = celsius
            warm = self.config.temp_warm
            if layer.latched:
                active = celsius > warm - self.config.temp_hysteresis
            else:
                active = celsius >= warm
            self._state_latch(layer, active, now)
        return self._state_is_active(layer, now)

    def update_audio(self, level, peak=0.0, now=None, spectrum=None,
                     beat=0.0, bass=None, bass_level=None, clarity=None,
                     input_db=None):
        """Feed one audio level sample; returns True while active."""
        now = self.now(now)
        layer = self._states[STATE_AUDIO]
        if not self.config.audio_enabled:
            layer.latched = False
            layer.last_active = None
            layer.started = None
            return False

        level = clamp(level, 0.0, 1.0)
        layer.level = level
        layer.peak = clamp(peak, 0.0, 1.0)
        if spectrum is not None:
            layer.spectrum = [clamp(band, 0.0, 1.0) for band in spectrum]
        if bass_level is not None:
            layer.bass_level = clamp(bass_level, 0.0, 1.0)
        if clarity is not None:
            layer.clarity = clamp(clarity, 0.0, 1.0)
        if input_db is not None:
            layer.input_db = input_db
        # Advance the hue palette: a slow drift plus low-end energy, so a
        # bright low end visibly rotates the colour. The time-domain level
        # is used rather than the spectrum because the dB-mapped bands sit
        # near 1.0 for any loud mix, which made the hue spin at the same
        # rate whatever was playing.
        layer.hue_phase = (
            layer.hue_phase + 0.003 + 0.05 * layer.bass_level) % 1.0
        if beat and beat > 0:
            layer.beat = clamp(beat, 0.0, 1.0)
            layer.beat_at = now
        if bass is not None:
            layer.bass = clamp(bass, 0.0, 1.0)
        self._state_latch(layer, level >= self.config.audio_threshold, now)
        return self._state_is_active(layer, now)

    def state_active(self, name, now=None):
        layer = self._states.get(name)
        if layer is None:
            return False
        return self._state_is_active(layer, self.now(now))

    # -- arbitration ---------------------------------------------------
    def _active_layers(self, now):
        layers = []
        for name in list(self._events):
            layer = self._events.get(name)
            if layer is None:
                continue
            if layer.animation.finished(now - layer.started):
                # pop(), not del: the ticker and a renderer thread may
                # both prune the same expired event.
                self._events.pop(name, None)
                if name in (EVENT_SUSPEND, EVENT_SHUTDOWN):
                    self._blackout = True
                    self._blackout_source = name
                    self._blackout_at = now
                continue
            layers.append(layer)
        for layer in self._states.values():
            if self._state_is_active(layer, now):
                layers.append(layer)
        return layers

    def _top_layer(self, now):
        layers = self._active_layers(now)
        if not layers:
            return None
        # Highest priority wins; the newest layer wins a tie so a fresh
        # notification replaces an older one instead of being swallowed.
        return max(layers, key=lambda layer: (layer.priority, layer.started))

    def _render_layer(self, layer, now):
        elapsed = now - layer.started
        if layer.kind == "event":
            return layer.animation.frame(elapsed, layer.base_pixels, self.num_leds)
        if layer.name == STATE_TEMPERATURE:
            return render_temperature(
                self.num_leds, self.config, layer.temperature, elapsed)
        beat = self._beat_envelope(layer, now)
        if self.config.audio_mode == "spectrum":
            frame = render_spectrum(self.num_leds, self.config,
                                    layer.spectrum, layer.hue_phase)
        elif self.config.audio_mode == "bass":
            # No beat flash here: the gate itself is the pulse, and a
            # second, differently timed multiplier would fight it.
            return render_bass(self.num_leds, self.config, layer.bass)
        else:
            frame = render_vu(self.num_leds, self.config, layer.level,
                              layer.peak)
        return apply_beat(frame, beat)

    @staticmethod
    def _beat_envelope(layer, now):
        """Beat strength decays exponentially so the flash is a pulse, not a step."""
        if not layer.beat or layer.beat_at is None:
            return 0.0
        elapsed = now - layer.beat_at
        if elapsed < 0 or elapsed > 1.0:
            return 0.0
        return layer.beat * math.exp(-elapsed / 0.18)

    def _apply_policy(self, overlay, now):
        config = self.config
        base = self._base
        if config.mode == MODE_OFF:
            return list(base) if base is not None else overlay
        if config.mode == MODE_IDLE_ONLY and self.base_is_live(now):
            return list(base)
        if config.mode == MODE_BLEND and base is not None and config.blend > 0:
            return blend_frames(base, overlay, config.blend)
        return overlay

    def compose(self, now=None, fallback=None):
        """Return the pixels to output for this instant, and remember them.

        ``fallback`` is what to show when no overlay owns the strip. The
        effect renderers pass their own animated frame; the frame loop
        passes nothing so the last Steam frame is used.
        """
        frame = self._compose(now, fallback)
        self._last_frame = frame
        return frame

    def preview(self, now=None):
        """What the strip is showing right now, for the desktop preview."""
        audio = self._states[STATE_AUDIO]
        frame = self._last_frame
        return {
            "ok": True,
            "mode": self.config.mode,
            "governing": self.governing(now),
            "leds": self.num_leds,
            "frame": [list(pixel) for pixel in frame] if frame else None,
            "audio": {
                "enabled": bool(self.config.audio_enabled),
                "mode": self.config.audio_mode,
                "active": self.active_layer(now) == STATE_AUDIO,
                "level": round(audio.level, 3),
                "bass": round(audio.bass, 3),
                "db": (None if audio.input_db is None
                       else round(audio.input_db, 1)),
            },
        }

    def _compose(self, now=None, fallback=None):
        now = self.now(now)
        layer = self._top_layer(now)
        if layer is not None and layer.kind == "event":
            # Events are full-frame by definition: idle_only and blend
            # exist to stop long-lived state layers from hiding Steam's
            # own effects, not to suppress a shutdown or a notification.
            self._governing = layer.name
            return self._render_layer(layer, now)
        if self._blackout:
            # Suspended (or shut down): the light bar stays off even if a
            # state layer is still latched or Steam keeps publishing.
            self._governing = self._blackout_source or GOVERNING_STEAM
            return [BLACK] * max(self.num_leds, 0)
        if layer is None:
            self._governing = GOVERNING_STEAM
            if fallback is not None:
                return list(fallback)
            return self.base
        self._governing = layer.name
        return self._apply_policy(self._render_layer(layer, now), now)

    def governing(self, now=None):
        """Name of the layer that owns the strip, or ``steam``."""
        now = self.now(now)
        layer = self._top_layer(now)
        if layer is not None:
            self._governing = layer.name
        elif self._blackout:
            self._governing = self._blackout_source or GOVERNING_STEAM
        else:
            self._governing = GOVERNING_STEAM
        return self._governing

    def active_layer(self, now=None):
        layer = self._top_layer(self.now(now))
        return None if layer is None else layer.name

    def reset(self):
        self._events.clear()
        for layer in self._states.values():
            layer.latched = False
            layer.last_active = None
            layer.started = None
        self.release_blackout()
        self._governing = GOVERNING_STEAM
