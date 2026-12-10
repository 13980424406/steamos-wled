#!/usr/bin/env python3
"""Privileged operations for the unprivileged Tk configuration manager."""

import argparse
import configparser
import locale
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import pwd
except ImportError:
    pwd = None

if __package__:
    from .i18n import LANGUAGES, get_system_language, translate
elif Path(__file__).with_name("steamos_wled_manager_i18n.py").is_file():
    from steamos_wled_manager_i18n import LANGUAGES, get_system_language, translate
else:
    from i18n import LANGUAGES, get_system_language, translate


CONFIG_PATH = Path("/etc/steamos-wled.conf")
SERVICE_NAME = "steamos-wled.service"
UNINSTALL_PATH = Path("/opt/steamos-wled/uninstall.sh")
AUTOSTART_NAME = "steam-steamos-wled.desktop"
VALID_OUTPUT_MODES = {"wled", "usb", "both"}
VALID_OVERLAY_MODES = {"preempt", "blend", "idle_only", "off"}
VALID_AUDIO_MODES = {"gradient", "solid", "pulse", "spectrum", "bass"}
VALID_AUDIO_DIRECTIONS = {"ltr", "rtl", "center"}
VALID_AUDIO_PALETTES = {"spectrum", "hue", "ratio"}
VALID_SPECTRUM_AGC = {"off", "normal", "vivid", "lazy"}
VALID_USB_BAUDS = {
    115200, 230400, 460800, 500000, 576000, 921600, 1000000, 1500000,
}
VALID_USB_PROTOCOLS = {"adalight", "json"}
SYSTEMCTL_TIMEOUT = 30

# The three audio colours the manager edits; the bridge defaults have to
# match (see AUDIO_SPEC in bridge/overlays.py).
DEFAULT_COLORS = {
    "audio_color_low": (0, 255, 0),
    "audio_color_high": (255, 0, 0),
    "audio_solid_color": (0, 174, 239),
}

OVERLAY_BOOLEAN_DEFAULTS = {
    "notify_overlay": True,
    "achievement_overlay": True,
    "boot_animation": True,
    "shutdown_animation": True,
    "suspend_animation": True,
    "resume_animation": True,
    "temp_overlay": False,
    "audio_overlay": False,
    "hide_steam_effect": False,
    "hide_download_progress": False,
    "beat_flash": True,
}


def _colour_setting(settings, key, language="zh"):
    """Validate an ``R,G,B`` colour and return it normalised."""
    raw = settings.get(key, "%d,%d,%d" % DEFAULT_COLORS[key])
    parts = str(raw).split(",")
    try:
        channels = [int(part.strip()) for part in parts]
    except (TypeError, ValueError) as exc:
        raise ValueError(translate(language, "audio_color_invalid",
                                   setting=key, value=raw)) from exc
    if len(channels) != 3 or any(c < 0 or c > 255 for c in channels):
        raise ValueError(translate(language, "audio_color_invalid",
                                   setting=key, value=raw))
    return "%d,%d,%d" % tuple(channels)


def _bool_setting(settings, key, default, language="zh"):
    value = settings.get(key, default)
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(translate(language, "overlay_boolean_invalid", setting=key))


