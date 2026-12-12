# SPDX-License-Identifier: GPL-2.0+
"""pyserial-backed sender for the Windows USB output leg.

``UsbSerialOutput`` already owns hot-plug retry, lazy opening and the
"newest frame wins" policy.  It only needs a sender class with the same
small interface as the Linux ``UsbSerialSender``; the frame encoders are
imported from the original module so both platforms put identical bytes on
the wire.
"""

import logging

from windows.common import bootstrap_paths

bootstrap_paths()

import usb_serial as core_usb  # noqa: E402

log = logging.getLogger("steamos_wled_serial")


class WindowsSerialSender:
    def __init__(self, device, baud=115200, write_timeout=1.0,
                 protocol="adalight"):
        core_usb._validate_settings(baud, protocol)
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError(
                "USB serial output requires the pyserial package "
                "(pip install pyserial)") from exc
        self.device = device
        self.protocol = protocol
        self.write_timeout = write_timeout
        self._serial = serial.Serial(
            device, baudrate=baud, timeout=0,
            write_timeout=write_timeout)
        self._json_initialized = False

    def send_pixels(self, pixels):
        encoder = (core_usb.encode_json_serial_frame
                   if self.protocol == "json"
                   else core_usb.encode_adalight_frame)
        frame = encoder(pixels)
        if self.protocol == "json" and not self._json_initialized:
            self._serial.write(b'{"on":true}\n')
            self._json_initialized = True
        self._serial.write(frame)
        self._serial.flush()

    def send_rgb(self, rgb):
        self.send_pixels(rgb)

    def close(self):
        ser, self._serial = getattr(self, "_serial", None), None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


def list_serial_devices():
    """COM ports currently known to the system, in pyserial's order."""
    try:
        import serial.tools.list_ports as list_ports
    except ImportError:
        return []
    return [port.device for port in list_ports.comports()]


def resolve_windows_device(device=None):
    """Keep an explicit COM port, or pick the first available one."""
    device = (device or "").strip()
    if device and device.upper() != "AUTO":
        return device
    ports = list_serial_devices()
    return ports[0] if ports else device or "COM3"
