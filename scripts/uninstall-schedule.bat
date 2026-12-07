@echo off
setlocal
rem Double-click launcher for uninstall-schedule.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall-schedule.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo uninstall-schedule.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
