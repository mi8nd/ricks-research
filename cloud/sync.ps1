<#
  Upload the minimum set of files the cloud VM needs to finish the research.

  What is sent (about 1.3 GB, dominated by the 862 MB of original media):
    * code:            tools/, config/, knowledge-base/, cloud/, reports/
    * media:           research/original-media/            (needed to re-extract frames)
    * precomputed:     research/frame-metrics/             (281 MB)
                       research/motion-analysis/           (60 MB)
                       research/metadata/                  (46 MB)
                       research/selected-videos/
    * audio features:  research/extracted-audio/*.json(l)  (~28 MB; the 200 MB of FLAC is skipped)
    * AI progress:     research/frame-interpretations/*.interpretations.jsonl
                       research/frame-interpretations/*.failures.jsonl
    * story (if any):  research/storytelling/

  Deliberately NOT sent:
    * research/extracted-frames/  (49.5 GB - re-extracted on the VM and verified)
    * research/contact-sheets/    (856 MB - not read by any downstream stage)
    * research/ai-input-cache/    (822 MB - regenerated on demand)
    * research/channel-inventory/ (366 MB - acquisition only)

  Usage:
    .\cloud\sync.ps1 -Vm ubuntu@140.238.12.34
    .\cloud\sync.ps1 -Vm ubuntu@140.238.12.34 -UploadKey     # also copy the Google key
    .\cloud\sync.ps1 -Vm ubuntu@140.238.12.34 -SkipMedia     # resume an interrupted upload
#>
param(
    [Parameter(Mandatory = $true)][string]$Vm,
    [string]$Dest = "~/ricks",
    [string]$Key = "$HOME\.ssh\oracle_rsa",
    [switch]$UploadKey,
    [switch]$SkipMedia
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$SshOpts = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=30")
$Remote = "$Vm`:$Dest"

function Send-Scp([string[]]$Paths) {
    if (-not $Paths -or $Paths.Count -eq 0) { return }
    & scp @SshOpts @Paths $Remote/
    if ($LASTEXITCODE -ne 0) { throw "scp failed for: $($Paths -join ', ')" }
}

Write-Host "== preparing remote directories on $Vm" -ForegroundColor Cyan
& ssh @SshOpts $Vm "mkdir -p $Dest/research/extracted-audio $Dest/research/frame-interpretations $Dest/logs"
if ($LASTEXITCODE -ne 0) { throw "ssh failed; check the host, user and key path (-Key)." }

Write-Host "== code and config" -ForegroundColor Cyan
& scp @SshOpts -r "$Root\tools" "$Root\config" "$Root\cloud" "$Root\reports" $Remote/
if (Test-Path "$Root\knowledge-base") {
    & scp @SshOpts -r "$Root\knowledge-base" $Remote/
}
if ($LASTEXITCODE -ne 0) { throw "scp failed while uploading code." }

if (-not $SkipMedia) {
    Write-Host "== original media (862 MB, slowest part)" -ForegroundColor Cyan
    & scp @SshOpts -r "$Root\research\original-media" $Remote/research/
    if ($LASTEXITCODE -ne 0) { throw "scp failed while uploading media." }
}

Write-Host "== precomputed analysis" -ForegroundColor Cyan
foreach ($dir in @("frame-metrics", "motion-analysis", "metadata", "selected-videos")) {
    $src = Join-Path $Root "research\$dir"
    if (Test-Path $src) {
        & scp @SshOpts -r $src $Remote/research/
        if ($LASTEXITCODE -ne 0) { throw "scp failed while uploading $dir." }
    }
}

Write-Host "== audio features (json only, no FLAC)" -ForegroundColor Cyan
$audio = Get-ChildItem "$Root\research\extracted-audio" -File |
    Where-Object { $_.Extension -in ".json", ".jsonl" } |
    ForEach-Object { $_.FullName }
Send-Scp $audio

Write-Host "== AI progress so far" -ForegroundColor Cyan
$interp = Get-ChildItem "$Root\research\frame-interpretations" -File |
    Where-Object { $_.Name -like "*.interpretations.jsonl" -or $_.Name -like "*.failures.jsonl" } |
    ForEach-Object { $_.FullName }
Send-Scp $interp

if (Test-Path "$Root\research\storytelling") {
    Write-Host "== storytelling" -ForegroundColor Cyan
    & scp @SshOpts -r "$Root\research\storytelling" $Remote/research/
}

if ($UploadKey) {
    Write-Host "== Google API key" -ForegroundColor Yellow
    $auth = "$HOME\.local\share\opencode\auth.json"
    if (-not (Test-Path $auth)) { throw "auth.json not found at $auth" }
    & ssh @SshOpts $Vm "mkdir -p ~/.local/share/opencode && chmod 700 ~/.local/share/opencode"
    & scp @SshOpts $auth "$Vm`:.local/share/opencode/auth.json"
    & ssh @SshOpts $Vm "chmod 600 ~/.local/share/opencode/auth.json"
    Write-Host "   key copied to the VM (mode 600)." -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Upload complete. On the VM:" -ForegroundColor Green
Write-Host "  cd $Dest"
Write-Host "  bash cloud/bootstrap.sh          # first time only"
Write-Host "  python3 cloud/verify_frames.py   # after frames are extracted"
