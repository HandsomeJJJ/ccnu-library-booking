@echo off
setlocal
cd /d "%~dp0"

rem Shared Windows bootstrap: detect Python -> install deps -> run gui_app.py
rem arg1 = silent  -> no console output, log to .gui_app.log (called by vbs)

set "SILENT=%~1"
set "BASE_DIR=%~dp0"
set "LOG=%BASE_DIR%.gui_app.log"

>>"%LOG%" echo [bootstrap] %DATE% %TIME%

rem 1. Detect Python 3 (use && so errorlevel is checked at runtime, not parse time)
set "PY_CMD="
py -3 -c "import sys" >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  python -c "import sys" >nul 2>nul && set "PY_CMD=python"
)

if not defined PY_CMD (
  >>"%LOG%" echo [error] Python 3 not found
  if not "%SILENT%"=="silent" (
    echo [Error] Python 3 not found. Please install from https://www.python.org/downloads/
    echo Make sure to check "Add Python to PATH" during installation.
    pause
  )
  exit /b 1
)

rem 2. Check and install dependencies (requests + cryptography)
%PY_CMD% -c "import requests, cryptography" >nul 2>nul
if errorlevel 1 (
  >>"%LOG%" echo [bootstrap] installing requests / cryptography ...
  if not "%SILENT%"=="silent" echo Installing dependencies: requests, cryptography ...
  %PY_CMD% -m pip install --user -r "%BASE_DIR%requirements.txt" >>"%LOG%" 2>&1
  %PY_CMD% -c "import requests, cryptography" >nul 2>nul
  if errorlevel 1 (
    >>"%LOG%" echo [error] dependency install failed
    if not "%SILENT%"=="silent" (
      echo [Error] Failed to install dependencies. Please check your network and retry.
      pause
    )
    exit /b 1
  )
)

rem 3. Start GUI
if "%SILENT%"=="silent" (
  >>"%LOG%" echo [bootstrap] starting gui_app.py in silent mode
  %PY_CMD% "%BASE_DIR%gui_app.py" >>"%LOG%" 2>&1
) else (
  echo Starting CCNU Library Booking GUI...
  %PY_CMD% "%BASE_DIR%gui_app.py"
)
exit /b %errorlevel%
