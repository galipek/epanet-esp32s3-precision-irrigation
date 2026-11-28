# Jalankan PowerShell sebagai Administrator
# 1. Instal NSSM
winget install NSSM.NSSM

# 2. Daftarkan dashboard.py dari venv312 sebagai Windows Service 24/7
$AppDir = (Resolve-Path "$PSScriptRoot\..").Path
$PyExe  = Join-Path $AppDir "venv312\Scripts\python.exe"
$Script = Join-Path $AppDir "dashboard.py"

nssm install SmartIrrigationDashboard $PyExe $Script
nssm set SmartIrrigationDashboard AppDirectory $AppDir
nssm set SmartIrrigationDashboard Start SERVICE_AUTO_START
nssm set SmartIrrigationDashboard AppExit Default Restart
nssm set SmartIrrigationDashboard AppRestartDelay 5000
nssm set SmartIrrigationDashboard AppStdout (Join-Path $AppDir "nssm_stdout.log")
nssm set SmartIrrigationDashboard AppStderr (Join-Path $AppDir "nssm_stderr.log")
nssm set SmartIrrigationDashboard AppRotateFiles 1
nssm set SmartIrrigationDashboard AppRotateBytes 5242880
nssm start SmartIrrigationDashboard

# 3. Buka Port 8080 pada Windows Firewall
New-NetFirewallRule -DisplayName "Smart Irrigation Dashboard 8080" `
    -Direction Inbound -Protocol TCP -LocalPort 8080 -Action Allow
