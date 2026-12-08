@echo off
setlocal
rem Double-click launcher for start-auto.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-auto.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo start-auto.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
