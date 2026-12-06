#requires -version 5
<#
  One-command runner for the Ricks Clips research pipeline.

  Usage (from anywhere):
      powershell -ExecutionPolicy Bypass -File D:\web-design\YT_PROJECT\research-project\run_all.ps1

  Or in an existing PowerShell window:
      D:\web-design\YT_PROJECT\research-project\run_all.ps1

  Behaviour:
    * runs every stage in the required order, all 20 videos, one video at a time;
    * stops immediately on a real error and prints where it stopped;
    * every stage is resumable, so re-running the same command continues where it left off;
    * appends a full transcript to logs\run_all.log.

  Optional switches:
      -SkipAI        run everything except the AI interpretation stage
      -From <stage>  start at a given stage (inspect|frames|audio_extract|sheets|metrics|
                     interpret|audio_analyze|motion|story|cross|master|reports|validate)
      -Until <stage> stop after this stage (inclusive); e.g. -From audio_analyze -Until motion
#>
param(
    [switch]$SkipAI,
    [string]$From = "",
    [string]$Until = ""
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

# Never inherit a sandbox override from another window.
Remove-Item Env:RESEARCH_DATA_ROOT -ErrorAction SilentlyContinue

$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "Python venv not found at $Py" -ForegroundColor Red
    exit 2
}

$LogDir = Join-Path $PSScriptRoot "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "run_all.log"

$Steps = @(
    @{ Name = "inspect";        Args = @("tools\run_pipeline.py", "--stage", "inspect") },
    @{ Name = "frames";         Args = @("tools\run_pipeline.py", "--stage", "frames") },
    @{ Name = "audio_extract";  Args = @("tools\run_pipeline.py", "--stage", "audio_extract") },
    @{ Name = "sheets";         Args = @("tools\run_pipeline.py", "--stage", "sheets") },
    @{ Name = "metrics";        Args = @("tools\run_pipeline.py", "--stage", "metrics") },
    @{ Name = "interpret";      Args = @("tools\run_pipeline.py", "--stage", "interpret"); AI = $true },
    @{ Name = "audio_analyze";  Args = @("tools\run_pipeline.py", "--stage", "audio_analyze") },
    @{ Name = "motion";         Args = @("tools\run_pipeline.py", "--stage", "motion") },
    @{ Name = "story";          Args = @("tools\run_pipeline.py", "--stage", "story") },
    @{ Name = "cross";          Args = @("tools\run_pipeline.py", "--stage", "cross") },
    @{ Name = "master";         Args = @("tools\run_pipeline.py", "--stage", "master") },
    @{ Name = "reports";        Args = @("tools\run_pipeline.py", "--stage", "reports") },
    @{ Name = "validate";       Args = @("tools\run_pipeline.py", "--stage", "validate") }
)

$started = Get-Date
if ($From -ne "") {
    $idx = -1
    for ($i = 0; $i -lt $Steps.Count; $i++) {
        if ($Steps[$i].Name -eq $From) { $idx = $i; break }
    }
    if ($idx -lt 0) {
        Write-Host "Unknown -From stage '$From'. Valid: $($Steps.Name -join ', ')" -ForegroundColor Red
        exit 2
    }
    $Steps = $Steps[$idx..($Steps.Count - 1)]
}

if ($Until -ne "") {
    $uidx = -1
    for ($i = 0; $i -lt $Steps.Count; $i++) {
        if ($Steps[$i].Name -eq $Until) { $uidx = $i; break }
    }
    if ($uidx -lt 0) {
        Write-Host "Unknown -Until stage '$Until'. Valid: $($Steps.Name -join ', ')" -ForegroundColor Red
        exit 2
    }
    $Steps = $Steps[0..$uidx]
}

"`n===== run_all start $(Get-Date -Format o) =====" | Tee-Object -FilePath $Log -Append
Write-Host "Progress dashboard: .\progress.ps1   (or reports\progress.md)" -ForegroundColor DarkGray

foreach ($step in $Steps) {
    if ($step.AI -and $SkipAI) {
        Write-Host "=== $($step.Name) (skipped by -SkipAI) ===" -ForegroundColor DarkYellow
        continue
    }
    Write-Host ""
    Write-Host "=== $($step.Name) ===" -ForegroundColor Cyan
    "`n=== $($step.Name) @ $(Get-Date -Format o) ===" | Tee-Object -FilePath $Log -Append
    $err = $null
    try {
        $argList = $step.Args
        & $Py @argList 2>&1 | Tee-Object -FilePath $Log -Append
        $rc = $LASTEXITCODE
    } catch {
        $err = $_
        $rc = 1
    }
    if ($err) {
        Write-Host "STOPPED: $($step.Name) threw: $err" -ForegroundColor Red
        "STOPPED: $($step.Name) threw: $err" | Tee-Object -FilePath $Log -Append
        exit 1
    }
    if ($rc -ne 0) {
        Write-Host ""
        Write-Host "STOPPED at '$($step.Name)' with rc=$rc." -ForegroundColor Red
        Write-Host "Progress is saved. Re-run the same command to resume." -ForegroundColor Yellow
        "STOPPED at '$($step.Name)' rc=$rc @ $(Get-Date -Format o)" | Tee-Object -FilePath $Log -Append
        exit $rc
    }
}

$elapsed = (Get-Date) - $started
Write-Host ""
Write-Host ("ALL STAGES COMPLETE in {0:hh\:mm\:ss}" -f $elapsed) -ForegroundColor Green
"ALL STAGES COMPLETE in $elapsed" | Tee-Object -FilePath $Log -Append
