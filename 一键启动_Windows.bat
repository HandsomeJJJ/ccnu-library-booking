@echo off
chcp 65001 >nul
title CCNU Nanhu Library Seat Booking
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    where python >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=python"
    )
)

if "%PY_CMD%"=="" (
    echo [Error] Python 3 not found. Please install Python 3 from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
    exit /b 1
)

echo Checking Python dependencies...
%PY_CMD% -c "import requests, cryptography" >nul 2>nul
if not %errorlevel%==0 (
    echo Installing required packages: requests, cryptography ...
    %PY_CMD% -m pip install -r requirements.txt
    if not %errorlevel%==0 (
        echo [Error] Failed to install dependencies. Please check your network and retry.
        pause
        exit /b 1
    )
)

echo Starting CCNU Nanhu Library Booking GUI...
%PY_CMD% gui_app.py
if not %errorlevel%==0 (
    pause
)
