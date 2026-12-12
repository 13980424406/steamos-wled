# SPDX-License-Identifier: GPL-2.0+
"""Process and Scheduled Task control for the Windows port.

The bridge runs as a per-user logon task rather than a Windows service:
audio loopback, notifications and desktop integration all belong to the
interactive session.  This module keeps the task/process details out of
the manager and the privileged-helper shim.
"""

import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from windows.common import (
    MANAGER_SHORTCUT,
    PROJECT_ROOT,
    TASK_NAME,
    pid_path,
)

log = logging.getLogger("steamos_wled_service")

RUN_BRIDGE = PROJECT_ROOT / "windows" / "run_bridge.pyw"


def _run(command, timeout=15):
    return subprocess.run(
        command, check=False, capture_output=True, text=True,
        timeout=timeout)


def is_windows():
    return os.name == "nt"


def task_exists():
    if not is_windows():
        return False
    try:
        return _run(["schtasks", "/Query", "/TN", TASK_NAME]).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def read_pid():
    try:
        return int(pid_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def process_alive(pid):
    if pid is None or pid <= 0:
        return False
    if is_windows():
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not ctypes.windll.kernel32.GetExitCodeProcess(
                        handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == 259  # STILL_ACTIVE
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _bridge_script():
    return RUN_BRIDGE


def _pythonw():
    executable = Path(sys.executable)
    if executable.name.lower() == "python.exe":
        candidate = executable.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(executable)


def _spawn_bridge():
    flags = 0
    if is_windows():
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    process = subprocess.Popen(
        [_pythonw(), str(_bridge_script())],
        cwd=str(PROJECT_ROOT),
        close_fds=True,
        creationflags=flags,
    )
    return process


def start():
    if task_exists():
        result = _run(["schtasks", "/Run", "/TN", TASK_NAME])
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(detail or "could not start the scheduled task")
    else:
        _spawn_bridge()
    if not wait_until_running(timeout=10):
        raise RuntimeError("bridge did not answer after start")


def stop():
    if task_exists():
        _run(["schtasks", "/End", "/TN", TASK_NAME])
    pid = read_pid()
    if process_alive(pid):
        if is_windows():
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           check=False, capture_output=True)
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
        for _ in range(20):
            if not process_alive(pid):
                break
            time.sleep(0.1)


def restart():
    stop()
    start()


def remove_task():
    if not task_exists():
        return
    _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])


def shortcut_paths():
    paths = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.append(Path(appdata) / "Microsoft" / "Windows" /
                     "Start Menu" / "Programs" / MANAGER_SHORTCUT)
        paths.append(Path(appdata) / "Microsoft" / "Windows" /
                     "Start Menu" / "Programs" / "Startup" /
                     "steamos-wled bridge.lnk")
    paths.append(Path.home() / "Desktop" / MANAGER_SHORTCUT)
    return paths


def remove_shortcuts():
    for path in shortcut_paths():
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def wait_until_running(timeout=10):
    from windows.bridge import win_events
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if win_events.ping(timeout=0.3) or process_alive(read_pid()):
            return True
        time.sleep(0.2)
    return False


def status():
    """Return a systemctl-compatible word for the manager's status line."""
    try:
        from windows.bridge import win_events
        if win_events.ping(timeout=0.25):
            return "active"
    except Exception:
        pass
    if process_alive(read_pid()):
        return "active"
    return "inactive"
