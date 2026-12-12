#!/usr/bin/env python3
"""Desktop-mode settings application for steamos-wled."""

import configparser
import colorsys
import json
import locale
import os
import shutil
import socket
import subprocess
import threading
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk

try:
    import pwd
except ImportError:
    pwd = None

if __package__:
    from .admin_helper import (
        CONFIG_PATH,
        SERVICE_NAME,
        VALID_USB_BAUDS,
        validate_settings,
    )
    from .i18n import (
        LANGUAGE_NAMES,
        get_system_language,
        load_language_preference,
        save_language_preference,
        translate,
    )
    from .discovery import discover as discover_wled
else:
    from admin_helper import (
        CONFIG_PATH,
        SERVICE_NAME,
        VALID_USB_BAUDS,
        validate_settings,
    )
    from i18n import (
        LANGUAGE_NAMES,
        get_system_language,
        load_language_preference,
        save_language_preference,
        translate,
    )
    from discovery import discover as discover_wled


ADMIN_HELPER = "/usr/local/libexec/steamos-wled-manager-admin"
LAUNCHER = "/usr/local/bin/steam-steamos-wled"
AUTOSTART_NAME = "steam-steamos-wled.desktop"
EVENT_SOCKET = "/run/steamos-wled/events.sock"
# The strip preview polls the bridge rather than reading the config: it
# shows the composed frame (Steam, overlays, audio) as it is on the LEDs.
PREVIEW_POLL_MS = 70
DEFAULTS = {
    "output_mode": "wled",
    "wled_host": "",
    "wled_port": "21324",
    "num_leds": "17",
    "usb_serial_device": "/dev/ttyACM0",
    "usb_serial_baud": "115200",
    "usb_serial_protocol": "adalight",
    "overlay_mode": "preempt",
    "overlay_blend": "0.0",
    "notify_overlay": "true",
    "notify_duration": "3.5",
    "achievement_overlay": "true",
    "achievement_duration": "5.0",
    "boot_animation": "true",
    "shutdown_animation": "true",
    "suspend_animation": "true",
    "resume_animation": "true",
    "temp_overlay": "false",
    "temp_threshold_warm": "65",
    "temp_threshold_hot": "80",
    "temp_indicator_leds": "0",
    "audio_overlay": "false",
    "hide_steam_effect": "false",
    "hide_download_progress": "false",
    "audio_mode": "gradient",
    "audio_direction": "ltr",
    "audio_release": "0.8",
    "audio_palette": "spectrum",
    "spectrum_agc": "normal",
    "spectrum_attack": "0.7",
    "spectrum_release": "0.25",
    "audio_peak_hold": "0.35",
    "audio_peak_fall": "3.0",
    "beat_flash": "true",
    "beat_sensitivity": "1.35",
    "audio_threshold": "0.02",
    "audio_level_floor": "-46",
    "audio_level_ceiling": "-6",
    "audio_noise_guard": "1.0",
    "spectrum_gain": "1.0",
    "spectrum_gamma": "0.8",
    "audio_bass_threshold": "0.25",
    "audio_bass_adapt": "5.0",
    "audio_bass_release": "0.12",
    "audio_color_low": "0,255,0",
    "audio_color_high": "255,0,0",
    "audio_solid_color": "0,174,239",
    "temp_hysteresis": "3",
    "temp_release": "2.0",
}
OUTPUT_MODE_CODES = ("wled", "usb", "both")
OVERLAY_MODE_CODES = ("preempt", "blend", "idle_only", "off")
# The unit states ``systemctl is-active`` can report and that are worth
# naming; ``status_unknown`` covers an empty answer.
SERVICE_STATES = ("active", "inactive", "failed", "activating",
                  "deactivating", "reloading")
# Drop-down arrow plus the field's internal padding, in pixels: a combo
# sized for its longest option has to leave room for them.
COMBO_CHROME_PX = 28
# The manager starts at a size that fits both languages; users can enlarge
# it when their display scaling or screen layout needs more room.
WINDOW_WIDTH = 724
WINDOW_HEIGHT = 664
AUDIO_MODE_CODES = ("gradient", "solid", "pulse", "spectrum", "bass")
AUDIO_PALETTE_CODES = ("spectrum", "hue", "ratio")
SPECTRUM_AGC_CODES = ("off", "normal", "vivid", "lazy")
AUDIO_DIRECTION_CODES = ("ltr", "rtl", "center")

# Which controls actually do something in each audio mode. Everything else
# is greyed out in the manager so a setting cannot be tuned in vain:
#   direction  - the bar has a direction (gradient/solid), the spectrum is
#                laid out across the strip, and the bass bar fills from one
#                end; only the pulsing bar is direction-less.
#   palette/agc/attack/release - only the spectrum renderer reads them.
#   peak hold/fall - only gradient/solid draw the peak marker.
#   beat flash - every mode except bass: there the gate itself is the pulse;
#                beat sensitivity feeds that same detector, so it follows
#                the flash switch.
NO_DIRECTION_MODES = ("pulse",)
SPECTRUM_ONLY_KEYS = ("audio_palette", "spectrum_agc", "spectrum_attack",
                      "spectrum_release", "spectrum_gain", "spectrum_gamma")
PEAK_MODES = ("gradient", "solid")
BEAT_MODE_EXCEPTIONS = ("bass",)
BASS_ONLY_KEYS = ("audio_bass_threshold", "audio_bass_adapt",
                  "audio_bass_release")
SOLID_COLOUR_MODES = ("solid", "pulse", "bass")


def clamp_channel(value):
    """One colour channel as the 0–255 integer the bridge expects."""
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return min(255, max(0, number))


def parse_rgb(text):
    """Parse the config file's ``R,G,B`` form, or return None."""
    parts = str(text).split(",")
    if len(parts) != 3:
        return None
    try:
        channels = [int(part.strip()) for part in parts]
    except ValueError:
        return None
    if any(channel < 0 or channel > 255 for channel in channels):
        return None
    return tuple(channels)


def audio_control_states(mode, beat_flash=True, palette="spectrum",
                         audio_enabled=True):
    """Return ``{control_key: enabled}`` for the audio settings of a mode.

    Pure function so it can be tested without a display; the manager only
    applies the result to widget states. The master switch is deliberately
    not part of this: with the audio layer off everything is inert, but
    greying the whole tab out would look broken instead of helpful. The
    two "hide Steam" switches are the exception: they are children of the
    master switch and would produce a permanently dark strip on their own,
    so they really do follow it.
    """
    spectrum = mode == "spectrum"
    beat = mode not in BEAT_MODE_EXCEPTIONS
    bass = mode in BEAT_MODE_EXCEPTIONS
    # The two ramp colours are read by `gradient` and by the frequency
    # palette of `spectrum`; the single colour covers the rest.
    ramp = mode == "gradient" or (spectrum and palette == "spectrum")
    states = {
        "audio_overlay": True,
        "audio_mode": True,
        # What Steam shows during the silences only exists while the audio
        # layer is the thing replacing it.
        "hide_steam_effect": bool(audio_enabled),
        "hide_download_progress": bool(audio_enabled),
        # The hold time decides when the strip is handed back to Steam, so
        # it applies to every mode.
        "audio_release": True,
        "audio_direction": mode not in NO_DIRECTION_MODES,
        "beat_flash": beat,
        # Sensitivity only matters while the flash is actually looked for.
        "beat_sensitivity": beat and bool(beat_flash),
        "audio_peak_hold": mode in PEAK_MODES,
        "audio_peak_fall": mode in PEAK_MODES,
        # The level window and the trigger threshold shape the level every
        # mode draws, so they always apply.
        "audio_threshold": True,
        "audio_level_floor": True,
        "audio_level_ceiling": True,
        # The guard sits in both detectors: the flash (every mode but bass)
        # and the bass gate itself.
        "audio_noise_guard": bass or (beat and bool(beat_flash)),
        "audio_color_low": ramp,
        "audio_color_high": ramp,
        "audio_solid_color": mode in SOLID_COLOUR_MODES,
        "temp_hysteresis": True,
        "temp_release": True,
    }
    for key in SPECTRUM_ONLY_KEYS:
        states[key] = spectrum
    for key in BASS_ONLY_KEYS:
        states[key] = bass
    return states


EXTRA_SETTINGS = (
    "overlay_mode", "overlay_blend",
    "notify_overlay", "notify_duration",
    "achievement_overlay", "achievement_duration",
    "boot_animation", "shutdown_animation", "suspend_animation",
    "resume_animation",
    "temp_overlay", "temp_threshold_warm", "temp_threshold_hot",
    "temp_indicator_leds",
    "audio_overlay", "audio_mode", "audio_direction", "audio_release",
    "hide_steam_effect", "hide_download_progress",
    "audio_palette",
    "spectrum_agc", "spectrum_attack", "spectrum_release",
    "audio_peak_hold", "audio_peak_fall",
    "beat_flash", "beat_sensitivity",
    "audio_threshold", "audio_level_floor", "audio_level_ceiling",
    "audio_noise_guard", "spectrum_gain", "spectrum_gamma",
    "audio_bass_threshold", "audio_bass_adapt", "audio_bass_release",
    "audio_color_low", "audio_color_high", "audio_solid_color",
    "temp_hysteresis", "temp_release",
)


def service_state_label(state, language="zh"):
    """Translate a ``systemctl is-active`` word, or pass an unknown one on.

    Anything not in the table (a newer systemd, or an odd unit state) is
    shown verbatim rather than hidden: a raw word still tells the user
    more than a blank.
    """
    text = str(state).strip().lower()
    if text in SERVICE_STATES:
        return translate(language, "service_" + text)
    return str(state).strip()


def _as_bool(value, default=False):
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _as_float(value, default):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def audio_preview_command(settings):
    """Build the socket line that applies audio settings live.

    Values must not contain spaces: the bridge parses the line with
    ``split()``, so a stray space would be read as a second key.
    """
    pairs = []
    for key, value in sorted(settings.items()):
        text = "%g" % value if isinstance(value, float) else str(value)
        if not text or any(character.isspace() for character in text):
            raise ValueError("setting %s contains whitespace" % key)
        pairs.append("%s=%s" % (key, text))
    return "config " + " ".join(pairs)


