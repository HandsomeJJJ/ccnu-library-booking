@echo off
setlocal
cd /d "%~dp0"

rem Windows 共用启动逻辑：探测 Python -> 自动装依赖 -> 启动 gui_app.py
rem %~1 = silent 时全程无窗口输出，日志写入 .gui_app.log（供 vbs 调用）

set "SILENT=%~1"
set "LOG=%CD%\.gui_app.log"

>>"%LOG%" echo [bootstrap] %DATE% %TIME%

rem 1. 探测 Python 3（用 && 避免括号块内 %errorlevel% 解析时机问题）
set "PY_CMD="
where py >nul 2>nul && set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul && set "PY_CMD=python"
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

rem 2. 依赖自检与自动安装（requests + cryptography）
%PY_CMD% -c "import requests, cryptography" >nul 2>nul
if errorlevel 1 (
  >>"%LOG%" echo [bootstrap] installing requests / cryptography ...
  if not "%SILENT%"=="silent" echo Installing dependencies: requests, cryptography ...
  %PY_CMD% -m pip install --user -r "%CD%\requirements.txt" >>"%LOG%" 2>&1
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

rem 3. 启动 GUI
if "%SILENT%"=="silent" (
  >>"%LOG%" echo [bootstrap] starting gui_app.py in silent mode
  %PY_CMD% "%CD%\gui_app.py" >>"%LOG%" 2>&1
) else (
  echo Starting CCNU Nanhu Library Booking GUI...
  %PY_CMD% "%CD%\gui_app.py"
)
exit /b %errorlevel%
