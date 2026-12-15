@echo off
setlocal
cd /d "%~dp0"
python -m pip install --upgrade pip
python -m pip install -r requirements-build.txt
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
python -m PyInstaller --noconfirm --clean --onedir --windowed --name Safelight --add-data "..\Safelight_AMOLED_4.3.py;." --collect-all webview --collect-all clr_loader SafelightDesktop.py
if errorlevel 1 (
  echo.
  echo BUILD FAILED. Review the error above.
  pause
  exit /b 1
)
echo.
echo BUILD COMPLETE: dist\Safelight\Safelight.exe
echo Zip the entire dist\Safelight folder to distribute the portable app.
pause
