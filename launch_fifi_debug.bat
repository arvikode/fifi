@echo off
cd /d "%~dp0"
set PYTHONUNBUFFERED=1
echo Starting Fifi (Debug Inspection Mode)...
".venv\Scripts\python.exe" -u -m fifi run --debug %*
if errorlevel 1 (
    echo.
    echo Fifi exited with an error. Press any key to close...
    pause >nul
)
