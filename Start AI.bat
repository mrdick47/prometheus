@echo off
setlocal
rem Start AI: double-click launcher in the drive root. Runs scripts\torch.ps1 ai start.
rem Pauses before closing so the AI address stays visible (ai start runs the server in the background).
set "APORT=8082"
if exist "%~dp0config\prometheus.conf" (
    for /f "usebackq tokens=1,* delims==" %%A in (`findstr /b /i "RAG_PORT=" "%~dp0config\prometheus.conf"`) do set "APORT=%%B"
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" ai start %*
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
    echo.
    echo AI search ^(RAG^): http://127.0.0.1:%APORT%/
)
if not "%RC%"=="0" (
    echo.
    echo Start AI failed with exit code %RC%.
)
echo.
pause
endlocal & exit /b %RC%
