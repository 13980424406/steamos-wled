#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""
steamos_wled_bridge.py - bridges /dev/steamos_wled to a physical WLED strip

Reads frames from the steamos_wled kernel module (see ../kernel/) and
drives a WLED device over its DNRGB realtime UDP protocol. LED count is
discovered automatically from the kernel module's num_leds parameter, so
this works with whatever length strip WLED is configured for.

"manual" mode is a straight passthrough of whatever userspace wrote to
the individual LED classdevs' brightness/multi_intensity files. Every
other effect name (patrol/breath/rainbow/...) is rendered by this
script, not the kernel - see the "Effect rendering" section below for
why, and how much to trust these specific curves.

No external dependencies - stdlib only.

Usage:
    python3 steamos_wled_bridge.py --wled 192.168.1.x
"""

import argparse
import collections
import colorsys
import configparser
import locale
import logging
import math
import os
import select
import signal
import socket
import struct
import sys
import threading
import time

try:
    from output import FanoutOutput
except ImportError:
    FanoutOutput = None

try:
    from usb_serial import MAX_PIXELS, UsbSerialOutput
except ImportError:
    MAX_PIXELS = 256
    UsbSerialOutput = None

from overlays import GOVERNING_STEAM, OverlayConfig, OverlayManager
from overlays import MODE_OFF
from overlays import EVENT_BOOT, EVENT_SHUTDOWN
from events import (
    DEFAULT_SOCKET,
    EventSocketServer,
    WledPower,
    start_logind_listener,
    start_notification_listener,
)
from system_state import AudioMonitor, TemperatureMonitor

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("steamos_wled_bridge")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SYSFS_NUM_LEDS = "/sys/module/steamos_wled/parameters/num_leds"
DEFAULT_DEVICE = "/dev/steamos_wled"

# Wire format from steamos_wled.h: 8 unsigned bytes, then u16 num_leds,
# little-endian, no padding (mirrors the __packed C struct exactly).
HDR_FMT = "<8BH"
HDR_SIZE = struct.calcsize(HDR_FMT)
HDR_FIELDS = [
    "enabled", "effect_index", "delay", "breath_offset", "breath_level",
    "patrol_num", "color_shift", "brightness_scale", "num_leds",
]

EFFECT_NAMES = ["patrol", "breath", "factory", "normal", "off", "rainbow", "demo", "manual"]
EFFECT_MANUAL = EFFECT_NAMES.index("manual")

# Effects Steam paints by writing whole frames itself, rather than by
# asking us to run an animation: only these can carry the download bar,
# which is why the gate classifies within them and nowhere else.
DOWNLOAD_EFFECTS = ("manual", "normal")

RENDER_FPS = 40
RENDER_INTERVAL = 1.0 / RENDER_FPS
FRAME_COALESCE_QUIET_WINDOW = 0.001
FRAME_COALESCE_MAX_WINDOW = 0.005

SRC_NUM_LEDS = 17
SRC_PIXEL_SIZE = 3
MAX_OUTPUT_LEDS = 256

# Overlay settings live in the same config file as the output settings.
# Kept as strings here so OverlayConfig.from_mapping() does the coercion
# and can reject a bad value without the bridge failing to start.
OVERLAY_DEFAULTS = {
    "overlay_enabled": "true",
    "overlay_mode": "",
    "overlay_over_steam": "true",
    "overlay_blend": "0.0",
    "overlay_idle_after": "1.0",
    "notify_overlay": "true",
    "notify_duration": "3.5",
    "notify_color": "0,120,255",
    "achievement_overlay": "true",
    "achievement_duration": "5.0",
    "achievement_color": "255,215,0",
    "boot_animation": "true",
    "boot_duration": "1.6",
    "boot_color": "0,174,239",
    "shutdown_animation": "true",
    "shutdown_duration": "1.5",
    "suspend_animation": "true",
    "suspend_duration": "1.0",
    "resume_animation": "true",
    "resume_duration": "1.0",
    "resume_color": "0,174,239",
    "temp_overlay": "false",
    "temp_threshold_warm": "65",
    "temp_threshold_hot": "80",
    "temp_hysteresis": "3",
    "temp_release": "2.0",
    "temp_indicator_leds": "0",
    "audio_overlay": "false",
    "hide_steam_effect": "false",
    "hide_download_progress": "false",
    "audio_threshold": "0.02",
    "audio_release": "0.8",
    "audio_mode": "gradient",
    "audio_direction": "ltr",
    "audio_color_low": "0,255,0",
    "audio_color_high": "255,0,0",
    "audio_solid_color": "0,174,239",
    "spectrum_gain": "1.0",
    "spectrum_gamma": "0.8",
    "audio_palette": "spectrum",
    "spectrum_agc": "normal",
    "spectrum_attack": "0.7",
    "spectrum_release": "0.25",
    "beat_flash": "true",
    "beat_sensitivity": "1.35",
    "audio_level_floor": "-46",
    "audio_level_ceiling": "-6",
    "audio_bass_threshold": "0.25",
    "audio_bass_adapt": "5.0",
    "audio_bass_release": "0.12",
    "audio_noise_guard": "1.0",
    "audio_peak_hold": "0.35",
    "audio_peak_fall": "3.0",
}

# Wiring for the event sources; kept separate from the layer settings
# above because these decide where events come from, not what they draw.
EVENT_DEFAULTS = {
    "event_socket": DEFAULT_SOCKET,
    "event_socket_enabled": "true",
    "notify_only_steam": "true",
    "wled_power_control": "false",
}


def _decode_config_bytes(raw):
    """Decode a config file regardless of how it was written.

    The file is normally UTF-8, but it is a plain text file users may
    edit on another machine (Windows Notepad can save UTF-16 or a legacy
    code page). A stray non-UTF-8 byte in a comment must not abort the
    service, so the last resort replaces undecodable bytes; keys and
    values are ASCII either way.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", locale.getpreferredencoding(False)):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def load_config(path="/etc/steamos-wled.conf"):
    """Load installer configuration without requiring external dependencies."""
    defaults = {
        "output_mode": "wled",
        "wled_host": "",
        "wled_port": str(WLEDSender.DEFAULT_PORT),
        "num_leds": str(SRC_NUM_LEDS),
        "usb_serial_device": "/dev/ttyACM0",
        "usb_serial_baud": "115200",
        "usb_serial_protocol": "adalight",
    }
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"steamos-wled": dict(
        dict(defaults, **OVERLAY_DEFAULTS), **EVENT_DEFAULTS)})
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            cfg.read_string(_decode_config_bytes(handle.read()), source=path)
    section = "steamos-wled"
    return {
        "output_mode": cfg.get(section, "output_mode").strip().lower(),
        "wled_host": cfg.get(section, "wled_host").strip(),
        "wled_port": cfg.getint(section, "wled_port"),
        "num_leds": cfg.getint(section, "num_leds"),
        "usb_serial_device": cfg.get(section, "usb_serial_device").strip(),
        "usb_serial_baud": cfg.getint(section, "usb_serial_baud"),
        "usb_serial_protocol": cfg.get(section, "usb_serial_protocol").strip().lower(),
        "overlay": {key: cfg.get(section, key) for key in OVERLAY_DEFAULTS},
        "events": {key: cfg.get(section, key) for key in EVENT_DEFAULTS},
    }


