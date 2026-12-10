#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""beat_accuracy.py - measure how well the beat detector really works

"it feels like it flashes at random" is impossible to argue with, so this
runs the real analysis chain over synthesised tracks whose kick times are
known exactly, then reports precision, recall, timing error and how the
false positives are distributed.

    python3 tools/beat_accuracy.py
    python3 tools/beat_accuracy.py --bpm 128 --verbose
    python3 tools/beat_accuracy.py --scenario "kick+noise"

Each scenario is 8 s of audio (unless --seconds says otherwise) and is fed
to ``AudioMonitor`` exactly the way the bridge feeds it: 20 ms chunks with
a clock that advances in real time, so the refractory period, the flux
floor and the noise rejection are all exercised.
"""

import argparse
import collections
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))

import system_state  # noqa: E402

RATE = system_state.AUDIO_SAMPLE_RATE
CHUNK = int(RATE * system_state.AUDIO_CHUNK_SECONDS)
TOLERANCE = 0.08          # a hit counts when it lands within +/- 80 ms


class Collector(object):
    """Minimal overlay sink: the detector only needs update_audio()."""

    def __init__(self):
        self.levels = []
        self.bass_levels = []
        self.bass = []
        self.clarity = []
        self.beats = []

    def update_audio(self, level, peak=0.0, now=None, spectrum=None,
                     beat=0.0, bass=None, bass_level=None, clarity=None,
                     input_db=None):
        self.levels.append(level)
        self.bass.append(bass)
        self.bass_levels.append(bass_level)
        self.clarity.append(clarity)
        self.beats.append(beat)


def synth(seconds, kick_times, *, bass=None, pad=None, hats=None,
          noise=0.0, drone=None, drone_hz=50.0, pink=None, brown=None,
          pinned=0.0, bass_offset=0.24, seed=1):
    """Build one mono track as a list of 20 ms chunks.

    Everything is additive and normalised only by clipping, so a "loud"
    track really is louder rather than just different. ``pink``/``brown``
    add 1/f and 1/f^2 noise, which is what a rain or waterfall recording
    actually looks like (plain white noise is the easy case).
    """
    rng = random.Random(seed)
    total = int(seconds * RATE)
    samples = [0.0] * total
    for index in range(total):
        samples[index] += noise * rng.uniform(-1.0, 1.0)
    if pink:
        rows = 16
        values = [rng.uniform(-1.0, 1.0) for _ in range(rows)]
        running = sum(values)
        for index in range(total):
            for row in range(rows):
                if index % (1 << row) == 0:
                    running -= values[row]
                    values[row] = rng.uniform(-1.0, 1.0)
                    running += values[row]
            samples[index] += pink * (running / rows) * 3.0
    if brown:
        state = 0.0
        for index in range(total):
            state = 0.995 * state + 0.02 * rng.uniform(-1.0, 1.0)
            samples[index] += brown * state * 8.0
    if drone:
        for index in range(total):
            moment = index / RATE
            samples[index] += drone * math.sin(
                2 * math.pi * drone_hz * moment)
    if pinned:
        # A master-bus compressor pins the low end: its level barely moves,
        # so a "how far did the level rise" gate finds nothing at all. What
        # does change is the spectrum, which is what an onset function is
        # for. Each beat adds a thump one band below the bed.
        for index in range(total):
            samples[index] += pinned * math.sin(2 * math.pi * 60.0 * index / RATE)
        for start in kick_times:
            begin = int(max(0.0, start) * RATE)
            for offset in range(int(0.09 * RATE)):
                index = begin + offset
                if index >= total:
                    break
                moment = offset / RATE
                samples[index] += pinned * 0.45 * math.exp(
                    -moment / 0.03) * math.sin(2 * math.pi * 46.0 * moment)
    if pad:
        for index in range(total):
            moment = index / RATE
            swell = 0.5 + 0.5 * math.sin(2 * math.pi * moment / 6.0)
            samples[index] += pad * swell * math.sin(
                2 * math.pi * 220.0 * moment)
            samples[index] += pad * 0.8 * swell * math.sin(
                2 * math.pi * 330.0 * moment)
    if bass:
        for start in kick_times:
            begin = int(max(0.0, start + bass_offset) * RATE)
            for offset in range(int(0.20 * RATE)):
                index = begin + offset
                if index >= total:
                    break
                moment = offset / RATE
                samples[index] += bass * math.exp(-moment / 0.12) * math.sin(
                    2 * math.pi * 82.0 * moment)
    if hats:
        for start in kick_times:
            begin = int(max(0.0, start + 0.12) * RATE)
            for offset in range(int(0.03 * RATE)):
                index = begin + offset
                if index >= total:
                    break
                moment = offset / RATE
                samples[index] += hats * math.exp(-moment / 0.008) * (
                    rng.uniform(-1.0, 1.0))
    for start in kick_times:
        begin = int(max(0.0, start) * RATE)
        for offset in range(int(0.16 * RATE)):
            index = begin + offset
            if index >= total:
                break
            moment = offset / RATE
            samples[index] += 0.85 * math.exp(-moment / 0.05) * math.sin(
                2 * math.pi * 58.0 * moment)
    chunks = []
    for start in range(0, total, CHUNK):
        block = samples[start:start + CHUNK]
        chunks.append([int(max(-1.0, min(1.0, value)) * 32767)
                       for value in block])
    return chunks


def grid(bpm, seconds, offset=0.1):
    interval = 60.0 / bpm
    return [offset + index * interval
            for index in range(int((seconds - offset) / interval) + 1)]


def beat_grid(bpm, seconds, offsets, bar_beats=4, offset=0.1):
    """Times of ``offsets`` (in beats) repeated every bar."""
    beat = 60.0 / bpm
    bar = beat * bar_beats
    times = []
    index = 0
    while True:
        start = offset + index * bar
        if start >= seconds:
            break
        for position in offsets:
            moment = start + position * beat
            if moment < seconds:
                times.append(moment)
        index += 1
    return times


def groove(seconds, bpm, kicks, snares=(), hats_per_beat=2, bar_beats=4,
           kick_gain=0.85, kick_hz=58.0, sub=None, bass=None, pad=None,
           noise=0.0, pink=None, snare_gain=0.35, hat_gain=0.12,
           gain=1.0, clip=1.0, seed=3):
    """A slightly more musical track: kick/snare/hat patterns in beats.

    ``kicks`` and ``snares`` are positions in beats inside a bar, which is
    enough to describe house, boom-bap, half-time, DnB and 3/4 patterns
    without pulling in a real sampler.
    """
    rng = random.Random(seed)
    total = int(seconds * RATE)
    samples = [0.0] * total
    if noise:
        for index in range(total):
            samples[index] += noise * rng.uniform(-1.0, 1.0)
    if pink:
        rows = 16
        values = [rng.uniform(-1.0, 1.0) for _ in range(rows)]
        running = sum(values)
        for index in range(total):
            for row in range(rows):
                if index % (1 << row) == 0:
                    running -= values[row]
                    values[row] = rng.uniform(-1.0, 1.0)
                    running += values[row]
            samples[index] += pink * (running / rows) * 3.0
    if sub:
        for index in range(total):
            samples[index] += sub * math.sin(2 * math.pi * 48.0 * index / RATE)
    if pad:
        for index in range(total):
            moment = index / RATE
            swell = 0.5 + 0.5 * math.sin(2 * math.pi * moment / 6.0)
            samples[index] += pad * swell * (
                math.sin(2 * math.pi * 220.0 * moment)
                + 0.7 * math.sin(2 * math.pi * 330.0 * moment))
    kick_times = beat_grid(bpm, seconds, kicks, bar_beats)
    snare_times = beat_grid(bpm, seconds, snares, bar_beats)
    hat_times = beat_grid(
        bpm, seconds,
        [index / float(hats_per_beat) for index in
         range(int(bar_beats * hats_per_beat))], bar_beats)
    for start in kick_times:
        begin = int(max(0.0, start) * RATE)
        for offset in range(int(0.16 * RATE)):
            index = begin + offset
            if index >= total:
                break
            moment = offset / RATE
            samples[index] += kick_gain * math.exp(-moment / 0.05) * math.sin(
                2 * math.pi * kick_hz * moment)
    for start in snare_times:
        begin = int(max(0.0, start) * RATE)
        for offset in range(int(0.09 * RATE)):
            index = begin + offset
            if index >= total:
                break
            moment = offset / RATE
            samples[index] += snare_gain * math.exp(-moment / 0.03) * (
                rng.uniform(-1.0, 1.0))
    for start in hat_times:
        begin = int(max(0.0, start) * RATE)
        for offset in range(int(0.02 * RATE)):
            index = begin + offset
            if index >= total:
                break
            moment = offset / RATE
            samples[index] += hat_gain * math.exp(-moment / 0.006) * (
                rng.uniform(-1.0, 1.0))
    if bass:
        for start in kick_times:
            begin = int(max(0.0, start + 0.5 * 60.0 / bpm) * RATE)
            for offset in range(int(0.18 * RATE)):
                index = begin + offset
                if index >= total:
                    break
                moment = offset / RATE
                samples[index] += bass * math.exp(-moment / 0.1) * math.sin(
                    2 * math.pi * 82.0 * moment)
    chunks = []
    for start in range(0, total, CHUNK):
        block = samples[start:start + CHUNK]
        out = []
        for value in block:
            value *= gain
            if clip < 1.0:
                value = max(-clip, min(clip, value))
            out.append(int(max(-1.0, min(1.0, value)) * 32767))
        chunks.append(out)
    parts = {
        "kicks": kick_times,
        "snares": snare_times,
        "bass": [start + 0.5 * 60.0 / bpm for start in kick_times] if bass else [],
    }
    return chunks, parts


def scenario(name, seconds, bpm=None, **kwargs):
    """Returns (chunks, expected beat times, expected silence).

    A bass line adds a second pulse per beat (the offbeat note), which is
    a genuine hit the strip should follow, so it belongs in the ground
    truth rather than in the false positives.
    """
    if bpm is None:
        kicks = []
        offset = 0.24
    else:
        kicks = grid(bpm, seconds)
        offset = 0.5 * 60.0 / bpm      # the offbeat bass note
    expected = list(kicks)
    if kwargs.get("bass"):
        expected += [moment + offset for moment in kicks
                     if moment + offset < seconds]
        expected.sort()
    kwargs.setdefault("bass_offset", offset)
    return synth(seconds, kicks, **kwargs), expected, not expected


class LegacyMonitor(system_state.AudioMonitor):
    """The detector this project shipped before the onset rewrite.

    It lives here, and only here, so a change under ``bridge/`` can be
    compared against the numbers it replaced: the same audio, the same
    scoring, run through both. It is the low-end energy gate: a hit has to
    rise 25 % above the last 100 ms and clear a flux threshold.
    """

    RISE_RATIO = 1.25
    RELATIVE_FLOOR = 0.02
    MIN_FLUX = 0.002
    REFRACTORY = 0.18
    DECAY = 0.90
    MEAN_CHUNKS = 5
    MIN_LEVEL = 0.05

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._previous = 0.0
        self._slow = 0.0
        self._flux = 0.0
        self._history = collections.deque(maxlen=self.MEAN_CHUNKS)
        self._last = -self.REFRACTORY

    def _beat_strength(self, analyser, bass_level, clarity):
        flux = max(0.0, bass_level - self._previous)
        self._previous = bass_level
        self._slow = self._slow * 0.98 + bass_level * 0.02
        self._flux = self._flux * self.DECAY + flux * (1.0 - self.DECAY)
        self._history.append(bass_level)
        recent = sum(self._history) / len(self._history)

        if not self.beat_flash or clarity <= 0.2:
            return 0.0
        if bass_level < self.MIN_LEVEL:
            return 0.0
        if bass_level <= recent * self.RISE_RATIO:
            return 0.0
        threshold = max(self._flux * self.beat_sensitivity,
                        self.RELATIVE_FLOOR * self._slow,
                        self.MIN_FLUX * self._bass_agc
                        * self.beat_sensitivity)
        if flux <= threshold or flux <= 0.0:
            return 0.0
        now = self._clock()
        if now - self._last < self.REFRACTORY:
            return 0.0
        self._last = now
        return min(1.0, flux / (flux + 2.0 * self._flux))


def run(chunks, noise_guard=1.0, legacy=False):
    collector = Collector()
    clock = [0.0]
    monitor_class = LegacyMonitor if legacy else system_state.AudioMonitor
    monitor = monitor_class(collector, detect=lambda: None,
                            spectrum=True, noise_guard=noise_guard,
                            clock=lambda: clock[0])
    detections = []
    for index, chunk in enumerate(chunks):
        clock[0] = index * system_state.AUDIO_CHUNK_SECONDS
        monitor._process(chunk)
        if monitor.last_beat > 0:
            detections.append((clock[0], monitor.last_beat))
    return detections, collector


def score(detections, expected, tolerance=TOLERANCE, warmup=0.0, bonus=()):
    """Match detections to expected hits.

    Detections that match nothing but land inside ``warmup`` are reported
    as "track start": any capture starts somewhere, and a step from silence
    to sound is a real onset even when the track is a drone. Expected hits
    inside ``warmup`` are not scored either — the detector cannot have data
    before its first chunk, so the opening hit of a capture is not a fair
    test.

    ``bonus`` lists times where a hit is musically fine but not a low-end
    event (a snare, say). Those are counted separately and kept out of the
    precision denominator.
    """
    scorable = [want for want in expected if want >= warmup]
    times = [moment for moment, _ in detections]
    used = [False] * len(times)
    errors = []
    missed = []
    for want in scorable:
        best = None
        for index, moment in enumerate(times):
            if used[index]:
                continue
            distance = abs(moment - want)
            if distance <= tolerance and (best is None
                                          or distance < best[0]):
                best = (distance, index)
        if best is None:
            missed.append(want)
        else:
            used[best[1]] = True
            errors.append(times[best[1]] - want)
    matched = len(errors)
    opens = 0
    extras = 0
    bonus_hits = 0
    for index, spare in enumerate(used):
        if spare:
            continue
        moment = times[index]
        if moment < warmup:
            opens += 1
        elif any(abs(moment - near) <= tolerance for near in bonus):
            bonus_hits += 1
        else:
            extras += 1
    scorable_detections = len(times) - opens - bonus_hits
    precision = matched / scorable_detections if scorable_detections else 1.0
    recall = matched / len(scorable) if scorable else 1.0
    return {
        "matched": matched,
        "expected": len(scorable),
        "detections": scorable_detections,
        "opens": opens,
        "bonus": bonus_hits,
        "extras": extras,
        "missed": missed,
        "precision": precision,
        "recall": recall,
        "mean_error": (sum(errors) / len(errors)) * 1000.0 if errors else 0.0,
        "max_error": max((abs(value) for value in errors), default=0.0) * 1000.0,
    }


SCENARIOS = (
    ("kick 90 BPM", dict(bpm=90)),
    ("kick 120 BPM", dict(bpm=120)),
    ("kick 128 BPM", dict(bpm=128)),
    ("kick 140 BPM", dict(bpm=140)),
    ("kick 174 BPM", dict(bpm=174)),
    ("kick+bass 128", dict(bpm=128, bass=0.55)),
    ("kick+pad 120", dict(bpm=120, pad=0.12)),
    ("kick+hats 140", dict(bpm=140, hats=0.12)),
    ("kick+noise 120", dict(bpm=120, noise=0.03)),
    ("kick over drone 128", dict(bpm=128, drone=0.35)),
    ("full mix 128", dict(bpm=128, bass=0.5, pad=0.1, hats=0.1, noise=0.02)),
    # A compressed master: the low end is pinned, so its level barely moves.
    # This is the case the previous level-ratio detector could not see.
    ("compressed master 124", dict(bpm=124, pinned=0.55)),
    ("compressed + hats", dict(bpm=128, pinned=0.5, hats=0.2)),
    ("compressed + bass", dict(bpm=120, pinned=0.5, bass=0.3)),
    ("ambient (no drums)", dict(bpm=None, pad=0.12)),
    ("drone only", dict(bpm=None, drone=0.35)),
    # 50 Hz is exactly one cycle per 20 ms chunk, which hides the ripple in
    # the chunk RMS; these two are not, and used to produce 5.5 false
    # "beats" per second (a drum roll out of a held note).
    ("drone 60 Hz", dict(bpm=None, drone=0.35, drone_hz=60.0)),
    ("held note 82 Hz", dict(bpm=None, drone=0.30, drone_hz=82.0)),
    ("white noise", dict(bpm=None, noise=0.35)),
    ("pink noise (rain)", dict(bpm=None, pink=0.30)),
    ("brown noise (waterfall)", dict(bpm=None, brown=0.35)),
    # Known limit: a loud brown-noise bed fills the low end, so the noise
    # guard (correctly) refuses to believe there is a drum in there. Set
    # audio_noise_guard = 0 to trade noise rejection for beats here.
    ("kick + brown noise*", dict(bpm=128, brown=0.20)),
)

# Real-world grooves: the kick is not always on every beat, and some
# genres put almost nothing in the low end. Each entry is
# (name, {groove kwargs}, extra synth kwargs).
GROOVES = (
    ("house 124", dict(bpm=124, kicks=[0, 1, 2, 3], hats_per_beat=2,
                       bass=0.5, pad=0.08)),
    ("techno 132", dict(bpm=132, kicks=[0, 1, 2, 3], hats_per_beat=4,
                        sub=0.25, pad=0.06)),
    ("trance 138", dict(bpm=138, kicks=[0, 1, 2, 3], hats_per_beat=2,
                        bass=0.45, pad=0.14)),
    ("dubstep half-time 140", dict(bpm=140, kicks=[0], snares=[2],
                                   hats_per_beat=2, sub=0.35)),
    ("drum&bass 174", dict(bpm=174, kicks=[0, 1.5], snares=[1, 3],
                           hats_per_beat=4, sub=0.2)),
    ("boom-bap 90", dict(bpm=90, kicks=[0, 1.5, 2.75], snares=[1, 3],
                         hats_per_beat=2, bass=0.4)),
    ("reggaeton 92", dict(bpm=92, kicks=[0, 1.5, 3], snares=[2],
                          hats_per_beat=2, bass=0.45)),
    ("waltz 3/4 90", dict(bpm=90, kicks=[0], snares=[1, 2], bar_beats=3,
                          hats_per_beat=2, bass=0.3)),
    ("rock 120 (soft kick)", dict(bpm=120, kicks=[0, 2], snares=[1, 3],
                                  hats_per_beat=2, kick_gain=0.35,
                                  kick_hz=90.0, snare_gain=0.5)),
    ("quiet master 120", dict(bpm=120, kicks=[0, 1, 2, 3], bass=0.4,
                              gain=0.12)),
    ("clipped master 128", dict(bpm=128, kicks=[0, 1, 2, 3], bass=0.6,
                                pad=0.12, gain=1.6, clip=0.75)),
    # A sparse kick under a continuous vinyl-hiss bed: the noise guard lets
    # the hits through (91 % recall) but a few hiss swells still flash, so
    # this is a documented limit rather than a pass/fail gate.
    ("lo-fi 80 with vinyl noise*", dict(bpm=80, kicks=[0, 2], snares=[1, 3],
                                        hats_per_beat=2, pink=0.10,
                                        bass=0.35)),
    ("ambient beat 70", dict(bpm=70, kicks=[0], pad=0.16, kick_gain=0.5)),
    ("sparse single kick", dict(bpm=60, kicks=[0], hat_gain=0.0)),
)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Score the beat detector against known kick times")
    parser.add_argument("--seconds", type=float, default=8.0)
    parser.add_argument("--bpm", type=float, default=None,
                        help="only run one tempo")
    parser.add_argument("--scenario", default=None,
                        help="only run scenarios whose name contains this")
    parser.add_argument("--grooves", action="store_true",
                        help="only run the real-world groove set")
    parser.add_argument("--all", action="store_true",
                        help="run both the synthetic and the groove sets")
    parser.add_argument("--verbose", action="store_true",
                        help="print every missed and extra detection")
    parser.add_argument("--warmup", type=float, default=0.15,
                        help="detections this early are the track start, "
                             "not false positives (default 0.15 s)")
    parser.add_argument("--noise-guard", type=float, default=1.0,
                        help="noise rejection strength sent to the monitor "
                             "(0 disables it, 1 is the default)")
    args = parser.parse_args(argv)

    print("%-26s %5s %5s %5s %6s %6s %8s %8s" % (
        "scenario", "want", "got", "ok", "extra", "miss", "prec", "recall"))
    print("-" * 78)
    failures = 0
    ran = 0

    def report(name, result, silent, informational=False):
        nonlocal failures
        print("%-26s %5d %5d %5d %6d %6d %8.2f %8.2f" % (
            name, result["expected"], result["detections"],
            result["matched"], result["extras"],
            len(result["missed"]), result["precision"], result["recall"]))
        if silent:
            ok = result["extras"] == 0
            print("%-26s %s" % ("", "silent track: %s" % (
                "no false beats" if ok else
                "%d false beats" % result["extras"])))
            failures += 0 if ok else 1
            return
        ok = result["recall"] >= 0.9 and result["precision"] >= 0.9
        print("%-26s timing %+.0f ms mean, %.0f ms worst" % (
            "", result["mean_error"], result["max_error"]))
        if informational:
            print("%-26s known limit (see audio_noise_guard)" % "")
            return
        failures += 0 if ok else 1
        if not ok:
            print("%-26s FAILED: recall %.0f%%, precision %.0f%%" % (
                "", result["recall"] * 100, result["precision"] * 100))
        if args.verbose:
            for want in result["missed"]:
                print("%-26s missed at %.2f s" % ("", want))
            if result["extras"]:
                print("%-26s %d extra detection(s)" % ("", result["extras"]))

    if not args.grooves:
        for name, options in SCENARIOS:
            if args.bpm is not None and options.get("bpm") != args.bpm:
                continue
            if args.scenario and args.scenario.lower() not in name.lower():
                continue
            chunks, expected, silent = scenario(name, args.seconds, **options)
            detections, _ = run(chunks, noise_guard=args.noise_guard)
            ran += 1
            report(name, score(detections, expected, warmup=args.warmup),
                   silent, informational=name.endswith("*"))

    if args.grooves or args.all:
        if not args.grooves:
            print("")
            print("real-world grooves")
            print("-" * 78)
        for name, options in GROOVES:
            if args.scenario and args.scenario.lower() not in name.lower():
                continue
            chunks, parts = groove(args.seconds, **options)
            detections, _ = run(chunks, noise_guard=args.noise_guard)
            # Ground truth is the *low-end* hits: kicks and the bass note.
            # A snare has almost no sub energy, so a strip driven by bass
            # cannot see it — those detections are reported but not scored.
            expected = sorted(parts["kicks"] + parts["bass"])
            result = score(detections, expected, warmup=args.warmup,
                           bonus=parts["snares"])
            ran += 1
            report(name, result, silent=False,
                   informational=name.endswith("*"))
            if result["bonus"]:
                print("%-26s %d hit(s) also landed on a snare" % (
                    "", result["bonus"]))

    print("")
    print("%d scenario(s) run, %d outside the 90%%/90%% target"
          % (ran, failures))
    return 0


if __name__ == "__main__":
    sys.exit(main())
