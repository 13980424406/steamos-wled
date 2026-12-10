#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0+
#
# Copyright (C) 2026 Gildas Le Nadan
"""Unit tests for overlays.py.

These cover the arbitration rules that are easy to get subtly wrong and
expensive to debug on real hardware: hysteresis and release timing for
level-driven layers, event expiry, priority between events and states,
and the guarantee that an overlay never replaces the Steam base frame.

Run with:
    cd bridge && python3 -m unittest -v
"""

import unittest

from overlays import (
    EVENT_ACHIEVEMENT,
    EVENT_BOOT,
    EVENT_NOTIFICATION,
    EVENT_RESUME,
    EVENT_SHUTDOWN,
    EVENT_SUSPEND,
    GOVERNING_STEAM,
    MODE_BLEND,
    MODE_IDLE_ONLY,
    MODE_OFF,
    MODE_PREEMPT,
    OverlayConfig,
    OverlayManager,
    STATE_AUDIO,
    STATE_TEMPERATURE,
    FadeOutAnimation,
    FlashAnimation,
    SweepAnimation,
    blend_frames,
    parse_color,
    apply_beat,
    render_bass,
    render_spectrum,
    render_temperature,
    render_vu,
    temperature_color,
)


BASE_RED = [(200, 40, 10)] * 8
BASE_GREEN = [(0, 200, 0)] * 8


def make_manager(mode=MODE_PREEMPT, num_leds=8, **config_values):
    config = OverlayConfig()
    config.mode = mode
    for key, value in config_values.items():
        setattr(config, key, value)
    return OverlayManager(num_leds, config)


class TestConfigParsing(unittest.TestCase):
    def test_strings_from_configparser_are_coerced(self):
        config = OverlayConfig.from_mapping({
            "overlay_over_steam": "false",
            "overlay_blend": "0",
            "notify_overlay": "no",
            "notify_duration": "2.5",
            "notify_color": "10, 20, 30",
            "temp_overlay": "yes",
            "temp_threshold_warm": "60",
            "temp_threshold_hot": "75",
            "temp_hysteresis": "4",
            "audio_mode": "pulse",
            "audio_direction": "rtl",
            "audio_color_low": "1,2,3",
            "resume_color": "9,8,7",
        })
        self.assertEqual(config.mode, MODE_IDLE_ONLY)
        self.assertFalse(config.notify_enabled)
        self.assertAlmostEqual(config.notify_duration, 2.5)
        self.assertEqual(config.notify_color, (10, 20, 30))
        self.assertTrue(config.temp_enabled)
        self.assertEqual(config.temp_hot, 75.0)
        self.assertEqual(config.temp_hysteresis, 4.0)
        self.assertEqual(config.audio_mode, "pulse")
        self.assertEqual(config.audio_direction, "rtl")
        self.assertEqual(config.audio_color_low, (1, 2, 3))
        self.assertEqual(config.resume_color, (9, 8, 7))

    def test_blend_implies_blend_mode_and_gets_a_factor(self):
        config = OverlayConfig.from_mapping({"overlay_blend": "0.4"})
        self.assertEqual(config.mode, MODE_BLEND)
        self.assertAlmostEqual(config.blend, 0.4)

    def test_malformed_values_fall_back_to_defaults(self):
        config = OverlayConfig.from_mapping({
            "notify_duration": "nonsense",
            "notify_color": "red",
            "audio_mode": "sideways",
            "overlay_mode": "wat",
            "temp_threshold_warm": "90",
            "temp_threshold_hot": "70",
        })
        self.assertAlmostEqual(config.notify_duration, 3.5)
        self.assertEqual(config.notify_color, (0, 120, 255))
        self.assertEqual(config.audio_mode, "gradient")
        self.assertIn(config.mode, (MODE_PREEMPT,))
        self.assertGreater(config.temp_hot, config.temp_warm)

    def test_parse_color_accepts_tuple_and_rejects_junk(self):
        self.assertEqual(parse_color((1, 2, 3), (0, 0, 0)), (1, 2, 3))
        self.assertEqual(parse_color("300,-5,9", (0, 0, 0)), (255, 0, 9))
        self.assertEqual(parse_color("junk", (9, 9, 9)), (9, 9, 9))

    def test_hiding_steam_defaults_to_off(self):
        config = OverlayConfig.from_mapping({})
        self.assertFalse(config.hide_steam_effect)
        self.assertFalse(config.hide_download_progress)

        config = OverlayConfig.from_mapping({
            "hide_steam_effect": "yes",
            "hide_download_progress": "on",
        })
        self.assertTrue(config.hide_steam_effect)
        self.assertTrue(config.hide_download_progress)


class TestTemperatureState(unittest.TestCase):
    def setUp(self):
        self.manager = make_manager(temp_enabled=True)
        self.manager.set_base(BASE_RED, now=0.0)

    def test_activates_at_warm_threshold(self):
        self.assertFalse(self.manager.update_temperature(60.0, now=0.0))
        self.assertTrue(self.manager.update_temperature(66.0, now=0.1))

    def test_hysteresis_keeps_it_on_just_below_warm(self):
        self.manager.update_temperature(70.0, now=0.0)
        # 65 - 3 = 62; 64 must stay latched instead of flickering off.
        self.assertTrue(self.manager.update_temperature(64.0, now=0.2))
        self.assertTrue(self.manager.state_active(STATE_TEMPERATURE, now=0.2))

    def test_releases_after_below_hysteresis_and_hold(self):
        self.manager.update_temperature(70.0, now=0.0)
        self.manager.update_temperature(61.0, now=0.1)
        # Still visible during the release hold...
        self.assertTrue(self.manager.state_active(STATE_TEMPERATURE, now=0.5))
        # ...and gone once the hold expires.
        self.assertFalse(self.manager.state_active(STATE_TEMPERATURE, now=2.5))

    def test_missing_sensor_releases_instead_of_freezing(self):
        manager = make_manager(temp_enabled=True, temp_release=0.5)
        manager.update_temperature(75.0, now=0.0)
        manager.update_temperature(None, now=1.0)
        self.assertFalse(manager.state_active(STATE_TEMPERATURE, now=2.0))

    def test_disabled_state_releases_immediately(self):
        manager = make_manager(temp_enabled=False)
        manager.update_temperature(90.0, now=0.0)
        self.assertFalse(manager.state_active(STATE_TEMPERATURE, now=0.0))
        self.assertIsNone(manager.compose(now=0.0))


