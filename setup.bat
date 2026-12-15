@echo off
setlocal
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
    echo OpenSkyDive requires uv ^(Python package manager^).
    echo Install it with: winget install astral-sh.uv
    echo Or see: https://docs.astral.sh/uv/
    goto :fail
)

echo [1/3] Installing Python dependencies...
uv sync --frozen
if errorlevel 1 goto :fail

echo [2/3] Downloading and verifying models and local engine...
uv run python scripts/fetch_models.py
if errorlevel 1 goto :fail

echo [3/3] Checking system readiness...
uv run openskydive doctor
if errorlevel 1 goto :fail

echo.
echo Setup complete. Run OpenSkyDive.bat to start.
call :maybe_pause
exit /b 0

:fail
echo.
echo Setup did not complete. Fix the issue above and run setup.bat again.
call :maybe_pause
exit /b 1

:maybe_pause
setlocal disabledelayedexpansion
echo %cmdcmdline% | find /i "%~f0" >nul
if errorlevel 1 exit /b 0
echo %cmdcmdline% | findstr /i /c:"/c \"\"" >nul
if not errorlevel 1 pause
exit /b 0
