# Safelight 4.4 — Windows Desktop and Installer Build

Safelight 4.4 keeps the existing AMOLED interface and wraps it in a native Windows window using pywebview. The build produces both a portable onedir app and, when Inno Setup 6 is installed, a standard Windows installer.

## Build on Windows

1. Install 64-bit Python 3.10–3.12.
2. Install Microsoft Edge WebView2 Runtime if needed.
3. Install Inno Setup 6 to produce the installer (optional for portable-only builds).
4. Extract the complete source kit and double-click `BUILD_SAFELIGHT_EXE.bat`.

Outputs:
- Portable app: `desktop\dist\Safelight\Safelight.exe` (distribute the entire `Safelight` folder).
- Installer: `desktop\dist-installer\Safelight-4.4.0-Setup-x64.exe`.

## Installed data location

The installed Windows version stores mutable data under `%LOCALAPPDATA%\Safelight\data`. This keeps settings, presets, history, logs, uploaded images, outputs and the downloaded Real-ESRGAN engine writable without requiring administrator access after installation. Uninstall deliberately preserves this user data.

For source/development runs, data remains in `safelight_data` beside the source. `SAFELIGHT_DATA_DIR` can override the data directory.

## Runtime notes

- The local server binds only to `127.0.0.1`.
- The first launch downloads the Real-ESRGAN NCNN Vulkan engine; an internet connection is needed for that first download.
- A Vulkan-capable GPU and current Vulkan driver are needed for GPU acceleration.
- The EXE is unsigned; Windows SmartScreen may show an unfamiliar-app warning.
- Windows binaries must be built on Windows. GitHub Actions performs this build automatically.
