# Rebuild "TeleAgent Gateway.exe" from the project root.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File desktop\build.ps1
param([string]$Python = "D:\anaconda3\python.exe")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONUTF8 = "1"
Push-Location $root
try {
    & $Python -m PyInstaller --noconfirm --clean --onefile --windowed `
        --name "TeleAgent Gateway" `
        --icon "desktop\assets\teleagent.ico" `
        --add-data "web;web" `
        --add-data "desktop\assets\teleagent.ico;desktop\assets" `
        --collect-submodules pystray `
        --hidden-import gateway.app `
        --exclude-module PyQt6 --exclude-module PySide6 --exclude-module PyQt5 --exclude-module PySide2 --exclude-module qtpy `
        --exclude-module pandas --exclude-module numpy --exclude-module scipy --exclude-module matplotlib `
        --exclude-module tkinter --exclude-module _tkinter --exclude-module IPython --exclude-module notebook `
        --exclude-module torch --exclude-module tensorflow --exclude-module sklearn --exclude-module sympy `
        --exclude-module numba --exclude-module llvmlite --exclude-module pyarrow `
        "desktop\launcher.py"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
    Copy-Item -LiteralPath "dist\TeleAgent Gateway.exe" -Destination "TeleAgent Gateway.exe" -Force
} finally {
    Pop-Location
}
