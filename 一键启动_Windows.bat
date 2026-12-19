@echo off
chcp 65001 >nul
title CCNU Library Seat Booking
cd /d "%~dp0"
if not exist "%~dp0_win_bootstrap.bat" (
  echo [Error] Missing _win_bootstrap.bat. Please keep it in the same folder.
  pause
  exit /b 1
)
call "%~dp0_win_bootstrap.bat"