def preview_colors(payload, default_leds=17):
    """RGB triples for the desktop strip preview, from a bridge reply.

    A missing or malformed frame becomes a dark strip rather than an
    exception inside the Tk event loop.
    """
    leds = default_leds
    if isinstance(payload, dict):
        reported = payload.get("leds")
        if isinstance(reported, int) and 0 < reported <= 1024:
            leds = reported
        frame = payload.get("frame")
        if frame:
            colors = []
            for pixel in frame:
                try:
                    channels = [int(value) for value in pixel][:3]
                except (TypeError, ValueError):
                    channels = []
                if len(channels) != 3:
                    channels = [0, 0, 0]
                colors.append(tuple(min(255, max(0, value))
                                    for value in channels))
            return colors
    return [(0, 0, 0)] * leds


def preview_db_text(payload):
    """Short input-level readout, so a muted capture is obvious."""
    audio = payload.get("audio") if isinstance(payload, dict) else None
    if not isinstance(audio, dict):
        return ""
    decibels = audio.get("db")
    if not isinstance(decibels, (int, float)):
        return ""
    return "%.1f dBFS" % decibels


class PreviewStrip(tk.Canvas):
    """The strip as the bridge is sending it, refreshed a few times a second."""

    GAP = 2

    def __init__(self, parent, leds=17, width=250, height=20):
        super().__init__(parent, width=width, height=height,
                         background="#0d0d0d", highlightthickness=0,
                         borderwidth=0)
        self._width = width
        self._height = height
        self._leds = 0
        self._items = []
        self.show_frame([(0, 0, 0)] * leds)

    def show_frame(self, colors):
        colors = list(colors) or [(0, 0, 0)] * max(self._leds, 1)
        if len(colors) != self._leds:
            self._build(len(colors))
        for item, (red, green, blue) in zip(self._items, colors):
            self.itemconfigure(
                item, fill="#%02x%02x%02x" % (red, green, blue))

    def _build(self, leds):
        self.delete("all")
        self._items = []
        self._leds = leds
        span = (self._width - self.GAP * (leds + 1)) / float(leds)
        span = max(span, 1.0)
        for index in range(leds):
            left = self.GAP + index * (span + self.GAP)
            self._items.append(self.create_rectangle(
                left, 2, left + span, self._height - 2,
                fill="#000000", width=0))


