@echo off
setlocal
rem Start Library: double-click launcher in the drive root. Runs scripts\torch.ps1 kiwix start.
rem Pauses before closing so the library address stays visible (kiwix start runs the server in the background).
set "KPORT=8080"
if exist "%~dp0config\prometheus.conf" (
    for /f "usebackq tokens=1,* delims==" %%A in (`findstr /b /i "KIWIX_PORT=" "%~dp0config\prometheus.conf"`) do set "KPORT=%%B"
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" kiwix start %*
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
    echo.
    echo Library: http://127.0.0.1:%KPORT%/
)
if not "%RC%"=="0" (
    echo.
    echo Start Library failed with exit code %RC%.
)
echo.
pause
endlocal & exit /b %RC%
