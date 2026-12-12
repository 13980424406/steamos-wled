# SPDX-License-Identifier: GPL-2.0+
"""Standalone Windows bridge: overlays, audio and WLED/USB output.

There is no kernel module and no Steam client on this platform, so the
bridge has no frame source to read.  The strip starts black and is driven
by the event channel, the temperature layer and the audio layer.  All the
rendering and arbitration is the original project's code; this module only
provides the process lifecycle and output assembly.
"""

import argparse
import logging
import os
import signal
import threading

from windows.common import (
    DEFAULT_USB_DEVICE,
    atomic_write_text,
    bootstrap_paths,
    config_path,
    ensure_stdio,
    pid_path,
    setup_logging,
)

bootstrap_paths()

import steamos_wled_bridge as core  # noqa: E402
import events as core_events  # noqa: E402
import system_state as core_state  # noqa: E402
from overlays import EVENT_BOOT, OverlayConfig, OverlayManager  # noqa: E402
from output import FanoutOutput  # noqa: E402
from usb_serial import UsbSerialOutput  # noqa: E402

from windows.bridge.win_audio import WindowsAudioRuntime  # noqa: E402
from windows.bridge.win_events import WindowsEventSocketServer  # noqa: E402
from windows.bridge.win_serial import WindowsSerialSender  # noqa: E402
from windows.bridge.win_state import read_windows_temperature  # noqa: E402

log = logging.getLogger("steamos_wled_bridge")


def _truthy(value, default=False):
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def build_outputs(config, serial_sender_cls=WindowsSerialSender):
    """Assemble the WLED and/or USB legs, mirroring the Linux installer."""
    mode = config["output_mode"]
    if mode not in ("wled", "usb", "both"):
        raise ValueError("output_mode must be wled, usb, or both")
    tolerant = mode == "both"
    outputs = []

    if mode in ("wled", "both"):
        host = (config.get("wled_host") or "").strip()
        if host:
            outputs.append(("wled", core.WLEDSender(
                host, config.get("wled_port", 21324))))
        elif tolerant:
            log.warning("wled_host is not configured - WLED output disabled")
        else:
            raise ValueError("wled_host is required for wled output mode")

    if mode in ("usb", "both"):
        try:
            outputs.append(("usb", UsbSerialOutput(
                config.get("usb_serial_device") or "COM3",
                baud=config.get("usb_serial_baud", 115200),
                protocol=config.get("usb_serial_protocol", "adalight"),
                sender_cls=serial_sender_cls,
            )))
        except Exception as exc:
            if not tolerant:
                raise
            log.warning("Disabling USB LED output: %s", exc)

    if not outputs:
        raise RuntimeError(
            "no LED output available for output_mode=%s" % mode)
    return outputs