def check_geometry(num_leds, output_leds):
    """Fail fast on a device/config mismatch, before any output is opened.

    Steam always publishes 17 logical LEDs; a virtual device advertising
    anything else means the wrong module or a stale config, and every
    later frame would be silently mis-sized.
    """
    if num_leds != SRC_NUM_LEDS:
        raise RuntimeError(
            f"steamos_wled module num_leds must be {SRC_NUM_LEDS}; got {num_leds}"
        )
    if not 1 <= output_leds <= MAX_OUTPUT_LEDS:
        raise ValueError(
            f"output LED count must be between 1 and {MAX_OUTPUT_LEDS}")


def remap_rgb(rgb: list, output_leds: int):
    """Map 17 logical Steam LEDs to an arbitrary physical LED count.

    Uses weighted overlap so downsampling averages neighbouring LEDs and
    upsampling spreads an LED across overlapping output positions.
    """
    if not 1 <= output_leds <= MAX_OUTPUT_LEDS:
        raise ValueError(f"output LED count must be between 1 and {MAX_OUTPUT_LEDS}")
    if len(rgb) != SRC_NUM_LEDS:
        if len(rgb) == output_leds:
            return list(rgb)
        raise ValueError(f"expected {SRC_NUM_LEDS} source LEDs, got {len(rgb)}")
    if output_leds == SRC_NUM_LEDS:
        return list(rgb)

    result = []
    for i in range(output_leds):
        start = i * SRC_NUM_LEDS / output_leds
        end = (i + 1) * SRC_NUM_LEDS / output_leds
        sums = [0.0, 0.0, 0.0]
        weight_total = 0.0
        j = int(start)
        while j < end and j < SRC_NUM_LEDS:
            lo = max(start, j)
            hi = min(end, j + 1)
            weight = hi - lo
            for channel in range(SRC_PIXEL_SIZE):
                sums[channel] += rgb[j][channel] * weight
            weight_total += weight
            j += 1

        if weight_total:
            result.append(tuple(
                min(255, int(round(sums[channel] / weight_total)))
                for channel in range(SRC_PIXEL_SIZE)
            ))
        else:
            result.append((0, 0, 0))
    return result


class BaseGate:
    """Stands in for Steam's picture while our audio layer owns the strip.

    Steam always shows exactly one thing: the effect chosen in its own
    settings, or, while a download runs, a progress bar it repaints
    hundreds of times a second. Both keep arriving underneath the audio
    bars, and both become visible again the moment the audio layer
    releases (``audio_release``, 0.8 s by default). The two switches this
    gate implements decide whether that is allowed to happen.

    Telling the two apart: the progress bar is *repainted*, so frames keep
    arriving, while a colour is announced once. Animated effects
    (``breath``, ``rainbow``, ...) come as a single frame too - Steam
    hands those to a renderer of ours instead of streaming them - so they
    always count as "the effect". Anything that streams at least
    ``DOWNLOAD_FRAMES`` in ``DOWNLOAD_HOLD`` seconds is a download.

    The gate never touches the overlays: it only decides what Steam's
    picture is worth, so the ticker keeps composing audio bars on top.
    """

    # A repaint stream, not a rate: a stalled progress bar is repainted
    # just as often as a moving one, which is exactly what distinguishes
    # it from the one-off write that sets a colour.
    DOWNLOAD_FRAMES = 3
    DOWNLOAD_HOLD = 0.1

    def __init__(self, overlays, clock=time.monotonic):
        self.overlays = overlays
        self._clock = clock
        self._pixels = []
        self._recent = []
        self.known = False
        # True while the strip is showing the black stand-in instead of
        # Steam's picture; the frame loop and the ticker both consult it.
        self.applied = False

    def offer(self, pixels, effect, batch_frames):
        """Record one Steam frame and report whether it must stay hidden."""
        self._pixels = list(pixels)
        self.known = True
        if effect in DOWNLOAD_EFFECTS:
            now = self._clock()
            self._recent = [stamp for stamp in self._recent
                            if now - stamp <= self.DOWNLOAD_HOLD]
            self._recent.extend([now] * max(1, batch_frames))
            # Bounded: only the verdict matters, not the history.
            self._recent = self._recent[-(self.DOWNLOAD_FRAMES * 2):]
        else:
            self._recent = []
        return self.hidden()

    def painting(self):
        """Whether Steam is repainting the strip right now."""
        now = self._clock()
        return sum(1 for stamp in self._recent
                   if now - stamp <= self.DOWNLOAD_HOLD) >= self.DOWNLOAD_FRAMES

    def hidden(self):
        """Whether the newest Steam picture should be kept off the strip."""
        config = self.overlays.config
        # With the audio layer off nothing would ever cover the black
        # stand-in, and with the policy off no overlay is drawn at all:
        # either way the strip would stay dark for good.
        if not config.audio_enabled or config.mode == MODE_OFF:
            return False
        return bool(config.hide_download_progress if self.painting()
                    else config.hide_steam_effect)

    def reset(self):
        """Forget the picture: Steam itself turned the strip off."""
        self._pixels = []
        self._recent = []
        self.known = False
        self.applied = False

    @property
    def pixels(self):
        return list(self._pixels)


