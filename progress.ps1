#requires -version 5
<#
  Detailed progress dashboard for the Ricks Clips research pipeline.

  Examples:
      .\progress.ps1
      .\progress.ps1 -Health
      .\progress.ps1 -Watch
      .\progress.ps1 -Watch -Interval 30
      .\progress.ps1 -Json

  The one-shot form prints a full table and writes reports\progress.md and
  reports\progress.json. -Watch prints one compact line every interval and keeps those
  files refreshed.
#>
param(
    [switch]$Watch,
    [int]$Interval = 30,
    [switch]$Health,
    [switch]$Json,
    [switch]$NoWrite
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "Python venv not found at $Py" -ForegroundColor Red
    exit 2
}

$cliArgs = @("tools\quality-control\progress.py")
if ($Watch)    { $cliArgs += @("--watch", "--interval", "$Interval") }
if ($Health)   { $cliArgs += "--health" }
if ($Json)     { $cliArgs += "--json" }
if ($NoWrite)  { $cliArgs += "--no-write" }

& $Py @cliArgs
exit $LASTEXITCODE
