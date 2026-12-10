#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""led_audio_probe.py - see what the audio overlay hears

Tuning audio-reactive LEDs blind is guesswork: the strip shows one thing
(brightness) while the analysis produces a level, sixteen bands and a beat
decision. This prints all of them, from the same code the bridge runs, so
a setting can be judged without staring at the bar.

    python3 tools/led_audio_probe.py --demo
    python3 tools/led_audio_probe.py --demo --mode spectrum --leds 17
    sudo python3 tools/led_audio_probe.py          # live sink capture
    python3 tools/led_audio_probe.py --config /etc/steamos-wled.conf

``--demo`` synthesises a click track, so the tool also works on a machine
with no PipeWire and no Steam.
"""

import argparse
import configparser
import math
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))

import onset  # noqa: E402
import system_state  # noqa: E402
from overlays import BLACK, OverlayConfig, OverlayManager  # noqa: E402

METER_BLOCKS = " .:-=+*#%@"
MINIMUM_DB_SPAN = 6.0
CHUNK_SAMPLES = int(system_state.AUDIO_SAMPLE_RATE
                    * system_state.AUDIO_CHUNK_SECONDS)


def level_meter(level, width=20):
    filled = int(round(max(0.0, min(1.0, level)) * width))
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def band_meter(levels):
    if not levels:
        return "-" * system_state.SPECTRUM_BANDS
    return "".join(
        METER_BLOCKS[min(len(METER_BLOCKS) - 1,
                         int(level * (len(METER_BLOCKS) - 1)))]
        for level in levels
    )


def strip_meter(frame):
    if not frame:
        return ""
    out = []
    for pixel in frame:
        # Blend maximum and mean so a dim red and a dim blue look alike.
        value = (max(pixel) + sum(pixel) / 3.0) / 2.0 / 255.0
        out.append(METER_BLOCKS[min(len(METER_BLOCKS) - 1,
                                    int(round(value * (len(METER_BLOCKS) - 1))))])
    return "".join(out)


def demo_chunk(offset, count=CHUNK_SAMPLES, seed=7):
    """One chunk of a kick / offbeat bass / pad / hat loop."""
    rate = system_state.AUDIO_SAMPLE_RATE
    rng = random.Random(seed + offset)
    samples = []
    for index in range(count):
        moment = (offset + index) / rate
        value = 0.10 * math.sin(2 * math.pi * 440 * moment)
        value += 0.07 * math.sin(2 * math.pi * 660 * moment)
        beat = moment % 0.5
        if beat < 0.12:
            value += 0.85 * math.exp(-beat / 0.045) * math.sin(
                2 * math.pi * 55 * moment)
        offbeat = (moment - 0.25) % 0.5
        if offbeat < 0.20:
            value += 0.55 * math.exp(-offbeat / 0.12) * math.sin(
                2 * math.pi * 82 * moment)
        hat = (moment + 0.125) % 0.25
        if hat < 0.03:
            value += 0.12 * math.exp(-hat / 0.008) * rng.uniform(-1, 1)
        value += 0.004 * rng.uniform(-1, 1)
        samples.append(int(max(-1.0, min(1.0, value)) * 32767))
    return samples


def demo_chunks():
    offset = 0
    while True:
        yield demo_chunk(offset)
        offset += CHUNK_SAMPLES


class Recorder(object):
    """Writes the captured PCM to a WAV so it can be listened to.

    Audible proof of what the analyser hears: if this recording is room
    noise or silence instead of the music, every mode will react to the
    same thing no matter what is playing.
    """

    def __init__(self, path):
        import wave
        self.path = path
        self._wave = wave.open(path, "wb")
        self._wave.setnchannels(1)
        self._wave.setsampwidth(2)
        self._wave.setframerate(system_state.AUDIO_SAMPLE_RATE)
        self.frames = 0

    def write(self, data):
        self._wave.writeframes(data)
        self.frames += len(data) // 2

    def close(self):
        self._wave.close()

    @property
    def seconds(self):
        return self.frames / float(system_state.AUDIO_SAMPLE_RATE)


def live_chunks(target=None, record=None):
    command = system_state._audio_command(target)
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    chunk_bytes = CHUNK_SAMPLES * 2
    recorder = Recorder(record) if record else None
    try:
        while True:
            data = process.stdout.read(chunk_bytes)
            if not data:
                return
            if recorder is not None:
                recorder.write(data)
            yield system_state._unpack_s16(data)
    finally:
        try:
            process.terminate()
        except OSError:
            pass
        if recorder is not None:
            recorder.close()


def load_config(path):
    config = OverlayConfig()
    if not path:
        return config
    try:
        parser = configparser.ConfigParser(interpolation=None)
        with open(path, encoding="utf-8", errors="replace") as handle:
            parser.read_file(handle)
        mapping = dict(parser.items("steamos-wled"))
    except (OSError, configparser.Error) as exc:
        print("cannot read %s (%s); using built-in defaults" % (path, exc),
              file=sys.stderr)
        return config
    try:
        floor = float(mapping.get("audio_level_floor",
                                  config.audio_level_floor))
        ceiling = float(mapping.get("audio_level_ceiling",
                                    config.audio_level_ceiling))
    except (TypeError, ValueError):
        floor, ceiling = config.audio_level_floor, config.audio_level_ceiling
    if ceiling <= floor + MINIMUM_DB_SPAN:
        # Same guard as the bridge: a window narrower than this leaves the
        # meter stuck at either end.
        mapping["audio_level_ceiling"] = str(floor + MINIMUM_DB_SPAN)
    return OverlayConfig.from_mapping(mapping)


def build_monitor(config, clock=None, num_leds=17):
    # The real overlay manager, not a stand-in: the preview has to come from
    # the same renderer (and the same hue phase, beat envelope and release
    # timing) as the strip, or tuning against it teaches the wrong reflexes.
    overlays = OverlayManager(num_leds, config, clock=clock or time.monotonic)
    # ``audio_enabled`` is the saved on/off switch; a probe that showed a
    # black strip because the feature is off would be useless for tuning it.
    config.audio_enabled = True
    return system_state.AudioMonitor(
        overlays,
        detect=lambda: "probe",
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
        clock=clock,
    )


def strip_frame(monitor, config, num_leds):
    """The frame the bridge would send for the chunk just analysed."""
    frame = monitor.overlays.compose()
    if frame is None:
        # No layer owns the strip: the bridge shows the last Steam frame,
        # and the probe has no Steam frame to show.
        return [BLACK] * max(num_leds, 0)
    return frame


def describe(monitor, config, num_leds):
    # Post-AGC, smoothed bands: what ``update_audio`` actually receives.
    bands = monitor.analyser.smoothed if monitor.analyser else None
    frame = strip_frame(monitor, config, num_leds)
    line = "%s %s %s" % (level_meter(monitor.level), band_meter(bands),
                         strip_meter(frame))
    if config.audio_mode == "bass":
        line += "  BASS %.2f" % monitor.bass
    if monitor.last_beat > 0:
        line += "  BEAT %.2f" % monitor.last_beat
    return line


def header(config, demo):
    """One block that says what is being shown and where it comes from."""
    lines = []
    lines.append("source: %s" % ("synthesised click track" if demo
                                 else "default sink (whatever is playing)"))
    if not demo:
        lines.append("capture: %s" % " ".join(system_state._audio_command()))
    lines.append("mode  : %s" % config.audio_mode)
    if config.audio_mode == "bass":
        lines.append("bass  : threshold %.2f | adapt %.1fs | release %.2fs"
                     % (config.audio_bass_threshold, config.audio_bass_adapt,
                        config.audio_bass_release))
    else:
        lines.append("level : window %.0f..%.0f dB | agc %s | beat %s"
                     % (config.audio_level_floor, config.audio_level_ceiling,
                        config.spectrum_agc,
                        "on" if config.beat_flash else "off"))
    lines.append("")
    lines.append("  time   level meter       16 bands         "
                 "what the strip would show")
    return "\n".join(lines)


class Summary(object):
    """Running statistics, so two tracks can be compared as numbers.

    Eyeballing a scrolling table cannot tell "this song is quieter" from
    "my capture is wrong"; a summary line can.
    """

    def __init__(self, bands=system_state.SPECTRUM_BANDS):
        self.frames = 0
        self.level_sum = 0.0
        self.level_min = 1.0
        self.level_max = 0.0
        self.band_sum = [0.0] * bands
        self.beats = 0
        self.bass_max = 0.0
        self.bass_sum = 0.0
        self.period = None

    def add(self, monitor):
        self.frames += 1
        self.level_sum += monitor.level
        self.level_min = min(self.level_min, monitor.level)
        self.level_max = max(self.level_max, monitor.level)
        bands = monitor.analyser.raw if monitor.analyser else None
        if bands:
            for index, value in enumerate(bands[:len(self.band_sum)]):
                self.band_sum[index] += value
        if monitor.last_beat > 0:
            self.beats += 1
        grid = monitor.onset.last_grid
        if grid is not None:
            self.period = grid.period
        self.bass_sum += monitor.bass
        self.bass_max = max(self.bass_max, monitor.bass)

    def report(self):
        if not self.frames:
            return "no audio received"
        seconds = self.frames * system_state.AUDIO_CHUNK_SECONDS
        bands = [value / self.frames for value in self.band_sum]
        loud = sum(1 for value in bands if value > 0.5)
        active = [value for value in bands if value > 0.05]
        parts = [
            "audio %.1f s" % seconds,
            "level mean %.2f (%.2f-%.2f)" % (
                self.level_sum / self.frames, self.level_min, self.level_max),
            "bands mean %.2f, %d/%d above half" % (
                sum(bands) / len(bands), loud, len(bands)),
            "loud bands spread %s" % ("flat" if len(active) > 10 else
                                      "peaky" if active else "silent"),
            "beats %.1f/s" % (self.beats / seconds if seconds else 0.0),
            "tempo %s" % ("%.0f BPM" % (60.0 / self.period)
                          if self.period else "not locked"),
            "bass gate mean %.2f max %.2f" % (
                self.bass_sum / self.frames, self.bass_max),
        ]
        return " | ".join(parts) + "\n" + self.diagnosis(seconds, bands, active)

    def diagnosis(self, seconds, bands, active):
        """Say out loud what the numbers mean, when they mean trouble."""
        notes = []
        rate = self.beats / seconds if seconds else 0.0
        ceiling = 1.0 / max(onset.REFACTORY_SECONDS, 0.01)
        contrast = (max(bands) - sum(bands) / len(bands)) if bands else 0.0
        flat = len(active) > 13 and contrast < 0.2
        if self.level_max < 0.05:
            notes.append("the input is silent: check that the music reaches "
                         "the default output (wpctl status)")
        if flat:
            notes.append("the spectrum is flat across every band: that is "
                         "noise, a fan, or a microphone, not a song "
                         "(beats %.1f/s at best %.1f/s)" % (rate, ceiling))
        elif rate >= 0.8 * ceiling:
            notes.append("every chunk is being called a beat (%.1f/s of "
                         "%.1f/s): if this music has no drums, the capture "
                         "is probably noise" % (rate, ceiling))
        if not notes and self.bass_max < 0.02 and contrast < 0.35:
            notes.append("no low-end transients at all: if this is dance "
                         "music, the capture is not reaching the bass")
        return ("  -> " + "\n  -> ".join(notes)) if notes else "  -> looks like real music"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Show the audio levels the LED overlay would render",
        epilog=(
            "examples:\n"
            "  led_audio_probe.py --demo\n"
            "      built-in click track, works with no audio and no Steam\n"
            "  led_audio_probe.py\n"
            "      live: your default output, run it in Desktop Mode\n"
            "  led_audio_probe.py --config /etc/steamos-wled.conf --mode bass\n"
            "      judge the installed settings, forcing the bass mode\n"
            "  led_audio_probe.py --demo --mode spectrum --leds 34\n"
            "      preview a 34 LED strip without touching the hardware\n"
            "  led_audio_probe.py --record /tmp/heard.wav\n"
            "      live, and save what the analyser hears so you can listen\n"
            "      to it (is it the music, or just the microphone?)\n"
            "\n"
            "The tool only reads audio; it never sends anything to the "
            "strip, so the running service keeps working.\n"
            "Ctrl-C stops it.\n"),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--demo", action="store_true",
                        help="use a synthesised click track")
    parser.add_argument("--config", default=None,
                        help="bridge config to read settings from")
    parser.add_argument("--mode", default=None,
                        choices=("gradient", "solid", "pulse", "spectrum",
                                 "bass"),
                        help="override audio_mode")
    parser.add_argument("--leds", type=int, default=17,
                        help="strip length to draw (default 17)")
    parser.add_argument("--frames", type=int, default=0,
                        help="stop after N chunks (0 = run until Ctrl-C)")
    parser.add_argument("--record", default=None, metavar="FILE",
                        help="also write what the analyser hears to a WAV "
                             "file, so you can listen to it")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.mode:
        config.audio_mode = args.mode
    # The demo runs as fast as the CPU allows, so it needs a synthetic
    # clock; a real one would put every hit inside the refractory period.
    tempo = [0.0]
    clock = (lambda: tempo[0]) if args.demo else None
    monitor = build_monitor(config, clock=clock, num_leds=args.leds)

    print(header(config, args.demo))
    chunks = demo_chunks() if args.demo else live_chunks(record=args.record)
    summary = Summary()
    try:
        for index, samples in enumerate(chunks):
            if args.frames and index >= args.frames:
                break
            tempo[0] = index * system_state.AUDIO_CHUNK_SECONDS
            monitor._process(samples)
            summary.add(monitor)
            print("%6.2fs %s" % (index * system_state.AUDIO_CHUNK_SECONDS,
                                 describe(monitor, config, args.leds)))
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print("audio capture unavailable (%s); try --demo" % exc,
              file=sys.stderr)
        return 1
    print("")
    print("summary: " + summary.report())
    return 0


if __name__ == "__main__":
    sys.exit(main())
