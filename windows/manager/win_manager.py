# SPDX-License-Identifier: GPL-2.0+
"""Windows shell around the original Tk manager.

The entire UI, validation flow and live preview rendering come from
``manager.steamos_wled_manager.Manager``.  This module patches only the
platform-specific names the original reads at runtime, then subclasses
the window to replace the privileged helper call, the service status
query and the event transport.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox

from windows.common import (
    DEFAULT_USB_DEVICE,
    PROJECT_ROOT,
    bootstrap_paths,
    config_path,
    enable_dpi_awareness,
    ensure_stdio,
    event_address,
    install_dir,
    preferred_ui_font,
)

bootstrap_paths()

from windows.manager import win_admin, win_discovery, win_service  # noqa: E402

import manager.steamos_wled_manager as mgr  # noqa: E402
from windows.bridge import win_events  # noqa: E402


def configure():
    """Point the original module at Windows state and helpers."""
    mgr.CONFIG_PATH = config_path()
    original_load = mgr.load_settings
    language_default = (original_load.__defaults__ or ("", "zh"))[-1]
    path_default = config_path()

    def load_settings(path=path_default, language=language_default):
        settings = original_load(path, language)
        if str(settings.get("usb_device", "")).startswith("/dev/"):
            settings["usb_device"] = DEFAULT_USB_DEVICE
        return settings

    mgr.load_settings = load_settings
    mgr.DEFAULTS["usb_serial_device"] = DEFAULT_USB_DEVICE
    mgr.EVENT_SOCKET = event_address()
    mgr.LAUNCHER = str(install_dir() / "steam-not-installed")
    mgr._is_steamos = lambda: False
    mgr._autostart_enabled = lambda: False
    mgr.validate_settings = win_admin.validate_settings
    mgr.discover_wled = win_discovery.discover


class WindowsManager(mgr.Manager):
    def __init__(self):
        super().__init__()
        self._tune_fonts()
        self._hide_steam_controls()

    def _tune_fonts(self):
        family = preferred_ui_font()
        if not family:
            return
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont",
                     "TkHeadingFont", "TkTooltipFont"):
            try:
                tkfont.nametofont(name).configure(family=family)
            except tk.TclError:
                pass

    def _hide_steam_controls(self):
        self.has_autostart = False
        for attribute in ("hide_effect_check", "hide_download_check",
                          "autostart_checkbutton"):
            widget = getattr(self, attribute, None)
            if widget is not None:
                try:
                    widget.grid_remove()
                except tk.TclError:
                    pass
        try:
            self.hide_effect.set(False)
            self.hide_download.set(False)
        except (AttributeError, tk.TclError):
            pass

    def _admin_command(self, args):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(PROJECT_ROOT), env.get("PYTHONPATH", "")]).strip(os.pathsep)
        return subprocess.run(
            [sys.executable, "-m", "windows.manager.win_admin", *args],
            cwd=str(PROJECT_ROOT),
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
        )

    def _refresh_status(self):
        try:
            state = win_service.status()
        except Exception as exc:
            self._status_state = None
            self._status_key = "status_query_failed"
            self._status_values = {"detail": exc}
        else:
            self._status_state = state
            self._status_key = "status"
            self._status_values = {}
        self._render_status()

    def _send_socket(self, text, expect_reply=False):
        return win_events.send_command(
            text, expect_reply=expect_reply, timeout=0.2)

    def _preview_start(self):
        if self._preview_socket is not None:
            return
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(0.05)
        except OSError:
            self.preview_strip.show_frame([])
            return
        self._preview_socket = sock
        self._preview_poll()

    def _preview_poll(self):
        self._preview_job = None
        sock = self._preview_socket
        if sock is None:
            return
        try:
            sock.sendto(b"preview", event_address())
            payload, _address = sock.recvfrom(65536)
            reply = json.loads(payload.decode("utf-8"))
        except (OSError, ValueError):
            self.preview_strip.show_frame([])
            self.preview_db.set("")
        else:
            self.preview_strip.show_frame(mgr.preview_colors(reply))
            self.preview_db.set(mgr.preview_db_text(reply))
        self._preview_job = self.after(
            mgr.PREVIEW_POLL_MS, self._preview_poll)

    def _uninstall(self):
        confirmed = messagebox.askyesno(
            mgr.translate(self.language, "uninstall_confirm_title"),
            mgr.translate(self.language, "uninstall_confirm"),
            icon="warning",
            parent=self,
        )
        if not confirmed:
            return
        self._set_busy(True)

        def worker():
            try:
                win_service.stop()
                win_service.remove_task()
                win_service.remove_shortcuts()
                target = install_dir()
                if (target / ".installed").is_file() and target != PROJECT_ROOT:
                    flags = 0
                    if os.name == "nt":
                        flags = getattr(subprocess, "DETACHED_PROCESS", 0)
                    subprocess.Popen(
                        ["cmd", "/c", "timeout", "/t", "3", "/nobreak",
                         ">nul", "&", "rmdir", "/s", "/q", str(target)],
                        creationflags=flags,
                        close_fds=True,
                    )
                self.after(0, self._uninstall_done)
            except Exception as exc:
                self.after(0, self._operation_failed, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _uninstall_done(self):
        self._set_busy(False)
        messagebox.showinfo(
            mgr.translate(self.language, "success_title"),
            mgr.translate(self.language, "uninstall_success"),
            parent=self,
        )
        self.destroy()


def main():
    ensure_stdio()
    configure()
    enable_dpi_awareness()
    app = WindowsManager()
    app.mainloop()


if __name__ == "__main__":
    main()
