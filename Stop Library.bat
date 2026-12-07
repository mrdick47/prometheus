@echo off
setlocal
rem Stop Library: double-click launcher in the drive root. Runs scripts\torch.ps1 kiwix stop.
rem Pauses before closing so the stop status stays visible.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" kiwix stop %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Stop Library failed with exit code %RC%.
)
echo.
pause
endlocal & exit /b %RC%
