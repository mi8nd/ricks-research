#requires -version 5
# Run the project's read-only unit tests.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    Write-Host "Python venv not found at $Py" -ForegroundColor Red
    exit 2
}

& $Py -m unittest discover -s tests -v
exit $LASTEXITCODE
