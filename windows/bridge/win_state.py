# SPDX-License-Identifier: GPL-2.0+
"""Windows temperature sampling for the overlay layer.

``TemperatureMonitor`` already accepts a ``reader`` callable, so the
original monitor is reused as-is.  This module supplies the reader:
``nvidia-smi`` through the original function, plus CPU temperatures from
LibreHardwareMonitor/OpenHardwareMonitor or the ACPI thermal zone when
those WMI providers are present.
"""

import logging
import os
import re
import subprocess
import time

from windows.common import bootstrap_paths

bootstrap_paths()

import system_state as core_state  # noqa: E402

log = logging.getLogger("steamos_wled_state")

TEMPERATURE_MIN = -40.0
TEMPERATURE_MAX = 150.0

LHM_QUERY = (
    "Get-CimInstance -Namespace root/LibreHardwareMonitor "
    "-ClassName Sensor -ErrorAction SilentlyContinue | "
    "Where-Object { $_.SensorType -eq 'Temperature' } | "
    "ForEach-Object { $_.Value }"
)
ACPI_QUERY = (
    "Get-CimInstance -Namespace root/wmi "
    "-ClassName MSAcpi_ThermalZoneTemperature -ErrorAction SilentlyContinue | "
    "ForEach-Object { $_.CurrentTemperature }"
)

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_CPU_CACHE_SECONDS = 10.0
_cpu_cache = (0.0, None)


def parse_temperature_output(text, kelvin_tenths=False):
    """Parse the line/bracket output of a temperature command."""
    readings = []
    for match in _NUMBER_RE.findall(text or ""):
        try:
            value = float(match)
        except ValueError:
            continue
        if kelvin_tenths:
            value = value / 10.0 - 273.15
        if TEMPERATURE_MIN <= value <= TEMPERATURE_MAX:
            readings.append(value)
    return readings


def _powershell(script, run=subprocess.run, timeout=4):
    command = [
        "powershell", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-Command", script,
    ]
    result = run(command, check=False, capture_output=True, text=True,
                 timeout=timeout)
    output = result.stdout
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    return output or ""


def read_cpu_temperature(run=subprocess.run):
    """Best-effort CPU temperature, or ``None`` when no provider exists."""
    global _cpu_cache
    cached_at, cached_value = _cpu_cache
    if run is subprocess.run and time.monotonic() - cached_at < _CPU_CACHE_SECONDS:
        return cached_value
    value = None
    for script, kelvin in ((LHM_QUERY, False), (ACPI_QUERY, True)):
        try:
            readings = parse_temperature_output(
                _powershell(script, run=run), kelvin_tenths=kelvin)
        except (OSError, subprocess.SubprocessError):
            continue
        if readings:
            value = max(readings)
            break
    if run is subprocess.run:
        _cpu_cache = (time.monotonic(), value)
    return value


def read_windows_temperature(run=subprocess.run):
    """Highest known CPU/GPU temperature in Celsius, or ``None``.

    The original reader is reused for ``nvidia-smi``; its sysfs globs
    simply match nothing on Windows.
    """
    readings = []
    try:
        gpu = core_state.read_max_temperature(
            temp_root=os.path.join(os.sep, "nonexistent-thermal"),
            drm_root=os.path.join(os.sep, "nonexistent-drm"),
            run=run,
        )
        if gpu is not None:
            readings.append(float(gpu))
    except Exception as exc:  # pragma: no cover - host specific
        log.debug("GPU temperature unavailable: %s", exc)
    cpu = read_cpu_temperature(run=run)
    if cpu is not None:
        readings.append(float(cpu))
    return max(readings) if readings else None
