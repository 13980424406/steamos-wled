# steamos-wled

English | [简体中文](README.zh-CN.md)

An adaptation of Valve's Steam Machine LED strip kernel driver
(`drivers/leds/rgb/leds-valve.c` in `evlaV/linux-integration`) for
driving a DIY replica strip of 1-256 LEDs via WLED, USB, or both. This is a
derivative work, not an independent reimplementation; see "License and
attribution" below.

## Quick start

From the cloned repository, run the installer without options to configure
the installation interactively:

```sh
sudo ./install.sh
```

In an interactive terminal, it asks for settings in this order:

1. Output mode (`wled`, `usb`, or `both`).
2. WLED address: existing configuration, then mDNS, then a scan of the
   local network, each answer validated against `/json/info`; manual
   entry stays available.
3. WLED port, when the selected mode uses WLED.
4. USB device, baud rate, and protocol, when the selected mode uses USB.
5. Physical LED count.
6. Steam desktop autostart on non-SteamOS systems.

Press Enter at a prompt to accept its displayed default. **On a
reinstall every default comes from the existing
`/etc/steamos-wled.conf`**, so pressing Enter through the prompts
reproduces the current working setup instead of resetting it to the
built-in defaults. Before anything is written, the installer prints the
resulting configuration (including inherited values, the WLED
reachability check, and the autostart choice) and asks for confirmation.

