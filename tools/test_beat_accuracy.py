#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Tests for the beat-accuracy harness and the detector it measures."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "tools"))

import beat_accuracy as bench  # noqa: E402


def exact(times):
    return [(moment, 0.8) for moment in times]


class ScoreTests(unittest.TestCase):
    def test_perfect_match(self):
        result = bench.score(exact([0.5, 1.0, 1.5]), [0.5, 1.0, 1.5])
        self.assertEqual(result["matched"], 3)
        self.assertEqual(result["precision"], 1.0)
        self.assertEqual(result["recall"], 1.0)
        self.assertEqual(result["mean_error"], 0.0)

    def test_extra_and_missed_are_separate(self):
        result = bench.score(exact([0.5, 1.5]), [0.5, 1.0], warmup=0.0)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["extras"], 1)
        self.assertEqual(len(result["missed"]), 1)
        self.assertAlmostEqual(result["precision"], 0.5)
        self.assertAlmostEqual(result["recall"], 0.5)

    def test_detections_within_tolerance_count(self):
        result = bench.score(exact([0.53]), [0.5])
        self.assertEqual(result["matched"], 1)
        self.assertAlmostEqual(result["mean_error"], 30.0, places=3)

    def test_track_start_is_not_a_false_positive(self):
        result = bench.score(exact([0.0, 0.5]), [0.5], warmup=0.15)
        self.assertEqual(result["extras"], 0)
        self.assertEqual(result["opens"], 1)
        self.assertEqual(result["precision"], 1.0)

    def test_no_detections_at_all(self):
        result = bench.score([], [0.5, 1.0])
        self.assertEqual(result["recall"], 0.0)
        self.assertEqual(len(result["missed"]), 2)

    def test_expected_hits_before_the_warmup_are_not_scored(self):
        result = bench.score(exact([0.5, 1.2]), [0.1, 0.5, 1.2], warmup=0.15)
        self.assertEqual(result["expected"], 2)
        self.assertEqual(result["recall"], 1.0)
        self.assertEqual(result["missed"], [])

    def test_bonus_hits_are_reported_but_not_penalised(self):
        # A snare hit at 0.4 is a real drum, just not a low-end one.
        result = bench.score(exact([0.5, 0.4]), [0.5], bonus=[0.4])
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["bonus"], 1)
        self.assertEqual(result["extras"], 0)
        self.assertEqual(result["precision"], 1.0)


class ScenarioTests(unittest.TestCase):
    def test_bass_line_is_part_of_the_ground_truth(self):
        _, expected, silent = bench.scenario("x", 2.0, bpm=120, bass=0.5)
        self.assertFalse(silent)
        # Kick on the beat plus the offbeat bass note (half a beat later,
        # so the interval follows the tempo).
        self.assertTrue(any(abs(moment - 0.1) < 1e-6 for moment in expected))
        self.assertTrue(any(abs(moment - 0.35) < 1e-6 for moment in expected))

    def test_silent_scenarios_have_no_expected_hits(self):
        for options in (dict(pad=0.1), dict(drone=0.3), dict(noise=0.3)):
            with self.subTest(options=options):
                _, expected, silent = bench.scenario("x", 1.0, **options)
                self.assertTrue(silent)
                self.assertEqual(expected, [])


class GrooveTests(unittest.TestCase):
    def test_groove_reports_kicks_snares_and_bass(self):
        chunks, parts = bench.groove(2.0, bpm=120, kicks=[0, 2], snares=[1],
                                     bass=0.4)
        self.assertTrue(chunks)
        self.assertTrue(parts["kicks"])
        self.assertTrue(parts["snares"])
        self.assertTrue(parts["bass"])
        # The bass note sits half a beat after each kick, whatever the tempo.
        self.assertAlmostEqual(parts["bass"][0] - parts["kicks"][0], 0.25)

    def test_bar_length_follows_the_time_signature(self):
        _, parts = bench.groove(4.0, bpm=120, kicks=[0], bar_beats=3)
        gaps = [b - a for a, b in zip(parts["kicks"], parts["kicks"][1:])]
        self.assertAlmostEqual(gaps[0], 1.5)      # 3 beats at 120 BPM


