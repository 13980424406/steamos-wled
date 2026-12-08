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

        config.audio_mode = "solid"
        config.audio_direction = "center"
        solid = render_vu(6, config, 1.0, 1.0)
        self.assertTrue(all(pixel == config.audio_solid_color for pixel in solid))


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
