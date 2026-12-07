# Restart both the local web service and the report-processing worker.
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectDir

$Uv = (Get-Command uv -ErrorAction Stop).Source
& $Uv run --no-sync python -m src.main service restart
if ($LASTEXITCODE -ne 0) {
    throw "Service restart failed with exit code $LASTEXITCODE."
}
& $Uv run --no-sync python -m src.main service health
if ($LASTEXITCODE -ne 0) {
    throw "Service health check failed with exit code $LASTEXITCODE."
}
