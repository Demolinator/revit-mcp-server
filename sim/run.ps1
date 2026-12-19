# Starts the Revit simulator in its own window, opens the 3D viewer, then runs
# the demo (build a building through MCP, then the security checks).
#
#   powershell -ExecutionPolicy Bypass -File sim\run.ps1             # secured
#   powershell -ExecutionPolicy Bypass -File sim\run.ps1 -Insecure   # like master
#   powershell -ExecutionPolicy Bypass -File sim\run.ps1 -Delay 3    # slower build
param([switch]$Insecure, [double]$Delay = 1.5)

$repo = Split-Path $PSScriptRoot -Parent
Set-Location $repo

$listening = Get-NetTCPConnection -LocalPort 48884 -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    Write-Host "Port 48884 is already in use (a simulator, or real Revit + pyRevit Routes)."
    Write-Host "Close it first; this script starts its own simulator."
    exit 1
}

$simArgs = @("run", "python", "sim/revit_sim.py")
if ($Insecure) { $simArgs += "--insecure" }
$sim = Start-Process uv -ArgumentList $simArgs -WorkingDirectory $repo -PassThru

for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Milliseconds 500
    if (Get-NetTCPConnection -LocalPort 48884 -State Listen -ErrorAction SilentlyContinue) { break }
}
Start-Process "http://localhost:48884/viewer/"
Write-Host "Viewer opened. Building starts in 4 seconds..."
Start-Sleep -Seconds 4

uv run python sim/demo.py --delay $Delay

Write-Host ""
Write-Host "The simulator keeps running in its own window (PID $($sim.Id)); close that window to stop it."
Write-Host "Try the attacker page: http://localhost:48886/"
