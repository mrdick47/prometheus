@echo off
setlocal
rem Double-click launcher for install-schedule.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-schedule.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo install-schedule.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
