# Safelight 4.3 — Windows Desktop Build

Safelight is a local image-upscaling studio. This package wraps its existing web interface in a native Windows window using pywebview; it does not redesign or replace the interface.

## Build the EXE

1. Install 64-bit Python 3.10–3.12 on Windows.
2. Install the Microsoft Edge WebView2 Runtime if it is not already installed (Windows 11 usually includes it).
3. Extract/clone the repository so Safelight_AMOLED_4.3.py is in the repository root and this folder is desktop.
4. Run build_windows.bat.

The portable build is created at desktop\dist\Safelight\Safelight.exe. Distribute the entire Safelight folder, not just the EXE. Zip that folder for sharing.

## Run

Double-click Safelight.exe. It opens Safelight in its own desktop window. The local server listens only on 127.0.0.1. Close the window to exit the app.

## Data and engine

The safelight_data folder is created beside Safelight.exe and stores settings, presets, history, logs, uploaded images, outputs, and the Real-ESRGAN engine. The engine is downloaded on first launch by Safelight itself. A Vulkan-capable GPU and a working Vulkan driver are required for Real-ESRGAN acceleration.

Keep the whole app folder writable. Do not run it from a protected Program Files location unless you have configured writable data storage.

## Notes

- This is an onedir portable build: the EXE is accompanied by runtime files in the same folder.
- Windows builds must be produced on Windows. The GitHub Actions workflow can build it for you.
- The first launch may take longer while the engine is downloaded.
- The EXE is not code-signed, so Windows SmartScreen may show an unfamiliar-app warning.


## One-click build kit
From the extracted repository root, double-click `BUILD_SAFELIGHT_EXE.bat`. It invokes the Windows build script in this folder and creates the portable desktop application under `desktop\dist\Safelight`.
