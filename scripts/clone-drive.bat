@echo off
setlocal
rem Double-click launcher for clone-drive.ps1 (same folder). Passes arguments through.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0clone-drive.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo clone-drive.ps1 exited with code %RC%.
    pause
)
endlocal & exit /b %RC%
