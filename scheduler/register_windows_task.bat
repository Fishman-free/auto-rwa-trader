@echo off
setlocal
powershell.exe -NoProfile -File "%~dp0register_resident.ps1"
exit /b %errorlevel%
