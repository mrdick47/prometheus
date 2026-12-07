@echo off
setlocal
rem Stop Library: double-click launcher in the drive root. Runs scripts\torch.ps1 kiwix stop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" kiwix stop %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Stop Library failed with exit code %RC%.
    pause
)
endlocal & exit /b %RC%
