@echo off
setlocal
rem Start AI: double-click launcher in the drive root. Runs scripts\torch.ps1 ai start.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" ai start %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Start AI failed with exit code %RC%.
    pause
)
endlocal & exit /b %RC%
