@echo off
setlocal
rem Search: double-click launcher in the drive root. Runs scripts\torch.ps1 query.
rem With no arguments (double-click), asks for the text first and always pauses at the end
rem so the results stay visible. With arguments, pauses only on an error.
set "RC=0"
set "DBL=0"
set "Q="
if "%~1"=="" (
    set "DBL=1"
    set /p "Q=Search for: "
) else (
    set "Q=%*"
)
rem drop double quotes so they cannot break the quoting below
if defined Q set "Q=%Q:"=%"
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
)
if "%DBL%"=="1" goto :pause
if not "%RC%"=="0" goto :pause
goto :end
:pause
echo.
pause
:end
endlocal & exit /b %RC%
