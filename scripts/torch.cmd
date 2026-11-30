@echo off
rem Prometheus front door for cmd.exe and PowerShell: J:\scripts\torch status  (see torch.ps1 help)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0torch.ps1" %*
exit /b %ERRORLEVEL%
