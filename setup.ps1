#!/usr/bin/env pwsh
#Requires -Version 7.0
<#
.SYNOPSIS
    Idempotent developer environment setup for blender-render-workbench (Windows x64).
    Creates .venv via `uv sync` and optionally fetches CC0 studio HDRIs.
    NEVER modifies Blender global preferences or third-party agent MCP configs.
#>
param(
    [switch]$DownloadHdris,
    [switch]$Dev
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "[1/3] Checking uv and syncing Python virtual environment..." -ForegroundColor Cyan
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv is not installed. Install uv first (https://docs.astral.sh/uv/)."
}

$SyncArgs = @("sync")
if (Test-Path (Join-Path $Root "uv.lock")) {
    $SyncArgs += "--locked"
}
if ($Dev) {
    $SyncArgs += @("--extra", "dev")
}
& uv @SyncArgs
if ($LASTEXITCODE -ne 0) {
    throw "uv sync failed with exit code $LASTEXITCODE."
}

$BrwExe = Join-Path $Root ".venv\Scripts\brw.exe"
if (-not (Test-Path $BrwExe)) {
    throw "Expected console script not found at $BrwExe after uv sync."
}

if ($DownloadHdris) {
    Write-Host "[2/3] Fetching verified CC0 studio HDRIs into OS cache..." -ForegroundColor Cyan
    & $BrwExe assets fetch-hdris
    if ($LASTEXITCODE -ne 0) {
        throw "brw assets fetch-hdris failed with exit code $LASTEXITCODE."
    }
} else {
    Write-Host "[2/3] Skipping HDRI download (pass -DownloadHdris or run 'brw assets fetch-hdris')." -ForegroundColor Yellow
}

Write-Host "[3/3] Running environment diagnostics (brw doctor)..." -ForegroundColor Cyan
& $BrwExe doctor --no-gpu-probe
if ($LASTEXITCODE -ne 0) {
    throw "brw doctor failed with exit code $LASTEXITCODE."
}

Write-Host ""
Write-Host "Setup complete!" -ForegroundColor Green
Write-Host "  CLI:        .\brw.ps1 doctor  (or uv run brw doctor)"
Write-Host "  MCP config: .\brw.ps1 mcp config --client claude|codex|generic"
