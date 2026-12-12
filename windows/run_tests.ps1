# SPDX-License-Identifier: GPL-2.0+
param(
    [string]$Python = "python",
    [switch]$WithRegression
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

Write-Host "Compiling windows/ ..."
$sources = Get-ChildItem -Path "windows" -Recurse -File |
    Where-Object { $_.Extension -in @(".py", ".pyw") } |
    ForEach-Object { $_.FullName }
& $Python -m py_compile $sources
if ($LASTEXITCODE -ne 0) { throw "py_compile failed" }

Write-Host "Running windows/tests ..."
& $Python -m unittest discover -s windows/tests -t . -v
if ($LASTEXITCODE -ne 0) { throw "windows tests failed" }

if ($WithRegression) {
    Write-Host "Running the original Python suites (normally a Linux job) ..."
    & $Python -m unittest discover -s bridge -p "test_*.py"
    if ($LASTEXITCODE -ne 0) { throw "bridge tests failed" }
    & $Python -m unittest discover -s tools -p "test_*.py"
    if ($LASTEXITCODE -ne 0) { throw "tools tests failed" }
    & $Python -m unittest manager.test_admin_helper manager.test_i18n `
        manager.test_discovery manager.test_live_preview manager.test_settings_parity
    if ($LASTEXITCODE -ne 0) { throw "manager tests failed" }
}

Write-Host "Windows tests passed."