> **Permissions:** the installed udev rule currently allows all local
> users to write LED controls. See [Permissions](#permissions-root-only-by-default)
> before installing on a shared system.

## On this page

- [Quick start](#quick-start)
- [Repository layout](#repository-layout)
- [Architecture and behavior](#architecture)
- [Event overlays](#event-overlays)
- [Installation and configuration](#one-click-installation)
- [Verification](#verification)
- [Build the kernel module](#manual-kernel-module-build)
- [Run, test, and debug the bridge](#running-the-bridge-and-tests)
- [Technical notes](#technical-notes)
- [License](#license-and-attribution)

## Repository layout

```
steamos-wled/
├── install.sh / uninstall.sh   # install and remove the project
├── kernel/                     # virtual LED module and udev rules
├── bridge/                     # frame bridge, overlays, event sources
├── manager/                    # desktop settings and uninstall GUI
├── lib/                        # shared installer helpers and discovery
├── tests/                      # shell and Python tests
├── spoof/                      # SteamOS identity shim
└── tools/                      # frame-stream and event diagnostics
```

## License and attribution

`kernel/steamos_wled.c` is GPL-2.0+, same as the file it's adapted
from. The `led-class-multicolor` registration loop and the custom
sysfs attribute group shape (`effect`, `delay`, `breath_*`,
`patrol_num`, `color_shift`, `brightness_scale`, `enabled`) are
adapted directly from:

> `drivers/leds/rgb/leds-valve.c`, "Valve LEDs driver"
> Copyright (C) 2025 Valve Corporation
> Author: Robert Beckett \<bob.beckett@collabora.com\>
> https://github.com/evlaV/linux-integration (GPL-2.0+)

The repository's license and third-party notices are collected in
[LICENSE](LICENSE).

What's actually original is the userspace-backed part: the in-memory frame
buffer, the misc character device, the wire format, and `steamos_wled_bridge.py`,
none of which has a real-hardware equivalent to derive from, since the real
driver talks to an EC over I/O ports instead.

## Architecture

```
sysfs LED controls
      │ writes
      ▼
kernel module ──frame──> /dev/steamos_wled
                               │ read()
                               ▼
                         bridge process
                           ├── effect renderer (Steam effects)
                           ├── overlay arbitration (events, levels)
                           ├── UDP DNRGB ──> WLED
                           └── USB serial ─> controller
```

Note the two different names in play: the LED classdevs are named
`valve-leds[N]`, matching the real `leds-valve.c` exactly, since
there's no collision risk (the real driver only binds via a DMI
match that non-Valve hardware will never satisfy) and matching gives
any SteamOS component that looks for that name by hardcoded path a
shot at finding this instead. The misc bridge device stays named
`steamos_wled`, since it has no real-hardware counterpart to match -
that part really is our own invention.

**Running on genuine SteamOS (or convincing the client you are) is a
hard requirement for Steam's own UI to touch this at all.** Confirmed:
the Steam client gates a large surface of OS-specific functionality,
this included, behind `Plat_IsSteamOS()` - which just checks
`/etc/os-release`'s `ID=` field, not any DMI/hardware identity. On
non-SteamOS hardware (Bazzite, tested), Steam's Customization UI
never writes to `valve-leds[N]` at all, no matter how correct the
naming/permissions are. Presenting SteamOS identity to Steam through
the project compatibility launcher enables effect selection and per-LED
color control. The classdev naming match is free and safe to keep, but on
its own it is NOT sufficient for Settings-UI-level compatibility - the
`Plat_IsSteamOS()` gate has to pass first.

The kernel module's only job is to *present the interface* (the
classdevs + custom sysfs attributes, byte-for-byte matching
leds-valve.c's shape) and hand state changes to userspace. It does
zero networking and zero animation - that's `steamos_wled_bridge.py`'s
job. This keeps the kernel side small, auditable, and safe to leave
loaded.

### Why not just leds-valve.c's approach, minus the hardware?

leds-valve.c talks to real registers over I/O ports. There's nothing
to substitute that with here - no hardware, so no regmap. Instead,
every classdev write (`brightness_set_blocking`) and every custom
sysfs write just updates an in-memory struct and bumps a generation
counter, waking anyone blocked on `read()`. That's architecturally the
same pattern the kernel's own `uleds` driver uses (`/dev/uleds`) -
except `uleds` only supports the simple monochrome LED class, not
`led-class-multicolor`, which is why a custom module was necessary at
all.

### Wire format

See `kernel/steamos_wled.h` for the exact struct - short version:
every `read()` on `/dev/steamos_wled` returns one full frame: an
8-byte header (enabled, effect_index, delay, breath_offset,
breath_level, patrol_num, color_shift, brightness_scale) + a 2-byte
LE `num_leds`, followed by `num_leds * 3` bytes of R,G,B - the current
per-LED colors. `manual` and `normal` pass these colors through directly;
`breath` and `patrol` use them as per-LED base colors, while `rainbow`
generates its own colors (see below).

`num_leds` is also independently readable from
`/sys/module/steamos_wled/parameters/num_leds`, which is how
`steamos_wled_bridge.py` sizes its read buffer *before* it ever opens
the character device.

### Effects: what's real vs. what's guessed

`effect_index` and its parameters (`delay`, `patrol_num`,
`breath_offset`, `breath_level`, `color_shift`) are named and shaped
identically to the real driver. But the actual curve math for
"patrol"/"breath"/"rainbow"/"demo" likely lives inside Valve's EC firmware as
compiled machine code. So:

- **`manual`** is a genuine, exact passthrough - whatever you write to
  an individual LED's `brightness`/`multi_intensity` sysfs files comes
  out the other end unmodified.
- **`patrol` / `breath` / `rainbow`** are *our* reimplementations in
  `steamos_wled_bridge.py`, tuned by eye against Valve's promo photo
  and the general vibe of what the parameter names imply. Good enough
  to look right, not something to assume is byte-identical to the
  original. They now also use each LED's own color as written by
  Steam's "Control LED strip colors individually" (confirmed via dmesg
  that Steam writes real per-LED colors through `brightness_set` even
  for named effects, not just `manual`), falling back to a hardcoded
  guess color only when nothing's been set yet.
- **`factory` / `demo`** have no implementation yet (the bridge logs a
  warning and goes dark) - we have no reference for what these even
  look like beyond the name existing in the sysfs enum.

**`delay`'s direction and range**, both confirmed empirically (Steam's
speed slider + `dmesg`, and cross-checked against the real
`leds-valve.c` source - see `SW_DELAY_RANGE_MIN`/`MAX` in
`steamos_wled.c`):

- Native range is **0 to 20**, not the 1-100 originally guessed from a
  `steamui.so` strings-table hit - that figure is almost certainly a
  UI-facing "Speed" percentage that the client scales down to this
  native range before writing to sysfs.
- The kernel rejects `delay` values outside 0-20 and rejects values above
  255 for the byte-sized effect parameters instead of silently truncating
  them in the userspace frame header.
- Patrol and rainbow both get **slower as `delay` increases**. Breathe
  was confirmed to do the **opposite** on real hardware (higher delay
  = faster) - plausibly because each named effect was its own firmware
  routine, free to interpret the shared register however was
  convenient. `steamos_wled_bridge.py` deliberately standardizes all
  three on the patrol/rainbow direction anyway: predictable, consistent
  behavior across effects matters more for this reimplementation than
  faithfully reproducing what looks like a firmware inconsistency.
- The bridge maps `delay` to speed/period with a straight linear
  interpolation across the 0-20 range (`linear_from_delay()`), not a
  `speed = k / delay` curve - the latter is steep near `delay=0` and
  flat near `delay=20`, which felt like "nothing happens until near the
  end of the slider, then it changes fast."

### Effects in the Steam UI: why only four (plus off)?

The `effect` attribute accepts all eight names above, but Steam's
Settings > Customization panel only ever offers four, plus off:

| Steam UI label | written to `effect` |
| --- | --- |
| Solid color | `normal` |
| Breathing | `breath` |
| Rainbow | `rainbow` |
| Patrol | `patrol` |
| Off / Cancel | `off` |

That shortlist is hardcoded in the client (`steamui.so`'s
`CLEDController` / `CLEDDeviceSysfs` pair and the `LEDManager` RPC on top
of it), not derived from whatever `effect_index` reports - so no change
to this module can add a fifth button. `factory` and `demo` are OEM /
internal states and `manual` is the mode the client uses to write
individual colors itself (see the download bar below); none of the three
is ever offered as a user-facing choice. Any extra effect has to be
rendered by the bridge from outside the Steam UI.

### Download progress: it is not an effect

Steam's progress bar never arrives as an `effect` value, and there is no
progress number anywhere in this interface. What the client does is
switch its own LED manager mode - `SetManagerMode` takes `2` (idle),
`3` (download) or `4` (customize) - and, while the download mode is
active, write each LED of the strip individually (`multi_intensity` plus
`brightness`) several hundred times per second in `manual` mode,
advancing a partly lit bar along the strip. Two independent projects
built on real Steam Machines (`couchside`, `SteamOS-Utility-Center`)
describe the same behaviour, and both ended up yielding the device to
Steam rather than repainting it.

For this project that means:

- Neither the kernel module nor the bridge needs download-specific
  code: those per-LED writes land in `sw_set_brightness()`, turn into
  ordinary `manual` frames, and are forwarded to WLED/USB like any other
  color. The bridge coalesces rapid per-LED writes over a short bounded
  window and outputs the latest state in each burst, reducing visible partial
  frames while keeping the input frame-rate summary accurate.
- What gates it is the client. If Steam never selects its download mode,
  nothing is written and the bridge has nothing to forward. Only the OS
  identity check described below is known to unlock the Customization
  panel itself; its download mode has been observed on genuine Steam
  Machines, has not been verified on other hardware, and cannot be
  triggered from the bridge.

So when the strip shows no progress while downloading, the question is
"is Steam writing frames at all" - answered by the frame summary line or
by `tools/led_watch.py`, both covered under Debugging below.

### Light bar vs. indicator LED: why 17, not 18

The Steam Machine has a 17-pixel **light bar** and a separate, color
**indicator LED** at the power-button position. Valve's
[Steam Machine LED reference](https://help.steampowered.com/en/faqs/view/6945-03B8-1EC9-0237)
documents them separately: for example, the light bar is off while the
indicator pulses white after AC power is connected, and the indicator
can be white or blue during normal states and red during errors. Its
behavior is controlled independently of the customizable light bar.

The upstream `leds-valve.c` driver confirms the distinction:
`VALVE_NUM_LEDS` is 17, and it registers only `valve-leds[0..16]`.
The driver also defines a separate `VALVE_PORT_BRIGHTNESS_PWRBTN`
register and `VALVE_BRIGHTNESS_CTRL_PWRBTN_BIT`, but does not write
either one. Those definitions are not an implemented control interface
for this project.

In other words, 18 describes the two kinds of lights together, not 18
addressable light-bar pixels. This project exposes and drives the 17
logical light-bar LEDs only. The indicator LED's control protocol is
not known from the available public driver interface, so this project
does not attempt to control it. The repository history reflects the
distinction: the first revision used 18, and a later revision changed
the default to 17 after comparison with the upstream driver.

## Event overlays

The strip can step in for system events and then hand control straight
back to Steam. Two kinds of layer exist and are handled differently on
purpose:

| Kind | Layers | Lifetime | Takes over Steam |
| --- | --- | --- | --- |
| Event | boot, shutdown, suspend, resume, achievement, notification | 1–5 seconds | Yes, then restores the newest Steam frame |
| State | temperature, audio | seconds to hours | Yes by default (`preempt`) |

Temperature and audio are levels, not events: a warm CPU stays warm for
a whole session, and any sound keeps the audio layer alive. Both therefore
use hysteresis (3 °C by default) plus a release hold (2 s for
temperature, 0.8 s after silence for audio), so a value sitting on its
threshold cannot make the strip flicker.

Priority, highest first:

1. shutdown / suspend / resume
2. achievement
3. notification
4. boot animation and user-triggered layers
5. temperature, then audio
6. Steam

Only one state layer draws at a time: temperature outranks audio, so a
warm CPU replaces the audio bars and they return on their own once the
temperature releases.

An event always wins; when it ends, a state layer that is still active
reappears on its own. The newest Steam frame is kept in memory the whole
time, so releasing an overlay never replays a stale picture.

Event layers are not suppressed by Steam's `off` state: a notification or
an achievement still flashes when the client has switched the strip off,
because those layers come from the system rather than from Steam.

A suspend or shutdown fade ends with the strip **held dark**: it stays off
until a resume/boot event, or until Steam publishes frames again after a
1.5 s grace, so a missed D-Bus signal cannot leave the strip black until
the service restarts. The wake-up sweep uses its own `resume_color`, which
is independent of the boot color.

`overlay_mode` selects how state layers share the strip:

| `overlay_mode` | Behaviour |
| --- | --- |
| `preempt` (default) | Temperature/audio own the whole strip while active |
| `blend` | Mix with Steam using `overlay_blend` (0–1) |
| `idle_only` | Only draw when Steam has published nothing for `overlay_idle_after` seconds |
| `off` | Disable every overlay |

With the default `preempt`, Steam's breath/rainbow effects are hidden
while the CPU is above `temp_threshold_warm` or while audio is playing.
That is the intended trade-off; lower the thresholds, limit
`temp_indicator_leds` to a few pixels, or switch to `blend`/`idle_only`
if you would rather keep Steam's effects visible. The desktop manager
exposes the same four modes.

`overlay_blend` is a per-LED, per-channel linear cross-fade:
`out = steam + (overlay − steam) × factor`, so `0.5` dims both pictures
instead of picking one. Only `blend` reads it, which is why the manager
greys the entry out under the other three policies.

### Keeping Steam's own picture hidden

Steam's chosen effect and the download progress bar keep arriving under
the audio layer and become visible again the moment it releases (after
`audio_release`, or on a quiet machine). Two switches on the audio tab's
master row decide whether that may happen:

| Setting | Manager label | Silences |
| --- | --- | --- |
| `hide_steam_effect` | Hide Steam effects | The effect chosen in Steam's own settings (breath, rainbow, …) |
| `hide_download_progress` | Hide download progress | The progress bar Steam paints during a download |

Both default to `false`; with both on, the strip is dark whenever there
is no audio. The two pictures are told apart by their traffic rather than
by a setting: Steam announces a colour once and hands animated effects to
a renderer, while the download bar is *repainted* continuously, so at
least 3 frames within 100 ms count as a download. Neither switch does
anything while the audio layer is off or the policy is `off` — nothing
would cover the black stand-in, and the strip would stay dark for good.

### Triggering events

The bridge listens on a local UNIX datagram socket
(`/run/steamos-wled/events.sock`, mode `0666`) and accepts one command
per datagram:

```sh
python3 tools/led_event.py achievement
python3 tools/led_event.py notification 0,120,255 2.5
python3 tools/led_event.py suspend
python3 tools/led_event.py status   # prints the layer that owns the strip
python3 tools/led_event.py preview  # the frame on the strip, as JSON
python3 tools/led_event.py clear    # cancel pending event layers
```

`tools/led_event.py` is a source-tree utility and is not installed; any
process can write to the socket instead:

```sh
printf 'achievement' | socat - UNIX-SENDTO:/run/steamos-wled/events.sock
```

This is the path to use from Game Mode or a Decky plugin: it needs no
D-Bus, no session bus, and no third-party Python packages.

### Automatic sources

When `python-dbus` and PyGObject are installed, two more sources start
on their own and degrade gracefully when absent:

- the session `org.freedesktop.Notifications` signal, filtered to
  notifications whose `desktop-entry`/app name mentions Steam
  (`notify_only_steam`, default on). Achievement wording is recognized
  in the languages Steam ships, not just English;
- systemd-logind's `PrepareForSleep`, which drives suspend and resume.

Without them the event socket still provides every event, so the feature
never depends on a desktop environment. `SIGTERM` plays the shutdown
animation before the service exits, and `wled_power_control = true`
switches the controller on at start and off at shutdown.

### Temperature and audio

`temp_overlay` reads `/sys/class/thermal/thermal_zone*/temp`,
`/sys/class/drm/card*/device/hwmon/hwmon*/temp1_input`, and `nvidia-smi`
every 2 seconds. `temp_indicator_leds` limits the indication to the first
N pixels (`0` = whole strip), `temp_threshold_warm`/`temp_threshold_hot`
set the two colour steps, `temp_hysteresis` is the dead band in °C that
keeps a reading hovering on a threshold from flickering between colours,
and `temp_release` is how long the colour lingers after the CPU cools
down before the strip goes back to Steam. The two temperature timing knobs
sit on the **Temperature** tab, next to the other temperature settings.

`audio_overlay` captures the default PipeWire sink with `pw-record` and
shows one of four meters (`audio_mode`):

| `audio_mode` | What it shows |
| --- | --- |
| `gradient` (default) | Bar that fills with the level, colored low→high |
| `solid` | One color, filled length follows the level |
| `pulse` | One color, the whole bar breathes with the level |
| `spectrum` | 16 log-spaced frequency bands laid across the strip, colored by pitch |
| `bass` | Subwoofer look: the whole strip slams on with the low end and goes black between hits |

Three colour keys decide what the strip actually shows, and the manager's
**Audio → Regular** page edits them directly (a swatch plus **Pick…**; the
change applies live):

| Setting | Manager label | Read by |
| --- | --- | --- |
| `audio_color_low` | Low colour | `gradient`, and `spectrum` while its palette is the frequency ramp |
| `audio_color_high` | High colour | same (the high end of that ramp) |
| `audio_solid_color` | Main colour | `solid`, `pulse`, `bass` |

The format is still `R,G,B` (0–255) from the configuration file; out-of-range
values are rejected instead of silently clamped. Colours a mode does not read
are greyed out — in `bass` the two ramp ends fade away and only the main
colour stays editable.

`bass` watches only the low end (a 120 Hz one-pole low pass, measured in
the time domain) and turns the strip into a single strobe: loud bass slams
it on, quiet bass blacks it out. Two things move together with the hit —
**how many LEDs are lit** (the bar fills up from one end, or outward from
the centre, following `audio_direction`) and **how bright they are** (35 %
at the gate threshold up to 100 %), so a kick reads as a full-length slam
and the decay shrinks *and* dims the bar. It also refuses anything that is
not a drum: a kick concentrates its energy in one or two bands, while
white noise, rain or a fan fills them all, so a flat spectrum keeps the
gate shut however loud it is (measured band contrast: 0.06–0.18 for
white/pink noise, 0.23–0.36 for brown noise, 0.46+ for music). Its floor
is **adaptive** — it
follows a slow envelope of the bass, so a drone or a bass-heavy chorus
cannot leave the strip fully lit: the envelope climbs one full-scale unit
every `audio_bass_adapt` seconds (default 5) and the strip fades to black
in that time, then slams back on at the next hit. `audio_bass_threshold`
(default 0.25) is how far above that floor the bass must go for full
brightness, and `audio_bass_release` (default 0.12 s) is the fade-out
after each hit. Set `audio_bass_adapt = 0` to disable the tracking if you
really want absolute brightness.

`bass` is also **level-independent**: it normalises the low end against a
slow (3 s) peak, so the same track looks the same whatever the system
volume is — the capture stream shows up in the desktop volume mixer as an
ordinary application, and turning it down used to make this mode need its
own, much louder, volume setting. `audio_bass_threshold` is therefore a
*share of the recent peak* ("a hit 25 % above the floor is full
brightness"), not an absolute level.

`gradient` and `solid` also keep a **peak marker**: one LED at the
highest recent level, holding the hit for `audio_peak_hold` seconds
(default 0.35) and then gliding back down the bar over `audio_peak_fall`
seconds (default 3) *while fading*. It is drawn only while the bar itself
is lit, so a black strip never gets a lone pixel crawling through it, and
it follows the bar's orientation — falling towards the origin for
`audio_direction = rtl`, mirrored on *both* sides for `center`.

**The two entries in the system volume mixer.** Capture is an ordinary
PipeWire stream, so it shows up next to the browser or the game:
`Chromium` (or the game) is the playback whose volume is being analysed,
and `steamos-wled` is this software's capture stream (it used to appear as
`pw-cat._`, because `pw-record` is a `pw-cat` symlink). The name is part
of the capture process' command line, so it only changes when that process
restarts — restart the service after updating
(`sudo systemctl restart steamos-wled`); the probe prints the exact
command it would run (`capture:` line) if you want to check. That slider
scales everything the analysis hears. `bass` mode, beat detection and the
noise check normalise their input, so they ignore it, but the level bars
(gradient, solid, pulse) and the spectrum bars still follow absolute
level on purpose — they are a loudness meter. If the capture is quiet,
widen the window with
`audio_level_floor` / `audio_level_ceiling` instead of guessing; the
desktop manager shows the resulting input level in dBFS next to the live
strip.

**Recipe: kick-synced full-strip flash (the DJ look).** Enable the audio
layer, select `bass`, and pick the flash colour:

```sh
python3 tools/led_event.py config audio_overlay=true audio_mode=bass \
    audio_solid_color=255,255,255
python3 tools/led_event.py config audio_bass_threshold=0.25 \
    audio_bass_adapt=5 audio_bass_release=0.12
```

The same values in `/etc/steamos-wled.conf`:

```ini
audio_overlay = true
audio_mode = bass
audio_solid_color = 255,255,255
beat_flash = false          ; the gate itself is the pulse
audio_bass_threshold = 0.25
audio_bass_adapt = 5
audio_bass_release = 0.12
```

With those values a 128 BPM four-on-the-floor track gives, every beat:
1.0 → 0.8 → 0.6 → 0.4 → 0.2 → black, then full again. Harder strobe:
`audio_bass_release = 0.08`, `audio_bass_threshold = 0.2`,
`audio_bass_adapt = 4`. Softer: `0.2 / 0.35 / 8`. Keep
`overlay_mode = preempt` (the default) so the layer actually owns the
strip, and make sure the music reaches the **default** output — the
capture is a monitor of that sink.

How it behaves, in order:

1. **The low end is measured in the time domain** (two cascaded 120 Hz one
   pole filters, linear RMS ×3, not the dB-mapped spectrum) so a loud mix
   still has headroom for a kick.
2. **Noise is refused** (white/pink/brown noise, rain, fans) by combining
   the low-band energy share with a smoothed spectral tonality.
3. **The gate compares that level with an adaptive floor**: loud bass is
   full brightness, quiet bass is black, and a *sustained* note fades out
   over `audio_bass_adapt` seconds instead of holding the strip lit.
4. **Rise is instant, fall is exponential** (`audio_bass_release`), so each
   hit slams on and decays like a strobe rather than a fade.
5. **The bar fills and brightens together** (`audio_solid_color`): the lit
   length follows the gate and the brightness ramps from 35 % to 100 %, so
   the strip reads as one slam that shrinks away; the beat-flash multiplier
   is *not* applied on top, because the gate already is the pulse.

It is completely independent of Steam: anything that reaches the default
output — music, a browser, a video player, Steam's own UI sounds — drives
the meter, and it works with Steam closed. Nothing about it depends on the
SteamOS identity shim.

`spectrum` is a pure-Python analyser (Goertzel filter bank over a
decimated signal, no numpy) using two resolutions: bass bands are measured
on a 40 ms window, where a 40 Hz bin is what separates a kick from a
bassline, and everything above 250 Hz on a densely probed 20 ms window, so
no tone falls between probes. That is 82 probes over 16 log bands, roughly
1.2 ms of CPU per 20 ms chunk (≈6 % of one core while audio plays).

Three groups of knobs shape how it looks, mirroring what WLED's audio
reactive usermod exposes:

| Setting | Effect |
| --- | --- |
| `spectrum_gain`, `spectrum_gamma` | Sensitivity and response curve |
| `spectrum_agc` (`off`/`normal`/`vivid`/`lazy`) | Automatic gain control: each band is divided by its own slowly decaying peak, so quiet music still fills the strip |
| `spectrum_attack`, `spectrum_release` | Per-band smoothing of the spectrum bars: how fast a band follows a rise and a fall (0.05–1, higher = snappier) |
| `audio_palette` (`spectrum`/`hue`/`ratio`) | Colors: fixed gradient by pitch, one hue rotating with the bass (the liveliest), or one color mixed from bass/mid/treble energy |
| `beat_flash`, `beat_sensitivity` | Short global brightness pulse on detected bass onsets (measured on the low end in the time domain); the knob decides how small a rise still counts — a bigger number accepts smaller ones |
| `audio_noise_guard` | Noise rejection for beats and the bass gate (1 = default, 0 = off) |
| `audio_level_floor`, `audio_level_ceiling` | dBFS window of the level bars (defaults −46…−6) |

`audio_noise_guard`, `audio_level_floor`/`audio_level_ceiling`,
`audio_threshold`, `spectrum_gain`/`spectrum_gamma` and the three bass
knobs (`audio_bass_threshold`/`_adapt`/`_release`) live on the **Advanced** panel
of the audio tab: they are tuned once while watching the dBFS readout, not
while playing. The knobs there still follow the display mode — the bass
ones grey out unless `bass` is selected, and so on — and each one can be
auditioned live like the rest of the audio tab.

**What the beat flash actually does.** The level picture rests at **78 %
brightness** (`BEAT_BASELINE`) and every detected low-end hit pushes it back
to 100 % plus a 20 % push towards white (`BEAT_WHITE`), decaying as
`exp(-t/0.18 s)` — about 0.2 s of visible lift. It rests low rather than
multiplying a full-brightness frame because the ends of a gradient are pure
`(0,255,0)` and `(255,0,0)`: multiplying those clips at 255 and leaves the
two LEDs that should flash brightest completely unchanged. That clipping was
the main reason the old flash looked like it did nothing. Turning the switch
off keeps the baseline, so the brightness does not jump when it is toggled,
and the subwoofer mode never adds this layer (its gate is the pulse).

Detection only counts a **rise in the low end**: above the last 100 ms mean
by a margin, above an adaptive flux threshold, on a low end that is actually
audible (`BEAT_MIN_LEVEL`), and at least 180 ms after the previous hit.
`beat_sensitivity` is a threshold multiplier whose direction is
**proportional**: the *higher* it is, the more counts. The strict end
(`1.05`) needs a rise of about 2 dB, the default `1.35` about 1.8 dB, and
`3.0` already counts a 7 % step. Mixes that sit pinned at full scale, or
kicks buried in a dense low end, can miss hits at the default — raise it to
`1.6`–`2.0`; if every hi-hat flashes, lower it towards `1.1`.

### Checking the detector itself

`tools/beat_accuracy.py` runs the real analysis chain over synthesised
tracks whose drum times are known exactly, so "it flashes at random" can be
replaced with numbers. Two families: synthetic edge cases and real-world
grooves (house, techno, trance, dubstep, drum & bass, boom-bap, reggaeton,
3/4 waltz, rock, quiet master, clipped master, lo-fi, ambient, sparse).

```sh
python3 tools/beat_accuracy.py                  # synthetic edge cases
python3 tools/beat_accuracy.py --grooves        # genre grooves
python3 tools/beat_accuracy.py --all --verbose  # both, with every miss
python3 tools/beat_accuracy.py --bpm 128
python3 tools/beat_accuracy.py --noise-guard 0  # see the other trade-off
```

Ground truth is the **low-end** hits (kicks and the offbeat bass note); a
detection on a snare is reported separately, since a sub-bass-driven strip
cannot see a snare. Detections and expected hits in the first 150 ms are
excluded (a capture starts somewhere, and the opening hit has no history).

A hit must also rise clearly above the low end's own recent mean (1.25×
over the last 100 ms). That is what keeps a **held note** from being read
as a drum roll: the 20 ms chunk RMS of a sustained 60 Hz tone ripples by
up to 18 % (1.2 cycles per chunk, so each chunk integrates a different
phase), and without the rule the detector fired at its refractory limit —
5.5 "beats" per second on a drone or an organ pad. Held tones measure
1.03–1.09 while real hits never drop below 1.41.

Current results: **33 of 33 scenarios at 100 %/100 %**, mean timing error
−8…+4 ms, worst case 47 ms:

```
kick 90..174 BPM          1.00/1.00     house 124          1.00/0.97
kick+bass 128             1.00/1.00     techno 132         1.00/1.00
kick+pad / +hats          1.00/1.00     trance 138         1.00/0.97
kick+noise 120            1.00/1.00     dubstep half-time  1.00/1.00
full mix 128              1.00/1.00     drum&bass 174      1.00/1.00
kick over drone           1.00/1.00     boom-bap 90        1.00/1.00
ambient / drone 50,60,82 Hz / white / pink / brown      0 false beats
quiet master 120          1.00/1.00     reggaeton 92       1.00/0.95
clipped master 128        1.00/1.00     waltz 3/4 90       1.00/1.00
rock 120 soft kick        1.00/1.00     ambient beat 70    1.00/1.00
lo-fi 80 + vinyl hiss     0.91 recall, 0.77 precision   ← known limit
```

The one known limit is a sparse kick under a continuous **vinyl-hiss/rain**
bed: recall stays high (91 %) but a few hiss swells also flash, because a
noise bed at a musical level is genuinely ambiguous with a sub-bass line.
If you DJ over such a bed, `audio_noise_guard = 0` trades noise rejection
for beats (`--noise-guard 0` shows both sides).

`beat_flash` applies to every audio mode, not just `spectrum`.

The analysis runs on exact 20 ms chunks whatever block size PipeWire
delivers, and while an audio layer owns the strip the overlay is
recomposed at 50 Hz (the analysis rate) instead of the usual 30 Hz — a
30 Hz refresh on 50 Hz data is what makes bars look like they are
stepping.

### Making it feel rhythmic

If the bar looks like it is only flickering, the analysis is fine but the
settings are wrong for the music. Three things matter:

1. **Watch the numbers instead of guessing.** Run the probe on the same
   machine, next to the same music:

   ```sh
   python3 tools/led_audio_probe.py --demo          # built-in click track
   python3 tools/led_audio_probe.py                 # what the sink carries
   python3 tools/led_audio_probe.py --leds 17 --mode spectrum
   ```

   It prints the 20 ms level meter, the 16 band levels and the strip that
   would be sent, and marks every `BEAT`. If `BEAT` never appears, the
   music has no bass transient at that level; if the level sits at full
   scale, the dB window is too narrow. The desktop manager shows the same
   strip as a live widget at the bottom of its window (see
   [Desktop configuration manager](#desktop-configuration-manager)), which
   is enough when you only need to see the colours.

2. **Use `spectrum` for rhythm.** A level bar only changes *length*, which
   reads as brightness. `audio_mode = spectrum` gives one bar per band, so
   a kick lights the left end while hi-hats light the right end.

3. **Then tune, in this order:**

   | Symptom | Setting |
   | --- | --- |
   | Bar always near full, tiny movement | raise `audio_level_floor` to −30 (or lower `audio_level_ceiling`) |
   | Bars twitch instead of pulsing | lower `spectrum_attack` (0.5), raise `spectrum_release` (0.4) |
   | Quiet passages look dead | `spectrum_agc = vivid`; for the opposite, `off` |
   | Flash misses the kick | raise `beat_sensitivity` (1.6–2.0); compressed masters and dense low ends need this, keep `beat_flash = true` |
   | Flash on every hi-hat | lower `beat_sensitivity` (1.1–1.2) |
   | Flash invisible at the strip ends | fixed: the audio layer rests at 78 % and a beat lifts it to 100 % with a hint of white; toggle `beat_flash` to compare |
   | Bottom LEDs never move | raise `spectrum_gain` (1.2–1.5) |
   | Bass mode holds too long | lower `audio_bass_adapt` (3–4 s) |
   | Bass mode glow too long | lower `audio_bass_release` (0.1–0.15 s) |
   | Bass mode not sensitive enough | lower `audio_bass_threshold` (0.2–0.25) |
   | Random LEDs light up, live strip is clean | the LED is not in the frame we send: `num_leds` must equal the real strip length (nothing is queried; the frame is exactly `num_leds` long) |

   Beats are detected on a *rise* of the low-end (time-domain) energy, not
   on the absolute level: a kick that lands on top of a sustained bassline
   still flashes, while a drone, hi-hats and hiss do not.

There is no user setting for the capture account: the bridge **detects**
the desktop session owner itself, from the live PipeWire/PulseAudio socket
in `/run/user/<uid>` (disambiguated by logind's active graphical session),
and re-detects it on every 5-second retry so a late login or a user
switch is picked up without restarting the service. The sink is resolved
with `wpctl` to a node id, falling back to `@DEFAULT_AUDIO_SINK@` when
`wpctl` is unavailable.

Because the capture is a monitor of the default sink, audio routed to a
different output (for example a game on HDMI while the default sink is a
headset) is not seen. When the music stops, the strip returns to Steam's
newest frame, or blanks itself if Steam never published one.

Both layers are disabled by default: they hide Steam's own effects while
active. All settings live in `/etc/steamos-wled.conf` and are also
editable from the desktop manager, whose *Temperature · Audio* tab
exposes the display mode, spectrum palette, auto gain and beat knobs below.

## One-click installation

### Run the installer

Run the installer as root on SteamOS 3.x, Bazzite (or another rpm-ostree
Fedora image), Nobara, or CachyOS:

For the no-options interactive command and its prompt sequence, see
[Quick start](#quick-start). You can also provide settings as command-line
options:

```sh
sudo ./install.sh --wled 192.168.1.50 --num-leds 8
```

### Platform setup

The installer detects the distribution and prepares the kernel build
environment before prompting for settings:

- **SteamOS:** Temporarily unlocks the root filesystem and installs
  `base-devel`, matching `linux-neptune-*-headers`, Tkinter, and polkit.
  SteamOS already reports `ID=steamos`, so the compatibility launcher is skipped.
- **Bazzite / rpm-ostree:** Layers missing build and GUI dependencies with
  `rpm-ostree`. If layering requires a reboot or another system transaction
  is active, follow the installer message and rerun the command afterward.
- **CachyOS / Arch:** Finds the package owning the running kernel and installs
  matching headers, `base-devel`, Tkinter, and polkit. It also detects whether
  a Clang-built kernel requires Clang/LLVM for the module.
- **Nobara / Fedora:** Installs matching `kernel-devel-uname-r` when available,
  otherwise the default `kernel-devel`, plus build and GUI dependencies.

### Validation status

- **Installer flow:** Tested successfully on Bazzite, CachyOS, and Nobara.
- **Steam UI to real WLED:** Confirmed end-to-end on Bazzite.
- **Other kernel, Secure Boot, serial-controller, and hardware combinations:**
  Validate on the target system; CI does not cover every combination.

### Physical LED count

`--num-leds` is the physical output strip length. Steam always sees 17 logical
Valve LEDs; the bridge remaps those 17 source LEDs to the configured count.

**Set it to the real strip length.** That count is the only length the bridge
knows, and every frame it sends is exactly that long: pixels a frame does not
mention would keep whatever the device had on them, which looks like LEDs
that should be dark lighting up on their own (with `audio_direction =
center` the strays break the symmetry too). Nothing is queried from the
device, so a frame is never shorter than `num_leds`.

### Kernel updates and Secure Boot

The module is always built in `/opt/steamos-wled/kernel` and loaded with
`insmod`; nothing is written to `/lib/modules`. On immutable systems this
is what makes the install possible at all. It also lets the bridge service
rebuild the module automatically at startup when the prebuilt `.ko` does
not match the running kernel and matching headers are installed. If a
kernel update arrives without matching headers, the service logs which
headers are missing; install them and restart `steamos-wled.service` or
re-run `sudo ./install.sh`.

With Secure Boot enabled, the module must be signed with a key the
firmware trusts. The installer signs it with the Fedora `akmods` key when
`/etc/pki/akmods` is present (Nobara and some Bazzite setups); otherwise
sign it with your own enrolled key or disable Secure Boot.

### Unattended installation

For unattended/scripted installation, use `--no-prompt` and provide all
required settings as options. For example:

```sh
sudo ./install.sh --no-prompt \
  --output-mode usb \
  --usb-device /dev/ttyACM0 \
  --usb-protocol adalight \
  --usb-baud 115200 \
  --num-leds 64
```

With `--no-prompt`, any value not given on the command line is taken
from the existing `/etc/steamos-wled.conf`; only a fresh install with
missing required values fails. To discover a controller without
interaction, add `--discover-wled`; the installer scans the local
network and fails with a clear message when nothing answers:

```sh
sudo ./install.sh --no-prompt --discover-wled --num-leds 64
```

Command-line options exist for scripted installs and tests; interactive
use is the supported default, and an existing configuration fills in
every prompt.

### Steam compatibility and startup

Native Steam at `/usr/bin/steam` is required for the compatibility
launcher; Flatpak Steam runs in a sandbox that cannot access the kernel
device. The launcher applies the `LD_PRELOAD` shim from
`/opt/steamos-wled/spoof` only to Steam and never rewrites
`/etc/os-release`. The installer currently deploys the 64-bit shim only.

The installer enables and starts the LED bridge service immediately.
On Bazzite, Nobara, and CachyOS it installs
`/usr/local/bin/steam-steamos-wled` and a `/usr/local/bin/steam` symlink,
so both Desktop Mode and the Game Mode session (`CLIENTCMD="steam ..."`,
resolved through `PATH`) load Steam with the SteamOS-identity shim. Any
existing `/usr/local/bin/steam` is backed up under
`/var/lib/steamos-wled/launcher-backups` and restored by the uninstaller.
For the detected desktop user, it also creates a per-user override of the
Steam desktop shortcut under `~/.local/share/applications` when the system
shortcut launches `/usr/bin/steam` directly. System package files are left
untouched, and uninstall restores or removes the user override.
It also offers to add Steam to the detected desktop user's autostart
(enabled by default on a fresh install); use `--no-steam-autostart` to opt
out or `--steam-autostart` to enable it without prompting. On a reinstall
the prompt defaults to the current state of that autostart file, so a
setting you turned off stays off. SteamOS skips the launcher and
autostart. The installer disables the previous
`steamos-led-wled` and `leds-valve-shim` services when present to prevent
duplicate Valve LED devices.

### Desktop configuration manager

Open **SteamOS WLED Settings** from the desktop application menu, or run
`steamos-wled-manager` from a terminal. The manager has four tabs:

- **Output** — output mode, WLED host/port (with **Detect**, which runs
  the same saved-host → mDNS → local-scan discovery as the installer),
  physical LED count, and USB device/baud/protocol.
- **Event effects** — overlay policy (`preempt`, `blend`, `idle_only`,
  `off`), the blend factor (editable only under `blend`), notification and
  achievement durations, and the four
  boot/shutdown/suspend/resume animations, plus buttons that preview a
  notification or an achievement on the strip.
- **Temperature** — the indicator switch, the warm/hot thresholds, how many
  LEDs it uses, plus the hysteresis and release delay that normally only
  live in the configuration file. The indication owns the strip while it
  is active, and hands it back after the delay once the CPU cools down.
- **Audio** — the **master switch** (`Audio lighting`) and the **master
  branch** (`Display mode`) sit at the top, and everything sound-related is
  their child, split into two panels. *Regular* lays two controls per row:
  flow direction / hold after silence, palette / auto gain, the two
  band-smoothing and two peak numbers, beat flash / sensitivity, and a last
  row with the **three colours** (low, high, main). The master row also
  holds the two switches that **hide Steam's effect** and **hide the
  download progress bar**. Colours open a dialog drawn by the manager
  itself — RGB spin boxes, HSV sliders, a preview and twelve presets, all
  in the window's language — and the pick applies live; so does every other
  edit once it settles. *Advanced* holds the knobs that rarely change:
  audio overlay trigger level, the level (dBFS) window, noise guard,
  spectrum gain/gamma and the three bass-gate settings. The advanced panel
  names the current display mode, and both panels grey out what that mode
  does not read.

| Output | Event effects | Temperature | Audio - regular | Audio - advanced |
| --- | --- | --- | --- | --- |
| ![Output tab: WLED host, port, LED count and USB settings](docs/images/manager-output-en.png) | ![Event effects tab: overlay policy, blend factor greyed out, durations and test buttons](docs/images/manager-events-en.png) | ![Temperature tab: indicator switch, warm/hot thresholds, LED count, hysteresis and release delay](docs/images/manager-temperature-en.png) | ![Audio tab, regular panel: master switch with the two hide switches and the display-mode combo on top, then two columns of flow direction, hold, palette, gain, smoothing, peak, beats and the three colours](docs/images/manager-audio-normal-en.png) | ![Audio tab, advanced panel: trigger level, dBFS window, noise guard and bass knobs, greyed for the current display mode](docs/images/manager-audio-advanced-en.png) |

Audio controls apply to the running service **as soon as they change**,
without saving: the manager debounces edits for 250 ms and sends a
`config …` line over the bridge's event socket, so a palette or beat
sensitivity can be auditioned against live music. Nothing is written to
`/etc/steamos-wled.conf` until **Save and Apply**, and if the service is
not running the tab says so instead of silently doing nothing. Controls
that the selected display mode does not read are greyed out, so a value
cannot be tuned in vain:

At the bottom of the window a **live strip** mirrors the LEDs. The manager
polls the bridge fourteen times a second (`preview` on the event socket)
for the frame the frame loop last sent, so what the widget shows is the
pixels on the strip, not a second renderer's guess — Steam frames, events,
temperature and audio all included. Untick **Live strip** to stop the
polling; a stopped service simply leaves the widget dark. Next to it the
window shows the analysed **input level in dBFS** — the fastest way to see
a capture stream that the system mixer has faded down.

| Display mode | Flow direction | Palette / auto gain / band smoothing | Peak hold / fall | Beat flash | Low/high colour | Main colour |
| --- | --- | --- | --- | --- | --- | --- |
| Gradient | yes | no | yes | yes | yes | no |
| Solid | yes | no | yes | yes | no | yes |
| Pulse | no (whole bar) | no | no | yes | no | yes |
| Spectrum | yes | yes | no | yes | only with the frequency palette | no |
| Subwoofer (bass) | yes — the bar fills from one end | no | no | no — the gate *is* the pulse | no | yes |

Beat *sensitivity* follows the flash switch: it is greyed out when the
flash is off, because nothing reads it then. The hold time after silence
applies to every mode: it decides when the strip is handed back to Steam.
The same path is available from a terminal:

```sh
python3 tools/led_event.py config audio_mode=spectrum beat_sensitivity=1.6
python3 tools/led_event.py config audio_palette=hue spectrum_agc=vivid
```

Only audio keys are accepted at runtime, each one is validated (an
invalid value keeps the previous setting), and the change lives in memory
only.

**Save and Apply** validates the settings, writes
`/etc/steamos-wled.conf`, and restarts the bridge service; the window
also displays the current service state.

The manager selects Chinese or English from the desktop language by
default; the language selector changes and saves the preference for the
current desktop user. The window has one fixed size (724 × 664 px) for
both languages — switching cannot resize it or reflow the form under the
pointer, and the combo boxes are measured against the widest label of
either language — so nothing jumps when you toggle the language. On
non-SteamOS systems with the compatibility
launcher installed, it also lets you enable or disable Steam's desktop
login autostart. SteamOS does not use this launcher or autostart option.
When enabled, autostart opens the regular Steam window rather than
starting silently in the tray.

The **Uninstall** button asks for confirmation, then invokes the same
privileged uninstaller as `sudo ./uninstall.sh`. Administrative changes
are performed by the bundled helper through `pkexec`. On SteamOS, saving
settings temporarily makes the root filesystem writable and restores its
previous state afterward. The manager uses the install manifest's normal
restore behavior when one is present; older installations without a
manifest keep `/etc/steamos-wled.conf` by default. The command-line
`--remove-config` option is not exposed in the GUI.

### Output modes and serial settings

The installer builds and loads `steamos_wled`, installs the udev rule,
service, and bridge. Use `--output-mode usb` or `--output-mode both` for
USB serial output. Run `sudo ./install.sh --help` for all options.
Supported serial rates are 115200, 230400, 460800, 500000, 576000,
921600, 1000000, and 1500000 baud; the controller
firmware must support the selected rate.

With `--output-mode both`, each output has an independent worker thread
and a stalled or failing leg does not block the other or stop the
service. USB is opened lazily and retried every 5 seconds, so it can
recover after the adapter is reconnected; look for
`USB serial device ... unavailable` warnings in the journal. WLED uses
UDP DNRGB, which does not confirm whether the remote device received a
packet; local send errors are reported without blocking USB. Each worker
keeps only the newest pending frame.

### Uninstall

```sh
sudo ./uninstall.sh
```

The uninstaller stops the bridge and conflicting legacy services, unloads
the virtual LED module, and restores or removes project files according to
the pre-install manifest. It also restores previously recorded enabled and
running states for the legacy services and any `/usr/local/bin/steam` it
replaced.
On SteamOS it temporarily disables `steamos-readonly` so the files can be
removed, then restores the previous read-only state. On new installations,
the manifest restores the configuration and project files to their
pre-install state. Installations from older versions without a manifest
preserve `/etc/steamos-wled.conf` by default; pass `--remove-config` to
delete it.

Uninstallation deliberately leaves system build tools, Python/Tkinter,
polkit, and kernel headers installed.

## Verification

### Automated compatibility checks

The [compatibility workflow](.github/workflows/compatibility.yml) checks:

- Python tests and shell tests for installer inputs and kernel build layout.
- SteamOS, Bazzite, Nobara, and CachyOS detection; SteamOS/CachyOS header
  selection is also checked with a mocked `pacman`.
- Manager dependencies in Ubuntu, Fedora, and Arch CI environments.

CI runs on GitHub-hosted runners and does not depend on the developer's OS.
It does not load a kernel module or reproduce every booted kernel, Secure
Boot configuration, systemd setup, or Steam session. Validate those on the
target system.

### Manual hardware acceptance

1. Check the service and logical LED interface:

   ```sh
   systemctl --no-pager status steamos-wled.service
   cat /sys/module/steamos_wled/parameters/num_leds
   ls /sys/class/leds/valve-leds0
   journalctl -u steamos-wled.service -b
   ```

2. Confirm that the module exposes 17 logical LEDs. The physical output
   count may differ. On non-SteamOS, launch Steam through the compatibility
   launcher and test solid color, breath, rainbow, patrol, and off.

3. For USB or dual output, unplug and reconnect the serial adapter; confirm
   USB recovers without interrupting WLED.

4. To check whether Steam is publishing frames, stop the bridge before
   opening its single-reader diagnostic device:

   ```sh
   sudo systemctl stop steamos-wled.service
   python3 tools/led_watch.py --duration 30
   sudo systemctl start steamos-wled.service
   ```

5. Confirm the event overlays take over and hand control back:

   ```sh
   python3 tools/led_event.py status      # expect "steam" while idle
   python3 tools/led_event.py achievement # gold flash, then Steam again
   python3 tools/led_event.py suspend     # fade out
   python3 tools/led_event.py resume      # sweep in
   python3 tools/led_event.py status
   ```

   If the flash never appears, check `journalctl -u steamos-wled -b` for
   `Event socket listening on ...`; if it is missing, the socket path is
   not writable or another process owns it.

6. With Secure Boot enabled, verify that the module is signed by an enrolled
   key. Repeat after a kernel update to confirm the service rebuilds against
   matching headers.

## Manual kernel module build

Standard out-of-tree kbuild module:

```sh
cd kernel
make                                    # builds .build/steamos_wled.ko against the running kernel
sudo modprobe led-class-multicolor      # dependency; not always auto-loaded
sudo insmod .build/steamos_wled.ko num_leds=17
```

Kbuild output is kept under `kernel/.build/` so generated files do not
mix with the source files. Run `make clean` to remove that build directory.

`led-class-multicolor` provides `led_mc_calc_color_components` and
`devm_led_classdev_multicolor_register_ext`, which this module needs.
If it isn't loaded yet, `insmod` fails with `Unknown symbol` errors for
those two symbols (`dmesg` will show them).

Or, using the Makefile's convenience targets, which modprobe the
dependency automatically:

```sh
make load NUM_LEDS=17     # build + insmod in one step
make reload                # rmmod + rebuild + insmod, for iterating
make unload
```

### Permissions: root-only by default

Both `/dev/steamos_wled` and the LED classdev sysfs attributes
(`effect`, `multi_intensity`, `brightness`, etc.) are root-owned by
default - fine for `sudo`-driven manual testing, but it silently
blocks anything running as an ordinary user, including the Steam
client itself and `steamos_wled_bridge.py`. The module sets its own
misc device node to `0444` (read-only is enough - `sw_dev_fops` never
implements `write`), but the classdev sysfs attributes are a mix of
this module's own and ones created by the `led-class-multicolor` core,
so they're handled via a udev rule instead:

```sh
cd kernel
make udev-install
```

One-time setup; the rule persists across reboots and module reloads.

### The SteamOS-specific catch

`KDIR` must point at headers matching the *exact* running kernel -
Valve's `neptune` branch, not a generic Arch `linux-headers` package.
Valve ships matching headers as versioned packages
(`linux-neptune-61-headers`, `linux-neptune-72-headers`, ...), and
`install.sh` detects the running kernel and installs the right one
automatically. Two constraints remain:

- The root filesystem must be unlocked (`sudo steamos-readonly disable`)
  while headers are installed or the module is rebuilt. The installer
  does this and restores the previous state on exit.
- SteamOS updates replace the root filesystem. Re-run `sudo ./install.sh`
  after an OS update so the headers and `/opt/steamos-wled` are recreated
  for the new kernel.

The module is built in `/opt/steamos-wled/kernel` and loaded with
`insmod` by `steamos-wled.service`, so nothing under `/usr/lib` is
modified. The loader itself lives at
`/usr/local/bin/steamos-wled-load-module` and rebuilds the module at
service start when the kernel changed and matching headers are
installed. This covers the same "rebuild on every SteamOS kernel update"
problem the community's `SteamOS-Utils` project solves with DKMS, without
adding a DKMS dependency.

The bridge service runs as root because `ExecStartPre` needs root to load
the module. Steam itself runs as the desktop user and talks to the
udev-chmodded sysfs attributes, so the LED interface remains available to
it. The current udev rule uses mode `0666` for immediate compatibility:
all local users can write the LED controls. Restricting this to the active
desktop user would require a managed group or ACL and a login/session
transition, so the installer intentionally keeps the broader access for now.

## Running the bridge and tests

```sh
python3 bridge/steamos_wled_bridge.py --wled 192.168.1.50
```

No dependencies beyond the Python 3 standard library. Use `--debug` for
verbose logging, `--device` for a non-default device path, and `--port`
for a non-default WLED UDP port. `--overlay-mode` temporarily overrides
the configured overlay policy and `--no-overlays` disables every event
and level layer, which is the quickest way to tell whether a strange
color comes from the bridge or from Steam itself.
Ctrl+C exits cleanly and blanks the strip on the way out.

### Unit tests

```sh
cd bridge && python3 -m unittest -v
```

The bridge suite covers frame parsing/coalescing, color remapping,
effect-renderer frame calculations, frame statistics, output fanout
isolation, and USB serial encoding/reconnect behavior (including a
pseudo-terminal test). It also covers the overlay arbitration:
event expiry, priority between events and level layers, hysteresis and
release timing, the four policy modes, the event-socket command parser,
notification classification, sensor parsing, and the connection between
the frame loop and the overlay manager
(`test_overlays.py`, `test_events.py`, `test_system_state.py`).
These tests do not load a kernel module or exercise the full blocking
bridge service against physical hardware.

From the repository root, the manager tests can be run with:

```sh
python3 -m unittest manager.test_admin_helper manager.test_i18n \
  manager.test_discovery manager.test_live_preview \
  manager.test_settings_parity
```

They cover settings validation (including the overlay settings),
localization, autostart handling, SteamOS read-only mode, configuration
rollback, and WLED discovery/probing against injected responses. The
shell checks are `bash tests/test_installer_platform.sh`,
`bash tests/test_installer_settings.sh`, and
`bash tests/test_kernel_build_layout.sh`; the settings test also starts a
local stand-in for `/json/info` to verify the installer's probe.

## Testing without real LEDs yet

Once the module is loaded, you can drive "manual" mode by hand to
sanity-check the whole pipeline before touching WLED at all:

```sh
echo manual | sudo tee /sys/class/leds/valve-leds\[0\]/effect
echo "255 0 0" | sudo tee /sys/class/leds/valve-leds\[0\]/multi_intensity
echo 255 | sudo tee /sys/class/leds/valve-leds\[0\]/brightness
```

With the bridge running and pointed at a real WLED device, LED 0
should go solid red. `effect` is shared across all LED class devices
(same as the real driver - see `sw_attr_group` being added to every
classdev in `steamos_wled.c`), so you only need to set it once.

## Debugging

Two independent layers, each with its own debug switch - a write can
be visible in one without the other, so check both when something
doesn't seem to be taking effect.

**Bridge (userspace, Python):** run with `--debug` for verbose
logging:

```sh
python3 bridge/steamos_wled_bridge.py --debug --wled 192.168.1.50
```

At the default (info) level the bridge logs **one summary line per
second** while frames are arriving, not one per frame:

```
218 frames/s effect=manual lit=7/17 ███████░░░░░░░░░░ - Steam is driving the strip
```

The frame rate and the bar are the only way this interface exposes a
download in progress (see "Download progress" above): `lit` is the
number of LEDs showing a meaningful level, so a bar that grows while the
rate stays in the hundreds is Steam painting its progress bar. The line
is logged at info while frames arrive at animation speed and on the two
transitions between "animating" and "settled"; slower updates are logged
at debug only, so a strip that was set once costs a single line. With
`--debug`, every frame also dumps its full header and a compact hex
RGB dump (`rrggbb` per LED). Since Python doesn't hot-reload, remember
to actually restart the bridge process after pulling in changes to it -
a stale running process will silently keep executing the old code with
no indication anything's outdated.

**Raw frame stream:** when the question is whether Steam writes
anything at all, skip the bridge and watch the device directly. The misc
device has a single reader, so stop the service first. `tools/led_watch.py`
is a source-tree diagnostic, not installed by the installer; run it from
the cloned repository:

```sh
sudo systemctl stop steamos-wled
python3 tools/led_watch.py            # add --raw for every frame, --duration 30 to bound it
sudo systemctl start steamos-wled
```

Run the Python command from the cloned repository; the installer does
not copy `tools/led_watch.py` into `/opt`. It prints the same frame rate
and bar, plus a line whenever the effect or its parameters change, which
makes a download's per-LED paint obvious and tells "Steam is not writing"
apart from "the bridge dropped it".

**Overlays:** when the strip shows the wrong color or a layer seems
stuck, ask the bridge who owns it instead of guessing:

```sh
python3 tools/led_event.py status
# {"governing": "temperature", "mode": "preempt"}
```

`governing` is `steam` when no overlay is active. A layer that never
releases usually means a level is still above its threshold: temperature
has a 3 °C hysteresis, audio is held 0.8 s after silence, and both stay
latched for `temp_release`/`audio_release` seconds. `clear` cancels event
layers only (shutdown/suspend keep their own priority), and
`--no-overlays` on the command line disables everything for a test run.
Startup logs one line per active source:
`Event socket listening on ...`, `Notification overlay: ...`,
`Power events: ...`, `Audio overlay: ...`.


**Kernel module:** every write path (`enabled`, `effect`, the generic
byte fields, and per-LED `brightness_set`) has `dev_dbg()` tracing,
gated behind the kernel's dynamic debug so it's silent by default and
costs nothing when off. Enable it per-module:

```sh
echo 'module steamos_wled +p' | sudo tee /sys/kernel/debug/dynamic_debug/control
sudo dmesg -wH
```

This is the most reliable way to confirm whether a write is even
reaching the driver at all - useful for telling apart "nothing wrote
to this attribute" from "it wrote, but something downstream (the
bridge, WLED, permissions) didn't pick it up." It's also what
conclusively proved the Steam client's real Customization panel
doesn't touch `valve-leds[N]` at all unless `Plat_IsSteamOS()` passes
(see below) - as opposed to `-testled`'s stub entries, which never
touch it regardless.

**Config file encoding:** `/etc/steamos-wled.conf` is read as UTF-8, but a
file saved on Windows (UTF-16, or a legacy code page such as GBK) is
decoded tolerantly instead of crashing the service loop; undecodable
bytes only affect comments, and the manager rewrites the file as UTF-8 on
the next save.

### If the service keeps restarting
Check what systemd actually runs before anything else:

```sh
systemctl cat steamos-wled
journalctl -u steamos-wled -n 40 --no-pager
```

A unit generated by an older installer may pass an empty placeholder as
`--wled` (`... --wled --port 21324 ...`). argparse then aborts with
`argument --wled: expected one argument`, exit code 2, and systemd
restarts it forever - the loop looks like a bridge crash, but nothing in
the bridge ever started. Re-run `sudo ./install.sh` to regenerate the
unit, and prefer keeping the connection details in
`/etc/steamos-wled.conf` with no command-line overrides in the unit.
`--wled ""` now falls back to the config file, but a flag with no value
at all still cannot be recovered.

## Technical notes

The Steam Customization UI requires SteamOS identity; the compatibility
launcher was verified on Bazzite with real WLED output and does not modify
the system's `/etc/os-release`. OpenRGB + motherboard ARGB was considered,
but ESP32 + WLED remains the recommended backend because it avoids
motherboard-specific SMBus and extra kernel-patch dependencies.
