# Remove the current-user Windows startup task without deleting user data.
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectDir

$Uv = (Get-Command uv -ErrorAction Stop).Source
& $Uv run --no-sync python -m src.main service uninstall
if ($LASTEXITCODE -ne 0) {
    throw "Service uninstall failed with exit code $LASTEXITCODE."
}
Write-Host "News Agent web and report-worker services removed. User configuration and news data were kept."
