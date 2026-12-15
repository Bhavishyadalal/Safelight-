@echo off
setlocal
title Safelight 4.4 - Windows Installer and EXE Builder
cd /d "%~dp0"
if not exist "Safelight_AMOLED_4.3.py" (
  echo Safelight source file is missing. Extract the complete source kit first.
  pause
  exit /b 1
)
call "desktop\build_windows.bat"
