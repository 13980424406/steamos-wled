# steamos-wled for Windows (standalone)

This directory contains an additive Windows port of the project. It does
**not** modify the original Linux files. Steam integration is intentionally
out of scope: there is no kernel module, no `valve-leds` sysfs device and
no Steam launcher shim.

What is kept:

- WLED realtime UDP output (DNRGB) and USB serial output (Adalight/JSON)
- Notification/achievement/boot/shutdown overlays over a local event channel
- Audio-reactive lighting using WASAPI loopback
- CPU/GPU temperature overlay
- The original Tk configuration manager, with Windows platform adapters

## Requirements

- Windows 10/11
- Python 3.10+ from [python.org](https://www.python.org/) with Tkinter
- Optional: a WLED controller on the LAN and/or a USB serial LED controller
- Optional Python packages, installed by the installer:
  `pyserial`, `soundcard`, `numpy`

No administrator rights are required: everything is installed per user and
started by a logon Scheduled Task.

## Install

From the repository root:

```powershell
powershell -ExecutionPolicy Bypass -File windows\install.ps1 `
    -WledHost 192.168.1.50 -NumLeds 17 -OutputMode wled
```

Useful options:

| Option | Meaning |
| --- | --- |
| `-InstallDir` | Install location (default `%LOCALAPPDATA%\steamos-wled`) |
| `-WledHost`, `-WledPort` | WLED address and realtime UDP port |
| `-OutputMode wled\|usb\|both` | Output legs |
| `-UsbDevice COM3`, `-UsbBaud`, `-UsbProtocol` | Serial output settings |
| `-NumLeds` | Physical strip length (1-256) |
| `-EnableAudio` | Start with the audio overlay enabled |
| `-SkipDeps` | Do not run `pip install` (no audio/USB until installed) |
| `-NoAutostart` | Do not create the logon task |
| `-NoStart` | Do not start the bridge after installing |

Installed layout:

- `%LOCALAPPDATA%\steamos-wled\` — program files and a private venv
- `%APPDATA%\steamos-wled\steamos-wled.conf` — configuration
- `%APPDATA%\steamos-wled\logs\bridge.log` — bridge log
- `%APPDATA%\steamos-wled\bridge.pid` — running process id

Open **SteamOS WLED Settings** from the Start menu to change settings. The
manager writes the config and restarts the logon task. A live strip at the
bottom polls the running bridge over `127.0.0.1:21325`.

## Event channel

The Linux bridge uses an `AF_UNIX` datagram socket; Windows uses a loopback
UDP socket at `127.0.0.1:21325` with the same command protocol:

```powershell
python windows\tools\event.py ping
python windows\tools\event.py notification 3.0
python windows\tools\event.py achievement 255,215,0 5
python windows\tools\event.py config audio_mode=spectrum
python windows\tools\event.py clear
```

`STEAMOS_WLED_EVENT_PORT` overrides the port. The socket is bound to
loopback only.

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File windows\uninstall.ps1
```

Close the settings manager first when running the command-line uninstaller.
Add `-RemoveConfig` to delete the configuration and logs as well. The
manager's Uninstall button performs the same steps and removes the program
directory after the window closes.

## Tests

```powershell
powershell -ExecutionPolicy Bypass -File windows\run_tests.ps1
```

The runner compiles the new files and runs `windows/tests`. Add
`-WithRegression` to also run the original bridge/tools/manager suites;
those are normally covered by the Linux job and some are POSIX-specific. On Linux the same
portable part can be run with:

```sh
python3 -m unittest discover -s windows/tests -t .
```

## Design notes

- `windows/common.py` adds the repository root and `bridge/` to
  `sys.path`; original modules are imported, never edited.
- `win_events.py` subclasses the original event server and replaces only
  the transport.
- `win_audio.py` subclasses the original `AudioMonitor` and feeds it with
  48 kHz mono s16 from WASAPI loopback; all analysis code is the original.
  Each capture thread initializes COM itself (COM is per-thread and
  soundcard only does it once, when it is imported) and picks the loopback
  device by id, so the layer keeps working after settings restart it.
- `win_serial.py` injects a pyserial sender into the original
  `UsbSerialOutput` and reuses its frame encoders.
- `win_state.py` injects a temperature reader into the original
  `TemperatureMonitor`.
- `win_manager.py` imports the original Tk manager, patches platform
  constants/functions, and subclasses it for status, preview and helper
  calls.
- `win_admin.py` reuses the original helper CLI by replacing four
  platform functions at runtime.

Limitations:

- No Steam settings UI, Steam autostart or os-release spoofing.
- No system notification or suspend/resume hooks; use the event channel.
- Audio capture runs in the interactive user session (by design).
- CPU temperature needs LibreHardwareMonitor/OpenHardwareMonitor or an
  ACPI thermal zone; otherwise only `nvidia-smi` readings are available.
