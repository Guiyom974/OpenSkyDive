@echo off
setlocal
cd /d "%~dp0"

set "EXE=.venv\Scripts\openskydive.exe"
if not exist "%EXE%" (
    echo OpenSkyDive is not set up yet. Run setup.bat first.
    call :maybe_pause
    exit /b 1
)

if "%~1"=="" (
    "%EXE%" run
) else (
    "%EXE%" %*
)
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo OpenSkyDive exited with code %RC%.
    if "%~1"=="" call :maybe_pause
)
exit /b %RC%

:maybe_pause
setlocal disabledelayedexpansion
echo %cmdcmdline% | findstr /i /c:"/c \"\"" >nul
if not errorlevel 1 pause
exit /b 0
