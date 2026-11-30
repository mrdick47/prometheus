@echo off
rem Prometheus front door for cmd.exe and PowerShell: J:\scripts\prom status  (see prom.ps1 help)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0prom.ps1" %*
exit /b %ERRORLEVEL%
