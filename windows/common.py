# SPDX-License-Identifier: GPL-2.0+
"""Shared Windows-side bootstrap for the steamos-wled port.

Everything in ``windows/`` is additive: the original ``bridge`` and
``manager`` packages are imported from the repository root, never edited.
This module keeps that path juggling, the per-user state locations and the
small Windows runtime tweaks (DPI awareness, file logging) in one place.
"""

import logging
import logging.handlers
import os
import sys
import tempfile
from pathlib import Path

WINDOWS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = WINDOWS_DIR.parent
BRIDGE_DIR = PROJECT_ROOT / "bridge"
MANAGER_DIR = PROJECT_ROOT / "manager"

DEFAULT_EVENT_PORT = 21325
DEFAULT_USB_DEVICE = "COM3"
TASK_NAME = "steamos-wled"
MANAGER_SHORTCUT = "SteamOS WLED Settings.lnk"

_PATHS_READY = False


def ensure_stdio():
    """pythonw has no console; give stray print() calls a sink."""
    if sys.stdout is None and sys.stderr is None:
        sink = None
        try:
            directory = log_dir()
            directory.mkdir(parents=True, exist_ok=True)
            sink = open(directory / "console.log", "a", encoding="utf-8")
        except OSError:
            pass
        if sink is None:
            sink = open(os.devnull, "w", encoding="utf-8")
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        else:
            sys.stdout = sink
        sys.stderr = sink
    elif sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    elif sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def bootstrap_paths():
    """Make the original project packages importable, once.

    ``bridge`` modules use bare imports (``from overlays import ...``), so
    both the repository root and ``bridge/`` have to be on ``sys.path``.
    The installed copy keeps the same layout, so this works there too.
    """
    global _PATHS_READY
    if _PATHS_READY:
        return
    for path in (str(PROJECT_ROOT), str(BRIDGE_DIR)):
        if path not in sys.path:
            sys.path.insert(0, path)
    _PATHS_READY = True


def state_dir():
    """Per-user state directory (config, logs, PID file)."""
    override = os.environ.get("STEAMOS_WLED_STATE_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / "steamos-wled"
    return Path.home() / ".config" / "steamos-wled"


def install_dir():
    """Where the installer copies the runnable tree."""
    override = os.environ.get("STEAMOS_WLED_INSTALL_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "steamos-wled"
    return Path.home() / "steamos-wled"


def config_path():
    override = os.environ.get("STEAMOS_WLED_CONFIG")
    if override:
        return Path(override).expanduser()
    return state_dir() / "steamos-wled.conf"


def log_dir():
    return state_dir() / "logs"


def pid_path():
    return state_dir() / "bridge.pid"


def event_host():
    return os.environ.get("STEAMOS_WLED_EVENT_HOST", "127.0.0.1")


def event_port():
    try:
        return int(os.environ.get("STEAMOS_WLED_EVENT_PORT",
                                  DEFAULT_EVENT_PORT))
    except ValueError:
        return DEFAULT_EVENT_PORT


def event_address():
    return event_host(), event_port()


def ensure_state_dir():
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def atomic_write_bytes(path, data):
    """Write *data* to *path* through a sibling temporary file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="wb", dir=str(path.parent), prefix=path.name + ".",
        delete=False,
    )
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, path)
    except Exception:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def atomic_write_text(path, text):
    atomic_write_bytes(path, text.encode("utf-8"))


def setup_logging(name, filename):
    """Console log when one exists, otherwise a rotating file in state dir."""
    handlers = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    try:
        directory = log_dir()
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            directory / filename, maxBytes=1_000_000, backupCount=3,
            encoding="utf-8")
        handlers.append(file_handler)
    except OSError:
        pass
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )
    return logging.getLogger(name)


def enable_dpi_awareness():
    """Opt into per-monitor DPI scaling before Tk creates its window."""
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def preferred_ui_font():
    if os.name != "nt":
        return None
    # Microsoft YaHei UI ships with Windows and covers both Chinese and
    # Latin labels; Tk falls back on its own if it is missing.
    return "Microsoft YaHei UI"
