#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
"""Unit tests for the onset detector and its beat grid.

The end-to-end behaviour is covered by tools/beat_accuracy.py; these tests
pin the individual published algorithms so a change to one of them fails
here, with a name, instead of only shifting a score in the harness.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))

import onset  # noqa: E402

BANDS = 16
FRAME = 0.02


QUIET_DB = -45.0
HIT_DB = -25.0


def pulse_train(period, seconds, strength=HIT_DB, length=0.04):
    """Band vectors (dBFS) for a kick-like hit every ``period`` seconds."""
    frames = int(round(seconds / FRAME))
    out = []
    for index in range(frames):
        moment = index * FRAME
        phase = moment % period
        bands = [strength if phase < length else QUIET_DB] * BANDS
        out.append(bands)
    return out


class BandWeightTests(unittest.TestCase):
    def test_the_weights_only_cover_the_low_end(self):
        weights = onset.band_weights(BANDS)
        self.assertAlmostEqual(sum(weights), 1.0)
        self.assertEqual(weights[0], max(weights))
        for index in range(onset.LOW_BANDS + 1, BANDS):
            self.assertEqual(weights[index], 0.0)

    def test_no_bands_yields_no_weights(self):
        self.assertEqual(onset.band_weights(0), [])


class MaxFilterTests(unittest.TestCase):
    def test_a_lone_bin_lifts_its_neighbours(self):
        filtered = onset.max_filter([0.0, 0.0, 1.0, 0.0, 0.0])
        self.assertEqual(filtered, [0.0, 1.0, 1.0, 1.0, 0.0])

    def test_the_edges_are_clipped(self):
        self.assertEqual(onset.max_filter([1.0, 0.0]), [1.0, 1.0])


class OnsetFunctionTests(unittest.TestCase):
    def test_a_step_is_an_onset(self):
        weights = onset.band_weights(BANDS)
        previous = [-40.0] * BANDS
        strength = onset.onset_function([-20.0] * BANDS, previous, weights)
        self.assertGreater(strength, 0.5)
        # The smoothing follows the new level.
        self.assertGreater(previous[0], -40.0)

    def test_a_settled_level_is_not_an_onset(self):
        weights = onset.band_weights(BANDS)
        previous = [-20.0] * BANDS
        self.assertEqual(onset.onset_function([-20.0] * BANDS, previous,
                                              weights), 0.0)

    def test_a_falling_level_is_not_an_onset(self):
        weights = onset.band_weights(BANDS)
        previous = [-20.0] * BANDS
        self.assertEqual(onset.onset_function([-40.0] * BANDS, previous,
                                              weights), 0.0)

    def test_a_steady_tone_scores_near_zero(self):
        """The ripple of a held note must not read as a drum."""
        weights = onset.band_weights(BANDS)
        previous = [-30.0] * BANDS
        values = [onset.onset_function(
                      [-30.0 + 0.2 * (index % 3)] * BANDS, previous, weights)
                  for index in range(30)]
        self.assertEqual(max(values), 0.0)


class TrackBeatsTests(unittest.TestCase):
    def make(self, period, seconds=8.0):
        times = [index * FRAME for index in range(int(seconds / FRAME))]
        values = [1.0 if (index * FRAME) % period < FRAME else 0.0
                  for index in range(len(times))]
        return times, values

    def test_a_steady_pulse_is_tracked(self):
        times, values = self.make(0.5)
        grid = onset.track_beats(times, values, FRAME)
        self.assertIsNotNone(grid)
        self.assertAlmostEqual(grid.period, 0.5, places=2)

    def test_the_phase_lands_on_the_hits(self):
        times, values = self.make(0.5)
        grid = onset.track_beats(times, values, FRAME)
        self.assertLess(abs(grid.offset(2.5)), FRAME)

    def test_predictions_continue_the_grid(self):
        times, values = self.make(0.5)
        grid = onset.track_beats(times, values, FRAME)
        predicted = grid.predict_after(times[-1], count=2)
        gaps = [later - earlier for earlier, later in zip(predicted,
                                                         predicted[1:])]
        for gap in gaps:
            self.assertAlmostEqual(gap, 0.5, places=2)

    def test_silence_has_no_grid(self):
        times = [index * FRAME for index in range(400)]
        self.assertIsNone(onset.track_beats(times, [0.0] * 400, FRAME))

    def test_too_little_history_has_no_grid(self):
        times = [index * FRAME for index in range(10)]
        self.assertIsNone(onset.track_beats(times, [1.0] * 10, FRAME))


class OnsetDetectorTests(unittest.TestCase):
    def feed(self, detector, chunks, clarity=1.0, enabled=True):
        hits = []
        for index, bands in enumerate(chunks):
            moment = index * FRAME
            if detector.push(bands, moment, clarity=clarity,
                             enabled=enabled) > 0.0:
                hits.append(moment)
        return hits

    def test_hits_are_reported_near_the_kicks(self):
        hits = self.feed(onset.OnsetDetector(FRAME, BANDS, 1.35),
                         pulse_train(0.5, 4.0))
        self.assertGreaterEqual(len(hits), 6)
        for moment in hits:
            phase = moment % 0.5
            self.assertLess(min(phase, 0.5 - phase), 0.05)

    def test_the_switch_off_means_silence(self):
        detector = onset.OnsetDetector(FRAME, BANDS, 1.35)
        hits = self.feed(detector, pulse_train(0.5, 2.0), enabled=False)
        self.assertEqual(hits, [])

    def test_a_flat_spectrum_is_refused(self):
        """White noise comes back from the noise guard as low clarity."""
        hits = self.feed(onset.OnsetDetector(FRAME, BANDS, 3.0),
                         pulse_train(0.5, 2.0), clarity=0.1)
        self.assertEqual(hits, [])

    def test_sensitivity_is_proportional(self):
        """A bigger number flashes more: a weak hit needs a loose gate."""
        # A 2 dB step: the strict end of the knob misses it, the loose end
        # catches it. A bigger step is found by both.
        weak = [[-28.0] * BANDS if (index * FRAME) % 0.5 < FRAME
                else [-30.0] * BANDS for index in range(200)]
        strict = self.feed(onset.OnsetDetector(FRAME, BANDS, 1.05), weak)
        loose = self.feed(onset.OnsetDetector(FRAME, BANDS, 3.0), weak)
        self.assertGreater(len(loose), len(strict))
        self.assertGreaterEqual(len(loose), 3)

    def test_one_hit_does_not_fire_twice(self):
        """Two adjacent frames of the same hit are one flash."""
        chunks = [[0.05] * BANDS if (index % 2) else [0.6] * BANDS
                  for index in range(100)]
        hits = self.feed(onset.OnsetDetector(FRAME, BANDS, 1.35), chunks)
        gaps = [later - earlier for earlier, later in zip(hits, hits[1:])]
        for gap in gaps:
            self.assertGreaterEqual(gap, onset.GRID_MIN_REFRACTORY)

    def test_a_new_sensitivity_is_picked_up(self):
        detector = onset.OnsetDetector(FRAME, BANDS, 1.05)
        detector.set_sensitivity(3.0)
        self.assertAlmostEqual(detector._picker.delta(),
                               onset.DELTA_SENSITIVE, places=6)


if __name__ == "__main__":
    unittest.main()
