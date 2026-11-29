#!/usr/bin/env pwsh
#Requires -Version 7.0
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BrwExe = Join-Path $Root ".venv\Scripts\brw.exe"

if (Test-Path $BrwExe) {
    & $BrwExe @args
    exit $LASTEXITCODE
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
    & uv run --project $Root brw @args
    exit $LASTEXITCODE
}

Write-Error "Virtual environment not found at $BrwExe and uv is not in PATH. Run .\setup.ps1 first."
exit 1
