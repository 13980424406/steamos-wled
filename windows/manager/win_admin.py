# SPDX-License-Identifier: GPL-2.0+
"""Windows replacement for the privileged manager helper.

The original ``manager.admin_helper.main`` already owns the complete CLI
contract used by the Tk manager.  Rather than duplicate it, the four
globals it dispatches through are replaced at runtime:

* ``_require_root``  - the per-user install needs no elevation;
* ``validate_settings`` - accepts COM ports instead of /dev paths;
* ``apply_settings`` - writes the user config and restarts the logon task;
* ``run_uninstaller`` - invokes the PowerShell uninstaller.
"""

import os
import subprocess

from windows.common import (
    PROJECT_ROOT,
    atomic_write_bytes,
    bootstrap_paths,
    config_path,
)
from windows.manager import win_service

bootstrap_paths()

from manager import admin_helper as ah  # noqa: E402
from manager.i18n import translate  # noqa: E402

UNINSTALL_SCRIPT = PROJECT_ROOT / "windows" / "uninstall.ps1"

_original_validate = ah.validate_settings


def validate_settings(settings, language="zh"):
    """Validate with the original rules, allowing ``COM3`` device names."""
    # argparse leaves unset optional switches as None; the original
    # validator expects them absent so its defaults apply.
    settings = {key: value for key, value in dict(settings).items()
                if value is not None}
    device = str(settings.get("usb_device", "")).strip()
    if not device or any(char.isspace() for char in device) or any(
            ord(char) < 32 or ord(char) == 127 for char in device):
        raise ValueError(translate(language, "usb_device_invalid"))

    normalized = dict(settings)
    normalized["usb_device"] = (
        device if device.startswith("/")
        else "/dev/" + device.replace("\\", "/")
    )
    validated = _original_validate(normalized, language=language)
    validated["usb_device"] = device
    return validated


def apply_settings(settings, autostart=None, uid=None,
                   runner=subprocess.run, language="zh"):
    """Validate, write the per-user config, then restart the bridge task."""
    validated = validate_settings(settings, language=language)
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = path.read_bytes() if path.exists() else None
    data = ah._config_bytes(validated, old_bytes)
    ah.atomic_write(path, data)
    try:
        win_service.restart()
    except Exception as exc:
        try:
            if old_bytes is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, old_bytes)
        except OSError:
            pass
        raise RuntimeError(
            translate(language, "apply_rollback", detail=exc)) from exc


def run_uninstaller(remove_config=False, runner=subprocess.run,
                    language="zh"):
    if os.name != "nt":
        return subprocess.CompletedProcess(
            ["uninstall.ps1"], 0, stdout="skipped on this platform\n",
            stderr="")
    command = [
        "powershell", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", str(UNINSTALL_SCRIPT),
        "-InstallDir", str(PROJECT_ROOT),
    ]
    if remove_config:
        command.append("-RemoveConfig")
    return subprocess.run(command, check=False, timeout=300)


def configure():
    """Install the Windows replacements into the original helper module."""
    ah._require_root = lambda language="zh": None
    ah.validate_settings = validate_settings
    ah.apply_settings = apply_settings
    ah.run_uninstaller = run_uninstaller


def main(argv=None):
    configure()
    return ah.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
