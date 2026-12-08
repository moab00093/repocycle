@echo off
setlocal enableextensions

REM 0. Python must be on PATH (pythonw launches the UI, python is used for checks)
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] python not found in PATH.
    pause
    exit /b 1
)
where pythonw >nul 2>&1
if errorlevel 1 (
    echo [ERROR] pythonw not found in PATH.
    pause
    exit /b 1
)

echo Launching Repo Cycle...
start "" pythonw "%~dp0repo_cycle.py"
exit /b 0