class RoutedSender:
    """Adapter used by effect renderers and the main frame loop.

    When an OverlayManager is attached, every frame Steam publishes is
    recorded as the base frame and replaced by the composed one, so a
    notification, a lifecycle animation, or a temperature/audio layer
    can temporarily own the strip without the writers ever knowing.

    ``send_rendered`` exists for the effect renderers: their frames are
    our own animation, not something Steam published, so they must not
    overwrite the base frame nor be mistaken for proof that the machine
    woke up (a breath renderer keeps posting frames while it sleeps).
    """

    def __init__(self, fanout, output_leds, overlays=None, clock=None):
        self.fanout = fanout
        self.output_leds = output_leds
        self.overlays = overlays
        self.gate = (BaseGate(overlays, clock or time.monotonic)
                     if overlays is not None else None)

    def send_rgb(self, rgb, effect="manual", batch_frames=1):
        """A frame written by Steam: becomes the base, then compose."""
        pixels = remap_rgb(rgb, self.output_leds)
        if self.overlays is None or self.gate is None:
            self.fanout.send_pixels(self._padded(pixels))
            return
        was_hidden = self.gate.applied
        hidden = self.gate.offer(pixels, effect, batch_frames)
        if hidden != was_hidden:
            # The decision flipped: one frame either way, no need to
            # repaint the picture we were asked to keep off the strip.
            self._apply_base(hidden)
            return
        if hidden:
            return
        self.overlays.set_base(pixels)
        frame = self.overlays.compose()
        if frame is not None:
            self.fanout.send_pixels(self._padded(frame))

    def offer_frame(self, rgb, effect, batch_frames=1):
        """Record a Steam frame without drawing it; returns ``hidden``.

        Used by the animated-effect branch, whose frames are drawn by a
        renderer of ours and must not go through ``send_rgb``.
        """
        if self.overlays is None or self.gate is None:
            return False
        pixels = remap_rgb(rgb, self.output_leds)
        was_hidden = self.gate.applied
        hidden = self.gate.offer(pixels, effect, batch_frames)
        if hidden != was_hidden:
            self._apply_base(hidden)
        return hidden

    def blank(self):
        """Steam turned its own strip off: go black and forget the picture."""
        if self.gate is not None:
            self.gate.reset()
        pixels = [(0, 0, 0)] * self.output_leds
        if self.overlays is None:
            self.fanout.send_pixels(self._padded(pixels))
            return
        self.overlays.set_base(pixels)
        frame = self.overlays.compose()
        if frame is not None:
            self.fanout.send_pixels(self._padded(frame))

    def refresh(self):
        """Re-apply a standing hide decision, without a new Steam frame.

        Needed because a static colour is published once: flipping the
        switch off (or turning the audio layer off) has to bring the last
        picture back on its own, or the strip would stay black until
        Steam happened to say something again.
        """
        gate = self.gate
        if gate is None or not gate.known:
            return False
        if self.overlays.blackout:
            # A slept-through strip must stay dark until something wakes
            # it; this is not the place to relight it.
            return False
        hidden = gate.hidden()
        if hidden == gate.applied:
            return False
        self._apply_base(hidden)
        return True

    @property
    def base_hidden(self):
        return self.gate is not None and self.gate.applied

    def _apply_base(self, hidden):
        gate = self.gate
        gate.applied = hidden
        if hidden:
            base = [(0, 0, 0)] * self.output_leds
        else:
            base = gate.pixels
        if not base:
            return
        self.overlays.set_base(base)
        frame = self.overlays.compose()
        if frame is not None:
            self.fanout.send_pixels(self._padded(frame))

    def send_rendered(self, rgb):
        """A frame produced by an effect renderer: compose only."""
        pixels = remap_rgb(rgb, self.output_leds)
        if self.overlays is None:
            self.fanout.send_pixels(self._padded(pixels))
            return
        if self.gate is not None and self.gate.hidden():
            # The renderer is animating the very picture the user asked to
            # keep off the strip (breath, rainbow, patrol), and it keeps
            # drawing after the switch is flipped until Steam says
            # something new - so it is stopped here instead.
            return
        frame = self.overlays.compose(fallback=pixels)
        if frame is not None:
            self.fanout.send_pixels(self._padded(frame))

    def send_output(self, pixels):
        """Send already-composed output pixels without touching the base."""
        self.fanout.send_pixels(self._padded(pixels))

    def _padded(self, pixels):
        """Exactly ``output_leds`` pixels; a short frame is filled black.

        An LED a frame does not mention keeps whatever the device had on
        it, which is exactly what "an LED that should be black lit up on
        its own" looks like. The count comes from ``num_leds`` alone —
        nothing is queried from the device.
        """
        pixels = list(pixels or ())
        if len(pixels) >= self.output_leds:
            return pixels[:self.output_leds]
        return pixels + [(0, 0, 0)] * (self.output_leds - len(pixels))

    def close(self):
        self.fanout.close()


class OverlayTicker:
    """Keeps overlays moving while Steam publishes nothing.

    Event expiry and a latched state layer both need a clock: with no
    incoming frames, nothing would recompose the strip, so a shutdown
    animation would freeze mid-sweep or a temperature color would stay
    up forever after the CPU cooled down. The ticker only sends while an
    overlay owns the strip (or on the frame that hands it back), so an
    idle bridge costs nothing but a clock check.

    The audio layer is refreshed at the audio rate instead of 30 Hz: the
    analysis produces a new level every 20 ms, and sampling that at 30 Hz
    is exactly what made the bars look like they were stepping.
    """

    INTERVAL = 1.0 / 30.0
    AUDIO_INTERVAL = 1.0 / 50.0

    def __init__(self, sender, overlays, interval=INTERVAL):
        self.sender = sender
        self.overlays = overlays
        self.interval = interval
        self.audio_interval = self.AUDIO_INTERVAL
        self._was_overlay = False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="led-overlay-ticker", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self, timeout=1.0):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _current_interval(self):
        try:
            if self.overlays.state_active("audio"):
                return self.audio_interval
        except Exception:
            pass
        return self.interval

    def _run(self):
        failures = 0
        while not self._stop.wait(self._current_interval()):
            try:
                self._tick()
                failures = 0
            except Exception as exc:  # never take the bridge down
                failures += 1
                # A persistent compose failure must not flood the
                # journal at 30 Hz; report it once, then every ~5 s.
                if failures in (1, 150) or failures % 300 == 0:
                    log.warning("Overlay tick failed (%d): %s", failures, exc)

    def _tick(self):
        # A hidden Steam picture has to be re-checked even when Steam has
        # nothing new to say: switching the hide off, or turning the audio
        # layer off, must bring the last picture back on its own.
        if self._refresh_base():
            return
        governing = self.overlays.governing()
        was_overlay = self._was_overlay
        self._was_overlay = governing != GOVERNING_STEAM
        if governing == GOVERNING_STEAM and not was_overlay:
            return
        if governing == GOVERNING_STEAM and self._base_hidden():
            # Nothing to compose: the strip is showing the black stand-in
            # and no overlay is active. Repainting it 30 times a second
            # would only cost packets.
            return

        frame = self.overlays.compose()
        if frame is not None:
            self.sender.send_output(frame)
        elif was_overlay:
            # Handing the strip back when Steam has never published a
            # frame (Steam closed, or the audio layer used on its own):
            # blank it instead of freezing the last overlay frame forever.
            self.sender.send_output([(0, 0, 0)] * self.sender.output_leds)

    def _refresh_base(self):
        """Let a real RoutedSender re-apply its gate; a stand-in has none."""
        refresh = getattr(type(self.sender), "refresh", None)
        if not callable(refresh):
            return False
        return bool(refresh(self.sender))

    def _base_hidden(self):
        hidden = getattr(type(self.sender), "base_hidden", None)
        if not isinstance(hidden, property):
            return False
        return bool(hidden.fget(self.sender))


