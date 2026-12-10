import configparser
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from manager import admin_helper
from manager import i18n
from manager import steamos_wled_manager


class HelperCliTests(unittest.TestCase):
    """The manager builds this command line; a renamed flag must fail here."""

    ARGV = [
        "apply", "--language", "en",
        "--output-mode", "wled",
        "--wled-host", "192.168.1.50",
        "--wled-port", "21324",
        "--num-leds", "17",
        "--usb-device", "/dev/ttyACM0",
        "--usb-baud", "115200",
        "--usb-protocol", "adalight",
        "--hide-steam-effect", "on",
        "--hide-download-progress", "off",
    ]

    def test_the_hide_switches_reach_the_helper_as_booleans(self):
        captured = {}

        def fake_apply(settings, **kwargs):
            captured.update(settings)

        with mock.patch.object(admin_helper, "_require_root",
                               lambda language="zh": None), \
                mock.patch.object(admin_helper, "apply_settings", fake_apply):
            admin_helper.main(list(self.ARGV))

        self.assertIs(captured["hide_steam_effect"], True)
        self.assertIs(captured["hide_download_progress"], False)


class ValidateSettingsTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "output_mode": "both",
            "wled_host": "192.168.1.50",
            "wled_port": "21324",
            "num_leds": "64",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        }

    def test_accepts_valid_settings_and_normalizes_case(self):
        self.settings["output_mode"] = "BOTH"
        result = admin_helper.validate_settings(self.settings)
        self.assertEqual(result["output_mode"], "both")
        self.assertEqual(result["wled_port"], 21324)
        self.assertEqual(result["num_leds"], 64)

    def test_usb_only_does_not_require_wled_host(self):
        self.settings["output_mode"] = "usb"
        self.settings["wled_host"] = ""
        self.assertEqual(
            admin_helper.validate_settings(self.settings)["wled_host"], ""
        )

    def test_rejects_bad_port_and_led_count(self):
        self.settings["wled_port"] = "65536"
        with self.assertRaises(ValueError):
            admin_helper.validate_settings(self.settings)

    def test_validation_errors_use_the_selected_language(self):
        self.settings["output_mode"] = "invalid"
        with self.assertRaisesRegex(ValueError, "Output mode must be"):
            admin_helper.validate_settings(self.settings, language="en")

        self.settings["wled_port"] = "21324"
        self.settings["num_leds"] = "257"
        with self.assertRaises(ValueError):
            admin_helper.validate_settings(self.settings)

    def test_rejects_relative_usb_path_and_unsupported_baud(self):
        self.settings["usb_device"] = "ttyACM0"
        with self.assertRaises(ValueError):
            admin_helper.validate_settings(self.settings)
        self.settings["usb_device"] = "/dev/ttyACM0"
        self.settings["usb_baud"] = "12345"
        with self.assertRaises(ValueError):
            admin_helper.validate_settings(self.settings)

    def test_accepts_wled_supported_usb_baud_rates(self):
        for baud in (
            115200, 230400, 460800, 500000,
            576000, 921600, 1000000, 1500000,
        ):
            with self.subTest(baud=baud):
                self.settings["usb_baud"] = str(baud)
                self.assertEqual(
                    admin_helper.validate_settings(self.settings)["usb_baud"],
                    baud,
                )

    def test_rejects_baud_rates_not_supported_by_wled(self):
        for baud in (9600, 19200, 38400, 57600, 250000):
            with self.subTest(baud=baud):
                self.settings["usb_baud"] = str(baud)
                with self.assertRaises(ValueError):
                    admin_helper.validate_settings(self.settings)

    def test_rejects_whitespace_in_wled_host(self):
        self.settings["wled_host"] = "wled room"
        with self.assertRaises(ValueError):
            admin_helper.validate_settings(self.settings)

    def test_overlay_defaults_are_applied_to_older_settings(self):
        result = admin_helper.validate_settings(self.settings)
        self.assertEqual(result["overlay_mode"], "preempt")
        self.assertEqual(result["overlay_blend"], 0.0)
        self.assertTrue(result["notify_overlay"])
        self.assertTrue(result["boot_animation"])
        self.assertFalse(result["temp_overlay"])
        self.assertFalse(result["audio_overlay"])
        self.assertEqual(result["audio_mode"], "gradient")

    def test_rejects_invalid_overlay_values(self):
        cases = (
            ({"overlay_mode": "sideways"}, "叠加策略"),
            ({"overlay_blend": "1.5"}, "混合比例"),
            ({"overlay_mode": "blend", "overlay_blend": "0"}, "大于 0"),
            ({"notify_duration": "7200"}, "持续时间"),
            ({"temp_threshold_warm": "85", "temp_threshold_hot": "80"},
             "温度阈值"),
            ({"temp_indicator_leds": "999"}, "灯珠数"),
            ({"audio_release": "60"}, "保持时间"),
            ({"audio_mode": "rainbow"}, "显示模式"),
            ({"audio_direction": "diagonal"}, "流水方向"),
            ({"audio_palette": "rainbow"}, "频谱配色"),
            ({"spectrum_agc": "turbo"}, "自动增益"),
            ({"beat_sensitivity": "1.0"}, "节拍灵敏度"),
            ({"temp_overlay": "maybe"}, "on/off"),
        )
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                settings = dict(self.settings, **overrides)
                with self.assertRaisesRegex(ValueError, message):
                    admin_helper.validate_settings(settings)

    def test_accepts_overlay_settings_and_normalizes_types(self):
        result = admin_helper.validate_settings(dict(
            self.settings,
            overlay_mode="Blend",
            overlay_blend="0.25",
            notify_overlay="off",
            achievement_overlay="on",
            temp_overlay="on",
            temp_threshold_warm="60",
            temp_threshold_hot="75",
            temp_indicator_leds="3",
            audio_overlay="on",
            audio_mode="Pulse",
            audio_direction="Center",
            audio_release="1.5",
        ))
        self.assertEqual(result["overlay_mode"], "blend")
        self.assertEqual(result["overlay_blend"], 0.25)
        self.assertFalse(result["notify_overlay"])
        self.assertTrue(result["achievement_overlay"])
        self.assertTrue(result["temp_overlay"])
        self.assertEqual(result["temp_indicator_leds"], 3)
        self.assertEqual(result["audio_mode"], "pulse")
        self.assertEqual(result["audio_direction"], "center")

    def test_accepts_spectrum_settings(self):
        result = admin_helper.validate_settings(dict(
            self.settings,
            audio_mode="Spectrum",
            audio_palette=" HUE ",
            spectrum_agc="Vivid",
            spectrum_attack="0.9",
            spectrum_release="0.1",
            beat_flash="off",
            beat_sensitivity="2.0",
        ))
        self.assertEqual(result["audio_mode"], "spectrum")
        self.assertEqual(result["audio_palette"], "hue")
        self.assertEqual(result["spectrum_agc"], "vivid")
        self.assertEqual(result["spectrum_attack"], 0.9)
        self.assertEqual(result["spectrum_release"], 0.1)
        self.assertFalse(result["beat_flash"])
        self.assertEqual(result["beat_sensitivity"], 2.0)

    def test_accepts_the_bass_mode(self):
        result = admin_helper.validate_settings(
            dict(self.settings, audio_mode="Bass"))
        self.assertEqual(result["audio_mode"], "bass")

    def test_keys_the_manager_does_not_show_survive_a_save(self):
        # Colors and the idle timeout have no control in the manager, so
        # saving must not drop what the file already said.
        original = (b"[steamos-wled]\n"
                    b"notify_color = 1,2,3\n"
                    b"achievement_color = 4,5,6\n"
                    b"overlay_idle_after = 2.5\n")
        settings = admin_helper.validate_settings({
            "output_mode": "wled",
            "wled_host": "192.168.1.50",
            "wled_port": "21324",
            "num_leds": "17",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        })
        data = admin_helper._config_bytes(settings, original)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(data.decode("utf-8"))
        section = "steamos-wled"
        self.assertEqual(parser.get(section, "notify_color"), "1,2,3")
        self.assertEqual(parser.get(section, "achievement_color"), "4,5,6")
        self.assertEqual(parser.get(section, "overlay_idle_after"), "2.5")

    def test_the_advanced_knobs_are_validated_and_written(self):
        settings = admin_helper.validate_settings(dict(
            self.settings,
            audio_threshold="0.1",
            spectrum_gain="2",
            spectrum_gamma="1.5",
            audio_level_floor="-50",
            audio_level_ceiling="-10",
            audio_noise_guard="0.5",
            audio_bass_threshold="0.4",
            audio_bass_adapt="8",
            audio_bass_release="0.3",
            temp_hysteresis="6",
            temp_release="4",
        ))
        for key, value in (("audio_threshold", 0.1), ("spectrum_gain", 2.0),
                           ("spectrum_gamma", 1.5),
                           ("audio_level_floor", -50.0),
                           ("audio_level_ceiling", -10.0),
                           ("audio_noise_guard", 0.5),
                           ("audio_bass_threshold", 0.4),
                           ("audio_bass_adapt", 8.0),
                           ("audio_bass_release", 0.3),
                           ("temp_hysteresis", 6.0), ("temp_release", 4.0)):
            self.assertAlmostEqual(settings[key], value, msg=key)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(
            admin_helper._config_bytes(settings, b"").decode("utf-8"))
        self.assertEqual(parser.get("steamos-wled", "spectrum_gain"), "2")
        self.assertEqual(
            parser.get("steamos-wled", "audio_level_floor"), "-50")

    def test_advanced_knobs_out_of_range_are_rejected(self):
        from manager.i18n import translate

        cases = (
            ({"audio_threshold": "1.5"}, "audio_threshold_range"),
            ({"spectrum_gain": "5"}, "spectrum_gain_range"),
            ({"spectrum_gamma": "0.1"}, "spectrum_gamma_range"),
            ({"audio_level_floor": "-90"}, "audio_level_floor_range"),
            ({"audio_level_ceiling": "-30"}, "audio_level_ceiling_range"),
            ({"audio_level_floor": "-16", "audio_level_ceiling": "-12"},
             "audio_level_ceiling_range"),
            ({"audio_noise_guard": "2"}, "audio_noise_guard_range"),
            ({"audio_bass_threshold": "0.95"}, "audio_bass_threshold_range"),
            ({"audio_bass_adapt": "90"}, "audio_bass_adapt_range"),
            ({"audio_bass_release": "9"}, "audio_bass_release_range"),
            ({"temp_hysteresis": "50"}, "temp_hysteresis_range"),
            ({"temp_release": "99"}, "temp_release_range"),
        )
        for overrides, key in cases:
            with self.subTest(overrides=overrides):
                settings = dict(self.settings, **overrides)
                with self.assertRaises(ValueError) as caught:
                    admin_helper.validate_settings(settings)
                self.assertIn(translate("zh", key), str(caught.exception))

    def test_spectrum_defaults_are_applied_to_older_settings(self):
        result = admin_helper.validate_settings(self.settings)
        self.assertEqual(result["audio_palette"], "spectrum")
        self.assertEqual(result["spectrum_agc"], "normal")
        self.assertEqual(result["spectrum_attack"], 0.7)
        self.assertEqual(result["spectrum_release"], 0.25)
        self.assertTrue(result["beat_flash"])
        self.assertEqual(result["beat_sensitivity"], 1.35)

    def test_the_audio_colours_are_normalised_and_written(self):
        result = admin_helper.validate_settings(dict(
            self.settings,
            audio_color_low=" 0, 255 ,0 ",
            audio_color_high="255,0,0",
            audio_solid_color="10,20,30",
        ))
        self.assertEqual(result["audio_color_low"], "0,255,0")
        self.assertEqual(result["audio_solid_color"], "10,20,30")
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(
            admin_helper._config_bytes(result, b"").decode("utf-8"))
        self.assertEqual(
            parser.get("steamos-wled", "audio_solid_color"), "10,20,30")

    def test_bad_colours_are_rejected_with_the_setting_name(self):
        from manager.i18n import translate

        for value in ("12,300,4", "abc", "1,2", "1,2,3,4", "-1,0,0", ""):
            with self.subTest(value=value):
                settings = dict(self.settings, audio_color_low=value)
                with self.assertRaises(ValueError) as caught:
                    admin_helper.validate_settings(settings)
                message = str(caught.exception)
                self.assertIn(translate(
                    "zh", "audio_color_invalid",
                    setting="audio_color_low", value=value), message)

    def test_the_hide_switches_are_validated_and_written(self):
        result = admin_helper.validate_settings(dict(
            self.settings, hide_steam_effect="on",
            hide_download_progress="off"))
        self.assertTrue(result["hide_steam_effect"])
        self.assertFalse(result["hide_download_progress"])
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(
            admin_helper._config_bytes(result, b"").decode("utf-8"))
        self.assertEqual(
            parser.get("steamos-wled", "hide_steam_effect"), "true")
        self.assertEqual(
            parser.get("steamos-wled", "hide_download_progress"), "false")

    def test_a_bad_hide_switch_is_rejected(self):
        for key in ("hide_steam_effect", "hide_download_progress"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    admin_helper.validate_settings(
                        dict(self.settings, **{key: "maybe"}))

    def test_audio_user_is_not_a_setting_any_more(self):
        result = admin_helper.validate_settings(
            dict(self.settings, audio_user="deck"))
        self.assertNotIn("audio_user", result)


class TestManagerSettingsSurface(unittest.TestCase):
    def test_settings_have_no_audio_user_field(self):
        self.assertNotIn("audio_user", steamos_wled_manager.DEFAULTS)
        self.assertNotIn("audio_user", steamos_wled_manager.EXTRA_SETTINGS)

    def test_missing_audio_user_is_absent_from_loaded_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "steamos-wled.conf"
            path.write_text("[steamos-wled]\nwled_host = 10.0.0.9\n",
                            encoding="utf-8")
            loaded = steamos_wled_manager.load_settings(
                str(path), language="en")
        self.assertNotIn("audio_user", loaded)
        self.assertEqual(loaded["wled_host"], "10.0.0.9")


class HelperLocalizationImportTests(unittest.TestCase):
    def test_installed_helper_can_import_its_localization_module(self):
        with tempfile.TemporaryDirectory() as directory:
            helper_path = Path(directory) / "admin_helper.py"
            translations_path = Path(directory) / "steamos_wled_manager_i18n.py"
            shutil.copyfile(admin_helper.__file__, helper_path)
            shutil.copyfile(i18n.__file__, translations_path)

            result = subprocess.run(
                [sys.executable, str(helper_path), "apply", "--help"],
                check=False,
                capture_output=True,
                text=True,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--language", result.stdout)


class SteamAutostartTests(unittest.TestCase):
    def test_autostart_launches_visible_steam_window(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "autostart" / "steam-steamos-wled.desktop"
            user = SimpleNamespace(pw_uid=1000, pw_gid=1000)

            def write_file(target, data, mode=0o644, owner=None):
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_bytes(data)

            with mock.patch.object(
                admin_helper,
                "_autostart_path",
                return_value=(user, path),
            ):
                with mock.patch.object(
                    admin_helper.Path,
                    "is_file",
                    return_value=True,
                ):
                    with mock.patch.object(
                        admin_helper,
                        "atomic_write",
                        side_effect=write_file,
                    ):
                        admin_helper._set_autostart(
                            True,
                            user.pw_uid,
                            language="en",
                        )

            content = path.read_text(encoding="utf-8")
            self.assertIn(
                "Exec=/usr/local/bin/steam-steamos-wled\n",
                content,
            )
            self.assertNotIn("-silent", content)

    def test_manager_recognizes_new_and_legacy_autostart_entries(self):
        user = SimpleNamespace(pw_dir="")
        for command in (
            "Exec=/usr/local/bin/steam-steamos-wled",
            "Exec=/usr/local/bin/steam-steamos-wled -silent",
        ):
            with self.subTest(command=command):
                with tempfile.TemporaryDirectory() as directory:
                    user.pw_dir = directory
                    path = (
                        Path(directory)
                        / ".config"
                        / "autostart"
                        / steamos_wled_manager.AUTOSTART_NAME
                    )
                    path.parent.mkdir(parents=True)
                    path.write_text(
                        f"[Desktop Entry]\n{command}\n",
                        encoding="utf-8",
                    )
                    with mock.patch.object(
                        steamos_wled_manager,
                        "pwd",
                        SimpleNamespace(getpwuid=mock.Mock(return_value=user)),
                    ):
                        with mock.patch.object(
                            steamos_wled_manager,
                            "os",
                            SimpleNamespace(getuid=lambda: 1000),
                        ):
                            self.assertTrue(
                                steamos_wled_manager._autostart_enabled()
                            )


class SteamOSReadonlyTests(unittest.TestCase):
    @mock.patch.object(admin_helper, "_is_steamos", return_value=True)
    @mock.patch.object(
        admin_helper.shutil,
        "which",
        return_value="/usr/bin/steamos-readonly",
    )
    @mock.patch.object(
        admin_helper.subprocess,
        "run",
        side_effect=[
            SimpleNamespace(returncode=0, stdout="enabled", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        ],
    )
    def test_temporarily_unlocks_and_restores_readonly_state(
        self, run, _which, _is_steamos
    ):
        was_readonly = admin_helper._temporarily_make_writable()
        admin_helper._restore_readonly(was_readonly)

        self.assertTrue(was_readonly)
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["steamos-readonly", "status"],
                ["steamos-readonly", "disable"],
                ["steamos-readonly", "enable"],
            ],
        )


class ApplySettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "steamos-wled.conf"
        self.config_patch = mock.patch.object(
            admin_helper, "CONFIG_PATH", self.config_path
        )
        self.config_patch.start()
        self.settings = {
            "output_mode": "wled",
            "wled_host": "192.168.1.50",
            "wled_port": "21324",
            "num_leds": "17",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        }

    def tearDown(self):
        self.config_patch.stop()
        self.temp_dir.cleanup()

    def test_writes_configuration_and_restarts_service(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stderr=""))
        admin_helper.apply_settings(self.settings, runner=runner)

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.config_path)
        self.assertEqual(
            parser.get("steamos-wled", "wled_host"), "192.168.1.50"
        )
        runner.assert_called_once_with(
            ["systemctl", "restart", admin_helper.SERVICE_NAME],
            check=False,
            capture_output=True,
            text=True,
            timeout=admin_helper.SYSTEMCTL_TIMEOUT,
        )

    def test_writes_overlay_settings_with_the_legacy_pair_in_sync(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stderr=""))
        settings = dict(
            self.settings,
            overlay_mode="idle_only",
            notify_overlay=False,
            temp_overlay=True,
            temp_threshold_warm="55",
            temp_threshold_hot="70",
            audio_mode="pulse",
        )
        admin_helper.apply_settings(settings, runner=runner)

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.config_path)
        section = "steamos-wled"
        self.assertEqual(parser.get(section, "overlay_mode"), "idle_only")
        self.assertEqual(parser.get(section, "overlay_over_steam"), "false")
        self.assertEqual(parser.get(section, "overlay_enabled"), "true")
        self.assertEqual(parser.get(section, "notify_overlay"), "false")
        self.assertEqual(parser.get(section, "temp_overlay"), "true")
        self.assertEqual(parser.get(section, "temp_threshold_warm"), "55")
        self.assertEqual(parser.get(section, "audio_mode"), "pulse")

    def test_writes_spectrum_settings(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stderr=""))
        admin_helper.apply_settings(dict(
            self.settings,
            audio_mode="spectrum",
            audio_palette="ratio",
            spectrum_agc="lazy",
            spectrum_attack="0.5",
            spectrum_release="0.4",
            beat_flash="off",
            beat_sensitivity="1.8",
        ), runner=runner)

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.config_path)
        section = "steamos-wled"
        self.assertEqual(parser.get(section, "audio_palette"), "ratio")
        self.assertEqual(parser.get(section, "spectrum_agc"), "lazy")
        self.assertEqual(parser.get(section, "spectrum_attack"), "0.5")
        self.assertEqual(parser.get(section, "spectrum_release"), "0.4")
        self.assertEqual(parser.get(section, "beat_flash"), "false")
        self.assertEqual(parser.get(section, "beat_sensitivity"), "1.8")

    def test_off_mode_disables_overlays_in_the_config(self):
        runner = mock.Mock(return_value=SimpleNamespace(returncode=0, stderr=""))
        admin_helper.apply_settings(
            dict(self.settings, overlay_mode="off"), runner=runner)

        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.config_path)
        self.assertEqual(
            parser.get("steamos-wled", "overlay_enabled"), "false")

    def test_legacy_audio_user_key_is_preserved_but_ignored(self):
        original = b"[steamos-wled]\naudio_user = oldaccount\n"
        settings = admin_helper.validate_settings({
            "output_mode": "wled",
            "wled_host": "192.168.1.50",
            "wled_port": "21324",
            "num_leds": "17",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        })
        data = admin_helper._config_bytes(settings, original)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(data.decode("utf-8"))
        # Left in place so a manual downgrade still works, but the bridge
        # no longer reads it.
        self.assertEqual(
            parser.get("steamos-wled", "audio_user"), "oldaccount")

    def test_restart_failure_restores_previous_configuration(self):
        original = b"[steamos-wled]\nwled_host = old-host\n"
        self.config_path.write_bytes(original)
        runner = mock.Mock(
            side_effect=[
                SimpleNamespace(returncode=1, stderr="restart failed"),
                SimpleNamespace(returncode=0, stderr=""),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "已尝试恢复原配置"):
            admin_helper.apply_settings(self.settings, runner=runner)

        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(runner.call_count, 2)

    def test_rollback_restart_failure_is_reported(self):
        original = b"[steamos-wled]\nwled_host = old-host\n"
        self.config_path.write_bytes(original)
        runner = mock.Mock(
            side_effect=[
                SimpleNamespace(returncode=1, stderr="apply restart failed"),
                SimpleNamespace(returncode=1, stderr="rollback restart failed"),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "rollback restart failed"):
            admin_helper.apply_settings(self.settings, runner=runner)

        self.assertEqual(self.config_path.read_bytes(), original)

    def test_restart_timeout_restores_configuration(self):
        original = b"[steamos-wled]\nwled_host = old-host\n"
        self.config_path.write_bytes(original)
        runner = mock.Mock(
            side_effect=[
                subprocess.TimeoutExpired(
                    ["systemctl", "restart", admin_helper.SERVICE_NAME],
                    admin_helper.SYSTEMCTL_TIMEOUT,
                ),
                SimpleNamespace(returncode=0, stderr=""),
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "timed out"):
            admin_helper.apply_settings(self.settings, runner=runner)

        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(runner.call_count, 2)

    def test_restart_failure_removes_new_config_when_none_existed(self):
        runner = mock.Mock(
            side_effect=[
                SimpleNamespace(returncode=1, stderr="restart failed"),
                SimpleNamespace(returncode=0, stderr=""),
            ]
        )
        with self.assertRaises(RuntimeError):
            admin_helper.apply_settings(self.settings, runner=runner)
        self.assertFalse(self.config_path.exists())

    def test_invalid_settings_do_not_touch_config(self):
        self.settings["num_leds"] = "0"
        runner = mock.Mock()
        with self.assertRaises(ValueError):
            admin_helper.apply_settings(self.settings, runner=runner)
        runner.assert_not_called()
        self.assertFalse(self.config_path.exists())


class ConfigEncodingTests(unittest.TestCase):
    """Configs written on Windows must not break the manager."""

    def test_legacy_codepage_original_is_preserved_and_rewritten(self):
        original = (
            "[steamos-wled]\n# 中文注释\nwled_host = old-host\n"
            "unknown_key = keep-me\n"
        ).encode("gb18030")
        settings = admin_helper.validate_settings({
            "output_mode": "wled",
            "wled_host": "192.168.1.50",
            "wled_port": "21324",
            "num_leds": "17",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        })
        data = admin_helper._config_bytes(settings, original)
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(data.decode("utf-8"))
        self.assertEqual(
            parser.get("steamos-wled", "wled_host"), "192.168.1.50")
        self.assertEqual(
            parser.get("steamos-wled", "unknown_key"), "keep-me")

    def test_utf16_original_is_rewritten_as_utf8(self):
        original = "[steamos-wled]\nwled_host = old-host\n".encode("utf-16")
        settings = admin_helper.validate_settings({
            "output_mode": "wled",
            "wled_host": "192.168.1.51",
            "wled_port": "21324",
            "num_leds": "17",
            "usb_device": "/dev/ttyACM0",
            "usb_baud": "115200",
            "usb_protocol": "adalight",
        })
        data = admin_helper._config_bytes(settings, original)
        self.assertFalse(data.startswith(b"\xff\xfe"))
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(data.decode("utf-8"))
        self.assertEqual(
            parser.get("steamos-wled", "wled_host"), "192.168.1.51")

    def test_manager_loads_a_legacy_codepage_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "steamos-wled.conf"
            path.write_bytes(
                "[steamos-wled]\n# 中文注释\nwled_host = 10.0.0.9\n"
                .encode("gb18030"))
            settings = steamos_wled_manager.load_settings(
                str(path), language="en")
        self.assertEqual(settings["wled_host"], "10.0.0.9")


if __name__ == "__main__":
    unittest.main()
