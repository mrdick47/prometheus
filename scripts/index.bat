@echo off
setlocal
rem Double-click launcher for index.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0index.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo index.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
