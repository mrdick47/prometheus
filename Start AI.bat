@echo off
setlocal
rem Start AI: double-click launcher in the drive root. Runs scripts\torch.ps1 ai start.
rem With no arguments (double-click), also starts the AI model, picking the tier automatically
rem (-Tier auto: high for a 12+ GiB NVIDIA GPU, mid for a 6-8 GiB GPU or strong CPU with lots of
rem RAM, otherwise low) and opens the library chat
rem page in the browser once the chat server is up. Arguments are passed through unchanged
rem (e.g. Start AI.bat -Tier high).
rem Pauses before closing so the AI address stays visible (ai start runs the servers in the background).
set "APORT=8082"
if exist "%~dp0config\prometheus.conf" (
    for /f "usebackq tokens=1,* delims==" %%A in (`findstr /b /i "RAG_PORT=" "%~dp0config\prometheus.conf"`) do set "APORT=%%B"
)
if "%~1"=="" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" ai start -Tier auto
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" ai start %*
)
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
    echo.
    echo AI chat: http://127.0.0.1:%APORT%/
    start "" "http://127.0.0.1:%APORT%/"
)
if not "%RC%"=="0" (
    echo.
    echo Start AI failed with exit code %RC%.
)
echo.
pause
endlocal & exit /b %RC%
