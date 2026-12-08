@echo off
setlocal
rem Stop AI: double-click launcher in the drive root. Runs scripts\torch.ps1 ai stop.
rem Stops the chat server (RAG) and the llamafile AI model; the library keeps running.
rem Pauses before closing so the stop status stays visible.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" ai stop %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Stop AI failed with exit code %RC%.
)
echo.
pause
endlocal & exit /b %RC%
