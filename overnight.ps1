#requires -version 5
<#
  Overnight runner for the Ricks Clips research pipeline.

  Waits for any active pipeline run to finish (local polling only), then resumes the
  AI stage when its daily free-tier quota resets. While paused it makes ZERO network
  requests - it sleeps until the recorded reset time. After the AI stage completes,
  the same command continues the offline stages (story, cross, master, validate).

  Usage:
      .\overnight.ps1                 # wait, resume, repeat until done
      .\overnight.ps1 --dry-run       # print the plan, launch nothing
      .\overnight.ps1 --max-cycles 8  # quota cycles (days) before giving up

  Stop cleanly at any time:
      New-Item logs\overnight.stop -ItemType File

  Keep the laptop plugged in; the runner asks Windows not to sleep while it works.
#>
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "Python venv not found at $Py" -ForegroundColor Red
    exit 2
}

& $Py (Join-Path $PSScriptRoot "tools\quality-control\overnight.py") @args
exit $LASTEXITCODE