class TestAudioState(unittest.TestCase):
    def test_temperature_outranks_the_audio_bars(self):
        manager = make_manager(temp_enabled=True, audio_enabled=True)
        manager.set_base(BASE_GREEN, now=0.0)
        manager.update_audio(1.0, 1.0, now=0.0)
        self.assertEqual(manager.governing(now=0.0), STATE_AUDIO)

        # An overheating CPU is rare and short-lived; it takes the strip
        # even while music is playing.
        manager.update_temperature(82.0, now=0.1)
        self.assertEqual(manager.governing(now=0.1), STATE_TEMPERATURE)
        manager.update_temperature(50.0, now=0.2)
        # Cooled down again: the bars are back, from the same samples.
        self.assertEqual(manager.governing(now=2.5), STATE_AUDIO)

    def test_silence_is_held_then_released(self):
        manager = make_manager(audio_enabled=True, audio_release=0.8)
        manager.set_base(BASE_GREEN, now=0.0)
        self.assertFalse(manager.update_audio(0.0, now=0.0))
        self.assertTrue(manager.update_audio(0.5, 0.6, now=1.0))
        # Returns whether the layer is still holding the strip, not
        # whether the level is still above the threshold.
        self.assertTrue(manager.update_audio(0.0, 0.0, now=1.1))
        self.assertTrue(manager.state_active(STATE_AUDIO, now=1.5))
        self.assertFalse(manager.state_active(STATE_AUDIO, now=1.95))

    def test_vu_renders_requested_length_and_escapes_steam(self):
        manager = make_manager(audio_enabled=True, audio_release=0.0)
        manager.set_base(BASE_GREEN, now=0.0)
        manager.update_audio(1.0, 1.0, now=0.0)
        frame = manager.compose(now=0.0)
        self.assertEqual(len(frame), 8)
        self.assertNotEqual(frame, BASE_GREEN)
        self.assertEqual(manager.governing(now=0.0), STATE_AUDIO)


class TestEventLayers(unittest.TestCase):
    def test_event_expires_and_restores_newest_base(self):
        manager = make_manager()
        manager.set_base(BASE_RED, now=0.0)
        self.assertTrue(manager.trigger(EVENT_NOTIFICATION, now=0.0))
        self.assertEqual(manager.governing(now=0.1), EVENT_NOTIFICATION)

        # Steam keeps publishing while the flash is up: the base must
        # follow the newest frame, not the snapshot taken at trigger
        # time, or the strip would jump back to a stale picture.
        manager.set_base(BASE_GREEN, now=1.0)
        self.assertNotEqual(manager.compose(now=1.1), BASE_GREEN)
        self.assertEqual(manager.compose(now=10.0), BASE_GREEN)
        self.assertEqual(manager.governing(now=10.0), GOVERNING_STEAM)

    def test_shutdown_outranks_notification(self):
        manager = make_manager()
        manager.set_base(BASE_RED, now=0.0)
        manager.trigger(EVENT_NOTIFICATION, now=0.0)
        manager.trigger(EVENT_SHUTDOWN, now=0.1)
        self.assertEqual(manager.governing(now=0.2), EVENT_SHUTDOWN)

    def test_newer_notification_replaces_older_one(self):
        manager = make_manager()
        manager.set_base(BASE_RED, now=0.0)
        manager.trigger(EVENT_NOTIFICATION, now=0.0)
        manager.trigger(EVENT_NOTIFICATION, now=1.0, color=(0, 255, 0))
        frame = manager.compose(now=1.05)
        self.assertTrue(all(pixel[1] > pixel[0] for pixel in frame[1:]))

    def test_disabled_event_is_ignored(self):
        manager = make_manager(notify_enabled=False)
        self.assertFalse(manager.trigger(EVENT_NOTIFICATION, now=0.0))

    def test_off_mode_ignores_every_layer(self):
        manager = make_manager(mode=MODE_OFF)
        manager.set_base(BASE_RED, now=0.0)
        self.assertFalse(manager.trigger(EVENT_NOTIFICATION, now=0.0))
        self.assertEqual(manager.compose(now=0.1), BASE_RED)

    def test_event_beats_state_then_state_returns(self):
        manager = make_manager(temp_enabled=True)
        manager.set_base(BASE_RED, now=0.0)
        manager.update_temperature(82.0, now=0.0)
        self.assertEqual(manager.governing(now=0.0), STATE_TEMPERATURE)

        manager.trigger(EVENT_ACHIEVEMENT, now=1.0)
        manager.update_temperature(82.0, now=1.0)
        self.assertEqual(manager.governing(now=1.5), EVENT_ACHIEVEMENT)
        gold = manager.compose(now=1.5)
        self.assertTrue(gold[0][0] > 200 and gold[0][1] > 150)

        # Achievement duration is 5s; the temperature latch is still
        # true, so the bar comes back without another sensor sample.
        self.assertEqual(manager.governing(now=7.0), STATE_TEMPERATURE)

    def test_reset_returns_control_to_steam(self):
        manager = make_manager(audio_enabled=True)
        manager.set_base(BASE_GREEN, now=0.0)
        manager.update_audio(0.8, 0.9, now=0.0)
        manager.trigger(EVENT_NOTIFICATION, now=0.0)
        manager.reset()
        self.assertEqual(manager.compose(now=0.1), BASE_GREEN)
        self.assertEqual(manager.governing(now=0.1), GOVERNING_STEAM)


