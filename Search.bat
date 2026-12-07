@echo off
setlocal
rem Search: double-click launcher in the drive root. Runs scripts\torch.ps1 query.
rem With no text given (double-click), asks for it first.
set "RC=0"
if "%~1"=="" (
    set "Q="
    set /p "Q=Search for: "
) else (
    set "Q=%*"
)
if not defined Q (
    echo Nothing to search for.
    set "RC=2"
    goto :done
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\torch.ps1" query "%Q%"
set "RC=%ERRORLEVEL%"
:done
if not "%RC%"=="0" (
    echo.
    echo Search failed with exit code %RC%.
    pause
)
endlocal & exit /b %RC%
