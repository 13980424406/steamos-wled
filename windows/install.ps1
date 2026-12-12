# SPDX-License-Identifier: GPL-2.0+
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "steamos-wled"),
    [string]$WledHost = "",
    [int]$WledPort = 21324,
    [int]$NumLeds = 17,
    [ValidateSet("wled", "usb", "both")]
    [string]$OutputMode = "wled",
    [string]$UsbDevice = "COM3",
    [int]$UsbBaud = 115200,
    [ValidateSet("adalight", "json")]
    [string]$UsbProtocol = "adalight",
    [switch]$EnableAudio,
    [switch]$SkipDeps,
    [switch]$NoAutostart,
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $InstallDir "venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonw = Join-Path $VenvDir "Scripts\pythonw.exe"
$StateDir = Join-Path $env:APPDATA "steamos-wled"
$ConfigPath = Join-Path $StateDir "steamos-wled.conf"

function Find-Python {
    foreach ($name in @("py", "python")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if (-not $command) { continue }
        try {
            if ($name -eq "py") {
                $output = & py -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -Last 1
            } else {
                $output = & python -c "import sys; print(sys.executable)" 2>$null | Select-Object -Last 1
            }
            if ($LASTEXITCODE -eq 0 -and $output) {
                return ("$output").Trim()
            }
        } catch { }
    }
    throw "Python 3.10+ was not found. Install it from python.org (Tkinter included) and retry."
}

function Assert-Python($python) {
    & $python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)"
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.10 or newer is required."
    }
    & $python -c "import tkinter"
    if ($LASTEXITCODE -ne 0) {
        throw "This Python installation has no Tkinter. Install the python.org build."
    }
}

function Copy-Tree($source, $destination) {
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    Get-ChildItem -LiteralPath $source -Force | Where-Object {
        $_.Name -ne "__pycache__" -and $_.Extension -ne ".pyc"
    } | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $destination -Recurse -Force
    }
}

if (-not (Test-Path (Join-Path $RepoRoot "bridge"))) {
    throw "Run this script from the repository's windows folder: $PSScriptRoot"
}
$resolvedInstall = Resolve-Path $InstallDir -ErrorAction SilentlyContinue
$resolvedRepo = Resolve-Path $RepoRoot
if ($resolvedInstall -and ($resolvedInstall.Path -eq $resolvedRepo.Path)) {
    throw "InstallDir must not be the source repository."
}

if (-not $WledHost -and $OutputMode -ne "usb") {
    $WledHost = Read-Host "WLED IP address (leave empty to configure later)"
}

$Python = Find-Python
Assert-Python $Python
Write-Host "Using Python: $Python"

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating per-user virtual environment..."
    & $Python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Could not create the virtual environment." }
}

if (-not $SkipDeps) {
    Write-Host "Installing optional runtime dependencies..."
    & $VenvPython -m pip install --disable-pip-version-check --upgrade pip | Out-Null
    & $VenvPython -m pip install --disable-pip-version-check `
        -r (Join-Path $RepoRoot "windows\requirements-windows.txt")
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Dependency install failed; audio/USB stay disabled until it succeeds."
    }
}

Write-Host "Copying the project into $InstallDir ..."
foreach ($directory in @("bridge", "manager", "windows")) {
    Copy-Tree (Join-Path $RepoRoot $directory) (Join-Path $InstallDir $directory)
}
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") `
    -Destination (Join-Path $InstallDir "LICENSE") -Force
Set-Content -LiteralPath (Join-Path $InstallDir ".installed") `
    -Value "steamos-wled windows install" -Encoding ASCII

New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
$audioValue = "false"
if ($EnableAudio) { $audioValue = "true" }
$config = @"
[steamos-wled]
output_mode = $OutputMode
wled_host = $WledHost
wled_port = $WledPort
num_leds = $NumLeds
usb_serial_device = $UsbDevice
usb_serial_baud = $UsbBaud
usb_serial_protocol = $UsbProtocol
audio_overlay = $audioValue
event_socket_enabled = true
"@
[IO.File]::WriteAllText($ConfigPath, $config,
    (New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false))

$startMenu = [Environment]::GetFolderPath("Programs")
$shell = New-Object -ComObject WScript.Shell
$shortcutPath = Join-Path $startMenu "SteamOS WLED Settings.lnk"
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $VenvPythonw
$shortcut.Arguments = "`"$InstallDir\windows\run_manager.pyw`""
$shortcut.WorkingDirectory = $InstallDir
$shortcut.IconLocation = "$VenvPythonw,0"
$shortcut.Description = "SteamOS WLED settings (Windows standalone)"
$shortcut.Save()
Write-Host "Start menu shortcut: $shortcutPath"

$taskInstalled = $false
if (-not $NoAutostart) {
    try {
        $action = New-ScheduledTaskAction -Execute $VenvPythonw `
            -Argument "`"$InstallDir\windows\run_bridge.pyw`"" `
            -WorkingDirectory $InstallDir
        $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
        $taskSettings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -MultipleInstances IgnoreNew
        Register-ScheduledTask -TaskName "steamos-wled" -Action $action `
            -Trigger $trigger -Settings $taskSettings -Force `
            -Description "Start the steamos-wled bridge at logon" | Out-Null
        $taskInstalled = $true
        Write-Host "Logon task installed: steamos-wled"
    } catch {
        Write-Warning "Could not create the logon task ($($_.Exception.Message)); using the Startup folder instead."
        $startup = [Environment]::GetFolderPath("Startup")
        $fallback = $shell.CreateShortcut((Join-Path $startup "steamos-wled bridge.lnk"))
        $fallback.TargetPath = $VenvPythonw
        $fallback.Arguments = "`"$InstallDir\windows\run_bridge.pyw`""
        $fallback.WorkingDirectory = $InstallDir
        $fallback.Save()
    }
}

if (-not $NoStart) {
    if ($taskInstalled) {
        Start-ScheduledTask -TaskName "steamos-wled" -ErrorAction SilentlyContinue
    } else {
        Start-Process -FilePath $VenvPythonw `
            -ArgumentList "`"$InstallDir\windows\run_bridge.pyw`"" `
            -WorkingDirectory $InstallDir -WindowStyle Hidden
    }
    Start-Sleep -Seconds 4
    & $VenvPython -c "import sys; sys.path.insert(0, r'$InstallDir'); from windows.bridge import win_events; raise SystemExit(0 if win_events.ping() else 1)"
    if ($LASTEXITCODE -eq 0) {
        Write-Host "Bridge is running."
    } else {
        Write-Warning "Bridge did not answer yet. Check $StateDir\logs\bridge.log."
    }
}

Write-Host ""
Write-Host "Installed to: $InstallDir"
Write-Host "Config:       $ConfigPath"
Write-Host "Manager:      Start menu > SteamOS WLED Settings"