# ---------------------------------------------------------------------------
# WLED UDP sender (DNRGB / protocol 4)
# ---------------------------------------------------------------------------
class WLEDSender:
    """
    Sends DNRGB realtime UDP frames to a WLED device.

    Packet layout (WLED UDP Realtime, protocol=4/DNRGB), verified against
    wled/WLED's wled00/udp.cpp (handleNotifications()) rather than
    remembered from documentation alone:

        byte 0:    0x04                       (DNRGB)
        byte 1:    timeout, seconds (0xFF = stay in realtime indefinitely,
                   maps to UINT32_MAX on the WLED side - fine since we're
                   always the active source while this daemon runs)
        byte 2-3:  start LED index, big-endian u16
        byte 4..:  N * (R, G, B)

    DNRGB caps out at 489 LEDs per packet (WLED docs); chunked via
    the start-index field for longer strips, though our LED counts
    are tiny so this will basically never fire in practice.
    """

    PROTOCOL_DNRGB = 4
    DEFAULT_PORT = 21324
    MAX_LEDS_PER_PACKET = 489

    def __init__(self, host: str, port: int = DEFAULT_PORT):
        self.addr = (host, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send_rgb(self, rgb: list, start: int = 0):
        """rgb: list of (r, g, b) tuples."""
        for offset in range(0, len(rgb), self.MAX_LEDS_PER_PACKET):
            chunk = rgb[offset:offset + self.MAX_LEDS_PER_PACKET]
            idx = start + offset

            packet = bytearray()
            packet.append(self.PROTOCOL_DNRGB)
            packet.append(0xFF)
            packet.append((idx >> 8) & 0xFF)
            packet.append(idx & 0xFF)
            for r, g, b in chunk:
                packet += bytes((r & 0xFF, g & 0xFF, b & 0xFF))

            # Send errors propagate: FanoutOutput runs each leg on its own
            # worker and reports failures with per-leg throttling, so a
            # broken WLED leg is visible (an unresolvable host raises here)
            # without slowing down the USB leg or the frame loop.
            self.sock.sendto(bytes(packet), self.addr)

    def close(self):
        self.sock.close()


# ---------------------------------------------------------------------------
# Kernel module frame source
# ---------------------------------------------------------------------------
def read_num_leds() -> int:
    with open(SYSFS_NUM_LEDS) as f:
        return int(f.read().strip())


def read_frame(fd: int, num_leds: int):
    """Blocking read of one frame. Returns (header_dict, rgb_list)."""
    frame_size = HDR_SIZE + num_leds * 3
    data = os.read(fd, frame_size)
    if len(data) != frame_size:
        raise IOError(f"short read from device: got {len(data)}, expected {frame_size}")

    header = dict(zip(HDR_FIELDS, struct.unpack(HDR_FMT, data[:HDR_SIZE])))
    rgb_bytes = data[HDR_SIZE:]
    rgb = [tuple(rgb_bytes[i:i + 3]) for i in range(0, len(rgb_bytes), 3)]

    return header, rgb


def read_coalesced_frames(fd: int, num_leds: int, initial_frame,
                          initial_time=None,
                          quiet_window=FRAME_COALESCE_QUIET_WINDOW,
                          max_window=FRAME_COALESCE_MAX_WINDOW):
    """Collect a short burst of per-LED writes and return every observed frame.

    Steam updates the 17 logical LEDs individually. A short quiet window lets
    the caller render the final state of that burst rather than every partial
    intermediate state, while the maximum window keeps continuous streams
    bounded.
    """
    frames = [(
        initial_frame,
        time.monotonic() if initial_time is None else initial_time,
    )]
    max_deadline = time.monotonic() + max_window
    quiet_deadline = min(time.monotonic() + quiet_window, max_deadline)

    while True:
        deadline = min(quiet_deadline, max_deadline)
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            return frames
        try:
            readable, _, _ = select.select([fd], [], [], timeout)
        except InterruptedError:
            continue
        if not readable:
            return frames
        frames.append((read_frame(fd, num_leds), time.monotonic()))
        quiet_deadline = min(time.monotonic() + quiet_window, max_deadline)


def header_key(header: dict, rgb: list):
    """Fields that matter for deciding whether a running renderer needs
    to be restarted with fresh parameters. Deliberately excludes
    'enabled' (handled separately). Per-LED colors ARE included -
    Steam writes real per-LED base colors via brightness_set even for
    named effects like breathe/patrol (confirmed by watching dmesg
    while using "Control LED strip colors individually"), not just for
    manual mode as originally assumed. Restarting on a color change
    does reset the animation phase (a visible jump), but that's a
    reasonable trade-off for actually reflecting the chosen colors."""
    return tuple(header[k] for k in
                 ("effect_index", "delay", "breath_offset", "breath_level",
                  "patrol_num", "color_shift", "brightness_scale")) + (tuple(rgb),)


# ---------------------------------------------------------------------------
# Frame stream statistics
#
# Steam paints its own download progress by writing every LED of the strip
# individually, several hundred times per second, in "manual" mode - it is
# not an effect name and there is no progress value anywhere in this
# interface, so the frame rate (and the bar the frames form) is the only
# signal that a download is being drawn. Logging each of those frames would
# flood the journal and slow the read loop down, so the bridge logs one
# summary per interval instead.
# ---------------------------------------------------------------------------
FrameReport = collections.namedtuple(
    "FrameReport", "rate effect lit bar streaming changed churn")


class FrameStats:
    """Aggregates the incoming frame stream into one summary per interval.

    streaming is true when the last full interval ran at >= high_rate
    frames per second, which in practice means Steam is animating the
    strip rather than having set a color once. changed reports whether
    that edge just happened, so the caller can log a single line when the
    stream starts and stops instead of repeating it every interval.
    """

    LIT_THRESHOLD = 16
    REPORT_INTERVAL = 1.0
    HIGH_RATE = 20.0
    # Escapes, not literal box-drawing characters: keeps this file pure
    # ASCII, so the format survives any editor or toolchain that is not
    # UTF-8 aware - this code is written on Windows and runs on Linux.
    BAR_FULL = "\u2588"
    BAR_EMPTY = "\u2591"

    def __init__(self, num_leds, report_interval=REPORT_INTERVAL, high_rate=HIGH_RATE):
        self.num_leds = num_leds
        self.report_interval = report_interval
        self.high_rate = high_rate
        self.streaming = False
        self._frames = 0
        self._changes = 0
        self._window_start = None
        self._last_rgb = None

    def bar(self, lit):
        """Bar with `lit` filled cells, clamped to the strip length."""
        lit = max(0, min(int(lit), self.num_leds))
        return self.BAR_FULL * lit + self.BAR_EMPTY * (self.num_leds - lit)

    def count_lit(self, rgb):
        """LEDs showing a meaningful level on at least one channel -
        Steam's progress bar literally draws individual pixels, so this
        is also the fill level of that bar."""
        return sum(1 for pixel in rgb if max(pixel) >= self.LIT_THRESHOLD)

    def observe(self, effect, rgb, now):
        """Record one frame. Returns a FrameReport once report_interval
        has elapsed since the last one, otherwise None."""
        self._frames += 1
        if self._last_rgb is not None and list(rgb) != self._last_rgb:
            self._changes += 1
        self._last_rgb = list(rgb)

        if self._window_start is None:
            self._window_start = now
            return None

        elapsed = now - self._window_start
        if elapsed < self.report_interval:
            return None

        rate = self._frames / elapsed
        streaming = rate >= self.high_rate
        changed = streaming != self.streaming
        self.streaming = streaming

        lit = self.count_lit(rgb)
        report = FrameReport(rate=rate, effect=effect, lit=lit, bar=self.bar(lit),
                             streaming=streaming, changed=changed,
                             churn=self._changes)

        self._frames = 0
        self._changes = 0
        self._window_start = now
        return report

    def format_report(self, report):
        line = (f"{report.rate:.0f} frames/s effect={report.effect} "
                f"lit={report.lit}/{self.num_leds} {report.bar}")
        if report.churn and not report.streaming:
            # Per-LED writes slower than a real animation - most often the
            # Steam client setting colors under a named effect.
            line += f" changes={report.churn}"
        return line


# ---------------------------------------------------------------------------
# Effect rendering
#
# "manual" is a straight passthrough - see run(), below, it never goes
# through an EffectRenderer at all.
#
# Every other effect name here is OUR OWN reimplementation, approximated
# by eye from watching the real Steam Machine's promo material. The
# actual curve math lives inside Valve's EC firmware as compiled machine
# code - there was no symbol-level way to recover it, so treat these as
# "same vibe," not "verified match."
#
# delay/speed: native range is 0-20 (confirmed against the real
# leds-valve.c source, see SW_DELAY_RANGE_MIN/MAX in steamos_wled.c).
# Empirically (Steam's speed slider + dmesg), patrol and rainbow both
# get slower as delay increases; breathe was confirmed to do the
# opposite on real hardware. We deliberately standardize all three on
# the patrol/rainbow direction here anyway - predictable, consistent
# behavior across effects matters more for this reimplementation than
# faithfully reproducing what looks like a firmware inconsistency.
#
# Also: a plain speed = K / delay curve is steep near delay=0 and flat
# near delay=20, which felt like "nothing happens until near the end of
# the slider, then it changes fast" - linear_from_delay() below maps
# the 0-20 range onto a chosen output range linearly instead, so the
# whole slider feels evenly distributed.
# ---------------------------------------------------------------------------
DELAY_MIN = 0
DELAY_MAX = 20


def linear_from_delay(delay, value_at_min, value_at_max):
    """Linearly map delay (0-20) to a value range - value_at_min is
    returned at delay=0, value_at_max at delay=20. Callers pass the
    args in whichever order matches their desired direction (e.g. pass
    (fast, slow) for a "higher delay = slower" effect)."""
    d = delay if delay is not None else (DELAY_MIN + DELAY_MAX) / 2
    d = max(DELAY_MIN, min(DELAY_MAX, d))
    t = (d - DELAY_MIN) / (DELAY_MAX - DELAY_MIN)
    return value_at_min + t * (value_at_max - value_at_min)


GAMMA = 2.2  # rough sRGB-ish gamma - see apply_gamma()


def apply_gamma(scale):
    """Perceptual brightness correction for a 0-1 linear scale factor.
    Human brightness perception is closer to power-law than linear, so
    multiplying R/G/B by a linear fraction makes a fade read as a sudden
    on/off blink rather than a smooth glow - most of the perceived
    change happens in a narrow slice near the top of the range. This is
    exactly why WLED itself ships a gamma-correction setting; since we
    send raw DNRGB directly we have to do it ourselves rather than rely
    on that.

    Applying the SAME gamma to all three channels together (rather than
    per-channel) keeps a composed color's hue/saturation exactly
    preserved through the fade - it only reshapes the brightness curve.
    It does NOT fix cross-hue perceived-luminosity matching (the fact
    that a "50% blue" and a "50% green" don't look equally bright to the
    eye, since human vision is far more sensitive to green) - that would
    need a proper perceptually-uniform color space, which is out of
    scope for this project; gamma-correcting the shared scale is the
    standard, good-enough fix for the "looks like blinking" problem."""
    return scale ** GAMMA


def dial_response(fraction):
    """Perceptual correction for a static, user-set dial (brightness_scale,
    breath_level) - NOT the same thing as apply_gamma() above, and
    deliberately the opposite exponent direction. apply_gamma() corrects
    a *shape* that varies over time/space (a fade, a pulse envelope) so
    it doesn't look like it blinks - that needs a >1 exponent, which
    suppresses low values.

    A dial is different: observed empirically that treating
    brightness_scale as a plain linear fraction made everything below
    roughly brightness_scale=55/255 (~22%) look completely black, then
    ramp up steeply only near the top of the range - the opposite of
    what turning a brightness dial up should feel like. This uses a <1
    exponent instead: dial position increases the actual output quickly
    at first, with diminishing returns near the top."""
    return fraction ** (1.0 / GAMMA)


class EffectRenderer:
    """Runs in its own thread, re-rendering at RENDER_FPS until stopped."""

    def __init__(self, sender: WLEDSender, num_leds: int):
        self.sender = sender
        self.num_leds = num_leds
        self._stop = threading.Event()
        self._thread = None

    def start(self, header: dict, rgb: list):
        self.stop()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(header, rgb), daemon=True)
        self._thread.start()

    def stop(self):
        if self._thread and self._thread.is_alive():
            self._stop.set()
            self._thread.join(timeout=1.0)

    def _run(self, header: dict, rgb: list):
        raise NotImplementedError

    def _base_colors(self, rgb: list, fallback):
        """Per-LED base colors to modulate. Steam writes real per-LED
        colors even for named effects (see header_key) - use those when
        present, falling back to a hardcoded guess only when nothing's
        been set yet (e.g. running standalone without a Steam client)."""
        if any(c != (0, 0, 0) for c in rgb):
            return rgb
        return [fallback] * self.num_leds