class BridgeService(object):
    """Owns the original overlay pipeline and the Windows event sources."""

    def __init__(self, config, outputs=None, temperature_reader=None,
                 audio_runtime_cls=WindowsAudioRuntime,
                 event_server_cls=WindowsEventSocketServer,
                 start_sources=True):
        self.config = config
        self.output_leds = int(config["num_leds"])
        core.check_geometry(core.SRC_NUM_LEDS, self.output_leds)
        self.overlay_config = OverlayConfig.from_mapping(config["overlay"])
        self.event_config = config.get("events") or {}
        self.temperature_reader = (temperature_reader
                                   or read_windows_temperature)
        self.audio_runtime_cls = audio_runtime_cls
        self.event_server_cls = event_server_cls
        self.start_sources = start_sources
        self._provided_outputs = outputs
        self._stop = threading.Event()
        self._started = False
        self._pid_written = False
        self.fanout = None
        self.overlays = None
        self.sender = None
        self.ticker = None
        self.audio = None
        self.power = None
        self.sources = []

    def start(self):
        if self._started:
            return self
        outputs = self._provided_outputs or build_outputs(self.config)
        self.fanout = FanoutOutput(outputs)
        self.overlays = OverlayManager(
            self.output_leds, self.overlay_config)
        self.sender = core.RoutedSender(
            self.fanout, self.output_leds, self.overlays)
        self.overlays.set_base([(0, 0, 0)] * self.output_leds)
        self.sender.blank()
        self._write_pid()
        self.ticker = core.OverlayTicker(self.sender, self.overlays).start()
        log.info("Overlay policy: %s", self.overlays.config.mode)
        self._started = True
        if self.overlays.config.mode != "off":
            self.overlays.trigger(EVENT_BOOT)
        if self.start_sources:
            self._start_sources()
        return self

    def _start_sources(self):
        overlays_on = self.overlays.config.mode != "off"
        if (_truthy(self.event_config.get("wled_power_control"))
                and self.config.get("wled_host") and overlays_on):
            self.power = core_events.WledPower(self.config["wled_host"])
            self.power.power_on_async()

        overlay_values = self.config.get("overlay") or {}
        if overlays_on and _truthy(overlay_values.get("temp_overlay")):
            self.sources.append(core_state.TemperatureMonitor(
                self.overlays, reader=self.temperature_reader).start())

        if overlays_on:
            self.audio = self.audio_runtime_cls(self.overlays)
            self.sources.append(self.audio)

        if _truthy(self.event_config.get("event_socket_enabled"), True):
            server = self.event_server_cls(
                self.overlays,
                on_config=(self.audio.apply if self.audio is not None
                           else None))
            if server.start():
                self.sources.append(server)

    def request_stop(self):
        self._stop.set()

    def run_forever(self):
        try:
            self.start()
            self._install_signal_handlers()
            while not self._stop.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self):
        if not self._started:
            return
        self._started = False
        self._stop.set()
        try:
            core._stop_event_sources(self.sources)
        finally:
            self.sources = []
        if self.ticker is not None:
            self.ticker.stop()
            self.ticker = None
        try:
            core._play_shutdown(self.sender, self.overlays, self.power)
        except Exception as exc:
            log.debug("Shutdown animation failed: %s", exc)
        try:
            self.sender.send_output([(0, 0, 0)] * self.output_leds)
        finally:
            try:
                self.sender.close()
            finally:
                self._remove_pid()
        log.info("Bridge stopped")

    def _install_signal_handlers(self):
        if threading.current_thread() is not threading.main_thread():
            return
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                signal.signal(signum, lambda *_: self.request_stop())
            except (ValueError, OSError):
                pass

    def _write_pid(self):
        try:
            atomic_write_text(pid_path(), str(os.getpid()))
            self._pid_written = True
        except OSError as exc:
            log.warning("Could not write PID file: %s", exc)

    def _remove_pid(self):
        if not self._pid_written:
            return
        try:
            pid_path().unlink(missing_ok=True)
        except OSError:
            pass
        self._pid_written = False


def main(argv=None):
    ensure_stdio()
    parser = argparse.ArgumentParser(
        description="Windows standalone bridge (no Steam, no kernel module)")
    parser.add_argument("--config", default=str(config_path()))
    parser.add_argument("--wled", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--num-leds", type=int, default=None)
    parser.add_argument("--output-mode", choices=("wled", "usb", "both"),
                        default=None)
    parser.add_argument("--usb-device", default=None)
    parser.add_argument("--usb-baud", type=int, default=None)
    parser.add_argument("--usb-protocol", choices=("adalight", "json"),
                        default=None)
    parser.add_argument("--no-audio", action="store_true")
    parser.add_argument("--no-temperature", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    setup_logging("steamos-wled-bridge", "bridge.log")
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    config = core.load_config(args.config)
    if args.wled:
        config["wled_host"] = args.wled
    if args.port is not None:
        config["wled_port"] = args.port
    if args.num_leds is not None:
        config["num_leds"] = args.num_leds
    if args.output_mode:
        config["output_mode"] = args.output_mode
    if str(config.get("usb_serial_device", "")).startswith("/dev/"):
        config["usb_serial_device"] = DEFAULT_USB_DEVICE
    if args.usb_device:
        config["usb_serial_device"] = args.usb_device
    if args.usb_baud is not None:
        config["usb_serial_baud"] = args.usb_baud
    if args.usb_protocol:
        config["usb_serial_protocol"] = args.usb_protocol
    if args.no_audio:
        config["overlay"]["audio_overlay"] = "false"
    if args.no_temperature:
        config["overlay"]["temp_overlay"] = "false"

    try:
        BridgeService(config).run_forever()
    except (ValueError, RuntimeError) as exc:
        log.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