class TestBlackout(unittest.TestCase):
    """A slept-through strip must stay dark until something wakes it."""

    def setUp(self):
        self.now = [0.0]
        self.config = OverlayConfig()
        self.manager = OverlayManager(
            8, self.config, clock=lambda: self.now[0])
        self.manager.set_base(BASE_GREEN, now=0.0)

    def test_suspend_holds_the_strip_dark_after_the_fade(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)
        self.assertTrue(self.manager.blackout)
        self.assertEqual(self.manager.governing(), EVENT_SUSPEND)

    def test_stale_steam_frames_do_not_relight_the_strip(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.set_base(BASE_RED, now=2.0)
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)

    def test_resume_uses_its_own_color_and_clears_the_blackout(self):
        self.config.resume_color = (0, 255, 0)
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.set_base(BASE_GREEN, now=2.0)

        self.manager.trigger(EVENT_RESUME, now=2.0)
        self.assertFalse(self.manager.blackout)
        self.now[0] = 2.9
        self.assertEqual(self.manager.compose(), [(0, 255, 0)] * 8)

    def test_boot_clears_a_shutdown_blackout(self):
        self.manager.trigger(EVENT_SHUTDOWN, now=0.0)
        self.now[0] = 2.0
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)
        self.assertTrue(self.manager.blackout)
        self.manager.trigger(EVENT_BOOT, now=2.0)
        self.assertFalse(self.manager.blackout)
        self.now[0] = 3.7
        self.assertEqual(self.manager.compose(), BASE_GREEN)

    def test_clear_releases_the_blackout(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.compose()
        self.assertTrue(self.manager.blackout)
        self.manager.cancel_all_events()
        self.assertFalse(self.manager.blackout)
        self.assertEqual(self.manager.compose(), BASE_GREEN)

    def test_latched_state_layer_cannot_relight_a_suspended_strip(self):
        self.config.temp_enabled = True
        self.manager.update_temperature(95.0, now=0.0)
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)

    def test_fresh_steam_frames_release_the_blackout_if_resume_is_missed(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)
        # Steam writing right after the fade (still going to sleep).
        self.manager.set_base(BASE_RED, now=2.0)
        self.assertTrue(self.manager.blackout)
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 8)
        # No wake signal ever arrives, but Steam is publishing again.
        self.manager.set_base(BASE_RED, now=4.0)
        self.assertFalse(self.manager.blackout)
        self.assertEqual(self.manager.compose(), BASE_RED)

    def test_reset_releases_the_blackout(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.compose()
        self.assertTrue(self.manager.blackout)
        self.manager.reset()
        self.assertFalse(self.manager.blackout)
        self.assertEqual(self.manager.compose(), BASE_GREEN)


class TestPolicyModes(unittest.TestCase):
    def test_idle_only_leaves_live_steam_alone(self):
        manager = make_manager(mode=MODE_IDLE_ONLY, base_idle_after=1.0,
                               temp_enabled=True)
        manager.set_base(BASE_RED, now=0.0)
        manager.update_temperature(90.0, now=0.0)
        self.assertEqual(manager.compose(now=0.5), BASE_RED)
        # No new Steam frame for over a second: the state layer owns
        # the strip now.
        self.assertNotEqual(manager.compose(now=2.0), BASE_RED)

    def test_blend_keeps_both_visible(self):
        manager = make_manager(mode=MODE_BLEND, blend=0.5, temp_enabled=True,
                               num_leds=4)
        manager.set_base([(100, 0, 0)] * 4, now=0.0)
        manager.update_temperature(90.0, now=0.0)
        frame = manager.compose(now=0.0)
        self.assertEqual(len(frame), 4)
        self.assertTrue(170 <= frame[0][0] <= 180)
        self.assertEqual(frame[0][1], 0)

    def test_blend_frames_pads_missing_base(self):
        mixed = blend_frames([(0, 0, 0)], [(255, 255, 255), (10, 10, 10)], 0.5)
        self.assertEqual(len(mixed), 2)
        self.assertEqual(mixed[0], (128, 128, 128))
        self.assertEqual(mixed[1], (5, 5, 5))

    def test_no_base_yet_still_renders_overlay(self):
        manager = make_manager()
        manager.trigger(EVENT_BOOT, now=0.0)
        frame = manager.compose(now=1.5)
        self.assertEqual(len(frame), 8)
        self.assertTrue(any(max(pixel) > 0 for pixel in frame))
        # Nothing to restore yet; compose returns None rather than an
        # empty list so the caller keeps whatever it last sent.
        manager.compose(now=99.0)
        self.assertIsNone(manager.base)


class TestAnimations(unittest.TestCase):
    def test_sweep_covers_whole_strip_at_the_end(self):
        animation = SweepAnimation((0, 174, 239), 1.6)
        frame = animation.frame(1.6, [], 17)
        self.assertEqual(len(frame), 17)
        self.assertTrue(all(pixel == (0, 174, 239) for pixel in frame))

    def test_shutdown_fade_ends_black(self):
        animation = FadeOutAnimation(1.5)
        frame = animation.frame(1.5, BASE_RED, 8)
        self.assertTrue(all(pixel == (0, 0, 0) for pixel in frame))

    def test_uniform_fade_matches_edge_fade_at_the_end(self):
        uniform = FadeOutAnimation(1.0, uniform=True)
        edges = FadeOutAnimation(1.0)
        self.assertEqual(uniform.frame(1.0, BASE_RED, 8), edges.frame(1.0, BASE_RED, 8))

    def test_flash_has_soft_edges_and_ends_transparent(self):
        animation = FlashAnimation((255, 215, 0), 3.0)
        start = animation.frame(0.0, [], 4)
        middle = animation.frame(0.5, [], 4)
        end = animation.frame(3.0, [], 4)
        self.assertTrue(all(pixel == (0, 0, 0) for pixel in start))
        self.assertTrue(all(pixel == (0, 0, 0) for pixel in end))
        self.assertTrue(any(pixel[0] > 150 for pixel in middle))

    def test_single_led_strip_does_not_divide_by_zero(self):
        manager = make_manager(num_leds=1)
        manager.set_base([(50, 50, 50)], now=0.0)
        manager.trigger(EVENT_BOOT, now=0.0)
        self.assertEqual(len(manager.compose(now=1.5)), 1)
        manager.trigger(EVENT_SHUTDOWN, now=2.0)
        self.assertEqual(manager.compose(now=3.5), [(0, 0, 0)])


class TestRenderers(unittest.TestCase):
    def test_temperature_color_range(self):
        self.assertIsNone(temperature_color(50.0, 65.0, 80.0))
        self.assertEqual(temperature_color(80.0, 65.0, 80.0), (255, 0, 0))
        warm = temperature_color(66.0, 65.0, 80.0)
        self.assertEqual(warm[0], 255)
        self.assertGreater(warm[1], 200)

    def test_indicator_limit_keeps_rest_dark(self):
        config = OverlayConfig()
        config.temp_indicator_leds = 2
        frame = render_temperature(6, config, 90.0, 0.0)
        self.assertEqual(len(frame), 6)
        self.assertTrue(all(max(pixel) > 0 for pixel in frame[:2]))
        self.assertTrue(all(pixel == (0, 0, 0) for pixel in frame[2:]))

    def test_vu_modes_and_directions(self):
        config = OverlayConfig()
        gradient = render_vu(6, config, 0.8, 0.9)
        self.assertEqual(len(gradient), 6)
        self.assertTrue(any(max(pixel) > 0 for pixel in gradient))

        config.audio_mode = "pulse"
        pulsed = render_vu(6, config, 0.5, 0.5)
        self.assertEqual(len(set(pulsed)), 1)
        self.assertTrue(all(max(pixel) > 0 for pixel in pulsed))

        config.audio_mode = "solid"
        config.audio_direction = "center"
        solid = render_vu(6, config, 1.0, 1.0)
        self.assertTrue(all(pixel == config.audio_solid_color for pixel in solid))

    def test_pulse_mode_is_black_at_silence(self):
        """The release hold must not flash a full-brightness solid color."""
        config = OverlayConfig()
        config.audio_mode = "pulse"
        self.assertEqual(render_vu(6, config, 0.0, 0.0), [(0, 0, 0)] * 6)

    def test_pulse_mode_scales_with_level(self):
        config = OverlayConfig()
        config.audio_mode = "pulse"
        quiet = render_vu(4, config, 0.1, 0.1)
        loud = render_vu(4, config, 0.8, 0.8)
        self.assertLess(max(quiet[0]), max(loud[0]))

    def test_pulse_mode_keeps_moving_at_the_top_of_the_range(self):
        """A gain clipped everything above 0.67 and froze the bar."""
        config = OverlayConfig()
        config.audio_mode = "pulse"
        softer = render_vu(4, config, 0.70, 0.70)
        louder = render_vu(4, config, 0.95, 0.95)
        self.assertLess(max(softer[0]), max(louder[0]))

    def test_peak_marker_never_lights_a_dark_strip(self):
        """The marker belongs to the bar: no lone pixel in a black strip."""
        config = OverlayConfig()
        config.audio_mode = "gradient"
        for direction in ("ltr", "rtl", "center"):
            config.audio_direction = direction
            for peak in (1.0, 0.6, 0.2):
                with self.subTest(direction=direction, peak=peak):
                    frame = render_vu(17, config, 0.0, peak)
                    self.assertEqual(frame, [(0, 0, 0)] * 17)

    def test_bar_tips_too_dim_to_see_are_black(self):
        config = OverlayConfig()
        config.audio_mode = "solid"
        frame = render_vu(17, config, 0.0002, 0.0002)
        self.assertEqual(frame, [(0, 0, 0)] * 17)

    def test_peak_marker_follows_the_bar_direction(self):
        """One LED at the held peak, mirrored to match the bar, fading as
        the peak falls."""
        config = OverlayConfig()
        config.audio_mode = "solid"
        config.audio_solid_color = (255, 0, 0)
        ltr = render_vu(9, config, 0.2, 0.9)
        self.assertEqual(ltr[7], (230, 0, 0))
        config.audio_direction = "rtl"
        rtl = render_vu(9, config, 0.2, 0.9)
        self.assertEqual(rtl[1], (230, 0, 0))
        config.audio_direction = "center"
        centered = render_vu(9, config, 0.2, 0.9)
        self.assertEqual(centered[0], (230, 0, 0))
        self.assertEqual(centered[-1], (230, 0, 0))
        self.assertEqual(centered.count((230, 0, 0)), 2)
        # A peak on its way out is dimmer, not an abrupt on/off pixel.
        self.assertLess(render_vu(9, config, 0.2, 0.3)[0],
                        render_vu(9, config, 0.2, 0.9)[0])


class TestSpectrumRendering(unittest.TestCase):
    def test_bands_map_left_to_right_and_stay_dark_when_quiet(self):
        config = OverlayConfig()
        config.audio_color_low = (0, 255, 0)
        config.audio_color_high = (255, 0, 0)
        levels = [0.0] * 16
        levels[0] = 1.0
        frame = render_spectrum(16, config, levels)
        self.assertEqual(len(frame), 16)
        self.assertTrue(any(max(pixel) > 0 for pixel in frame[:2]))
        self.assertTrue(all(pixel == (0, 0, 0) for pixel in frame[3:]))

    def test_colour_follows_frequency(self):
        config = OverlayConfig()
        config.audio_color_low = (0, 255, 0)
        config.audio_color_high = (255, 0, 0)
        frame = render_spectrum(8, config, [1.0] * 16)
        self.assertGreater(frame[0][1], frame[-1][1])
        self.assertGreater(frame[-1][0], frame[0][0])

    def test_reverse_and_centre_directions(self):
        config = OverlayConfig()
        levels = [0.0] * 16
        levels[0] = 1.0

        config.audio_direction = "rtl"
        reversed_frame = render_spectrum(8, config, levels)
        self.assertTrue(any(max(pixel) > 0 for pixel in reversed_frame[-2:]))

        config.audio_direction = "center"
        centred = render_spectrum(8, config, [1.0] * 16)
        self.assertTrue(any(max(pixel) > 0 for pixel in centred))

    def test_empty_spectrum_is_black(self):
        config = OverlayConfig()
        self.assertEqual(render_spectrum(6, config, []), [(0, 0, 0)] * 6)

    def test_gain_and_gamma_shape_the_output(self):
        config = OverlayConfig()
        config.audio_color_low = (255, 255, 255)
        config.audio_color_high = (255, 255, 255)
        levels = [0.5] * 16
        plain = render_spectrum(4, config, levels)[0][0]
        config.spectrum_gain = 2.0
        brighter = render_spectrum(4, config, levels)[0][0]
        config.spectrum_gain = 1.0
        config.spectrum_gamma = 2.0
        darker = render_spectrum(4, config, levels)[0][0]
        self.assertLess(plain, brighter)
        self.assertGreater(plain, darker)

    def test_manager_renders_spectrum_mode(self):
        config = OverlayConfig()
        config.audio_enabled = True
        config.audio_mode = "spectrum"
        config.audio_release = 0.0
        manager = OverlayManager(8, config, clock=lambda: 0.0)
        manager.update_audio(0.8, 0.9, now=0.0, spectrum=[1.0] * 16)
        frame = manager.compose(now=0.0)
        self.assertEqual(len(frame), 8)
        self.assertTrue(any(max(pixel) > 0 for pixel in frame))

    def test_hue_palette_colours_differ_along_the_strip(self):
        config = OverlayConfig()
        config.audio_palette = "hue"
        frame = render_spectrum(8, config, [1.0] * 16, hue_phase=0.0)
        self.assertGreater(len(set(frame)), 1)

    def test_ratio_palette_mixes_bass_mid_treble(self):
        config = OverlayConfig()
        config.audio_palette = "ratio"
        spectrum = [0.0] * 16
        spectrum[0] = 1.0     # bass only
        frame = render_spectrum(8, config, spectrum)
        self.assertGreater(frame[0][0], 0)   # red channel from bass
        self.assertEqual(frame[0][1], 0)
        self.assertEqual(frame[0][2], 0)

        spectrum = [0.0] * 16
        spectrum[-1] = 1.0    # treble only
        frame = render_spectrum(8, config, spectrum)
        self.assertEqual(frame[-1][0], 0)
        self.assertGreater(frame[-1][2], 0)

    def test_palette_choice_falls_back_to_spectrum(self):
        config = OverlayConfig.from_mapping({"audio_palette": "sideways"})
        self.assertEqual(config.audio_palette, "spectrum")

    def test_hue_follows_the_time_domain_bass_level(self):
        """The hue must track the kick, not the (saturated) band values."""
        config = OverlayConfig()
        config.audio_enabled = True
        config.audio_palette = "hue"
        manager = OverlayManager(8, config, clock=lambda: 0.0)
        spectrum = [0.9] * 16
        manager.update_audio(0.5, 0.5, now=0.0, spectrum=spectrum,
                             bass_level=0.0)
        slow = manager._states[STATE_AUDIO].hue_phase
        manager.update_audio(0.5, 0.5, now=0.0, spectrum=spectrum,
                             bass_level=1.0)
        fast = manager._states[STATE_AUDIO].hue_phase - slow
        self.assertAlmostEqual(slow, 0.003)
        self.assertGreater(fast, 0.04)

    def test_bass_mode_fills_and_brightens_together(self):
        config = OverlayConfig()
        self.assertEqual(render_bass(8, config, 0.0), [(0, 0, 0)] * 8)
        full = render_bass(8, config, 1.0)
        self.assertEqual(len(set(full)), 1)
        self.assertEqual(full[0], config.audio_solid_color)

        half = render_bass(8, config, 0.5)
        lit = [pixel for pixel in half if pixel != (0, 0, 0)]
        dark = [pixel for pixel in half if pixel == (0, 0, 0)]
        self.assertTrue(lit and dark, half)
        # More level => more LEDs and brighter LEDs, never just one of them.
        self.assertGreater(len(lit), 3)
        self.assertLess(len(lit), 8)
        self.assertLess(max(max(p) for p in half),
                        max(max(p) for p in full))
        self.assertGreater(max(max(p) for p in half), 0)

    def test_bass_mode_respects_the_bar_direction(self):
        config = OverlayConfig()
        config.audio_direction = "ltr"
        left = render_bass(8, config, 0.4)
        self.assertNotEqual(left[0], (0, 0, 0))
        self.assertEqual(left[-1], (0, 0, 0))

        config.audio_direction = "rtl"
        right = render_bass(8, config, 0.4)
        self.assertEqual(right[0], (0, 0, 0))
        self.assertNotEqual(right[-1], (0, 0, 0))

        config.audio_direction = "center"
        centre = render_bass(8, config, 0.4)
        self.assertNotEqual(centre[3], (0, 0, 0))
        self.assertEqual(centre[0], (0, 0, 0))

    def test_bass_mode_uses_the_gate_not_the_vu_level(self):
        config = OverlayConfig()
        config.audio_enabled = True
        config.audio_mode = "bass"
        manager = OverlayManager(4, config, clock=lambda: 0.0)
        manager.update_audio(0.9, 0.9, now=0.0, bass=0.0)
        dark = manager.compose(now=0.0)
        self.assertEqual(dark, [(0, 0, 0)] * 4)

        manager.update_audio(0.9, 0.9, now=0.0, bass=1.0)
        lit = manager.compose(now=0.0)
        self.assertEqual(lit, [config.audio_solid_color] * 4)

    def test_spectrum_settings_are_read_from_the_config(self):
        config = OverlayConfig.from_mapping({
            "spectrum_agc": "Vivid",
            "spectrum_attack": "0.9",
            "spectrum_release": "0.1",
            "beat_flash": "off",
            "beat_sensitivity": "1.8",
        })
        self.assertEqual(config.spectrum_agc, "vivid")
        self.assertAlmostEqual(config.spectrum_attack, 0.9)
        self.assertAlmostEqual(config.spectrum_release, 0.1)
        self.assertFalse(config.beat_flash)
        self.assertAlmostEqual(config.beat_sensitivity, 1.8)

    def test_out_of_range_spectrum_settings_are_clamped(self):
        config = OverlayConfig.from_mapping({
            "spectrum_agc": "turbo",
            "spectrum_attack": "7",
            "beat_sensitivity": "0.2",
        })
        self.assertEqual(config.spectrum_agc, "normal")
        self.assertAlmostEqual(config.spectrum_attack, 1.0)
        self.assertAlmostEqual(config.beat_sensitivity, 1.05)

    def test_beat_brightens_then_decays(self):
        config = OverlayConfig()
        config.audio_enabled = True
        config.audio_mode = "spectrum"
        config.audio_release = 10.0
        config.audio_threshold = 0.0
        now = [10.0]
        manager = OverlayManager(8, config, clock=lambda: now[0])
        manager.update_audio(0.8, 0.9, now=now[0], spectrum=[0.5] * 16,
                             beat=1.0)
        bright = manager.compose(now=now[0])
        now[0] = 10.4
        dim = manager.compose(now=now[0])
        self.assertGreater(sum(max(p) for p in bright), sum(max(p) for p in dim))

    def test_beat_expires_completely(self):
        config = OverlayConfig()
        config.audio_enabled = True
        config.audio_mode = "spectrum"
        config.audio_release = 10.0
        config.audio_threshold = 0.0
        now = [0.0]
        manager = OverlayManager(8, config, clock=lambda: now[0])
        manager.update_audio(0.8, 0.9, now=0.0, spectrum=[0.5] * 16, beat=1.0)
        now[0] = 2.0
        reference = OverlayManager(8, config, clock=lambda: now[0])
        reference.update_audio(0.8, 0.9, now=0.0, spectrum=[0.5] * 16)
        self.assertEqual(manager.compose(now=now[0]),
                         reference.compose(now=now[0]))

    def test_apply_beat_rests_on_a_baseline_and_lifts_on_a_beat(self):
        # The layer sits at BEAT_BASELINE all the time, so a beat has
        # somewhere to go: multiplying a full-brightness colour clipped and
        # the flash was invisible at the saturated ends of a gradient.
        self.assertEqual(apply_beat([(255, 0, 0)], 0.0), [(199, 0, 0)])
        # A beat lifts it back to full and pushes a little towards white,
        # which is the only way a pure primary can look brighter.
        self.assertEqual(apply_beat([(255, 0, 0)], 1.0), [(255, 51, 51)])
        self.assertEqual(apply_beat([(0, 255, 0)], 1.0), [(51, 255, 51)])
        # Half a beat lands between the two.
        half = apply_beat([(255, 0, 0)], 0.5)
        self.assertGreater(half[0][0], 199)
        self.assertEqual(half[0][1], 26)
        # Unlit LEDs stay dark: a flash that lights the empty part of the
        # bar reads as a second, unrelated effect.
        self.assertEqual(apply_beat([(0, 0, 0)], 1.0), [(0, 0, 0)])
        self.assertEqual(apply_beat([], 1.0), [])


class RecordingFanout(object):
    def __init__(self):
        self.frames = []
        self.closed = False

    def send_pixels(self, pixels):
        self.frames.append(list(pixels))

    def close(self):
        self.closed = True


class TestRoutedSenderIntegration(unittest.TestCase):
    """The seam between the bridge loop and the overlay manager."""

    def setUp(self):
        from steamos_wled_bridge import RoutedSender
        self.RoutedSender = RoutedSender
        self.now = [0.0]
        self.fanout = RecordingFanout()
        self.config = OverlayConfig()
        self.manager = OverlayManager(
            4, self.config, clock=lambda: self.now[0])
        self.sender = RoutedSender(self.fanout, 4, self.manager)

    def test_steam_frame_is_remapped_and_recorded_as_base(self):
        self.sender.send_rgb([(200, 0, 0)] * 17)
        self.assertEqual(len(self.fanout.frames[-1]), 4)
        self.assertEqual(self.manager.base, [(200, 0, 0)] * 4)

    def test_notification_preempts_then_base_comes_back(self):
        self.sender.send_rgb([(200, 0, 0)] * 17)
        self.manager.trigger(EVENT_NOTIFICATION, now=0.0)
        self.now[0] = 0.5
        self.sender.send_rgb([(200, 0, 0)] * 17)
        self.assertNotEqual(self.fanout.frames[-1], [(200, 0, 0)] * 4)

        # Steam changed its color while the flash was up; after the
        # event the strip must show the new color, not the old one.
        self.now[0] = 10.0
        self.sender.send_rgb([(0, 0, 200)] * 17)
        self.assertEqual(self.fanout.frames[-1], [(0, 0, 200)] * 4)

    def test_send_output_does_not_touch_the_base(self):
        self.sender.send_rgb([(200, 0, 0)] * 17)
        self.sender.send_output([(1, 2, 3)] * 4)
        self.assertEqual(self.manager.base, [(200, 0, 0)] * 4)

    def test_sender_without_overlays_is_a_plain_passthrough(self):
        plain = self.RoutedSender(RecordingFanout(), 4)
        plain.send_rgb([(1, 2, 3)] * 17)
        self.assertEqual(plain.fanout.frames, [[(1, 2, 3)] * 4])

    def test_renderer_output_does_not_become_the_base_frame(self):
        """A renderer's animated frame is not something Steam published."""
        self.sender.send_rgb([(200, 0, 0)] * 17)
        self.sender.send_rendered([(0, 0, 255)] * 17)
        self.assertEqual(self.manager.base, [(200, 0, 0)] * 4)
        self.assertEqual(self.fanout.frames[-1], [(0, 0, 255)] * 4)

    def test_renderer_output_cannot_wake_a_suspended_strip(self):
        """An effect renderer keeps sending while the machine sleeps."""
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.assertEqual(self.manager.compose(), [(0, 0, 0)] * 4)

        # The breath/rainbow thread keeps posting frames every 25 ms.
        for step in range(1, 200):
            self.now[0] = 2.0 + step * 0.025
            self.sender.send_rendered([(0, 255, 0)] * 17)
        self.assertTrue(self.manager.blackout,
                        "renderer frames released the blackout")
        self.assertEqual(self.fanout.frames[-1], [(0, 0, 0)] * 4)

    def test_real_frames_still_wake_the_strip(self):
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.compose()
        self.now[0] = 4.0
        self.sender.send_rgb([(0, 0, 200)] * 17)
        self.assertFalse(self.manager.blackout)
        self.assertEqual(self.fanout.frames[-1], [(0, 0, 200)] * 4)


class TestBaseGate(unittest.TestCase):
    """Steam's picture is suppressed only when the audio layer says so."""

    STEAM = [(200, 0, 0)] * 17
    STEAM_OUT = [(200, 0, 0)] * 4
    BLACK = [(0, 0, 0)] * 4

    def setUp(self):
        from steamos_wled_bridge import RoutedSender
        self.now = [0.0]
        self.fanout = RecordingFanout()
        self.config = OverlayConfig()
        self.config.audio_enabled = True
        self.manager = OverlayManager(
            4, self.config, clock=lambda: self.now[0])
        self.sender = RoutedSender(self.fanout, 4, self.manager,
                                   clock=lambda: self.now[0])

    def paint(self, frames=4, step=0.01):
        """Emulate the download bar: a stream of frames, not one write."""
        for _ in range(frames):
            self.now[0] += step
            self.sender.send_rgb(self.STEAM, "manual", 1)

    def test_default_shows_every_steam_frame(self):
        self.sender.send_rgb(self.STEAM)
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)
        self.assertEqual(self.manager.base, self.STEAM_OUT)
        self.assertFalse(self.sender.base_hidden)

    def test_the_effect_can_be_hidden(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.assertEqual(self.fanout.frames[-1], self.BLACK)
        self.assertTrue(self.sender.base_hidden)

    def test_the_download_bar_is_not_the_effect(self):
        """Each switch only silences its own picture."""
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.paint()
        self.assertFalse(self.sender.base_hidden)
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_the_effect_survives_when_only_the_download_is_hidden(self):
        self.config.hide_download_progress = True
        self.sender.send_rgb(self.STEAM)
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)
        self.paint()
        self.assertEqual(self.fanout.frames[-1], self.BLACK)

    def test_a_single_write_is_never_read_as_a_download(self):
        self.config.hide_download_progress = True
        for batch in (1, 2):
            self.now[0] += 1.0
            self.sender.send_rgb(self.STEAM, "normal", batch)
            self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_a_repaint_stream_of_any_rate_counts_as_a_download(self):
        # 30 fps is the slowest plausible bar; the window must catch it.
        self.config.hide_download_progress = True
        for _ in range(4):
            self.now[0] += 0.033
            self.sender.send_rgb(self.STEAM, "manual", 1)
        self.assertTrue(self.sender.base_hidden)

    def test_the_download_window_expires_on_its_own(self):
        """A stalled-then-finished bar must not stay classified forever."""
        self.config.hide_download_progress = True
        self.paint()
        self.assertTrue(self.sender.base_hidden)
        self.now[0] += 1.0
        self.assertTrue(self.sender.refresh())
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_an_animated_effect_is_classified_as_the_effect(self):
        self.config.hide_download_progress = True
        self.sender.send_rgb(self.STEAM, "breath", 40)
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)
        self.config.hide_steam_effect = True
        self.assertTrue(self.sender.offer_frame(self.STEAM, "breath", 40))

    def test_hiding_alone_does_not_dark_the_silence_twice(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        sent = len(self.fanout.frames)
        # Steam republishing the same colour must not add frames of its
        # own: the stand-in is already on the strip.
        for _ in range(5):
            self.now[0] += 1.0
            self.sender.send_rgb(self.STEAM)
        self.assertEqual(len(self.fanout.frames), sent)

    def test_refresh_brings_the_picture_back_without_a_new_frame(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.config.hide_steam_effect = False
        self.assertTrue(self.sender.refresh())
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)
        # Nothing left to do once the decision is stable again.
        self.assertFalse(self.sender.refresh())

    def test_switching_the_audio_layer_off_releases_the_picture(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.config.audio_enabled = False
        self.assertTrue(self.sender.refresh())
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_nothing_is_hidden_while_the_policy_is_off(self):
        self.config.hide_steam_effect = True
        self.config.hide_download_progress = True
        self.config.mode = MODE_OFF
        self.sender.send_rgb(self.STEAM)
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_steams_own_blackout_is_forgotten(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.sender.blank()
        self.assertEqual(self.fanout.frames[-1], self.BLACK)
        # A later hide must not resurrect the picture Steam switched off.
        self.config.hide_steam_effect = False
        self.assertFalse(self.sender.refresh())
        self.assertEqual(self.fanout.frames[-1], self.BLACK)

    def test_refresh_leaves_a_suspended_strip_dark(self):
        self.config.hide_steam_effect = True
        self.sender.send_rgb(self.STEAM)
        self.manager.trigger(EVENT_SUSPEND, now=0.0)
        self.now[0] = 2.0
        self.manager.compose()
        self.config.hide_steam_effect = False
        self.assertFalse(self.sender.refresh())
        self.assertEqual(self.fanout.frames[-1], self.BLACK)

    def test_the_audio_bars_keep_their_black_background(self):
        self.config.hide_steam_effect = True
        self.manager.update_audio(0.9, 1.0, now=0.0)
        self.sender.send_rgb(self.STEAM)
        self.assertTrue(any(max(pixel) > 0 for pixel in self.fanout.frames[-1]))
        self.assertTrue(self.sender.base_hidden)

    def test_the_ticker_restores_the_picture_without_a_new_frame(self):
        """A static colour is published once: waiting is not an option."""
        from steamos_wled_bridge import OverlayTicker

        self.config.hide_steam_effect = True
        ticker = OverlayTicker(self.sender, self.manager)
        self.sender.send_rgb(self.STEAM)
        self.assertEqual(self.fanout.frames[-1], self.BLACK)

        self.config.hide_steam_effect = False
        ticker._tick()
        self.assertEqual(self.fanout.frames[-1], self.STEAM_OUT)

    def test_a_running_renderer_is_silenced_too(self):
        """Breath/rainbow keep drawing after the switch is flipped."""
        self.sender.send_rgb(self.STEAM, "breath")
        self.sender.send_rendered([(0, 255, 0)] * 17)
        self.assertEqual(self.fanout.frames[-1], [(0, 255, 0)] * 4)

        self.config.hide_steam_effect = True
        sent = len(self.fanout.frames)
        self.sender.send_rendered([(0, 255, 0)] * 17)
        self.assertEqual(len(self.fanout.frames), sent)

        # Switching the hide off lets the animation through again.
        self.config.hide_steam_effect = False
        self.sender.send_rendered([(0, 255, 0)] * 17)
        self.assertEqual(self.fanout.frames[-1], [(0, 255, 0)] * 4)


class TestPreviewPayload(unittest.TestCase):
    """The desktop tool draws the frame the frame loop last sent."""

    def test_reports_the_last_composed_frame(self):
        manager = OverlayManager(4, OverlayConfig())
        manager.set_base([(1, 2, 3)] * 4)
        frame = manager.compose()
        payload = manager.preview()
        self.assertEqual(payload["frame"], [list(pixel) for pixel in frame])
        self.assertEqual(payload["leds"], 4)
        self.assertEqual(payload["governing"], "steam")

    def test_reports_the_audio_layer(self):
        config = OverlayConfig()
        config.audio_enabled = True
        manager = OverlayManager(4, config, clock=lambda: 0.0)
        manager.update_audio(0.8, 0.9, now=0.0,
                             spectrum=[0.5] * 16, bass=0.6)
        manager.compose(now=0.0)
        payload = manager.preview(now=0.0)
        self.assertTrue(payload["audio"]["active"])
        self.assertEqual(payload["audio"]["mode"], config.audio_mode)
        self.assertAlmostEqual(payload["audio"]["level"], 0.8)
        self.assertAlmostEqual(payload["audio"]["bass"], 0.6)

    def test_a_dark_strip_is_reported_as_no_frame(self):
        manager = OverlayManager(6, OverlayConfig())
        payload = manager.preview()
        self.assertIsNone(payload["frame"])
        self.assertEqual(payload["leds"], 6)


class TestOverlayTicker(unittest.TestCase):
    """The ticker is what keeps overlays alive without Steam frames."""

    def setUp(self):
        from steamos_wled_bridge import OverlayTicker
        self.Ticker = OverlayTicker
        self.now = [0.0]
        self.config = OverlayConfig()
        self.manager = OverlayManager(
            8, self.config, clock=lambda: self.now[0])
        self.sent = []

        class Sender(object):
            output_leds = 8

            def send_output(inner, pixels):
                self.sent.append(list(pixels))

        self.sender = Sender()
        self.ticker = self.Ticker(self.sender, self.manager)

    def test_audio_alone_drives_the_strip_without_steam(self):
        self.config.audio_enabled = True
        self.manager.update_audio(0.6, 0.7, now=0.0)
        self.ticker._tick()
        self.assertTrue(self.sent, "no frame sent without a Steam base")
        self.assertTrue(any(max(pixel) > 0 for pixel in self.sent[-1]))

    def test_strip_is_blanked_when_audio_stops_without_steam(self):
        self.config.audio_enabled = True
        self.manager.update_audio(0.6, 0.7, now=0.0)
        self.ticker._tick()
        self.assertTrue(any(max(pixel) > 0 for pixel in self.sent[-1]))

        # Silence, then past the release hold.
        self.manager.update_audio(0.0, 0.0, now=0.1)
        self.now[0] = 5.0
        self.ticker._tick()
        self.assertEqual(self.sent[-1], [(0, 0, 0)] * 8)

    def test_steam_base_is_restored_instead_of_being_blanked(self):
        self.config.audio_enabled = True
        self.manager.set_base([(10, 20, 30)] * 8, now=0.0)
        self.manager.update_audio(0.6, 0.7, now=0.0)
        self.ticker._tick()
        self.manager.update_audio(0.0, 0.0, now=0.1)
        self.now[0] = 5.0
        self.ticker._tick()
        self.assertEqual(self.sent[-1], [(10, 20, 30)] * 8)

    def test_idle_ticker_sends_nothing(self):
        self.ticker._tick()
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