class BreathRenderer(EffectRenderer):
    """Sine-wave brightness pulse over each LED's own base color (as set
    via Steam's "Control LED strip colors individually", or a hardcoded
    fallback if nothing's been set). breath_level scales peak
    brightness, delay controls period - higher delay = slower, same
    direction as patrol/rainbow (see module comment above the
    linear_from_delay() helper: real breathe hardware was confirmed to
    behave the opposite way, but we standardize on one direction here
    deliberately)."""

    FALLBACK_COLOR = (0, 100, 255)
    MIN_PERIOD = 0.5    # seconds, at delay=0 (fastest)
    MAX_PERIOD = 6.0    # seconds, at delay=20 (slowest)

    def frame_at(self, header, rgb, elapsed):
        """Pure: given a header/rgb snapshot and elapsed seconds since
        this renderer started, return one frame. Kept separate from
        _run()'s loop so it's directly testable without threads/sleep -
        see test_steamos_wled_bridge.py, which pins down the exact
        header-field-default assumptions this makes (e.g. breath_level=0
        meaning "untouched", not "user wants zero")."""
        base_colors = self._base_colors(rgb, self.FALLBACK_COLOR)
        period = linear_from_delay(header["delay"], self.MIN_PERIOD, self.MAX_PERIOD)
        # breath_level=0 here means "never explicitly set" (the kernel
        # doesn't initialize it in probe(), unlike brightness_scale
        # which starts at 255) - so a fallback-when-untouched is correct
        # for this one, same reasoning as patrol_num's "or 3" in
        # PatrolRenderer. brightness_scale does NOT get this treatment:
        # it starts at a real 255, so an observed 0 there is always a
        # deliberate write, and silently replacing it broke breathe
        # entirely (permanently black regardless of color/brightness).
        peak_raw = header["breath_level"] or 255
        peak = dial_response(peak_raw / 255.0) * 255
        brightness = dial_response(header["brightness_scale"] / 255.0)

        period_phase = (elapsed % period) / period
        level = (math.sin(period_phase * 2 * math.pi) + 1) / 2  # 0..1
        # Gamma only the time-varying shape (avoids the "blink" look) -
        # peak/brightness are user-set dimming levels, kept linear so
        # low settings don't get crushed by a second gamma pass on an
        # already-small combined product.
        scale = apply_gamma(level) * (peak / 255.0) * brightness
        # round(), not int() truncation - see PatrolRenderer for why
        # (truncating lets a composed color's weaker channel hit 0
        # before its stronger one, visibly skewing hue at dim levels).
        return [(round(r * scale), round(g * scale), round(b * scale)) for r, g, b in base_colors]

    def _run(self, header, rgb):
        t0 = time.monotonic()
        while not self._stop.is_set():
            frame = self.frame_at(header, rgb, time.monotonic() - t0)
            self.sender.send_rendered(frame)
            time.sleep(RENDER_INTERVAL)


