@echo off
rem Sets up the bird board on this PC. Safe to run again.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup-windows.ps1"
echo.
pause
