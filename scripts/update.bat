@echo off
setlocal
rem Double-click launcher for update.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo update.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