class ColourDialog(tk.Toplevel):
    """A colour picker that speaks the UI language.

    ``tkinter.colorchooser`` opens Tk's own dialog, whose buttons, slider
    labels and colour names are English: its message catalogs are a
    separate package that a SteamOS image does not always ship. Owning the
    three sliders also gives a bigger target than Tk's thumbnail wheel,
    which matters when picking a strip colour.

    RGB and HSV are kept in sync from one source of truth (``_rgb``): move
    a slider and the entries follow; type a channel and the sliders do.
    """

    PRESETS = (
        (255, 0, 0), (255, 128, 0), (255, 255, 0), (0, 255, 0),
        (0, 255, 128), (0, 255, 255), (0, 128, 255), (0, 0, 255),
        (128, 0, 255), (255, 0, 255), (255, 0, 128), (255, 255, 255),
    )

    def __init__(self, parent, title, colour, language="zh"):
        super().__init__(parent)
        self.language = language
        self.result = None
        self._rgb = [clamp_channel(channel) for channel in colour]
        self._syncing = False
        self.title(title)
        self.transient(parent)
        self.resizable(False, False)
        self.configure(padx=12, pady=10)
        self.columnconfigure(1, weight=1)

        preview_row = ttk.Frame(self)
        preview_row.grid(row=0, column=0, columnspan=4, sticky="w",
                         pady=(0, 8))
        self._label(preview_row, "color_preview").grid(
            row=0, column=0, sticky="w", padx=(0, 8))
        self.preview = tk.Canvas(preview_row, width=54, height=24,
                                 highlightthickness=1,
                                 highlightbackground="#9a9a9a")
        self.preview.grid(row=0, column=1, sticky="w")
        self.hex_label = ttk.Label(preview_row, text="")
        self.hex_label.grid(row=0, column=2, sticky="w", padx=(8, 0))

        self.channel_vars = [tk.IntVar(value=value) for value in self._rgb]
        self.channel_spins = []
        for index, key in enumerate(("color_red", "color_green",
                                     "color_blue")):
            self._label(self, key).grid(row=1 + index, column=0,
                                        sticky="w", pady=2)
            spin = tk.Spinbox(
                self, from_=0, to=255, width=5,
                textvariable=self.channel_vars[index],
                command=self._channels_changed)
            spin.grid(row=1 + index, column=1, sticky="w", pady=2)
            spin.bind("<KeyRelease>", lambda _event: self._channels_changed())
            self.channel_spins.append(spin)

        self.hsv_scales = []
        for index, (key, top) in enumerate((
                ("color_hue", 359), ("color_saturation", 100),
                ("color_value", 100))):
            self._label(self, key).grid(row=1 + index, column=2,
                                        sticky="e", padx=(18, 6), pady=2)
            scale = ttk.Scale(self, from_=0, to=top, length=150,
                              command=self._scale_moved)
            scale.grid(row=1 + index, column=3, sticky="ew", pady=2)
            self.hsv_scales.append(scale)

        preset_row = ttk.Frame(self)
        preset_row.grid(row=4, column=0, columnspan=4, sticky="w",
                        pady=(10, 0))
        self._label(preset_row, "color_presets").grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 4))
        self.preset_buttons = []
        for index, preset in enumerate(self.PRESETS):
            button = tk.Canvas(preset_row, width=22, height=18,
                               highlightthickness=1,
                               highlightbackground="#9a9a9a",
                               background="#%02x%02x%02x" % preset)
            button.grid(row=1 + index // 6, column=index % 6, padx=2, pady=2)
            button.bind("<Button-1>",
                        lambda _event, c=preset: self.set_rgb(c))
            self.preset_buttons.append(button)

        buttons = ttk.Frame(self)
        buttons.grid(row=5, column=0, columnspan=4, sticky="e", pady=(12, 0))
        self.cancel_button = self._button(buttons, "color_cancel",
                                          self._cancel)
        self.cancel_button.grid(row=0, column=0, padx=(0, 6))
        self.ok_button = self._button(buttons, "color_ok", self._ok)
        self.ok_button.grid(row=0, column=1)
        self.bind("<Return>", lambda _event: self._ok())
        self.bind("<Escape>", lambda _event: self._cancel())
        self._sync_from_rgb()
        self._centre_on(parent)

    def _centre_on(self, parent):
        """Open over the manager instead of at the screen's top-left."""
        try:
            self.update_idletasks()
            left = (parent.winfo_rootx()
                    + (parent.winfo_width() - self.winfo_reqwidth()) // 2)
            top = (parent.winfo_rooty()
                   + (parent.winfo_height() - self.winfo_reqheight()) // 3)
        except tk.TclError:
            return
        self.geometry("+%d+%d" % (max(left, 0), max(top, 0)))

    def _label(self, parent, key):
        return ttk.Label(parent, text=translate(self.language, key))

    def _button(self, parent, key, command):
        return ttk.Button(parent, text=translate(self.language, key),
                          command=command)

    def set_rgb(self, colour):
        self._rgb = [clamp_channel(channel) for channel in colour]
        self._sync_from_rgb()

    def _sync_from_rgb(self):
        """Push ``_rgb`` into the entries, the sliders and the preview."""
        if self._syncing:
            return
        self._syncing = True
        try:
            for index, value in enumerate(self._rgb):
                self.channel_vars[index].set(value)
            hue, saturation, value = colorsys.rgb_to_hsv(
                *[channel / 255.0 for channel in self._rgb])
            for scale, scaled in zip(
                    self.hsv_scales,
                    (hue * 359, saturation * 100, value * 100)):
                scale.set(scaled)
            self._draw_preview()
        finally:
            self._syncing = False

    def _channels_changed(self, _event=None):
        try:
            colour = [var.get() for var in self.channel_vars]
        except tk.TclError:      # a half-typed or empty entry
            return
        self._rgb = [clamp_channel(channel) for channel in colour]
        self._sync_from_rgb()

    def _scale_moved(self, _value=None):
        if self._syncing:
            return
        self._syncing = True
        try:
            hue = float(self.hsv_scales[0].get()) / 359.0
            saturation = float(self.hsv_scales[1].get()) / 100.0
            value = float(self.hsv_scales[2].get()) / 100.0
            self._rgb = [
                clamp_channel(int(round(channel * 255)))
                for channel in colorsys.hsv_to_rgb(hue, saturation, value)]
            for index, channel in enumerate(self._rgb):
                self.channel_vars[index].set(channel)
            self._draw_preview()
        finally:
            self._syncing = False

    def _draw_preview(self):
        fill = "#%02x%02x%02x" % tuple(self._rgb)
        self.preview.delete("all")
        self.preview.create_rectangle(0, 0, 54, 24, outline="", fill=fill)
        self.hex_label.configure(text=fill.upper())

    def _ok(self):
        self.result = tuple(self._rgb)
        self.destroy()

    def _cancel(self):
        self.result = None
        self.destroy()

    def show(self):
        """Block until the user answers; returns ``(r, g, b)`` or None."""
        self.grab_set()
        self.wait_window()
        return self.result


def _decode_config_bytes(raw):
    """Decode a config file written on any platform (see the bridge)."""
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


def load_settings(path=CONFIG_PATH, language="zh"):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict({"steamos-wled": DEFAULTS})
    try:
        if Path(path).exists():
            parser.read_string(
                _decode_config_bytes(Path(path).read_bytes()), source=str(path))
        section = "steamos-wled"
        settings = {
            "output_mode": parser.get(section, "output_mode").strip().lower(),
            "wled_host": parser.get(section, "wled_host").strip(),
            "wled_port": parser.get(section, "wled_port").strip(),
            "num_leds": parser.get(section, "num_leds").strip(),
            "usb_device": parser.get(section, "usb_serial_device").strip(),
            "usb_baud": parser.get(section, "usb_serial_baud").strip(),
            "usb_protocol": parser.get(section, "usb_serial_protocol").strip().lower(),
        }
        for key in EXTRA_SETTINGS:
            settings[key] = parser.get(section, key).strip()
        return settings
    except (OSError, UnicodeDecodeError, configparser.Error) as exc:
        raise RuntimeError(
            translate(language, "load_error", detail=exc)
        ) from exc


def _is_steamos():
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("ID="):
                return line.partition("=")[2].strip().strip('"') == "steamos"
    except OSError:
        return False
    return False


def _autostart_enabled():
    if pwd is None:
        return False
    try:
        user = pwd.getpwuid(os.getuid())
    except KeyError:
        return False
    path = Path(user.pw_dir) / ".config" / "autostart" / AUTOSTART_NAME
    try:
        content = path.read_text(encoding="utf-8")
        return any(
            line.strip()
            in {
                "Exec=/usr/local/bin/steam-steamos-wled",
                "Exec=/usr/local/bin/steam-steamos-wled -silent",
            }
            for line in content.splitlines()
        )
    except OSError:
        return False


class Manager(tk.Tk):
    def __init__(self):
        super().__init__()
        self.language = get_system_language()
        self._language_preference_error = None
        try:
            self.language = load_language_preference()
        except (OSError, ValueError) as exc:
            self._language_preference_error = exc
        self._busy = False
        self._config_load_failed = False
        self._live_job = None
        self._preview_job = None
        self._preview_socket = None
        self._ready = False
        # Style used for labels whose control is meaningless in the
        # currently selected audio mode.
        ttk.Style().configure("Muted.TLabel", foreground="#8a8a8a")
        ttk.Style().configure("Section.TLabel", font=("", 9, "bold"))
        self._build_ui()
        self._set_initial_geometry()
        if self._language_preference_error is not None:
            messagebox.showwarning(
                translate(self.language, "language_load_title"),
                translate(
                    self.language,
                    "language_load_warning",
                    detail=self._language_preference_error,
                ),
                parent=self,
            )
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._load_current()
        self._refresh_status()
        if self.preview_enabled.get():
            self._preview_start()

    def _set_initial_geometry(self):
        """Fit the naturally scaled form to the available screen space."""
        self.update_idletasks()
        available_width = max(1, self.winfo_screenwidth() - 48)
        available_height = max(1, self.winfo_screenheight() - 80)
        min_width = min(WINDOW_WIDTH, available_width)
        min_height = min(WINDOW_HEIGHT, available_height)
        width = min(max(WINDOW_WIDTH, self.winfo_reqwidth()), available_width)
        height = min(max(WINDOW_HEIGHT, self.winfo_reqheight()),
                     available_height)
        self.minsize(min_width, min_height)
        self.geometry("%dx%d" % (width, height))

    def _build_ui(self):
        outer = ttk.Frame(self, padding=16)
        outer.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        outer.columnconfigure(1, weight=1)

        self._text_widgets = {}
        self._colour_swatches = {}
        self._colour_buttons = []
        self.language_var = tk.StringVar(value=LANGUAGE_NAMES[self.language])
        self._add_text_widget(
            "language",
            ttk.Label(outer),
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.language_combo = ttk.Combobox(
            outer,
            textvariable=self.language_var,
            values=tuple(LANGUAGE_NAMES[language] for language in ("zh", "en")),
            state="readonly",
            width=14,
        )
        self.language_combo.grid(row=0, column=1, sticky="e", pady=(0, 6))
        self.language_combo.bind(
            "<<ComboboxSelected>>",
            self._language_changed,
        )
        self.title_label = ttk.Label(outer, font=("", 16, "bold"))
        self._add_text_widget("header", self.title_label).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 2)
        )
        self._add_text_widget("intro", ttk.Label(outer)).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )

        self.output_mode = tk.StringVar()
        self._output_mode_value = "wled"
        self.wled_host = tk.StringVar()
        self.wled_port = tk.StringVar()
        self.num_leds = tk.StringVar()
        self.usb_device = tk.StringVar()
        self.usb_baud = tk.StringVar()
        self.usb_protocol = tk.StringVar()

        self.overlay_mode = tk.StringVar()
        self._overlay_mode_value = "preempt"
        self.overlay_blend = tk.StringVar()
        self.notify_enabled = tk.BooleanVar(value=True)
        self.notify_duration = tk.StringVar()
        self.achievement_enabled = tk.BooleanVar(value=True)
        self.achievement_duration = tk.StringVar()
        self.boot_enabled = tk.BooleanVar(value=True)
        self.shutdown_enabled = tk.BooleanVar(value=True)
        self.suspend_enabled = tk.BooleanVar(value=True)
        self.resume_enabled = tk.BooleanVar(value=True)
        self.temp_enabled = tk.BooleanVar(value=False)
        self.temp_warm = tk.StringVar()
        self.temp_hot = tk.StringVar()
        self.temp_indicator = tk.StringVar()
        self.audio_enabled = tk.BooleanVar(value=False)
        # Children of the audio layer: they decide whether Steam's own
        # picture may be seen during the silences, so they are meaningless
        # (and greyed) while the audio layer is off.
        self.hide_effect = tk.BooleanVar(value=False)
        self.hide_download = tk.BooleanVar(value=False)
        self.audio_mode = tk.StringVar()
        self._audio_mode_value = "gradient"
        self.audio_direction = tk.StringVar()
        self._audio_direction_value = "ltr"
        self.audio_release = tk.StringVar()
        self.audio_palette = tk.StringVar()
        self._audio_palette_value = "spectrum"
        self.audio_agc = tk.StringVar()
        self._audio_agc_value = "normal"
        self.audio_attack = tk.StringVar()
        self.audio_fall = tk.StringVar()
        self.audio_peak_hold = tk.StringVar()
        self.audio_peak_fall = tk.StringVar()
        self.beat_enabled = tk.BooleanVar(value=True)
        self.beat_sensitivity = tk.StringVar()
        self.audio_threshold = tk.StringVar()
        self.audio_level_floor = tk.StringVar()
        self.audio_level_ceiling = tk.StringVar()
        self.audio_noise_guard = tk.StringVar()
        self.spectrum_gain = tk.StringVar()
        self.spectrum_gamma = tk.StringVar()
        self.audio_bass_threshold = tk.StringVar()
        self.audio_bass_adapt = tk.StringVar()
        self.audio_bass_release = tk.StringVar()
        self.temp_hysteresis = tk.StringVar()
        self.temp_release = tk.StringVar()
        self.color_low = tk.StringVar()
        self.color_high = tk.StringVar()
        self.color_solid = tk.StringVar()
        self.colour_vars = {
            "audio_color_low": self.color_low,
            "audio_color_high": self.color_high,
            "audio_solid_color": self.color_solid,
        }
        self.advanced_mode_hint = tk.StringVar()

        self.notebook = ttk.Notebook(outer)
        self.notebook.grid(row=3, column=0, columnspan=2, sticky="nsew")
        self.output_tab = ttk.Frame(self.notebook, padding=10)
        self.events_tab = ttk.Frame(self.notebook, padding=10)
        self.temperature_tab = ttk.Frame(self.notebook, padding=10)
        self.audio_tab = ttk.Frame(self.notebook, padding=10)
        for tab in (self.output_tab, self.events_tab, self.temperature_tab,
                    self.audio_tab):
            tab.columnconfigure(1, weight=1)
            self.notebook.add(tab)
        self._tabs = (
            (self.output_tab, "tab_output"),
            (self.events_tab, "tab_events"),
            (self.temperature_tab, "tab_temperature"),
            (self.audio_tab, "tab_audio"),
        )
        self._build_output_tab(self.output_tab)
        self._build_events_tab(self.events_tab)
        self._build_temperature_tab(self.temperature_tab)
        self._build_audio_tab(self.audio_tab)

        self._status_key = "status_checking"
        self._status_values = {}
        # The raw word from systemctl: translated at render time so a
        # language switch can retranslate it.
        self._status_state = None
        self.status = tk.StringVar()
        status_row = ttk.Frame(outer)
        status_row.grid(row=4, column=0, columnspan=2, sticky="ew",
                        pady=(10, 10))
        self.preview_enabled = tk.BooleanVar(value=True)
        self.preview_check = ttk.Checkbutton(
            status_row, variable=self.preview_enabled,
            command=self._preview_toggled)
        self._add_text_widget("preview_label", self.preview_check)
        self.preview_check.grid(row=0, column=0, sticky="w")
        # Same row as the status text, so the preview costs no extra height
        # in a window that already fills a 1280x800 desktop.
        self.preview_strip = PreviewStrip(status_row, width=250)
        self.preview_strip.grid(row=0, column=1, sticky="w", padx=(10, 12))
        self.preview_db = tk.StringVar(value="")
        ttk.Label(status_row, textvariable=self.preview_db,
                  width=11).grid(row=0, column=2, sticky="w", padx=(0, 12))
        ttk.Label(status_row, textvariable=self.status).grid(
            row=0, column=3, sticky="w"
        )

        buttons = ttk.Frame(outer)
        buttons.grid(row=5, column=0, columnspan=2, sticky="ew")
        buttons.columnconfigure(0, weight=1)
        self.save_button = ttk.Button(buttons, command=self._apply)
        self._add_text_widget("save_apply", self.save_button)
        self.save_button.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.uninstall_button = ttk.Button(buttons, command=self._uninstall)
        self._add_text_widget("uninstall", self.uninstall_button)
        self.uninstall_button.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self._apply_language()

    def _build_output_tab(self, parent):
        row = 0
        self.output_mode_combo = self._combo(
            parent, row, "output_mode", self.output_mode, ())
        self.output_mode_combo.bind(
            "<<ComboboxSelected>>",
            self._output_mode_changed,
        )
        row += 1
        self._entry(parent, row, "wled_host", self.wled_host)
        self.detect_button = ttk.Button(parent, command=self._detect_wled)
        self._add_text_widget("detect_wled", self.detect_button)
        self.detect_button.grid(row=row, column=2, padx=(6, 0))
        row += 1
        self._entry(parent, row, "wled_port", self.wled_port)
        row += 1
        self._entry(parent, row, "num_leds", self.num_leds)
        row += 1
        self._entry(parent, row, "usb_device", self.usb_device)
        row += 1
        self._combo(
            parent, row, "usb_baud", self.usb_baud,
            tuple(str(value) for value in sorted(VALID_USB_BAUDS)),
        )
        row += 1
        self._combo(
            parent, row, "usb_protocol", self.usb_protocol,
            ("adalight", "json"),
        )
        row += 1

        self.autostart = tk.BooleanVar(value=False)
        if not _is_steamos() and Path(LAUNCHER).is_file():
            self.autostart_checkbutton = self._check(
                parent, row, "autostart", self.autostart, columnspan=2,
                pady=(8, 0))
            self.has_autostart = True
        else:
            self.has_autostart = False
            self.autostart_checkbutton = None

    def _build_events_tab(self, parent):
        row = 0
        self._add_text_widget(
            "events_intro",
            ttk.Label(parent, wraplength=560, justify="left"),
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 8))
        row += 1
        self.overlay_mode_combo = self._code_combo(
            parent, row, "overlay_policy", self.overlay_mode,
            ("preempt", "blend", "idle_only", "off"), "policy_")
        self.overlay_mode_combo.bind(
            "<<ComboboxSelected>>", self._overlay_mode_changed)
        row += 1
        # Spans both value columns so it ends where the policy combo above
        # does: the factor is the policy's parameter, not a stray box.
        self._add_text_widget("overlay_blend", ttk.Label(parent)).grid(
            row=row, column=0, sticky="w", pady=4)
        self.overlay_blend_entry = ttk.Entry(
            parent, textvariable=self.overlay_blend, width=12)
        self.overlay_blend_entry.grid(row=row, column=1, columnspan=2,
                                      sticky="ew", pady=4)
        row += 1
        self._check(parent, row, "notify_overlay", self.notify_enabled)
        self._duration_entry(parent, row, "notify_duration",
                             self.notify_duration)
        row += 1
        self._check(parent, row, "achievement_overlay",
                    self.achievement_enabled)
        self._duration_entry(parent, row, "achievement_duration",
                             self.achievement_duration)
        row += 1
        self._check(parent, row, "boot_animation", self.boot_enabled)
        self._check(parent, row, "shutdown_animation", self.shutdown_enabled,
                    column=2)
        row += 1
        self._check(parent, row, "suspend_animation", self.suspend_enabled)
        self._check(parent, row, "resume_animation", self.resume_enabled,
                    column=2)
        row += 1
        tests = ttk.Frame(parent)
        tests.grid(row=row, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self._add_text_widget("test_events", ttk.Label(tests)).grid(
            row=0, column=0, sticky="w", padx=(0, 8))
        for index, (key, event) in enumerate((
                ("test_notification", "notification"),
                ("test_achievement", "achievement"))):
            button = ttk.Button(
                tests, command=lambda name=event: self._send_event(name))
            self._add_text_widget(key, button)
            button.grid(row=0, column=1 + index, padx=(0, 6))

    def _build_audio_tab(self, parent):
        """The audio tab: two masters, then the regular/advanced panels.

        "Audio lighting" is the master switch and "Display mode" the master
        branch, so both sit above the panels: everything sound-related is
        their child, and the panels only split it by how often you touch
        it. Temperature and the event effects are separate tabs.
        """
        parent.columnconfigure(1, weight=1)
        row = 0
        self._add_text_widget(
            "audio_intro",
            ttk.Label(parent, wraplength=560, justify="left"),
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 8))
        row += 1
        self.audio_enabled_check = self._check(
            parent, row, "audio_overlay", self.audio_enabled, columnspan=2)
        self.audio_enabled_check.configure(
            command=self._audio_overlay_toggled)
        row += 1
        self.hide_effect_check, self.hide_download_check, \
            self.audio_mode_combo = self._audio_master_row(parent, row)
        self.audio_mode_combo.bind(
            "<<ComboboxSelected>>", self._audio_mode_changed)

        self.level_notebook = ttk.Notebook(parent)
        self.level_notebook.grid(row=row + 1, column=0, columnspan=2,
                                 sticky="nsew", pady=(10, 0))
        self.regular_page = ttk.Frame(self.level_notebook)
        self.advanced_page = ttk.Frame(self.level_notebook)
        for page in (self.regular_page, self.advanced_page):
            page.columnconfigure(1, weight=1)
            self.level_notebook.add(page)
        self._level_tabs = (
            (self.regular_page, "subtab_regular"),
            (self.advanced_page, "subtab_advanced"),
        )
        self._build_regular_page(self.regular_page)
        self._build_advanced_page(self.advanced_page)

        self.live_status = tk.StringVar(value="")
        # The message is kept as a key plus values so a language switch can
        # re-render it; the StringVar only holds the current rendering.
        self._live_key = None
        self._live_values = {}
        ttk.Label(parent, textvariable=self.live_status, wraplength=560,
                  justify="left").grid(row=row + 2, column=0, columnspan=2,
                                       sticky="w", pady=(6, 0))

    def _audio_master_row(self, parent, row):
        """The two "hide Steam" switches and the display mode, on one line.

        Both switches are children of the master checkbox above them: they
        only mean anything while the audio layer owns the strip, because
        they decide what shows through during the silences. Sharing the
        line the display-mode combo used to hold alone keeps the master
        block the same height as before instead of adding two rows to a
        page that is already dense.
        """
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, columnspan=2, sticky="ew")
        hide_effect = ttk.Checkbutton(
            frame, variable=self.hide_effect,
            command=self._schedule_live_preview)
        self._add_text_widget("hide_steam_effect", hide_effect)
        hide_effect.grid(row=0, column=0, sticky="w", pady=4)
        hide_download = ttk.Checkbutton(
            frame, variable=self.hide_download,
            command=self._schedule_live_preview)
        self._add_text_widget("hide_download_progress", hide_download)
        hide_download.grid(row=0, column=1, sticky="w", padx=(14, 0), pady=4)
        self._add_text_widget("audio_mode", ttk.Label(frame)).grid(
            row=0, column=2, sticky="e", padx=(20, 6), pady=4)
        combo = ttk.Combobox(frame, textvariable=self.audio_mode,
                             state="readonly", width=10)
        combo.grid(row=0, column=3, sticky="w", pady=4)
        combo._steamos_wled_codes = AUDIO_MODE_CODES
        combo._steamos_wled_prefix = "audio_"
        return hide_effect, hide_download, combo

    def _build_regular_page(self, parent):
        row = 0
        # Two settings per row in one table: a handful of short controls
        # would otherwise each claim a full row and leave the right half of
        # the page empty.
        (self.audio_direction_combo, self.audio_release_entry,
         self.audio_palette_combo, self.audio_agc_combo,
         self.audio_attack_entry, self.audio_fall_entry,
         self.audio_peak_hold_entry, self.audio_peak_fall_entry,
         self.beat_flash_check, self.beat_sensitivity_entry) = self._pair_grid(
            parent, row, (
                ({"kind": "combo", "key": "audio_direction",
                  "var": self.audio_direction,
                  "codes": AUDIO_DIRECTION_CODES, "prefix": "dir_",
                  "width": 17, "command": self._audio_direction_changed},
                 {"kind": "entry", "key": "audio_release",
                  "var": self.audio_release, "width": 7}),
                ({"kind": "combo", "key": "audio_palette",
                  "var": self.audio_palette,
                  "codes": AUDIO_PALETTE_CODES, "prefix": "palette_",
                  "width": 18, "command": self._audio_palette_changed},
                 {"kind": "combo", "key": "spectrum_agc",
                  "var": self.audio_agc,
                  "codes": SPECTRUM_AGC_CODES, "prefix": "agc_",
                  "width": 14, "command": self._audio_agc_changed}),
                ({"kind": "entry", "key": "spectrum_attack",
                  "var": self.audio_attack, "width": 7},
                 {"kind": "entry", "key": "spectrum_release",
                  "var": self.audio_fall, "width": 7}),
                ({"kind": "entry", "key": "audio_peak_hold",
                  "var": self.audio_peak_hold, "width": 7},
                 {"kind": "entry", "key": "audio_peak_fall",
                  "var": self.audio_peak_fall, "width": 7}),
                ({"kind": "check", "key": "beat_flash",
                  "var": self.beat_enabled,
                  "command": self._beat_flash_toggled},
                 {"kind": "entry", "key": "beat_sensitivity",
                  "var": self.beat_sensitivity, "width": 7}),
            ))
        row += 1
        self.color_low_swatch, self.color_low_button, \
            self.color_high_swatch, self.color_high_button, \
            self.color_solid_swatch, self.color_solid_button = self._colour_row(
                parent, row, (
                    ("audio_color_low", self.color_low),
                    ("audio_color_high", self.color_high),
                    ("audio_solid_color", self.color_solid),
                ))
        for variable in (self.audio_release, self.audio_attack,
                         self.audio_fall, self.beat_sensitivity,
                         self.audio_peak_hold, self.audio_peak_fall):
            variable.trace_add("write", self._schedule_live_preview)
        for key, variable in self.colour_vars.items():
            variable.trace_add(
                "write", lambda *_args, k=key: self._colour_changed(k))

    def _build_advanced_page(self, parent):
        row = 0
        self._add_text_widget(
            "advanced_intro",
            ttk.Label(parent, wraplength=560, justify="left"),
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 2))
        row += 1
        ttk.Label(parent, textvariable=self.advanced_mode_hint,
                  style="Muted.TLabel", wraplength=560,
                  justify="left").grid(row=row, column=0, columnspan=3,
                                       sticky="w", pady=(2, 8))

        row += 1
        (self.audio_threshold_entry, self.audio_level_floor_entry,
         self.audio_level_ceiling_entry, self.audio_noise_guard_entry,
         self.spectrum_gain_entry, self.spectrum_gamma_entry,
         self.audio_bass_threshold_entry, self.audio_bass_adapt_entry,
         self.audio_bass_release_entry) = self._entry_grid(parent, row, (
             (("audio_threshold", self.audio_threshold),
              ("audio_level_floor", self.audio_level_floor)),
             (("audio_level_ceiling", self.audio_level_ceiling),
              ("audio_noise_guard", self.audio_noise_guard)),
             (("spectrum_gain", self.spectrum_gain),
              ("spectrum_gamma", self.spectrum_gamma)),
             (("audio_bass_threshold", self.audio_bass_threshold),
              ("audio_bass_adapt", self.audio_bass_adapt)),
             (("audio_bass_release", self.audio_bass_release),),
         ))

        for variable in (self.audio_threshold, self.audio_level_floor,
                         self.audio_level_ceiling, self.audio_noise_guard,
                         self.spectrum_gain, self.spectrum_gamma,
                         self.audio_bass_threshold, self.audio_bass_adapt,
                         self.audio_bass_release):
            variable.trace_add("write", self._schedule_live_preview)

    def _build_temperature_tab(self, parent):
        parent.columnconfigure(1, weight=1)
        row = 0
        self._add_text_widget(
            "temperature_intro",
            ttk.Label(parent, wraplength=560, justify="left"),
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 8))
        row += 1
        self._check(parent, row, "temp_overlay", self.temp_enabled,
                    columnspan=3)
        row += 1
        self._entry(parent, row, "temp_threshold_warm", self.temp_warm)
        row += 1
        self._entry(parent, row, "temp_threshold_hot", self.temp_hot)
        row += 1
        self._entry(parent, row, "temp_indicator_leds", self.temp_indicator)
        row += 1
        self.temp_hysteresis_entry, self.temp_release_entry = self._entry_grid(
            parent, row, (
                (("temp_hysteresis", self.temp_hysteresis),
                 ("temp_release", self.temp_release)),
            ))
        for variable in (self.temp_hysteresis, self.temp_release):
            variable.trace_add("write", self._schedule_live_preview)

    def _section(self, parent, row, key, pady=(2, 0)):
        label = ttk.Label(parent, style="Section.TLabel")
        self._add_text_widget(key, label)
        label.grid(row=row, column=0, columnspan=3, sticky="w", pady=pady)
        return label

    def _add_text_widget(self, key, widget):
        self._text_widgets[key] = widget
        return widget

    def _entry(self, parent, row, label, variable, column=1):
        self._add_text_widget(label, ttk.Label(parent)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        entry = ttk.Entry(parent, textvariable=variable, width=28)
        entry.grid(row=row, column=column, sticky="ew", pady=4)
        return entry

    def _entry_grid(self, parent, row, rows):
        """Lay out label+entry pairs as one aligned table.

        Two audio settings share each row, so both rows live in a single grid:
        the label and entry columns get the same width on every row, and the
        stretch entry keeps the right edge flush with the single-value rows.
        """
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, columnspan=3, sticky="ew")
        entries = []
        for line, pairs in enumerate(rows):
            for index, (key, variable) in enumerate(pairs):
                column = index * 2
                self._add_text_widget(key, ttk.Label(frame)).grid(
                    row=line, column=column, sticky="w",
                    padx=(0 if index == 0 else 20, 6), pady=4)
                entry = ttk.Entry(frame, textvariable=variable, width=9)
                entry.grid(row=line, column=column + 1, sticky="ew", pady=4)
                entries.append(entry)
        for column in (0, 2):
            frame.columnconfigure(column, uniform="pair_label")
        for column in (1, 3):
            frame.columnconfigure(column, weight=1, uniform="pair_entry")
        return tuple(entries)

    def _pair_grid(self, parent, row, rows):
        """Lay out two settings per line in one aligned table.

        Each cell is a dict: ``kind`` is ``entry``, ``combo`` or ``check``;
        ``key`` is the i18n key the language switch rewrites; ``var`` is the
        variable it edits. Entries keep a fixed width instead of stretching
        to the page edge, so numbers stay compact next to a combo.
        """
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, columnspan=3, sticky="ew")
        widgets = []
        for line, cells in enumerate(rows):
            for index, cell in enumerate(cells):
                base = 0 if index == 0 else 3
                kind = cell["kind"]
                if kind == "check":
                    widget = ttk.Checkbutton(frame, variable=cell["var"])
                    self._add_text_widget(cell["key"], widget)
                    if cell.get("command"):
                        widget.configure(command=cell["command"])
                    widget.grid(row=line, column=base, columnspan=2,
                                sticky="w", pady=4)
                    widgets.append(widget)
                    continue
                self._add_text_widget(cell["key"], ttk.Label(frame)).grid(
                    row=line, column=base, sticky="w",
                    padx=(0 if index == 0 else 18, 6), pady=4)
                if kind == "combo":
                    widget = ttk.Combobox(
                        frame, textvariable=cell["var"], state="readonly",
                        width=cell.get("width", 16))
                    widget._steamos_wled_codes = cell["codes"]
                    widget._steamos_wled_prefix = cell["prefix"]
                    if cell.get("command"):
                        widget.bind("<<ComboboxSelected>>", cell["command"])
                else:
                    widget = ttk.Entry(frame, textvariable=cell["var"],
                                       width=cell.get("width", 7))
                widget.grid(row=line, column=base + 1, sticky="ew", pady=4)
                widgets.append(widget)
        for column in (0, 3):
            frame.columnconfigure(column, uniform="pair_label")
        # One width per column, like the advanced page: a combo and the
        # entry next to it must line up instead of each keeping its own.
        for column in (1, 4):
            frame.columnconfigure(column, weight=1, uniform="pair_entry")
        return tuple(widgets)

    def _colour_row(self, parent, row, entries):
        """One row of swatch + picker per colour, without text boxes."""
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, columnspan=3, sticky="ew",
                   pady=(6, 0))
        created = []
        for index, (key, variable) in enumerate(entries):
            base = index * 3
            self._add_text_widget(key, ttk.Label(frame)).grid(
                row=0, column=base, sticky="w",
                padx=(0 if index == 0 else 16, 6))
            swatch = tk.Canvas(frame, width=26, height=18,
                               highlightthickness=1,
                               highlightbackground="#9a9a9a",
                               background="#ffffff")
            swatch._steamos_wled_key = key
            swatch.grid(row=0, column=base + 1, sticky="w")
            swatch.bind("<Button-1>",
                        lambda _event, k=key: self._pick_colour(k))
            button = ttk.Button(
                frame, text=translate(self.language, "pick_color"),
                command=lambda k=key: self._pick_colour(k))
            button.grid(row=0, column=base + 2, sticky="w", padx=(6, 0))
            self._colour_swatches[key] = swatch
            self._colour_buttons.append(button)
            self._draw_swatch(swatch, variable)
            created.extend((swatch, button))
        for column in range(0, 9, 3):
            frame.columnconfigure(column, uniform="colour_label")
        return tuple(created)

    def _draw_swatch(self, swatch, variable, enabled=True):
        swatch.delete("all")
        colour = parse_rgb(variable.get())
        if colour is None:
            fill = "#b0b0b0"
            swatch.create_text(13, 9, text="?", fill="#404040")
        else:
            if not enabled:
                # Mix towards the panel background instead of hiding it:
                # the value stays readable while the mode ignores it.
                colour = tuple(int(round(c + (240 - c) * 0.62)) for c in colour)
            fill = "#%02x%02x%02x" % colour
        swatch.configure(background=fill)
        swatch.create_rectangle(0, 0, 26, 18, outline="", fill=fill)

    def _colour_changed(self, key):
        swatch = self._colour_swatches.get(key)
        if swatch is not None:
            states = audio_control_states(
                self._audio_mode_value, self.beat_enabled.get(),
                self._audio_palette_value)
            self._draw_swatch(swatch, self.colour_vars[key],
                              states.get(key, True))
        self._schedule_live_preview()

    def _pick_colour(self, key):
        variable = self.colour_vars[key]
        current = parse_rgb(variable.get()) or (0, 0, 0)
        dialog = ColourDialog(
            self,
            translate(self.language, "color_pick_title",
                      label=translate(self.language, key)),
            current, self.language)
        chosen = dialog.show()
        if chosen is None:
            return
        variable.set("%d,%d,%d" % chosen)

    def _duration_entry(self, parent, row, label, variable):
        self._add_text_widget(label, ttk.Label(parent)).grid(
            row=row, column=1, sticky="e", padx=(8, 6), pady=4
        )
        entry = ttk.Entry(parent, textvariable=variable, width=8)
        entry.grid(row=row, column=2, sticky="w", pady=4)
        return entry

    def _combo(self, parent, row, label, variable, values):
        self._add_text_widget(label, ttk.Label(parent)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        combo = ttk.Combobox(
            parent,
            textvariable=variable,
            values=values,
            state="readonly",
            width=28,
        )
        combo.grid(row=row, column=1, sticky="ew", pady=4)
        return combo

    def _code_combo(self, parent, row, label, variable, codes, prefix):
        self._add_text_widget(label, ttk.Label(parent)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        combo = ttk.Combobox(
            parent,
            textvariable=variable,
            state="readonly",
            width=28,
        )
        combo.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
        combo._steamos_wled_codes = codes
        combo._steamos_wled_prefix = prefix
        return combo

    def _fit_combo(self, combo):
        """Widen a read-only combo so its longest option is fully visible.

        ``width`` is in average characters, and the labels are Chinese and
        English: a number that fits ``By frequency`` clips
        ``低音炮（低频全亮）``. Measuring the rendered text is the only way
        to get both right.

        Both catalogues are measured, not just the current language, so a
        combo keeps one width when the language changes and the form does
        not reflow under the pointer.
        """
        labels = [str(value) for value in (combo.cget("values") or ())]
        codes = getattr(combo, "_steamos_wled_codes", None)
        prefix = getattr(combo, "_steamos_wled_prefix", None)
        if codes and prefix:
            for language in LANGUAGE_NAMES:
                labels.extend(translate(language, prefix + code)
                              for code in codes)
        if not labels:
            return
        try:
            default = tkfont.nametofont("TkDefaultFont")
            text = tkfont.nametofont("TkTextFont")
        except tk.TclError:      # no display
            return
        unit = max(default.measure("0"), text.measure("0"), 1)
        widest = max(max(default.measure(label), text.measure(label))
                     for label in labels)
        combo.configure(
            width=max(8, (widest + COMBO_CHROME_PX) // unit + 1))

    def _check(self, parent, row, label, variable, column=0, columnspan=1,
               pady=4):
        widget = ttk.Checkbutton(parent, variable=variable)
        self._add_text_widget(label, widget)
        widget.grid(row=row, column=column, columnspan=columnspan,
                    sticky="w", pady=pady)
        return widget

    def _code_from_label(self, variable, codes, prefix, current):
        label = variable.get()
        for code in codes:
            if label == translate(self.language, prefix + code):
                return code
        return current

    def _overlay_mode_changed(self, _event=None):
        self._overlay_mode_value = self._code_from_label(
            self.overlay_mode,
            ("preempt", "blend", "idle_only", "off"),
            "policy_", self._overlay_mode_value)
        self._apply_overlay_control_states()

    def _apply_overlay_control_states(self):
        """Grey out the blend factor unless the policy actually blends.

        ``OverlayConfig._apply_policy`` only reads ``blend`` in blend mode:
        the other three replace Steam outright, so the number would be
        tuned in vain. The value stays visible so it is not lost when the
        policy is switched back.
        """
        enabled = self._overlay_mode_value == "blend"
        self.overlay_blend_entry.configure(
            state="normal" if enabled else "disabled")
        label = self._text_widgets.get("overlay_blend")
        if isinstance(label, ttk.Label):
            label.configure(style="TLabel" if enabled else "Muted.TLabel")

    def _audio_control_widgets(self):
        return {
            "audio_overlay": self.audio_enabled_check,
            "audio_mode": self.audio_mode_combo,
            "hide_steam_effect": self.hide_effect_check,
            "hide_download_progress": self.hide_download_check,
            "audio_direction": self.audio_direction_combo,
            "audio_release": self.audio_release_entry,
            "audio_palette": self.audio_palette_combo,
            "spectrum_agc": self.audio_agc_combo,
            "spectrum_attack": self.audio_attack_entry,
            "spectrum_release": self.audio_fall_entry,
            "audio_peak_hold": self.audio_peak_hold_entry,
            "audio_peak_fall": self.audio_peak_fall_entry,
            "beat_flash": self.beat_flash_check,
            "beat_sensitivity": self.beat_sensitivity_entry,
            "audio_threshold": self.audio_threshold_entry,
            "audio_level_floor": self.audio_level_floor_entry,
            "audio_level_ceiling": self.audio_level_ceiling_entry,
            "audio_noise_guard": self.audio_noise_guard_entry,
            "spectrum_gain": self.spectrum_gain_entry,
            "spectrum_gamma": self.spectrum_gamma_entry,
            "audio_bass_threshold": self.audio_bass_threshold_entry,
            "audio_bass_adapt": self.audio_bass_adapt_entry,
            "audio_bass_release": self.audio_bass_release_entry,
            "temp_hysteresis": self.temp_hysteresis_entry,
            "temp_release": self.temp_release_entry,
            "audio_color_low": (self.color_low_swatch, self.color_low_button),
            "audio_color_high": (self.color_high_swatch,
                                 self.color_high_button),
            "audio_solid_color": (self.color_solid_swatch,
                                  self.color_solid_button),
        }

    def _apply_audio_control_states(self):
        """Grey out the audio settings the current mode does not read.

        Tuning a control that has no effect is worse than not seeing it, so
        the irrelevant ones are disabled instead of silently ignored.
        """
        widgets = self._audio_control_widgets()
        states = audio_control_states(self._audio_mode_value,
                                      self.beat_enabled.get(),
                                      self._audio_palette_value,
                                      self.audio_enabled.get())
        self.advanced_mode_hint.set(translate(
            self.language, "advanced_mode_hint",
            mode=translate(self.language, "audio_" + self._audio_mode_value)))
        for key, widget in widgets.items():
            enabled = states.get(key, True)
            for item in widget if isinstance(widget, tuple) else (widget,):
                if isinstance(item, tk.Canvas):
                    self._draw_swatch(item, self.colour_vars[key], enabled)
                elif isinstance(item, ttk.Combobox):
                    item.configure(state="readonly" if enabled
                                   else "disabled")
                else:
                    item.configure(state="normal" if enabled else "disabled")
            label = self._text_widgets.get(key)
            if isinstance(label, ttk.Label):
                # ttk labels have no -foreground; use a muted style.
                label.configure(style="TLabel" if enabled
                                else "Muted.TLabel")

    def _audio_mode_changed(self, _event=None):
        self._audio_mode_value = self._code_from_label(
            self.audio_mode, AUDIO_MODE_CODES,
            "audio_", self._audio_mode_value)
        self._apply_audio_control_states()
        self._schedule_live_preview()

    def _audio_overlay_toggled(self):
        self._apply_audio_control_states()
        self._schedule_live_preview()

    def _beat_flash_toggled(self):
        # Sensitivity is meaningless with the flash off, so the greying
        # follows this switch as well as the VU mode.
        self._apply_audio_control_states()
        self._schedule_live_preview()

    def _audio_direction_changed(self, _event=None):
        self._audio_direction_value = self._code_from_label(
            self.audio_direction, ("ltr", "rtl", "center"),
            "dir_", self._audio_direction_value)
        self._schedule_live_preview()

    def _audio_palette_changed(self, _event=None):
        self._audio_palette_value = self._code_from_label(
            self.audio_palette, AUDIO_PALETTE_CODES,
            "palette_", self._audio_palette_value)
        # The palette decides whether the two ramp colours are read at all.
        self._apply_audio_control_states()
        self._schedule_live_preview()

    def _audio_agc_changed(self, _event=None):
        self._audio_agc_value = self._code_from_label(
            self.audio_agc, SPECTRUM_AGC_CODES,
            "agc_", self._audio_agc_value)
        self._schedule_live_preview()

    def _detect_wled(self):
        current = self.wled_host.get().strip()
        self.detect_button.configure(state="disabled")

        def worker():
            try:
                found = discover_wled(current=current)
                self.after(0, self._detection_done, found, None)
            except Exception as exc:
                self.after(0, self._detection_done, [], exc)

        threading.Thread(target=worker, daemon=True).start()

    def _detection_done(self, found, error):
        self.detect_button.configure(state="normal")
        if error is not None:
            messagebox.showwarning(
                translate(self.language, "detect_title"),
                translate(self.language, "detect_failed", detail=error),
                parent=self,
            )
            return
        if not found:
            messagebox.showinfo(
                translate(self.language, "detect_title"),
                translate(self.language, "detect_none"),
                parent=self,
            )
            return
        self.wled_host.set(found[0])
        key = "detect_many" if len(found) > 1 else "detect_found"
        messagebox.showinfo(
            translate(self.language, "detect_title"),
            translate(self.language, key, host=found[0]),
            parent=self,
        )

    def _audio_live_payload(self):
        """The audio settings the running bridge should adopt right now."""
        return {
            "audio_overlay": "true" if self.audio_enabled.get() else "false",
            "hide_steam_effect": "true" if self.hide_effect.get() else "false",
            "hide_download_progress": (
                "true" if self.hide_download.get() else "false"),
            "audio_mode": self._audio_mode_value,
            "audio_direction": self._audio_direction_value,
            "audio_release": "%g" % _as_float(self.audio_release.get(), 0.8),
            "audio_palette": self._audio_palette_value,
            "spectrum_agc": self._audio_agc_value,
            "spectrum_attack": "%g" % _as_float(self.audio_attack.get(), 0.7),
            "spectrum_release": "%g" % _as_float(self.audio_fall.get(), 0.25),
            "beat_flash": "true" if self.beat_enabled.get() else "false",
            "beat_sensitivity": "%g" % _as_float(
                self.beat_sensitivity.get(), 1.35),
            "audio_peak_hold": "%g" % _as_float(
                self.audio_peak_hold.get(), 0.35),
            "audio_peak_fall": "%g" % _as_float(
                self.audio_peak_fall.get(), 3.0),
            "audio_threshold": "%g" % _as_float(
                self.audio_threshold.get(), 0.02),
            "spectrum_gain": "%g" % _as_float(
                self.spectrum_gain.get(), 1.0),
            "spectrum_gamma": "%g" % _as_float(
                self.spectrum_gamma.get(), 0.8),
            "audio_level_floor": "%g" % _as_float(
                self.audio_level_floor.get(), -46.0),
            "audio_level_ceiling": "%g" % _as_float(
                self.audio_level_ceiling.get(), -6.0),
            "audio_noise_guard": "%g" % _as_float(
                self.audio_noise_guard.get(), 1.0),
            "audio_bass_threshold": "%g" % _as_float(
                self.audio_bass_threshold.get(), 0.25),
            "audio_bass_adapt": "%g" % _as_float(
                self.audio_bass_adapt.get(), 5.0),
            "audio_bass_release": "%g" % _as_float(
                self.audio_bass_release.get(), 0.12),
            "audio_color_low": self._colour_value(self.color_low, "0,255,0"),
            "audio_color_high": self._colour_value(self.color_high,
                                                   "255,0,0"),
            "audio_solid_color": self._colour_value(self.color_solid,
                                                    "0,174,239"),
        }

    @staticmethod
    def _colour_value(variable, default):
        """The colour a live push should carry; the default if unparseable."""
        colour = parse_rgb(variable.get())
        return "%d,%d,%d" % colour if colour else default

    def _schedule_live_preview(self, *_args):
        """Debounce edits so dragging a value does not flood the socket."""
        if not getattr(self, "_ready", False) or self._busy:
            return
        if self._live_job is not None:
            try:
                self.after_cancel(self._live_job)
            except Exception:
                pass
        self._live_job = self.after(250, self._send_live_preview)

    def _send_live_preview(self):
        self._live_job = None
        if not getattr(self, "_ready", False):
            return
        settings = self._audio_live_payload()
        try:
            reply = self._send_socket(
                audio_preview_command(settings), expect_reply=True)
        except (OSError, ValueError, AttributeError) as exc:
            self._set_live_status("live_preview_offline", detail=exc)
            return
        if reply is not None and not reply.get("ok", True):
            # The bridge checks every value again; saying "sent" for a
            # value it refused would leave the form and the strip disagreeing.
            self._set_live_status("live_preview_rejected",
                                  detail=reply.get("error", ""))
            return
        self._set_live_status("live_preview_sent")

    def _set_live_status(self, key, **values):
        """Show a live-preview message, remembering how to re-translate it.

        The label is a plain StringVar, so storing the formatted text would
        freeze the message in the language it was produced in: switching to
        English afterwards would leave the last Chinese note on screen.
        """
        self._live_key = key
        self._live_values = values
        self._render_live_status()

    def _render_live_status(self):
        key = getattr(self, "_live_key", None)
        if key is None:
            self.live_status.set("")
            return
        self.live_status.set(
            translate(self.language, key, **self._live_values))

    def _send_socket(self, text, expect_reply=False):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            client.settimeout(0.2)
            try:
                # The bridge answers to the address the datagram came from,
                # so an unbound socket can never read the answer.
                client.bind("\0steamos-wled-manager-%d" % os.getpid())
            except (OSError, ValueError):
                pass
            client.sendto(text.encode("utf-8"), EVENT_SOCKET)
            if not expect_reply:
                return None
            try:
                payload = client.recvfrom(4096)[0].decode("utf-8", "replace")
            except (OSError, socket.timeout):
                return None
            try:
                return json.loads(payload)
            except ValueError:
                return None
        finally:
            client.close()

    def _send_event(self, event):
        try:
            self._send_socket(event)
        except OSError as exc:
            messagebox.showwarning(
                translate(self.language, "operation_failed_title"),
                translate(self.language, "test_failed", detail=exc),
                parent=self,
            )

    def _apply_language(self):
        self.title(translate(self.language, "title"))
        for key, widget in self._text_widgets.items():
            widget.configure(text=translate(self.language, key))
        for button in self._colour_buttons:
            button.configure(text=translate(self.language, "pick_color"))
        for tab, key in self._tabs:
            self.notebook.tab(tab, text=translate(self.language, key))
        for tab, key in self._level_tabs:
            self.level_notebook.tab(tab, text=translate(self.language, key))
        self.language_var.set(LANGUAGE_NAMES[self.language])
        self.output_mode_combo.configure(
            values=tuple(
                translate(self.language, f"mode_{code}")
                for code in OUTPUT_MODE_CODES
            )
        )
        self.output_mode.set(self._output_mode_label(self._output_mode_value))
        self.overlay_mode_combo.configure(
            values=tuple(
                translate(self.language, f"policy_{code}")
                for code in OVERLAY_MODE_CODES
            )
        )
        self.overlay_mode.set(
            translate(self.language, f"policy_{self._overlay_mode_value}"))
        self.audio_mode_combo.configure(
            values=tuple(
                translate(self.language, f"audio_{code}")
                for code in AUDIO_MODE_CODES
            )
        )
        self.audio_mode.set(
            translate(self.language, f"audio_{self._audio_mode_value}"))
        self.audio_direction_combo.configure(
            values=tuple(
                translate(self.language, f"dir_{code}")
                for code in AUDIO_DIRECTION_CODES
            )
        )
        self.audio_direction.set(
            translate(self.language, f"dir_{self._audio_direction_value}"))
        self.audio_palette_combo.configure(
            values=tuple(
                translate(self.language, f"palette_{code}")
                for code in AUDIO_PALETTE_CODES
            )
        )
        self.audio_palette.set(
            translate(self.language, f"palette_{self._audio_palette_value}"))
        self.audio_agc_combo.configure(
            values=tuple(
                translate(self.language, f"agc_{code}")
                for code in SPECTRUM_AGC_CODES
            )
        )
        self.audio_agc.set(
            translate(self.language, f"agc_{self._audio_agc_value}"))
        # The labels just changed language, so their width did too.
        for combo in (self.output_mode_combo, self.overlay_mode_combo,
                      self.audio_mode_combo, self.audio_direction_combo,
                      self.audio_palette_combo, self.audio_agc_combo):
            self._fit_combo(combo)
        # Not every state has a label of its own: the greying uses widget
        # state and styles, which survive a language switch, so refresh it
        # here to stay correct even before the config has been read.
        self._apply_overlay_control_states()
        # Both of these are formatted strings on a StringVar, not widgets
        # with text of their own, so the loop above cannot reach them.
        self._apply_audio_control_states()
        self._render_live_status()
        self._render_status()

    def _output_mode_label(self, code):
        if code not in OUTPUT_MODE_CODES:
            return code
        return translate(self.language, f"mode_{code}")

    def _output_mode_changed(self, _event=None):
        for code in OUTPUT_MODE_CODES:
            if self.output_mode.get() == self._output_mode_label(code):
                self._output_mode_value = code
                return

    def _language_changed(self, _event=None):
        selected = self.language_var.get()
        language = next(
            code for code, name in LANGUAGE_NAMES.items() if name == selected
        )
        if language == self.language:
            return
        self.language = language
        self._apply_language()
        try:
            save_language_preference(language)
        except (OSError, ValueError) as exc:
            messagebox.showwarning(
                translate(language, "language_save_title"),
                translate(
                    language,
                    "language_save_warning",
                    detail=exc,
                ),
                parent=self,
            )

    def _render_status(self):
        values = dict(self._status_values)
        if self._status_state is not None:
            # Translated here, not when the answer arrived: the language
            # can change long afterwards, and a cached word would stay in
            # the language systemctl was polled in.
            raw = self._status_state.strip()
            values["state"] = (
                service_state_label(raw, self.language) if raw
                else translate(self.language, "status_unknown"))
        self.status.set(
            translate(self.language, self._status_key, **values)
        )

    def _load_current(self):
        try:
            settings = load_settings(language=self.language)
        except RuntimeError as exc:
            self._config_load_failed = True
            messagebox.showerror(
                translate(self.language, "load_error_title"),
                str(exc),
                parent=self,
            )
            settings = dict(DEFAULTS)
            settings.update(
                {
                    "usb_device": DEFAULTS["usb_serial_device"],
                    "usb_baud": DEFAULTS["usb_serial_baud"],
                    "usb_protocol": DEFAULTS["usb_serial_protocol"],
                }
            )
        self._output_mode_value = settings["output_mode"]
        self.output_mode.set(
            self._output_mode_label(self._output_mode_value)
        )
        self.wled_host.set(settings["wled_host"])
        self.wled_port.set(settings["wled_port"])
        self.num_leds.set(settings["num_leds"])
        self.usb_device.set(settings["usb_device"])
        self.usb_baud.set(settings["usb_baud"])
        self.usb_protocol.set(settings["usb_protocol"])

        overlay_mode = settings.get("overlay_mode", "preempt").lower()
        self._overlay_mode_value = (
            overlay_mode if overlay_mode in OVERLAY_MODE_CODES else "preempt"
        )
        self.overlay_blend.set(settings.get("overlay_blend", "0"))
        self.notify_enabled.set(_as_bool(settings.get("notify_overlay"), True))
        self.notify_duration.set(settings.get("notify_duration", "3.5"))
        self.achievement_enabled.set(
            _as_bool(settings.get("achievement_overlay"), True))
        self.achievement_duration.set(
            settings.get("achievement_duration", "5.0"))
        self.boot_enabled.set(_as_bool(settings.get("boot_animation"), True))
        self.shutdown_enabled.set(
            _as_bool(settings.get("shutdown_animation"), True))
        self.suspend_enabled.set(
            _as_bool(settings.get("suspend_animation"), True))
        self.resume_enabled.set(
            _as_bool(settings.get("resume_animation"), True))
        self.temp_enabled.set(_as_bool(settings.get("temp_overlay"), False))
        self.temp_warm.set(settings.get("temp_threshold_warm", "65"))
        self.temp_hot.set(settings.get("temp_threshold_hot", "80"))
        self.temp_indicator.set(settings.get("temp_indicator_leds", "0"))
        self.audio_enabled.set(_as_bool(settings.get("audio_overlay"), False))
        self.hide_effect.set(
            _as_bool(settings.get("hide_steam_effect"), False))
        self.hide_download.set(
            _as_bool(settings.get("hide_download_progress"), False))
        audio_mode = settings.get("audio_mode", "gradient").lower()
        self._audio_mode_value = (
            audio_mode if audio_mode in AUDIO_MODE_CODES else "gradient"
        )
        direction = settings.get("audio_direction", "ltr").lower()
        self._audio_direction_value = (
            direction if direction in AUDIO_DIRECTION_CODES else "ltr"
        )
        self.audio_release.set(settings.get("audio_release", "0.8"))
        palette = settings.get("audio_palette", "spectrum").lower()
        self._audio_palette_value = (
            palette if palette in AUDIO_PALETTE_CODES else "spectrum"
        )
        agc = settings.get("spectrum_agc", "normal").lower()
        self._audio_agc_value = (
            agc if agc in SPECTRUM_AGC_CODES else "normal"
        )
        self.audio_attack.set(settings.get("spectrum_attack", "0.7"))
        self.audio_fall.set(settings.get("spectrum_release", "0.25"))
        self.audio_peak_hold.set(settings.get("audio_peak_hold", "0.35"))
        self.audio_peak_fall.set(settings.get("audio_peak_fall", "3.0"))
        self.beat_enabled.set(_as_bool(settings.get("beat_flash"), True))
        self.beat_sensitivity.set(settings.get("beat_sensitivity", "1.35"))
        self.audio_threshold.set(settings.get("audio_threshold", "0.02"))
        self.audio_level_floor.set(settings.get("audio_level_floor", "-46"))
        self.audio_level_ceiling.set(
            settings.get("audio_level_ceiling", "-6"))
        self.audio_noise_guard.set(settings.get("audio_noise_guard", "1.0"))
        self.spectrum_gain.set(settings.get("spectrum_gain", "1.0"))
        self.spectrum_gamma.set(settings.get("spectrum_gamma", "0.8"))
        self.audio_bass_threshold.set(
            settings.get("audio_bass_threshold", "0.25"))
        self.audio_bass_adapt.set(settings.get("audio_bass_adapt", "5.0"))
        self.audio_bass_release.set(
            settings.get("audio_bass_release", "0.12"))
        self.temp_hysteresis.set(settings.get("temp_hysteresis", "3"))
        self.temp_release.set(settings.get("temp_release", "2.0"))
        self.color_low.set(settings.get("audio_color_low", "0,255,0"))
        self.color_high.set(settings.get("audio_color_high", "255,0,0"))
        self.color_solid.set(
            settings.get("audio_solid_color", "0,174,239"))
        self._apply_language()
        if self._config_load_failed:
            self.save_button.configure(state="disabled")
        if self.has_autostart:
            self.autostart.set(_autostart_enabled())
        self._apply_audio_control_states()
        self._apply_overlay_control_states()
        self._ready = True

    def _refresh_status(self):
        try:
            result = subprocess.run(
                ["systemctl", "is-active", SERVICE_NAME],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._status_state = None
            self._status_key = "status_query_failed"
            self._status_values = {"detail": exc}
            self._render_status()
            return
        self._status_state = result.stdout.strip()
        self._status_key = "status"
        self._status_values = {}
        self._render_status()

    def _settings(self):
        return {
            "output_mode": self._output_mode_value,
            "wled_host": self.wled_host.get(),
            "wled_port": self.wled_port.get(),
            "num_leds": self.num_leds.get(),
            "usb_device": self.usb_device.get(),
            "usb_baud": self.usb_baud.get(),
            "usb_protocol": self.usb_protocol.get(),
            "overlay_mode": self._overlay_mode_value,
            "overlay_blend": self.overlay_blend.get(),
            "notify_overlay": self.notify_enabled.get(),
            "notify_duration": self.notify_duration.get(),
            "achievement_overlay": self.achievement_enabled.get(),
            "achievement_duration": self.achievement_duration.get(),
            "boot_animation": self.boot_enabled.get(),
            "shutdown_animation": self.shutdown_enabled.get(),
            "suspend_animation": self.suspend_enabled.get(),
            "resume_animation": self.resume_enabled.get(),
            "temp_overlay": self.temp_enabled.get(),
            "temp_threshold_warm": self.temp_warm.get(),
            "temp_threshold_hot": self.temp_hot.get(),
            "temp_indicator_leds": self.temp_indicator.get(),
            "audio_overlay": self.audio_enabled.get(),
            "hide_steam_effect": self.hide_effect.get(),
            "hide_download_progress": self.hide_download.get(),
            "audio_mode": self._audio_mode_value,
            "audio_direction": self._audio_direction_value,
            "audio_release": self.audio_release.get(),
            "audio_palette": self._audio_palette_value,
            "spectrum_agc": self._audio_agc_value,
            "spectrum_attack": self.audio_attack.get(),
            "spectrum_release": self.audio_fall.get(),
            "audio_peak_hold": self.audio_peak_hold.get(),
            "audio_peak_fall": self.audio_peak_fall.get(),
            "beat_flash": self.beat_enabled.get(),
            "beat_sensitivity": self.beat_sensitivity.get(),
            "audio_threshold": self.audio_threshold.get(),
            "audio_level_floor": self.audio_level_floor.get(),
            "audio_level_ceiling": self.audio_level_ceiling.get(),
            "audio_noise_guard": self.audio_noise_guard.get(),
            "spectrum_gain": self.spectrum_gain.get(),
            "spectrum_gamma": self.spectrum_gamma.get(),
            "audio_bass_threshold": self.audio_bass_threshold.get(),
            "audio_bass_adapt": self.audio_bass_adapt.get(),
            "audio_bass_release": self.audio_bass_release.get(),
            "temp_hysteresis": self.temp_hysteresis.get(),
            "temp_release": self.temp_release.get(),
            "audio_color_low": self._colour_value(self.color_low, "0,255,0"),
            "audio_color_high": self._colour_value(self.color_high,
                                                   "255,0,0"),
            "audio_solid_color": self._colour_value(self.color_solid,
                                                    "0,174,239"),
        }

    def _admin_command(self, args):
        if not shutil.which("pkexec"):
            raise RuntimeError(translate(self.language, "missing_pkexec"))
        if not Path(ADMIN_HELPER).is_file():
            raise RuntimeError(
                translate(self.language, "missing_helper")
            )
        return subprocess.run(
            ["pkexec", ADMIN_HELPER, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def _set_busy(self, busy):
        self._busy = busy
        self.save_button.configure(
            state="disabled" if busy or self._config_load_failed else "normal"
        )
        self.uninstall_button.configure(state="disabled" if busy else "normal")
        self.language_combo.configure(
            state="disabled" if busy else "readonly"
        )

    def _preview_toggled(self):
        if self.preview_enabled.get():
            self._preview_start()
        else:
            self._preview_stop()

    def _preview_start(self):
        """Bind a datagram address so the bridge can answer ``preview``."""
        if self._preview_socket is not None:
            return
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            # Abstract name: no file to clean up, and unique per manager.
            sock.bind("\0steamos-wled-preview-%d" % os.getpid())
            sock.settimeout(0.05)
        except (OSError, AttributeError):
            self.preview_strip.show_frame([])
            return
        self._preview_socket = sock
        self._preview_poll()

    def _preview_stop(self):
        if self._preview_job is not None:
            try:
                self.after_cancel(self._preview_job)
            except Exception:
                pass
            self._preview_job = None
        if self._preview_socket is not None:
            try:
                self._preview_socket.close()
            except OSError:
                pass
            self._preview_socket = None

    def _preview_poll(self):
        self._preview_job = None
        sock = self._preview_socket
        if sock is None:
            return
        try:
            sock.sendto(b"preview", EVENT_SOCKET)
            payload, _address = sock.recvfrom(65536)
            reply = json.loads(payload.decode("utf-8"))
        except (OSError, ValueError):
            # Bridge stopped (or never started): keep the widget quiet
            # instead of raising inside the Tk loop.
            self.preview_strip.show_frame([])
            self.preview_db.set("")
        else:
            self.preview_strip.show_frame(preview_colors(reply))
            self.preview_db.set(preview_db_text(reply))
        self._preview_job = self.after(PREVIEW_POLL_MS, self._preview_poll)

    def _close(self):
        self._preview_stop()
        if not self._busy:
            self.destroy()

    def _run_async(self, args, success_message, on_success=None):
        self._set_busy(True)

        def worker():
            try:
                result = self._admin_command(args)
                if result.returncode:
                    detail = (result.stderr or result.stdout or "").strip()
                    if not detail:
                        detail = translate(
                            self.language,
                            "operation_failed_fallback",
                            returncode=result.returncode,
                        )
                    self.after(0, self._operation_failed, detail)
                else:
                    self.after(0, self._operation_succeeded, success_message, on_success)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                self.after(0, self._operation_failed, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _operation_failed(self, detail):
        self._set_busy(False)
        messagebox.showerror(
            translate(self.language, "operation_failed_title"),
            detail,
            parent=self,
        )
        self._refresh_status()

    def _operation_succeeded(self, message, callback):
        self._set_busy(False)
        if message:
            messagebox.showinfo(
                translate(self.language, "success_title"),
                message,
                parent=self,
            )
        if callback is not None:
            callback()
        else:
            self._refresh_status()

    def _apply(self):
        raw = self._settings()
        try:
            validated = validate_settings(raw, language=self.language)
        except (KeyError, ValueError) as exc:
            messagebox.showerror(
                translate(self.language, "validation_error_title"),
                str(exc),
                parent=self,
            )
            return

        args = [
            "apply",
            "--language",
            self.language,
            "--output-mode",
            validated["output_mode"],
            "--wled-host",
            validated["wled_host"],
            "--wled-port",
            str(validated["wled_port"]),
            "--num-leds",
            str(validated["num_leds"]),
            "--usb-device",
            validated["usb_device"],
            "--usb-baud",
            str(validated["usb_baud"]),
            "--usb-protocol",
            validated["usb_protocol"],
            "--overlay-mode",
            validated["overlay_mode"],
            "--overlay-blend",
            "%g" % validated["overlay_blend"],
            "--notify-overlay",
            "on" if validated["notify_overlay"] else "off",
            "--notify-duration",
            "%g" % validated["notify_duration"],
            "--achievement-overlay",
            "on" if validated["achievement_overlay"] else "off",
            "--achievement-duration",
            "%g" % validated["achievement_duration"],
            "--boot-animation",
            "on" if validated["boot_animation"] else "off",
            "--shutdown-animation",
            "on" if validated["shutdown_animation"] else "off",
            "--suspend-animation",
            "on" if validated["suspend_animation"] else "off",
            "--resume-animation",
            "on" if validated["resume_animation"] else "off",
            "--temp-overlay",
            "on" if validated["temp_overlay"] else "off",
            "--temp-threshold-warm",
            "%g" % validated["temp_threshold_warm"],
            "--temp-threshold-hot",
            "%g" % validated["temp_threshold_hot"],
            "--temp-indicator-leds",
            str(validated["temp_indicator_leds"]),
            "--audio-overlay",
            "on" if validated["audio_overlay"] else "off",
            "--hide-steam-effect",
            "on" if validated["hide_steam_effect"] else "off",
            "--hide-download-progress",
            "on" if validated["hide_download_progress"] else "off",
            "--audio-mode",
            validated["audio_mode"],
            "--audio-direction",
            validated["audio_direction"],
            "--audio-release",
            "%g" % validated["audio_release"],
            "--audio-palette",
            validated["audio_palette"],
            "--spectrum-agc",
            validated["spectrum_agc"],
            "--spectrum-attack",
            "%g" % validated["spectrum_attack"],
            "--spectrum-release",
            "%g" % validated["spectrum_release"],
            "--beat-flash",
            "on" if validated["beat_flash"] else "off",
            "--beat-sensitivity",
            "%g" % validated["beat_sensitivity"],
            "--audio-peak-hold",
            "%g" % validated["audio_peak_hold"],
            "--audio-peak-fall",
            "%g" % validated["audio_peak_fall"],
            "--audio-threshold",
            "%g" % validated["audio_threshold"],
            "--audio-level-floor",
            "%g" % validated["audio_level_floor"],
            "--audio-level-ceiling",
            "%g" % validated["audio_level_ceiling"],
            "--audio-noise-guard",
            "%g" % validated["audio_noise_guard"],
            "--spectrum-gain",
            "%g" % validated["spectrum_gain"],
            "--spectrum-gamma",
            "%g" % validated["spectrum_gamma"],
            "--audio-bass-threshold",
            "%g" % validated["audio_bass_threshold"],
            "--audio-bass-adapt",
            "%g" % validated["audio_bass_adapt"],
            "--audio-bass-release",
            "%g" % validated["audio_bass_release"],
            "--temp-hysteresis",
            "%g" % validated["temp_hysteresis"],
            "--temp-release",
            "%g" % validated["temp_release"],
            "--audio-color-low",
            validated["audio_color_low"],
            "--audio-color-high",
            validated["audio_color_high"],
            "--audio-solid-color",
            validated["audio_solid_color"],
        ]
        if self.has_autostart:
            args.extend(
                ["--steam-autostart", "on" if self.autostart.get() else "off"]
            )
        self._run_async(args, translate(self.language, "apply_success"))

    def _uninstall(self):
        confirmed = messagebox.askyesno(
            translate(self.language, "uninstall_confirm_title"),
            translate(self.language, "uninstall_confirm"),
            icon="warning",
            parent=self,
        )
        if not confirmed:
            return
        self._run_async(
            ["uninstall", "--language", self.language],
            translate(self.language, "uninstall_success"),
            on_success=self.destroy,
        )


if __name__ == "__main__":
    Manager().mainloop()