def validate_settings(settings, language="zh"):
    """Validate settings received over argv before writing privileged files."""
    mode = str(settings["output_mode"]).strip().lower()
    host = str(settings["wled_host"]).strip()
    device = str(settings["usb_device"]).strip()
    protocol = str(settings["usb_protocol"]).strip().lower()

    if mode not in VALID_OUTPUT_MODES:
        raise ValueError(translate(language, "output_mode_invalid"))
    if mode != "usb" and not host:
        raise ValueError(translate(language, "wled_host_required"))
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in host):
        raise ValueError(translate(language, "wled_host_invalid"))
    if any(ord(char) < 32 or ord(char) == 127 for char in device):
        raise ValueError(translate(language, "usb_device_invalid"))
    if not device.startswith("/"):
        raise ValueError(translate(language, "usb_device_absolute"))
    try:
        port = int(settings["wled_port"])
        led_count = int(settings["num_leds"])
        baud = int(settings["usb_baud"])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            translate(language, "numeric_settings_invalid")
        ) from exc
    if not 1 <= port <= 65535:
        raise ValueError(translate(language, "wled_port_range"))
    if not 1 <= led_count <= 256:
        raise ValueError(translate(language, "led_count_range"))
    if baud not in VALID_USB_BAUDS:
        raise ValueError(translate(language, "usb_baud_invalid"))
    if protocol not in VALID_USB_PROTOCOLS:
        raise ValueError(translate(language, "usb_protocol_invalid"))

    overlay_mode = str(settings.get("overlay_mode", "preempt")).strip().lower()
    if overlay_mode not in VALID_OVERLAY_MODES:
        raise ValueError(translate(language, "overlay_mode_invalid"))
    try:
        blend = float(settings.get("overlay_blend", 0.0))
        notify_duration = float(settings.get("notify_duration", 3.5))
        achievement_duration = float(
            settings.get("achievement_duration", 5.0))
        temp_warm = float(settings.get("temp_threshold_warm", 65.0))
        temp_hot = float(settings.get("temp_threshold_hot", 80.0))
        temp_indicator = int(settings.get("temp_indicator_leds", 0))
        audio_release = float(settings.get("audio_release", 0.8))
        spectrum_attack = float(settings.get("spectrum_attack", 0.7))
        spectrum_release = float(settings.get("spectrum_release", 0.25))
        beat_sensitivity = float(settings.get("beat_sensitivity", 1.35))
        audio_peak_hold = float(settings.get("audio_peak_hold", 0.35))
        audio_peak_fall = float(settings.get("audio_peak_fall", 3.0))
        audio_threshold = float(settings.get("audio_threshold", 0.02))
        audio_level_floor = float(settings.get("audio_level_floor", -46.0))
        audio_level_ceiling = float(settings.get("audio_level_ceiling", -6.0))
        audio_noise_guard = float(settings.get("audio_noise_guard", 1.0))
        spectrum_gain = float(settings.get("spectrum_gain", 1.0))
        spectrum_gamma = float(settings.get("spectrum_gamma", 0.8))
        audio_bass_threshold = float(
            settings.get("audio_bass_threshold", 0.25))
        audio_bass_adapt = float(settings.get("audio_bass_adapt", 5.0))
        audio_bass_release = float(settings.get("audio_bass_release", 0.12))
        temp_hysteresis = float(settings.get("temp_hysteresis", 3.0))
        temp_release = float(settings.get("temp_release", 2.0))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            translate(language, "overlay_numeric_invalid")
        ) from exc
    colours = {key: _colour_setting(settings, key, language)
               for key in DEFAULT_COLORS}

    if not 0.0 <= blend <= 1.0:
        raise ValueError(translate(language, "overlay_blend_range"))
    if overlay_mode == "blend" and blend <= 0:
        raise ValueError(translate(language, "overlay_blend_required"))
    for value in (notify_duration, achievement_duration):
        if not 0.2 <= value <= 60.0:
            raise ValueError(translate(language, "overlay_duration_range"))
    if not -40.0 <= temp_warm < temp_hot <= 150.0:
        raise ValueError(translate(language, "temp_threshold_invalid"))
    if not 0 <= temp_indicator <= 256:
        raise ValueError(translate(language, "temp_indicator_range"))
    if not 0.0 <= audio_release <= 30.0:
        raise ValueError(translate(language, "audio_release_range"))
    if not 1.05 <= beat_sensitivity <= 3.0:
        raise ValueError(translate(language, "beat_sensitivity_range"))
    if not 0.0 <= audio_peak_hold <= 10.0:
        raise ValueError(translate(language, "audio_peak_hold_range"))
    if not 0.05 <= audio_peak_fall <= 30.0:
        raise ValueError(translate(language, "audio_peak_fall_range"))
    if not 0.0 <= audio_threshold <= 1.0:
        raise ValueError(translate(language, "audio_threshold_range"))
    if not 0.2 <= spectrum_gain <= 4.0:
        raise ValueError(translate(language, "spectrum_gain_range"))
    if not 0.2 <= spectrum_gamma <= 3.0:
        raise ValueError(translate(language, "spectrum_gamma_range"))
    if not -80.0 <= audio_level_floor <= -6.0:
        raise ValueError(translate(language, "audio_level_floor_range"))
    if not -24.0 <= audio_level_ceiling <= 0.0:
        raise ValueError(translate(language, "audio_level_ceiling_range"))
    if audio_level_ceiling <= audio_level_floor + 6.0:
        raise ValueError(translate(language, "audio_level_ceiling_range"))
    if not 0.0 <= audio_noise_guard <= 1.0:
        raise ValueError(translate(language, "audio_noise_guard_range"))
    if not 0.0 <= audio_bass_threshold <= 0.9:
        raise ValueError(translate(language, "audio_bass_threshold_range"))
    if not 0.0 <= audio_bass_adapt <= 60.0:
        raise ValueError(translate(language, "audio_bass_adapt_range"))
    if not 0.02 <= audio_bass_release <= 5.0:
        raise ValueError(translate(language, "audio_bass_release_range"))
    if not 0.0 <= temp_hysteresis <= 40.0:
        raise ValueError(translate(language, "temp_hysteresis_range"))
    if not 0.0 <= temp_release <= 60.0:
        raise ValueError(translate(language, "temp_release_range"))

    audio_mode = str(settings.get("audio_mode", "gradient")).strip().lower()
    if audio_mode not in VALID_AUDIO_MODES:
        raise ValueError(translate(language, "audio_mode_invalid"))
    audio_direction = str(
        settings.get("audio_direction", "ltr")).strip().lower()
    if audio_direction not in VALID_AUDIO_DIRECTIONS:
        raise ValueError(translate(language, "audio_direction_invalid"))

    audio_palette = str(
        settings.get("audio_palette", "spectrum")).strip().lower()
    if audio_palette not in VALID_AUDIO_PALETTES:
        raise ValueError(translate(language, "audio_palette_invalid"))

    spectrum_agc = str(
        settings.get("spectrum_agc", "normal")).strip().lower()
    if spectrum_agc not in VALID_SPECTRUM_AGC:
        raise ValueError(translate(language, "spectrum_agc_invalid"))

    overlay_flags = {
        key: _bool_setting(settings, key, default, language)
        for key, default in OVERLAY_BOOLEAN_DEFAULTS.items()
    }

    result = {
        "output_mode": mode,
        "wled_host": host,
        "wled_port": port,
        "num_leds": led_count,
        "usb_device": device,
        "usb_baud": baud,
        "usb_protocol": protocol,
        "overlay_mode": overlay_mode,
        "overlay_blend": blend,
        "notify_duration": notify_duration,
        "achievement_duration": achievement_duration,
        "temp_threshold_warm": temp_warm,
        "temp_threshold_hot": temp_hot,
        "temp_indicator_leds": temp_indicator,
        "audio_mode": audio_mode,
        "audio_direction": audio_direction,
        "audio_release": audio_release,
        "audio_palette": audio_palette,
        "spectrum_agc": spectrum_agc,
        "spectrum_attack": spectrum_attack,
        "spectrum_release": spectrum_release,
        "beat_sensitivity": beat_sensitivity,
        "audio_peak_hold": audio_peak_hold,
        "audio_peak_fall": audio_peak_fall,
        "audio_threshold": audio_threshold,
        "audio_level_floor": audio_level_floor,
        "audio_level_ceiling": audio_level_ceiling,
        "audio_noise_guard": audio_noise_guard,
        "spectrum_gain": spectrum_gain,
        "spectrum_gamma": spectrum_gamma,
        "audio_bass_threshold": audio_bass_threshold,
        "audio_bass_adapt": audio_bass_adapt,
        "audio_bass_release": audio_bass_release,
        "temp_hysteresis": temp_hysteresis,
        "temp_release": temp_release,
    }
    result.update(colours)
    result.update(overlay_flags)
    return result


