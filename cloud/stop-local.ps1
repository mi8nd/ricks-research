<#
  Stop the local pipeline cleanly before handing over to the VM.

  It creates logs/overnight.stop, waits briefly, then ends any remaining pipeline
  process. A hard stop can leave one unterminated JSONL line; the AI stage repairs
  that on its next start (`repair_trailing_partial`), so nothing is lost.

  Usage:
    .\cloud\stop-local.ps1
#>
$ErrorActionPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

New-Item -ItemType File -Force -Path "logs\overnight.stop" | Out-Null
Write-Host "stop file created; waiting up to 30 s for the runner to exit..." -ForegroundColor Cyan

function Get-PipelineProcs {
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'overnight\.py|run_pipeline\.py|interpret_frames\.py' }
}

for ($i = 0; $i -lt 30; $i++) {
    if (-not (Get-PipelineProcs)) { break }
    Start-Sleep -Seconds 1
}

$left = Get-PipelineProcs
if ($left) {
    Write-Host "force-stopping $($left.Count) remaining process(es)..." -ForegroundColor Yellow
    $left | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
}

if (Test-Path "logs\run.lock") { Remove-Item "logs\run.lock" -Force }

$still = Get-PipelineProcs
if ($still) {
    Write-Host "WARNING: some pipeline processes are still alive:" -ForegroundColor Red
    $still | Select-Object ProcessId, CommandLine | Format-Table -Auto -Wrap
    exit 1
}
Write-Host "local pipeline stopped. Next: .\cloud\sync.ps1 -Vm ubuntu@<IP> -Key `"$HOME\.ssh\oracle_rsa`" -UploadKey" -ForegroundColor Green
