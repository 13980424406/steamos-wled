# SPDX-License-Identifier: GPL-2.0+
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "steamos-wled"),
    [switch]$RemoveConfig
)

$ErrorActionPreference = "Continue"
Set-Location $env:TEMP

$StateDir = Join-Path $env:APPDATA "steamos-wled"
$PidPath = Join-Path $StateDir "bridge.pid"

function Stop-Bridge {
    & schtasks /End /TN "steamos-wled" 2>$null | Out-Null
    if (Test-Path $PidPath) {
        $processId = Get-Content $PidPath -ErrorAction SilentlyContinue
        if ($processId) {
            & taskkill /PID $processId /T /F 2>$null | Out-Null
        }
    }
    & schtasks /Delete /TN "steamos-wled" /F 2>$null | Out-Null
}

function Remove-Shortcuts {
    $paths = @(
        (Join-Path ([Environment]::GetFolderPath("Programs")) "SteamOS WLED Settings.lnk"),
        (Join-Path ([Environment]::GetFolderPath("Startup")) "steamos-wled bridge.lnk"),
        (Join-Path ([Environment]::GetFolderPath("Desktop")) "SteamOS WLED Settings.lnk")
    )
    foreach ($path in $paths) {
        if (Test-Path $path) { Remove-Item -LiteralPath $path -Force }
    }
}

Stop-Bridge
Remove-Shortcuts

$marker = Join-Path $InstallDir ".installed"
$isSourceTree = (Test-Path (Join-Path $InstallDir ".git")) -or (Test-Path (Join-Path $InstallDir "install.sh"))
if ((Test-Path $marker) -and -not $isSourceTree) {
    # The manager may still be closing. Let Windows release the files, then
    # remove the tree from a detached cmd process.
    Start-Process cmd.exe -WindowStyle Hidden -ArgumentList @(
        "/c",
        "timeout /t 3 /nobreak >nul & rmdir /s /q `"$InstallDir`""
    )
}

if ($RemoveConfig) {
    if (Test-Path $StateDir) {
        Remove-Item -LiteralPath $StateDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "steamos-wled has been removed."
if (-not $RemoveConfig) {
    Write-Host "Configuration and logs kept in: $StateDir"
}