class RainbowRenderer(EffectRenderer):
    """Hue cycles along the strip - colors are synthesized, not taken
    from per-LED input (there's no single "base color" concept for a
    rainbow). color_shift offsets the starting hue, delay controls
    speed - higher delay = slower, confirmed empirically and consistent
    with patrol (see module comment above linear_from_delay())."""

    MIN_SPEED = 0.02   # cycles/sec, at delay=20 (slowest)
    MAX_SPEED = 0.6     # cycles/sec, at delay=0 (fastest)

    def frame_at(self, header, rgb, elapsed):
        """Pure - see BreathRenderer.frame_at() for why this is split
        out from _run()'s loop. rgb is unused here (rainbow synthesizes
        its own colors) but kept in the signature for a consistent
        interface across all three renderers."""
        speed = linear_from_delay(header["delay"], self.MAX_SPEED, self.MIN_SPEED)
        offset = header["color_shift"] / 255.0
        # dial_response(), not apply_gamma(): brightness_scale is a
        # static user-set dial, not a time-varying shape - see
        # dial_response() docstring. No "or 255" fallback either - see
        # BreathRenderer for why that silently broke brightness_scale=0.
        brightness = dial_response(header["brightness_scale"] / 255.0)

        t = elapsed * speed
        frame = []
        for i in range(self.num_leds):
            hue = (offset + t + i / self.num_leds) % 1.0
            fr, fg, fb = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
            frame.append((round(fr * 255 * brightness), round(fg * 255 * brightness), round(fb * 255 * brightness)))
        return frame

    def _run(self, header, rgb):
        t0 = time.monotonic()
        while not self._stop.is_set():
            frame = self.frame_at(header, rgb, time.monotonic() - t0)
            self.sender.send_rendered(frame)
            time.sleep(RENDER_INTERVAL)


class PatrolRenderer(EffectRenderer):
    """
    Best-effort reconstruction of the 'swoop' seen in Valve's promo
    photo: a smooth pulse of light sweeping across the strip, each LED
    showing its own base color (as set via Steam's "Control LED strip
    colors individually", or a hardcoded fallback) scaled by the
    pulse's envelope as it passes. patrol_num sets the pulse width,
    delay controls speed - higher delay = slower, confirmed empirically
    (see module comment above linear_from_delay()).

    The envelope is a raised-cosine window (0 at both edges, peak at
    the center) rather than the "instant full brightness at the front,
    linear fade at the back" shape it originally had - that hard
    leading-edge discontinuity made each LED look like it was blinking
    on rather than easing in, even though the trailing fade was already
    smooth. This trades a bit of "comet with a sharp bright head"
    authenticity for actually looking smooth, which matters more here
    since the shape was only ever a guess from one photo anyway - see
    the module docstring.
    """

    FALLBACK_COLOR = (0, 200, 255)
    MIN_SPEED = 1.0     # LEDs/sec, at delay=20 (slowest)
    MAX_SPEED = 15.0    # LEDs/sec, at delay=0 (fastest)

    def frame_at(self, header, rgb, elapsed):
        """Pure - see BreathRenderer.frame_at() for why this is split
        out from _run()'s loop."""
        base_colors = self._base_colors(rgb, self.FALLBACK_COLOR)
        # patrol_num=0 legitimately means "never explicitly set" (the
        # kernel doesn't initialize it in probe(), unlike
        # brightness_scale), so falling back to a sane default width
        # here is intentional - unlike the brightness_scale/breath_level
        # "or" patterns elsewhere, which were silently eating a real 0.
        width = max(2, header["patrol_num"] or 3)
        speed = linear_from_delay(header["delay"], self.MAX_SPEED, self.MIN_SPEED)
        brightness = dial_response(header["brightness_scale"] / 255.0)
        span = self.num_leds + width

        pos = (elapsed * speed) % span
        frame = []
        for i in range(self.num_leds):
            dist = pos - i
            r, g, b = base_colors[i]
            if 0 <= dist < width:
                envelope = 0.5 * (1 - math.cos(2 * math.pi * dist / width))
                # Gamma only the spatial shape, not the product with
                # brightness - see BreathRenderer for why (otherwise
                # low brightness_scale crushes even the pulse's peak
                # toward black instead of just dimming it linearly).
                scale = apply_gamma(envelope) * brightness
                # round(), not int() truncation: a composed color's
                # weaker channel (e.g. G in a not-quite-balanced
                # yellow) would otherwise hit 0 before the stronger
                # one as the envelope dims toward the pulse's edges,
                # visibly skewing hue toward whichever channel is
                # strongest (reported as a "blinking red dot" for a
                # yellow-set patrol pulse).
                frame.append((round(r * scale), round(g * scale), round(b * scale)))
            else:
                frame.append((0, 0, 0))
        return frame

    def _run(self, header, rgb):
        t0 = time.monotonic()
        while not self._stop.is_set():
            frame = self.frame_at(header, rgb, time.monotonic() - t0)
            self.sender.send_rendered(frame)
            time.sleep(RENDER_INTERVAL)


# "factory" and "demo" are effect names we know exist (from the sysfs
# `effect` attribute's valid values) but have no reference behavior for
# at all - falls through to solid-off in run() below rather than guessing.
EFFECT_RENDERERS = {
    "breath": BreathRenderer,
    "rainbow": RainbowRenderer,
    "patrol": PatrolRenderer,
}


# ---------------------------------------------------------------------------
# Main bridge loop
# ---------------------------------------------------------------------------
def log_frame_report(stats, report):
    """Log one frame-stream summary.

    INFO while frames arrive at animation speed (Steam painting its
    download bar) and on the two transition edges, DEBUG otherwise - a
    strip that was simply set to a color once should not cost a journal
    line per second.
    """
    line = stats.format_report(report)
    if report.changed:
        state = "Steam is driving the strip" if report.streaming else "frame stream settled"
        log.info("%s - %s", line, state)
    elif report.streaming:
        log.info("%s", line)
    else:
        log.debug("%s", line)


