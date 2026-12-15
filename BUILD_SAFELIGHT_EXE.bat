@echo off
setlocal
title Safelight 4.3 - Windows EXE Builder
cd /d "%~dp0"
if not exist "Safelight_AMOLED_4.3.py" (
  echo Safelight source file is missing.
  echo Please extract the complete Safelight build kit ZIP first.
  pause
  exit /b 1
)
call "desktop\build_windows.bat"