class DetectorRegressionTests(unittest.TestCase):
    """Cheap end-to-end checks so the detector cannot silently regress."""

    def run_scenario(self, seconds=4.0, legacy=False, **options):
        chunks, expected, _ = bench.scenario("x", seconds, **options)
        detections, _ = bench.run(chunks, legacy=legacy)
        return bench.score(detections, expected)

    def test_a_compressed_master_is_detected(self):
        """The case the level-ratio gate could not see at all.

        A compressor pins the low end, so its level barely moves between
        chunks; only the shape of the spectrum changes on a hit.
        """
        result = self.run_scenario(seconds=8.0, bpm=124, pinned=0.55)
        self.assertGreaterEqual(result["recall"], 0.9)
        self.assertGreaterEqual(result["precision"], 0.9)

    def test_the_new_detector_beats_the_old_one_on_a_compressed_master(self):
        chunks, expected, _ = bench.scenario("x", 8.0, bpm=120, pinned=0.5,
                                             bass=0.3)
        old, _ = bench.run(chunks, legacy=True)
        new, _ = bench.run(chunks)
        self.assertLess(bench.score(old, expected)["recall"], 0.8)
        self.assertGreater(bench.score(new, expected)["recall"], 0.9)

    def test_the_new_detector_is_not_worse_on_any_real_groove(self):
        """The rewrite has to earn its place: same audio, same scoring."""
        for name, options in bench.GROOVES:
            with self.subTest(groove=name):
                chunks, parts = bench.groove(4.0, **options)
                expected = parts["kicks"] + parts["bass"]
                old, _ = bench.run(chunks, legacy=True)
                new, _ = bench.run(chunks)
                before = bench.score(old, expected, warmup=0.15,
                                     bonus=parts["snares"])
                after = bench.score(new, expected, warmup=0.15,
                                    bonus=parts["snares"])
                self.assertGreaterEqual(after["recall"],
                                        before["recall"] - 0.05)
                self.assertLessEqual(after["extras"], before["extras"] + 1)

    def run_groove(self, **options):
        chunks, parts = bench.groove(4.0, **options)
        detections, _ = bench.run(chunks)
        return bench.score(detections, parts["kicks"] + parts["bass"],
                           warmup=0.15, bonus=parts["snares"])

    def test_kick_track_is_detected_reliably(self):
        result = self.run_scenario(bpm=120)
        self.assertGreaterEqual(result["recall"], 0.9)
        self.assertGreaterEqual(result["precision"], 0.9)
        self.assertLess(abs(result["mean_error"]), 40.0)

    def test_kick_with_noise_floor_is_still_detected(self):
        result = self.run_scenario(bpm=120, noise=0.03)
        self.assertGreaterEqual(result["recall"], 0.9)

    def test_ambient_pads_do_not_produce_beats(self):
        result = self.run_scenario(pad=0.12)
        self.assertEqual(result["extras"], 0)

    def test_white_noise_does_not_produce_beats(self):
        result = self.run_scenario(noise=0.35)
        self.assertEqual(result["extras"], 0)

    def test_held_notes_do_not_produce_beats(self):
        # 50 Hz is one cycle per chunk and cannot ripple; 60 and 82 Hz are
        # not, and used to fire at the refractory limit (5.5 beats/s).
        for frequency in (60.0, 82.0, 110.0):
            with self.subTest(frequency=frequency):
                result = self.run_scenario(drone=0.30,
                                           drone_hz=frequency)
                self.assertEqual(result["extras"], 0)

    def test_kick_over_a_held_note_is_still_detected(self):
        result = self.run_scenario(bpm=128, drone=0.30, drone_hz=60.0)
        self.assertGreaterEqual(result["recall"], 0.9)
        self.assertGreaterEqual(result["precision"], 0.9)

    def test_house_groove(self):
        result = self.run_groove(bpm=124, kicks=[0, 1, 2, 3],
                                 hats_per_beat=2, bass=0.5, pad=0.08)
        self.assertGreaterEqual(result["recall"], 0.9)
        self.assertGreaterEqual(result["precision"], 0.9)

    def test_waltz_groove(self):
        result = self.run_groove(bpm=90, kicks=[0], snares=[1, 2],
                                 bar_beats=3, hats_per_beat=2, bass=0.3)
        self.assertGreaterEqual(result["recall"], 0.9)

    def test_quiet_master_is_still_detected(self):
        result = self.run_groove(bpm=120, kicks=[0, 1, 2, 3], bass=0.4,
                                 gain=0.12)
        self.assertGreaterEqual(result["recall"], 0.9)

    def test_vinyl_noise_bed_keeps_most_of_the_hits(self):
        result = self.run_groove(bpm=80, kicks=[0, 2], snares=[1, 3],
                                 hats_per_beat=2, pink=0.10, bass=0.35)
        # Known limit: recall stays high, a few hiss swells also flash.
        self.assertGreaterEqual(result["recall"], 0.8)


if __name__ == "__main__":
    unittest.main()