def build_outputs(output_mode: str, wled_host: str, wled_port: int,
                  usb_device: str, usb_baud: int, usb_protocol: str):
    """Build the fanout legs for output_mode.

    With output_mode="both", a leg that cannot be configured at all (no
    WLED host, unsupported serial settings, no serial support) is dropped
    with a warning instead of aborting the bridge, so the surviving leg
    keeps working. Single-path modes stay strict.
    """
    if output_mode not in ("wled", "usb", "both"):
        raise ValueError("output_mode must be wled, usb, or both")
    tolerant = output_mode == "both"

    def build(name, factory):
        try:
            return factory()
        except Exception as exc:
            if not tolerant:
                raise
            log.warning("Disabling %s LED output: %s", name, exc)
            return None

    def make_usb():
        if UsbSerialOutput is None:
            raise RuntimeError("USB serial support is unavailable")
        return UsbSerialOutput(usb_device, baud=usb_baud,
                               protocol=usb_protocol)

    outputs = []
    if output_mode in ("wled", "both"):
        if wled_host:
            output = build("wled", lambda: WLEDSender(wled_host, wled_port))
            if output is not None:
                outputs.append(("wled", output))
        elif tolerant:
            log.warning("wled_host is not configured - WLED output disabled")
        else:
            raise ValueError("wled_host is required for wled output mode")
    if output_mode in ("usb", "both"):
        output = build("usb", make_usb)
        if output is not None:
            outputs.append(("usb", output))
    if not outputs:
        raise RuntimeError(f"no LED output available for output_mode={output_mode}")
    return outputs


def _config_bool(value, default=True):
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


class _ShutdownRequested(Exception):
    """Raised from the SIGTERM handler to unwind the blocking read loop."""


def _request_shutdown(signum, frame):
    raise _ShutdownRequested()


class AudioRuntime(object):
    """Owns the audio monitor so its settings can change at runtime."""

    def __init__(self, overlays):
        self.overlays = overlays
        self.monitor = None
        if overlays.config.audio_enabled:
            self._start_monitor()

    def _options(self):
        config = self.overlays.config
        return dict(
            # The bass bands drive beat detection, the spectrum renderer,
            # and the "is this a drum or just noise" check of the bass mode.
            spectrum=(config.audio_mode in ("spectrum", "bass")
                      or config.beat_flash),
            agc=config.spectrum_agc,
            attack=config.spectrum_attack,
            release=config.spectrum_release,
            beat_flash=config.beat_flash,
            beat_sensitivity=config.beat_sensitivity,
            floor_db=config.audio_level_floor,
            ceiling_db=config.audio_level_ceiling,
            bass_threshold=config.audio_bass_threshold,
            bass_adapt=config.audio_bass_adapt,
            bass_release=config.audio_bass_release,
            noise_guard=config.audio_noise_guard,
            peak_hold=config.audio_peak_hold,
            peak_fall=config.audio_peak_fall,
        )

    def _start_monitor(self):
        self.monitor = AudioMonitor(self.overlays, **self._options()).start()

    def apply(self, settings):
        """Apply audio settings coming from the event socket."""
        applied = self.overlays.apply_audio_settings(settings)
        if not applied:
            return applied
        config = self.overlays.config
        if not config.audio_enabled:
            if self.monitor is not None:
                self.monitor.stop()
                self.monitor = None
            return applied
        if self.monitor is None:
            self._start_monitor()
        else:
            self.monitor.update_settings(**self._options())
        return applied

    def stop(self):
        if self.monitor is not None:
            try:
                self.monitor.stop()
            except Exception as exc:
                log.debug("Stopping the audio monitor failed: %s", exc)
            self.monitor = None


def _start_event_sources(overlays, event_config, wled_host):
    """Start the optional event sources. Returns (sources, power)."""
    sources = []
    power = None

    if _config_bool(event_config.get("wled_power_control"), False) and wled_host:
        power = WledPower(wled_host)
        power.power_on_async()

    only_steam = _config_bool(event_config.get("notify_only_steam"), True)
    listener = start_notification_listener(overlays, only_steam=only_steam)
    if listener is not None:
        sources.append(listener)
    logind = start_logind_listener(overlays)
    if logind is not None:
        sources.append(logind)

    if overlays.config.temp_enabled:
        sources.append(TemperatureMonitor(overlays).start())
    audio = AudioRuntime(overlays)
    sources.append(audio)

    if _config_bool(event_config.get("event_socket_enabled"), True):
        path = event_config.get("event_socket") or DEFAULT_SOCKET
        server = EventSocketServer(overlays, path=path,
                                   on_config=audio.apply)
        if server.start():
            sources.append(server)
    return sources, power


def _stop_event_sources(sources):
    for source in sources:
        stop = getattr(source, "stop", None)
        if stop is None:
            continue
        try:
            stop()
        except Exception as exc:
            log.debug("Stopping event source failed: %s", exc)


def _play_shutdown(sender, overlays, power=None):
    """Run the shutdown fade, blank the strip, and power WLED down."""
    try:
        if overlays.trigger(EVENT_SHUTDOWN):
            deadline = time.monotonic() + overlays.config.shutdown_duration + 0.35
            while time.monotonic() < deadline:
                frame = overlays.compose()
                if frame is not None:
                    sender.send_output(frame)
                time.sleep(RENDER_INTERVAL)
    finally:
        if power is not None:
            power.power_off()


