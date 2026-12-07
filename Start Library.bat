@echo off
setlocal
rem Start Library: double-click launcher in the drive root. Runs scripts\torch.ps1 kiwix start.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" kiwix start %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Start Library failed with exit code %RC%.
    pause
)
endlocal & exit /b %RC%
