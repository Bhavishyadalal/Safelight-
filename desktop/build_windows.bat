@echo off
setlocal
cd /d "%~dp0"
echo ========================================
echo       SAFELIGHT 4.4 WINDOWS BUILDER
echo ========================================
python -m pip install --upgrade pip
if errorlevel 1 goto :fail
python -m pip install -r requirements-build.txt
if errorlevel 1 goto :fail
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist dist-installer rmdir /s /q dist-installer
python -m PyInstaller --noconfirm --clean --onedir --windowed --name Safelight --add-data "..\Safelight_AMOLED_4.3.py;." --collect-all webview --collect-all clr_loader SafelightDesktop.py
if errorlevel 1 goto :fail
if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" (
  "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" Safelight-Setup.iss
) else if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" (
  "%ProgramFiles%\Inno Setup 6\ISCC.exe" Safelight-Setup.iss
) else (
  echo.
  echo Portable build completed. Install Inno Setup 6 to also create the installer.
  echo https://jrsoftware.org/isinfo.php
  goto :portable
)
if errorlevel 1 goto :fail
echo.
echo INSTALLER: dist-installer\Safelight-4.4.0-Setup-x64.exe
:portable
echo PORTABLE: dist\Safelight\Safelight.exe
echo Keep the complete Safelight folder when distributing the portable version.
pause
exit /b 0
:fail
echo.
echo BUILD FAILED. Review the error above.
pause
exit /b 1
