@echo off
cd /d "%~dp0"
set PYTHONUNBUFFERED=1
echo Starting Fifi Planner Debug...
".venv\Scripts\python.exe" -u -m fifi planner-debug %*
if errorlevel 1 (
    echo.
    echo Fifi Planner Debug exited with an error. Press any key to close...
    pause >nul
)