def run(wled_host: str, wled_port: int, device_path: str,
        output_leds: int = SRC_NUM_LEDS, output_mode: str = "wled",
        usb_device: str = "/dev/ttyACM0", usb_baud: int = 115200,
        usb_protocol: str = "adalight", overlay_config=None,
        event_config=None):
    num_leds = read_num_leds()
    log.info("Kernel module reports %d logical LEDs", num_leds)
    check_geometry(num_leds, output_leds)

    outputs = build_outputs(output_mode, wled_host, wled_port,
                            usb_device, usb_baud, usb_protocol)
    fanout = FanoutOutput(outputs) if FanoutOutput is not None else outputs[0][1]
    overlays = OverlayManager(output_leds, overlay_config or OverlayConfig())
    sender = RoutedSender(fanout, output_leds, overlays)
    event_config = event_config or {}
    log.info("Overlay policy: %s", overlays.config.mode)

    fd = os.open(device_path, os.O_RDONLY)
    try:
        signal.signal(signal.SIGTERM, _request_shutdown)
    except (ValueError, OSError):
        pass
    ticker = OverlayTicker(sender, overlays).start()
    log.info("Opened %s, entering read loop. Ctrl+C to stop.", device_path)

    sources = []
    power = None
    if overlays.config.mode != "off":
        overlays.trigger(EVENT_BOOT)
        sources, power = _start_event_sources(overlays, event_config, wled_host)

    active_renderer = None
    active_key = None
    stats = FrameStats(num_leds)
    idle_logged = False
    shutdown_requested = False

    try:
        while True:
            first_frame = read_frame(fd, num_leds)
            first_time = time.monotonic()
            frame_batch = [(first_frame, first_time)]
            first_header = first_frame[0]
            first_effect_idx = first_header["effect_index"]
            first_effect = (
                EFFECT_NAMES[first_effect_idx]
                if first_effect_idx < len(EFFECT_NAMES)
                else "manual"
            )
            if first_effect in DOWNLOAD_EFFECTS:
                frame_batch = read_coalesced_frames(
                    fd, num_leds, first_frame, first_time)

            for (frame_header, frame_rgb), received_at in frame_batch:
                frame_effect_idx = frame_header["effect_index"]
                frame_effect = (
                    EFFECT_NAMES[frame_effect_idx]
                    if frame_effect_idx < len(EFFECT_NAMES)
                    else "manual"
                )
                report = stats.observe(
                    frame_effect, frame_rgb, received_at)
                if log.isEnabledFor(logging.DEBUG):
                    log.debug(
                        "frame: effect=%s header=%s rgb=%s",
                        frame_effect,
                        frame_header,
                        "".join("%02x%02x%02x" % tuple(pixel)
                                for pixel in frame_rgb),
                    )
                if report is not None:
                    log_frame_report(stats, report)

            header, rgb = frame_batch[-1][0]
            effect_idx = header["effect_index"]
            effect = EFFECT_NAMES[effect_idx] if effect_idx < len(EFFECT_NAMES) else "manual"
            batch_frames = len(frame_batch)

            if not header["enabled"] or effect == "off":
                # Only on the transition - Steam can keep writing frames
                # while the strip is off, and one line per write would
                # bury everything else.
                if not idle_logged:
                    log.info("Disabled/off - blanking strip")
                    idle_logged = True
                if active_renderer:
                    active_renderer.stop()
                    active_renderer = None
                active_key = None
                sender.blank()
                continue

            idle_logged = False

            if effect in DOWNLOAD_EFFECTS:
                # "normal" (Steam's "Solid Color") gets the same
                # straight passthrough as "manual" - it's a static,
                # non-animated color, and Steam writes the real per-LED
                # values via brightness_set the same way it does for
                # manual (confirmed empirically). Originally this fell
                # through to the "no renderer implemented" branch below
                # and silently blanked the strip instead of showing the
                # chosen color.
                #
                # Steam also uses this mode to paint its own download
                # progress bar a few hundred times a second, which is why
                # the frame summary above exists and this path logs
                # nothing per frame.
                if active_renderer:
                    active_renderer.stop()
                    active_renderer = None
                active_key = None
                sender.send_rgb(rgb, effect, batch_frames)
                continue

            # Animated effect - (re)start its renderer thread if the
            # effect or any of its parameters (including per-LED base
            # colors) changed since last time.
            key = header_key(header, rgb)
            if sender.offer_frame(rgb, effect, batch_frames):
                # The user asked for Steam's picture to stay hidden, so
                # this animation must not run at all - it is exactly what
                # they hid.
                if active_renderer:
                    active_renderer.stop()
                    active_renderer = None
                active_key = None
                continue
            if key != active_key:
                if active_renderer:
                    active_renderer.stop()

                renderer_cls = EFFECT_RENDERERS.get(effect)
                if renderer_cls is None:
                    log.warning("No renderer implemented for effect '%s' yet, going dark", effect)
                    sender.send_rgb([(0, 0, 0)] * num_leds)
                    active_renderer = None
                else:
                    log.info("Starting '%s' renderer", effect)
                    active_renderer = renderer_cls(sender, num_leds)
                    active_renderer.start(header, rgb)

                active_key = key

    except (KeyboardInterrupt, _ShutdownRequested):
        shutdown_requested = True
        log.info("Stopping - playing the shutdown animation.")
    except OSError as e:
        log.error("Device error: %s", e)
        raise
    finally:
        try:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        except (ValueError, OSError):
            pass
        _stop_event_sources(sources)
        ticker.stop()
        if active_renderer:
            active_renderer.stop()
        if shutdown_requested:
            _play_shutdown(sender, overlays, power)
        os.close(fd)
        sender.send_output([(0, 0, 0)] * output_leds)
        sender.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    config = load_config()
    parser = argparse.ArgumentParser(
        description="Bridge the steamos_wled kernel module to a WLED device"
    )
    parser.add_argument(
        "--wled", default=None, metavar="IP",
        help="IP address of your WLED device (e.g. 192.168.1.50)",
    )
    parser.add_argument(
        "--port", type=int, default=None, metavar="PORT",
        help=f"WLED UDP realtime port (default {WLEDSender.DEFAULT_PORT})",
    )
    parser.add_argument(
        "--device", default=DEFAULT_DEVICE, metavar="PATH",
        help=f"steamos_wled character device (default {DEFAULT_DEVICE})",
    )
    parser.add_argument(
        "--num-leds", type=int, default=None, metavar="COUNT",
        help=f"physical output LED count (default {SRC_NUM_LEDS})",
    )
    parser.add_argument(
        "--output-mode", choices=("wled", "usb", "both"), default=None,
        help="send frames to WLED, USB serial, or both",
    )
    parser.add_argument(
        "--usb-device", default=None, metavar="PATH",
        help="USB serial device path (default /dev/ttyACM0)",
    )
    parser.add_argument(
        "--usb-baud", type=int, default=None, metavar="BAUD",
        help="USB serial baud rate (default 115200)",
    )
    parser.add_argument(
        "--usb-protocol", choices=("adalight", "json"), default=None,
        help="USB serial protocol (default adalight)",
    )
    parser.add_argument(
        "--overlay-mode", choices=("preempt", "blend", "idle_only", "off"),
        default=None,
        help="how temperature/audio layers share the strip with Steam "
             "(default from config, normally preempt)",
    )
    parser.add_argument(
        "--no-overlays", action="store_true",
        help="disable every system-event overlay layer",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()
    # `is not None` would treat an empty --wled "" as a real host and fail
    # later at send time; fall back to the config file instead, so a
    # half-filled unit file still yields a clear "--wled is required"
    # error rather than a runtime exception.
    wled_host = args.wled if args.wled else config["wled_host"]
    wled_port = args.port if args.port is not None else config["wled_port"]
    num_leds = args.num_leds if args.num_leds is not None else config["num_leds"]
    output_mode = args.output_mode if args.output_mode is not None else config["output_mode"]
    usb_device = args.usb_device if args.usb_device is not None else config["usb_serial_device"]
    usb_baud = args.usb_baud if args.usb_baud is not None else config["usb_serial_baud"]
    usb_protocol = args.usb_protocol if args.usb_protocol is not None else config["usb_serial_protocol"]

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    if output_mode == "wled" and not wled_host:
        parser.error("--wled is required for wled output mode")

    overlay_config = OverlayConfig.from_mapping(config.get("overlay"))
    if args.overlay_mode:
        overlay_config.mode = args.overlay_mode
        if args.overlay_mode == "blend" and overlay_config.blend <= 0:
            overlay_config.blend = 0.5
    if args.no_overlays:
        overlay_config.mode = "off"

    try:
        run(
            wled_host,
            wled_port,
            args.device,
            output_leds=num_leds,
            output_mode=output_mode,
            usb_device=usb_device,
            usb_baud=usb_baud,
            usb_protocol=usb_protocol,
            overlay_config=overlay_config,
            event_config=config.get("events"),
        )
    except FileNotFoundError:
        log.error(
            "Couldn't open %s or %s - is the steamos_wled kernel module loaded? "
            "(cd kernel && make load)", args.device, SYSFS_NUM_LEDS,
        )
        sys.exit(1)
    except (ValueError, RuntimeError) as exc:
        log.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