def atomic_write(path, data, mode=0o644, owner=None):
    """Atomically replace a file and optionally set its ownership."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, mode)
        if owner is not None:
            os.chown(temp_name, owner[0], owner[1])
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _is_steamos():
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if line.startswith("ID="):
                return line.partition("=")[2].strip().strip('"') == "steamos"
    except OSError:
        return False
    return False


def _run_readonly_command(action, language="zh"):
    try:
        result = subprocess.run(
            ["steamos-readonly", action],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            translate(
                language,
                "readonly_command_error",
                action=action,
                detail=exc,
            )
        ) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            detail
            or translate(
                language,
                "readonly_command_failed",
                action=action,
            )
        )
    return result


def _temporarily_make_writable(language="zh"):
    if not _is_steamos() or not shutil.which("steamos-readonly"):
        return False
    status = _run_readonly_command("status", language)
    state = f"{status.stdout}\n{status.stderr}".lower()
    if "enabled" not in state:
        if "disabled" in state:
            return False
        raise RuntimeError(translate(language, "readonly_status_unknown"))
    _run_readonly_command("disable", language)
    return True


def _restore_readonly(was_readonly, language="zh"):
    if not was_readonly:
        return
    try:
        _run_readonly_command("enable", language)
    except RuntimeError as exc:
        raise RuntimeError(
            translate(
                language,
                "readonly_restore_failed",
                detail=exc,
            )
        ) from exc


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


def _flag(value):
    return "true" if value else "false"


def _config_bytes(settings, original):
    config = configparser.ConfigParser(interpolation=None)
    if original is not None:
        config.read_string(_decode_config_bytes(original))
    section = "steamos-wled"
    if not config.has_section(section):
        config.add_section(section)
    values = {
        "output_mode": settings["output_mode"],
        "wled_host": settings["wled_host"],
        "wled_port": str(settings["wled_port"]),
        "num_leds": str(settings["num_leds"]),
        "usb_serial_device": settings["usb_device"],
        "usb_serial_baud": str(settings["usb_baud"]),
        "usb_serial_protocol": settings["usb_protocol"],
        # The explicit mode wins in the bridge; keep the legacy pair in
        # sync so an older bridge build still behaves the same.
        "overlay_mode": settings["overlay_mode"],
        "overlay_enabled": _flag(settings["overlay_mode"] != "off"),
        "overlay_over_steam": _flag(
            settings["overlay_mode"] in ("preempt", "blend")),
        "overlay_blend": "%g" % settings["overlay_blend"],
        "notify_overlay": _flag(settings["notify_overlay"]),
        "notify_duration": "%g" % settings["notify_duration"],
        "achievement_overlay": _flag(settings["achievement_overlay"]),
        "achievement_duration": "%g" % settings["achievement_duration"],
        "boot_animation": _flag(settings["boot_animation"]),
        "shutdown_animation": _flag(settings["shutdown_animation"]),
        "suspend_animation": _flag(settings["suspend_animation"]),
        "resume_animation": _flag(settings["resume_animation"]),
        "temp_overlay": _flag(settings["temp_overlay"]),
        "temp_threshold_warm": "%g" % settings["temp_threshold_warm"],
        "temp_threshold_hot": "%g" % settings["temp_threshold_hot"],
        "temp_indicator_leds": str(settings["temp_indicator_leds"]),
        "audio_overlay": _flag(settings["audio_overlay"]),
        "hide_steam_effect": _flag(settings["hide_steam_effect"]),
        "hide_download_progress": _flag(settings["hide_download_progress"]),
        "audio_mode": settings["audio_mode"],
        "audio_direction": settings["audio_direction"],
        "audio_release": "%g" % settings["audio_release"],
        "audio_palette": settings["audio_palette"],
        "spectrum_agc": settings["spectrum_agc"],
        "spectrum_attack": "%g" % settings["spectrum_attack"],
        "spectrum_release": "%g" % settings["spectrum_release"],
        "beat_flash": _flag(settings["beat_flash"]),
        "beat_sensitivity": "%g" % settings["beat_sensitivity"],
        "audio_peak_hold": "%g" % settings["audio_peak_hold"],
        "audio_peak_fall": "%g" % settings["audio_peak_fall"],
        "audio_threshold": "%g" % settings["audio_threshold"],
        "audio_level_floor": "%g" % settings["audio_level_floor"],
        "audio_level_ceiling": "%g" % settings["audio_level_ceiling"],
        "audio_noise_guard": "%g" % settings["audio_noise_guard"],
        "spectrum_gain": "%g" % settings["spectrum_gain"],
        "spectrum_gamma": "%g" % settings["spectrum_gamma"],
        "audio_bass_threshold": "%g" % settings["audio_bass_threshold"],
        "audio_bass_adapt": "%g" % settings["audio_bass_adapt"],
        "audio_bass_release": "%g" % settings["audio_bass_release"],
        "temp_hysteresis": "%g" % settings["temp_hysteresis"],
        "temp_release": "%g" % settings["temp_release"],
        "audio_color_low": settings["audio_color_low"],
        "audio_color_high": settings["audio_color_high"],
        "audio_solid_color": settings["audio_solid_color"],
    }
    for key, value in values.items():
        config.set(section, key, value)
    from io import StringIO

    output = StringIO()
    config.write(output)
    return output.getvalue().encode("utf-8")


def _autostart_path(uid, language="zh"):
    if pwd is None:
        raise RuntimeError(translate(language, "linux_only"))
    try:
        user = pwd.getpwuid(uid)
    except KeyError as exc:
        raise ValueError(translate(language, "desktop_user_unknown")) from exc
    if uid < 1000 or uid >= 60000:
        raise ValueError(translate(language, "desktop_user_unsupported"))
    return user, Path(user.pw_dir) / ".config" / "autostart" / AUTOSTART_NAME


def _set_autostart(enabled, uid, language="zh"):
    user, path = _autostart_path(uid, language)
    if path.is_symlink():
        raise ValueError(
            translate(language, "autostart_symlink", path=path)
        )
    current = path.read_text(encoding="utf-8") if path.exists() else None
    owned = current is not None and (
        "X-SteamOS-WLED-Managed=true" in current
        or any(
            line.strip()
            in {
                "Exec=/usr/local/bin/steam-steamos-wled",
                "Exec=/usr/local/bin/steam-steamos-wled -silent",
            }
            for line in current.splitlines()
        )
    )
    if current is not None and not owned:
        raise ValueError(
            translate(language, "autostart_existing", path=path)
        )

    if enabled:
        launcher = "/usr/local/bin/steam-steamos-wled"
        if not Path(launcher).is_file():
            raise ValueError(translate(language, "launcher_missing"))
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Steam (SteamOS LED compatibility)\n"
            "Comment=Start Steam with the SteamOS LED compatibility shim\n"
            f"Exec={launcher}\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n"
            "X-SteamOS-WLED-Managed=true\n"
        ).encode("utf-8")
        atomic_write(path, content, owner=(user.pw_uid, user.pw_gid))
    elif owned:
        path.unlink()


def apply_settings(
    settings,
    autostart=None,
    uid=None,
    runner=subprocess.run,
    language="zh",
):
    """Write configuration and restart service, rolling back on failure."""
    validated = validate_settings(settings, language)
    if CONFIG_PATH.is_symlink():
        raise ValueError(
            translate(language, "config_symlink", path=CONFIG_PATH)
        )
    old_exists = CONFIG_PATH.exists()
    old_bytes = CONFIG_PATH.read_bytes() if old_exists else None
    old_mode = CONFIG_PATH.stat().st_mode & 0o777 if old_exists else 0o644
    old_autostart = None
    autostart_path = None

    if autostart is not None:
        if uid is None:
            raise ValueError(translate(language, "desktop_uid_missing"))
        user, autostart_path = _autostart_path(uid, language)
        if autostart_path.is_symlink():
            raise ValueError(
                translate(
                    language,
                    "autostart_symlink",
                    path=autostart_path,
                )
            )
        old_autostart = (
            autostart_path.read_bytes() if autostart_path.exists() else None
        )

    readonly_was_enabled = _temporarily_make_writable(language)
    try:
        atomic_write(CONFIG_PATH, _config_bytes(validated, old_bytes), mode=old_mode)
        try:
            if autostart is not None:
                _set_autostart(autostart, uid, language)
            result = runner(
                ["systemctl", "restart", SERVICE_NAME],
                check=False,
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
            )
            if result.returncode:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    detail or translate(language, "systemctl_restart_failed")
                )
        except Exception as exc:
            rollback_errors = []
            try:
                if old_exists:
                    atomic_write(CONFIG_PATH, old_bytes, mode=old_mode)
                else:
                    CONFIG_PATH.unlink(missing_ok=True)
            except OSError as rollback_exc:
                rollback_errors.append(f"config restore: {rollback_exc}")
            if autostart_path is not None:
                try:
                    if old_autostart is None:
                        autostart_path.unlink(missing_ok=True)
                    else:
                        atomic_write(
                            autostart_path,
                            old_autostart,
                            owner=(user.pw_uid, user.pw_gid),
                        )
                except OSError as rollback_exc:
                    rollback_errors.append(f"autostart restore: {rollback_exc}")
            try:
                rollback_result = runner(
                    ["systemctl", "restart", SERVICE_NAME],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=SYSTEMCTL_TIMEOUT,
                )
                if rollback_result.returncode:
                    rollback_detail = (
                        rollback_result.stderr or rollback_result.stdout or ""
                    ).strip()
                    rollback_errors.append(
                        rollback_detail or "systemctl restart returned a failure status"
                    )
            except (OSError, subprocess.TimeoutExpired) as rollback_exc:
                rollback_errors.append(f"service restart: {rollback_exc}")
            detail = str(exc)
            if rollback_errors:
                detail += "; rollback errors: " + "; ".join(rollback_errors)
            raise RuntimeError(
                translate(language, "apply_rollback", detail=detail)
            ) from exc
    finally:
        _restore_readonly(readonly_was_enabled, language)


def run_uninstaller(
    remove_config=False,
    runner=subprocess.run,
    language="zh",
):
    if not UNINSTALL_PATH.is_file():
        raise FileNotFoundError(translate(language, "uninstaller_missing"))
    command = ["/usr/bin/bash", str(UNINSTALL_PATH)]
    if remove_config:
        command.append("--remove-config")
    return runner(command, check=False, timeout=300)


def _require_root(language="zh"):
    if os.geteuid() != 0:
        raise PermissionError(translate(language, "root_required"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="steamos-wled privileged helper")
    subparsers = parser.add_subparsers(dest="action", required=True)

    apply_parser = subparsers.add_parser("apply")
    apply_parser.add_argument(
        "--language",
        choices=LANGUAGES,
        default=get_system_language(),
    )
    apply_parser.add_argument("--output-mode", required=True)
    apply_parser.add_argument("--wled-host", default="")
    apply_parser.add_argument("--wled-port", required=True)
    apply_parser.add_argument("--num-leds", required=True)
    apply_parser.add_argument("--usb-device", required=True)
    apply_parser.add_argument("--usb-baud", required=True)
    apply_parser.add_argument("--usb-protocol", required=True)
    apply_parser.add_argument("--steam-autostart", choices=("on", "off"))
    apply_parser.add_argument(
        "--overlay-mode", choices=sorted(VALID_OVERLAY_MODES),
        default="preempt",
    )
    apply_parser.add_argument("--overlay-blend", default="0")
    apply_parser.add_argument("--notify-overlay", choices=("on", "off"))
    apply_parser.add_argument("--notify-duration", default="3.5")
    apply_parser.add_argument("--achievement-overlay", choices=("on", "off"))
    apply_parser.add_argument("--achievement-duration", default="5.0")
    apply_parser.add_argument("--boot-animation", choices=("on", "off"))
    apply_parser.add_argument("--shutdown-animation", choices=("on", "off"))
    apply_parser.add_argument("--suspend-animation", choices=("on", "off"))
    apply_parser.add_argument("--resume-animation", choices=("on", "off"))
    apply_parser.add_argument("--temp-overlay", choices=("on", "off"))
    apply_parser.add_argument("--temp-threshold-warm", default="65")
    apply_parser.add_argument("--temp-threshold-hot", default="80")
    apply_parser.add_argument("--temp-indicator-leds", default="0")
    apply_parser.add_argument("--audio-overlay", choices=("on", "off"))
    apply_parser.add_argument("--hide-steam-effect", choices=("on", "off"))
    apply_parser.add_argument(
        "--hide-download-progress", choices=("on", "off"))
    apply_parser.add_argument(
        "--audio-mode", choices=sorted(VALID_AUDIO_MODES),
        default="gradient",
    )
    apply_parser.add_argument(
        "--audio-direction", choices=sorted(VALID_AUDIO_DIRECTIONS),
        default="ltr",
    )
    apply_parser.add_argument("--audio-release", default="0.8")
    apply_parser.add_argument(
        "--audio-palette", choices=sorted(VALID_AUDIO_PALETTES),
        default="spectrum",
    )
    apply_parser.add_argument(
        "--spectrum-agc", choices=sorted(VALID_SPECTRUM_AGC),
        default="normal",
    )
    apply_parser.add_argument("--spectrum-attack", default="0.7")
    apply_parser.add_argument("--spectrum-release", default="0.25")
    apply_parser.add_argument("--beat-flash", choices=("on", "off"))
    apply_parser.add_argument("--beat-sensitivity", default="1.35")
    apply_parser.add_argument("--audio-peak-hold", default="0.35")
    apply_parser.add_argument("--audio-peak-fall", default="3.0")
    apply_parser.add_argument("--audio-threshold", default="0.02")
    apply_parser.add_argument("--audio-level-floor", default="-46")
    apply_parser.add_argument("--audio-level-ceiling", default="-6")
    apply_parser.add_argument("--audio-noise-guard", default="1.0")
    apply_parser.add_argument("--spectrum-gain", default="1.0")
    apply_parser.add_argument("--spectrum-gamma", default="0.8")
    apply_parser.add_argument("--audio-bass-threshold", default="0.25")
    apply_parser.add_argument("--audio-bass-adapt", default="5.0")
    apply_parser.add_argument("--audio-bass-release", default="0.12")
    apply_parser.add_argument("--temp-hysteresis", default="3")
    apply_parser.add_argument("--temp-release", default="2.0")
    apply_parser.add_argument("--audio-color-low", default="0,255,0")
    apply_parser.add_argument("--audio-color-high", default="255,0,0")
    apply_parser.add_argument("--audio-solid-color", default="0,174,239")

    uninstall_parser = subparsers.add_parser("uninstall")
    uninstall_parser.add_argument("--remove-config", action="store_true")
    uninstall_parser.add_argument(
        "--language",
        choices=LANGUAGES,
        default=get_system_language(),
    )

    args = parser.parse_args(argv)
    try:
        _require_root(args.language)
        if args.action == "apply":
            settings = vars(args)
            # argparse stores the tri-state switches as "on"/"off"; the
            # validator expects booleans (or their string spellings).
            for key in OVERLAY_BOOLEAN_DEFAULTS:
                value = settings.get(key)
                if value is not None:
                    settings[key] = value == "on"
            uid = None
            if args.steam_autostart is not None:
                try:
                    uid = int(os.environ["PKEXEC_UID"])
                except (KeyError, ValueError) as exc:
                    raise ValueError(
                        translate(args.language, "desktop_user_unknown")
                    ) from exc
            apply_settings(
                settings,
                autostart=(
                    None
                    if args.steam_autostart is None
                    else args.steam_autostart == "on"
                ),
                uid=uid,
                language=args.language,
            )
            print(translate(args.language, "helper_apply_success"))
        elif args.action == "uninstall":
            result = run_uninstaller(
                args.remove_config,
                language=args.language,
            )
            if result.returncode:
                raise RuntimeError(
                    translate(
                        args.language,
                        "uninstall_exit_code",
                        returncode=result.returncode,
                    )
                )
            print(translate(args.language, "helper_uninstall_success"))
    except (
        OSError,
        ValueError,
        RuntimeError,
        PermissionError,
        subprocess.TimeoutExpired,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
