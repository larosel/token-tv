@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Stop-TokenTV.ps1"
exit /b %errorlevel%
