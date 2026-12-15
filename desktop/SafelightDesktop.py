#!/usr/bin/env python3
"""Native desktop shell for Safelight, using pywebview."""
import importlib.util
import sys
import threading
import time
from pathlib import Path
import webview

APP_FILE = "Safelight_AMOLED_4.3.py"
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
SOURCE = BUNDLE_DIR / APP_FILE
if not SOURCE.exists():
    raise FileNotFoundError(f"Safelight application source not found: {SOURCE}")

spec = importlib.util.spec_from_file_location("safelight_core", SOURCE)
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)

ready = threading.Event()
launch_url = {"value": None}
def _capture_window_url(url):
    launch_url["value"] = url
    ready.set()
    return "desktop-window"

# Redirect Safelight's browser launch into the embedded native window.
app.open_in_chrome = _capture_window_url
def _run_server():
    try:
        app.main()
    except SystemExit:
        pass
    except Exception:
        import traceback
        traceback.print_exc()
        ready.set()

threading.Thread(target=_run_server, name="SafelightServer", daemon=True).start()
deadline = time.time() + 30
while not ready.is_set() and time.time() < deadline:
    time.sleep(0.1)
if not launch_url["value"]:
    raise RuntimeError("Safelight local server did not start. Check safelight_data/session.log.")

webview.create_window(
    "Safelight 4.3 — AMOLED Image Studio",
    launch_url["value"],
    width=1500, height=960, min_size=(900, 640),
    background_color="#050607",
)
webview.start()
