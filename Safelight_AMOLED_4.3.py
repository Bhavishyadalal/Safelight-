#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
  SAFELIGHT  -  a local darkroom for Real-ESRGAN image upscaling
===============================================================================

  Run:      python Safelight_AMOLED_4.3.py

  What happens:
      1. A tiny local web server starts (standard library only).
      2. Chrome opens on the Safelight interface.
      3. The Real-ESRGAN ncnn-vulkan engine is downloaded once, automatically.
      4. You drop images in, pick a model, and watch every step happen live.

  Requirements
      * Python 3.8+
      * A Vulkan-capable GPU (NVIDIA / AMD / Intel) for the engine
      * Pillow is OPTIONAL. Install it (pip install pillow) to unlock
        exact-size targets, sharpening, JPEG quality control, chained
        multi-pass scaling above 4x and fast thumbnails. Everything else
        works without it.

  Everything is stored next to this file in ./safelight_data
===============================================================================
"""

import http.server
import json
import math
import os
import platform
import queue
import re
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from collections import deque
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

APP_NAME = "Safelight"
APP_VERSION = "4.4.0 AMOLED Edition"

# ---------------------------------------------------------------------------
# Optional Pillow
# ---------------------------------------------------------------------------
try:
    from PIL import Image, ImageFilter, ImageOps  # type: ignore
    PIL_OK = True
    try:
        PIL_VERSION = Image.__version__  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        PIL_VERSION = "unknown"
except Exception:  # noqa: BLE001
    Image = None  # type: ignore
    PIL_OK = False
    PIL_VERSION = None

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
# Installed Windows builds keep mutable data outside Program Files.
# This keeps engine downloads, settings, history and outputs writable.
if os.environ.get("SAFELIGHT_DATA_DIR"):
    DATA_DIR = Path(os.environ["SAFELIGHT_DATA_DIR"]).expanduser().resolve()
elif getattr(sys, "frozen", False) and os.name == "nt":
    _local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    DATA_DIR = _local_app_data / "Safelight" / "data"
else:
    DATA_DIR = APP_DIR / "safelight_data"
ENGINE_DIR = DATA_DIR / "engine"
UPLOAD_DIR = DATA_DIR / "source"
OUTPUT_DIR = DATA_DIR / "upscaled"
THUMB_DIR = DATA_DIR / "thumbs"
CONFIG_PATH = DATA_DIR / "settings.json"
STATS_PATH = DATA_DIR / "stats.json"
PRESET_PATH = DATA_DIR / "presets.json"
HISTORY_PATH = DATA_DIR / "history.json"
LOG_PATH = DATA_DIR / "session.log"

HOST = "127.0.0.1"
PREFERRED_PORT = 8765

RELEASE_BASE = "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/"
ENGINE_ZIPS = {
    "Windows": "realesrgan-ncnn-vulkan-20220424-windows.zip",
    "Linux": "realesrgan-ncnn-vulkan-20220424-ubuntu.zip",
    "Darwin": "realesrgan-ncnn-vulkan-20220424-macos.zip",
}

ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif", ".heic", ".heif", ".jxl"}
ENGINE_NATIVE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
MAX_UPLOAD_MB = 128
MAX_LOG_LINES = 4000
MAX_TARGET_PIXELS = 250_000_000
MAX_WORK_PIXELS = 300_000_000
MAX_JSON_BYTES = 1_048_576

# ---------------------------------------------------------------------------
# Model catalogue
#
# The ncnn build ships four models. Any extra .param/.bin pair dropped into
# safelight_data/engine/models is picked up automatically and shown in the UI
# with sensible defaults, so the model list grows with whatever you install.
# ---------------------------------------------------------------------------
MODEL_CATALOG = {
    "realesrgan-x4plus": {
        "name": "Photograph",
        "family": "photo",
        "blurb": "The all-rounder. Rebuilds skin, fabric and foliage on real camera shots.",
        "detail": "Trained on degraded real-world photographs. Invents plausible micro-texture, "
                  "which is what makes a 200px face look shot on a real lens again. It will also "
                  "invent texture in flat areas, so it is the wrong pick for logos or line art.",
        "scales": [4],
        "speed": 2,
        "texture": 5,
        "good_for": ["Camera photos", "Portraits", "Old scans", "Screenshots of real scenes"],
        "avoid": ["Flat vector art", "Text-heavy UI captures"],
    },
    "realesrnet-x4plus": {
        "name": "Photograph, gentle",
        "family": "photo",
        "blurb": "Same family, far less invention. Keeps what is there instead of guessing.",
        "detail": "The RealESRNet checkpoint skips the adversarial polish step. Results look "
                  "softer and slightly plastic next to x4plus, but it almost never hallucinates "
                  "a detail that was not in the source. Use it when accuracy beats punch.",
        "scales": [4],
        "speed": 2,
        "texture": 2,
        "good_for": ["Documents", "Product shots", "Anything that must stay truthful"],
        "avoid": ["Very soft sources that need rescuing"],
    },
    "realesrgan-x4plus-anime": {
        "name": "Illustration",
        "family": "art",
        "blurb": "Clean line weight and flat colour fills, no grain added.",
        "detail": "A compact model tuned on drawn artwork. It protects hard edges and refuses to "
                  "sprinkle film grain across flat cel shading. Roughly a third the size of the "
                  "photo model, so it is also noticeably quicker.",
        "scales": [4],
        "speed": 4,
        "texture": 2,
        "good_for": ["Anime frames", "Manga pages", "Cel-shaded art", "Game sprites"],
        "avoid": ["Photographs of people"],
    },
    "realesr-animevideov3": {
        "name": "Illustration, fast",
        "family": "art",
        "blurb": "Built for video frames. The only model that offers 2x and 3x natively.",
        "detail": "A tiny network meant to chew through thousands of animation frames. Because it "
                  "supports 2x and 3x directly you avoid the upscale-then-shrink round trip, which "
                  "keeps edges crisper when you only need a modest enlargement.",
        "scales": [2, 3, 4],
        "speed": 5,
        "texture": 3,
        "good_for": ["Batches of frames", "Modest 2x enlargements", "Low-VRAM machines"],
        "avoid": ["Maximum quality single hero images"],
    },
    "realesr-general-x4v3": {
        "name": "General purpose",
        "family": "photo",
        "blurb": "Mixed-content model that handles photos and art in the same batch.",
        "detail": "A later general checkpoint that behaves reasonably on almost anything. Worth "
                  "having when a batch contains a mix of photographs, screenshots and artwork and "
                  "you do not want to sort them by hand.",
        "scales": [4],
        "speed": 4,
        "texture": 3,
        "good_for": ["Mixed batches", "Unknown sources"],
        "avoid": ["Cases where a specialist model clearly applies"],
    },
    "realesr-general-wdn-x4v3": {
        "name": "General, denoised",
        "family": "photo",
        "blurb": "The general model with noise suppression baked in.",
        "detail": "Same architecture as the general checkpoint with a stronger denoise prior. "
                  "Good for phone photos shot in poor light or heavily re-compressed JPEGs.",
        "scales": [4],
        "speed": 4,
        "texture": 2,
        "good_for": ["Noisy phone photos", "Re-saved JPEGs", "Low-light footage"],
        "avoid": ["Clean sources with fine grain you want to keep"],
    },
    "realesrgan-x2plus": {
        "name": "Photograph X2", "family": "photo",
        "blurb": "Native 2x general-image model for cleaner moderate enlargement.",
        "detail": "Official Real-ESRGAN X2 model. It is a genuine 2x network rather than a 4x model shrunk back.",
        "scales": [2], "speed": 3, "texture": 4,
        "good_for": ["2x prints", "UI captures", "Moderate enlargements"],
        "avoid": ["Maximum 4x detail"],
    },
    "realesrgan-x4plus-anime-6b": {
        "name": "Illustration 6B", "family": "art",
        "blurb": "Compact high-quality anime/illustration checkpoint.",
        "detail": "Official RealESRGAN_x4plus_anime_6B model. This is a PyTorch checkpoint and must be converted to NCNN before use here.",
        "scales": [4], "speed": 3, "texture": 2,
        "good_for": ["Anime", "Manga", "Illustration"], "avoid": ["Natural photographs"],
    },
}

FAMILY_LABEL = {"photo": "Photographic", "art": "Drawn artwork", "other": "Installed model"}

DEFAULT_SETTINGS = {
    "model": "realesrgan-x4plus",
    "scale": 4,
    "format": "png",
    "tile": 0,
    "gpu": "auto",
    "tta": False,
    "jpeg_quality": 92,
    "sharpen": 0,
    "target_mode": "scale",     # scale | width | height | longest
    "target_value": 2048,
    "theme": "amoled",
    "sound": False,
    "reduce_motion": False,
    "threads": "1:2:2",
    "auto_model": False,
    "keep_source": True,
    "tour_done": False,
}

# ---------------------------------------------------------------------------
# Runtime state
# ---------------------------------------------------------------------------
JOBS = {}
JOBS_LOCK = threading.RLock()
QUEUE = deque()
QUEUE_CV = threading.Condition()
CANCEL_FLAGS = set()
SUBSCRIBERS = []
SUB_LOCK = threading.Lock()
LOG_BUFFER = deque(maxlen=MAX_LOG_LINES)
LOG_LOCK = threading.Lock()
SEQ = {"n": 0}

ENGINE_STATE = {
    "status": "checking",
    "message": "Looking for the engine",
    "progress": 0,
    "path": None,
    "models": [],
    "gpus": [],
    "probe": [],
    "selftest": None,
}

STATS = {
    "images": 0,
    "pixels_in": 0,
    "pixels_out": 0,
    "seconds": 0.0,
    "bytes_out": 0,
    "failures": 0,
}

SETTINGS = dict(DEFAULT_SETTINGS)
PRESETS = []
HISTORY = []
START_TIME = time.time()


def ensure_dirs():
    for d in (DATA_DIR, ENGINE_DIR, UPLOAD_DIR, OUTPUT_DIR, THUMB_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Logging: every line is broadcast to the browser console panel live
# ---------------------------------------------------------------------------
def log(message, level="info", source="app", job=None):
    """Record a line and push it to every connected browser immediately."""
    with LOG_LOCK:
        SEQ["n"] += 1
        sequence = SEQ["n"]
    entry = {
        "seq": sequence,
        "t": time.time(),
        "level": level,
        "source": source,
        "job": job,
        "text": str(message).rstrip(),
    }
    with LOG_LOCK:
        LOG_BUFFER.append(entry)
    broadcast("log", entry)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            stamp = time.strftime("%H:%M:%S", time.localtime(entry["t"]))
            f.write(f"{stamp} [{level:5}] {source:8} {entry['text']}\n")
    except Exception:  # noqa: BLE001
        pass
    return entry


def broadcast(kind, payload):
    """Fan events out; ask lagging clients to refresh instead of silently detaching."""
    msg = json.dumps({"kind": kind, "data": payload})
    with SUB_LOCK:
        subs = list(SUBSCRIBERS)
    for q in subs:
        try:
            q.put_nowait(msg)
        except queue.Full:
            # A slow tab must not remain connected while permanently missing updates.
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(json.dumps({"kind": "resync", "data": {}}))
            except queue.Full:
                pass


def push_job(job):
    if job.get("_removed"):
        return
    broadcast("job", public_job(job))


def push_engine():
    broadcast("engine", ENGINE_STATE)


def push_stats():
    write_json(STATS_PATH, STATS)
    broadcast("stats", stats_payload())


def stats_payload():
    out = dict(STATS)
    out["uptime"] = round(time.time() - START_TIME)
    out["megapixels_added"] = round((STATS["pixels_out"] - STATS["pixels_in"]) / 1_000_000, 1)
    out["avg_seconds"] = round(STATS["seconds"] / STATS["images"], 1) if STATS["images"] else 0
    return out


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def safe_name(name):
    # Upload names are display labels only, never trusted as paths.
    name = str(name).replace("\\", "/").split("/")[-1]
    keep = "".join(c if (c.isascii() and (c.isalnum() or c in "._- ")) else "_"
                   for c in name)
    return keep.strip(" .")[:150] or "image"


def human_bytes(n):
    if not n:
        return "0 B"
    units = ["B", "KB", "MB", "GB"]
    i = min(int(math.log(n, 1024)), len(units) - 1)
    return f"{n / (1024 ** i):.1f} {units[i]}".replace(".0 ", " ")


def read_json(path, fallback):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log(f"Could not read {path.name}: {e}", "warn", "disk")
    return fallback


def write_json(path, data):
    try:
        # Crash during save must not leave a half-written settings/history file.
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"Could not save {path.name}: {e}", "error", "disk")
        return False


def validate_setting_patch(patch):
    """Validate preferences before saving them, including old/corrupt profiles.

    Unknown fields are ignored so settings written by older releases remain
    forward-compatible.  Invalid known values are rejected instead of being
    persisted and crashing the interface on the next launch.
    """
    if not isinstance(patch, dict):
        raise ValueError("Settings must be an object")
    result = {}
    bool_fields = {"tta", "sound", "reduce_motion", "auto_model", "keep_source", "tour_done"}
    int_fields = {
        "scale": {2, 3, 4, 6, 8, 12, 16},
        "tile": {0, 64, 128, 256, 512},
    }
    enum_fields = {
        "format": {"png", "jpg", "webp"},
        "target_mode": {"scale", "width", "height", "longest"},
        "theme": {"amoled", "safelight", "ember", "ultraviolet", "graphite", "daylight"},
        "threads": {"1:2:2", "2:2:2", "2:4:2"},
    }
    for key, value in patch.items():
        if key not in DEFAULT_SETTINGS:
            continue
        if key in bool_fields:
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
        elif key in int_fields:
            if type(value) is not int or value not in int_fields[key]:
                raise ValueError(f"Invalid {key}")
        elif key in ("jpeg_quality", "sharpen", "target_value"):
            limits = {"jpeg_quality": (60, 100), "sharpen": (0, 100),
                      "target_value": (64, 30000)}
            low, high = limits[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
        elif key in enum_fields:
            if not isinstance(value, str) or value not in enum_fields[key]:
                raise ValueError(f"Invalid {key}")
        elif key == "gpu":
            if not isinstance(value, str) or not (value == "auto" or
                re.fullmatch(r"(?:[0-9]|1[0-5])", value)):
                raise ValueError("Invalid graphics device")
        elif key == "model":
            if not isinstance(value, str) or not 1 <= len(value) <= 128:
                raise ValueError("Invalid model identifier")
        if key == "theme" and value == "daylight":
            value = "amoled"
        result[key] = value
    return result


def load_state_from_disk():
    global SETTINGS, PRESETS, HISTORY
    stored = read_json(CONFIG_PATH, {})
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(stored, dict):
        # An invalid value in a years-old settings file must not block startup.
        for key, value in stored.items():
            try:
                merged.update(validate_setting_patch({key: value}))
            except ValueError:
                log(f"Ignoring invalid saved setting: {key}", "warn", "disk")
    # The legacy auto_start preference is intentionally not supported.
    SETTINGS = merged
    saved_presets = read_json(PRESET_PATH, [])
    PRESETS = [p for p in saved_presets if isinstance(p, dict) and
               isinstance(p.get("name"), str) and isinstance(p.get("options"), dict)][-24:] \
        if isinstance(saved_presets, list) else []
    history = read_json(HISTORY_PATH, [])
    HISTORY = [h for h in history if isinstance(h, dict)][-400:] if isinstance(history, list) else []
    saved_stats = read_json(STATS_PATH, None)
    stat_keys = ("images", "pixels_in", "pixels_out", "seconds", "bytes_out", "failures")
    if isinstance(saved_stats, dict) and all(
        isinstance(saved_stats.get(k), (int, float)) and not isinstance(saved_stats.get(k), bool)
        for k in stat_keys
    ):
        for key in stat_keys:
            STATS[key] = saved_stats[key]
    else:
        # Migrate older installs once; future totals are independent of the capped history.
        STATS["images"] = len(HISTORY)
        for h in HISTORY:
            for key in ("pixels_in", "pixels_out", "seconds", "bytes_out"):
                value = h.get(key, 0)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    STATS[key] += value
        write_json(STATS_PATH, STATS)


def record_history(job):
    src = job.get("src_dims") or [0, 0]
    out = job.get("out_dims") or [0, 0]
    entry = {
        "id": job["id"],
        "name": job["name"],
        "model": job.get("model"),
        "scale": job.get("scale"),
        "at": time.time(),
        "seconds": job.get("seconds") or 0,
        "pixels_in": src[0] * src[1],
        "pixels_out": out[0] * out[1],
        "bytes_out": job.get("out_size") or 0,
        "out_name": job.get("out_name"),
    }
    HISTORY.append(entry)
    del HISTORY[:-400]
    write_json(HISTORY_PATH, HISTORY)
    STATS["images"] += 1
    STATS["pixels_in"] += entry["pixels_in"]
    STATS["pixels_out"] += entry["pixels_out"]
    STATS["seconds"] += entry["seconds"]
    STATS["bytes_out"] += entry["bytes_out"]
    push_stats()


# ---------------------------------------------------------------------------
# Image dimensions without Pillow (PNG / JPEG / WEBP / BMP / GIF headers)
# ---------------------------------------------------------------------------
def image_size(path):
    if PIL_OK:
        try:
            with Image.open(path) as im:  # type: ignore[union-attr]
                w, h = im.size
                if im.getexif().get(274) in (5, 6, 7, 8):
                    w, h = h, w
                return w, h
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if head[:2] == b"BM":
                f.seek(18)
                w = int.from_bytes(f.read(4), "little")
                h = abs(int.from_bytes(f.read(4), "little", signed=True))
                return w, h
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                f.seek(12)
                chunk = f.read(4)
                f.read(4)
                if chunk == b"VP8 ":
                    d = f.read(10)
                    return (int.from_bytes(d[6:8], "little") & 0x3FFF,
                            int.from_bytes(d[8:10], "little") & 0x3FFF)
                if chunk == b"VP8L":
                    d = f.read(5)
                    b = int.from_bytes(d[1:5], "little")
                    return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
                if chunk == b"VP8X":
                    d = f.read(10)
                    return (int.from_bytes(d[4:7], "little") + 1,
                            int.from_bytes(d[7:10], "little") + 1)
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    marker_prefix = f.read(1)
                    if marker_prefix != b"\xff":
                        return None
                    marker = f.read(1)
                    while marker == b"\xff":  # legal JPEG fill bytes
                        marker = f.read(1)
                    if not marker or marker in (b"\xd9", b"\xda"):
                        return None
                    code = marker[0]
                    if code in (0x01, 0xD8) or 0xD0 <= code <= 0xD7:
                        continue  # standalone markers have no length
                    length_bytes = f.read(2)
                    if len(length_bytes) != 2:
                        return None
                    seglen = int.from_bytes(length_bytes, "big")
                    if seglen < 2:
                        return None
                    if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                                0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        if len(f.read(1)) != 1:
                            return None
                        h = int.from_bytes(f.read(2), "big")
                        w = int.from_bytes(f.read(2), "big")
                        return w, h
                    f.seek(seglen - 2, 1)
    except Exception:  # noqa: BLE001
        return None
    return None



def normalize_for_engine(src_path):
    """Convert formats the NCNN CLI may not decode into a temporary PNG.

    The UI accepts modern/legacy image formats, but the bundled NCNN executable
    documents JPG/PNG/WEBP as its native inputs. Pillow becomes the compatibility
    bridge for TIFF/BMP/GIF/AVIF/HEIF/JXL when a decoder is available.
    """
    src = Path(src_path)
    if src.suffix.lower() in ENGINE_NATIVE_EXT:
        # NCNN does not consistently honor the camera's EXIF orientation.
        # Convert only images that actually require it, leaving ordinary input untouched.
        if not PIL_OK:
            return src, None
        with Image.open(src) as im:
            if im.getexif().get(274, 1) == 1:
                return src, None
    if not PIL_OK:
        raise RuntimeError(f"{src.suffix.upper()} input needs Pillow. Install Pillow and retry.")
    normalized = UPLOAD_DIR / f".normalized_{uuid.uuid4().hex}.png"
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            # Animated formats are accepted as a single still image (first frame).
            if getattr(im, "is_animated", False):
                im.seek(0)
            if im.mode not in ("RGB", "RGBA", "L", "LA"):
                im = im.convert("RGBA" if "transparency" in im.info or "A" in im.getbands()
                                else "RGB")
            im.save(normalized, "PNG", optimize=True)
        return normalized, normalized
    except Exception as e:
        normalized.unlink(missing_ok=True)
        raise RuntimeError(f"Could not decode {src.suffix.upper()} with Pillow: {e}")


def make_thumb(src_path, out_path, box=560):
    """Downscale a copy for the filmstrip so huge files do not choke the browser."""
    if not PIL_OK:
        return None
    try:
        with Image.open(src_path) as im:  # type: ignore[union-attr]
            im = ImageOps.exif_transpose(im)
            im.thumbnail((box, box))
            if im.mode != "RGB":
                rgba = im.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                im = background
            im.save(out_path, "JPEG", quality=82)
        return out_path
    except Exception:  # noqa: BLE001
        return None


# ===========================================================================
#  ENGINE: download, discover models, probe hardware
# ===========================================================================
def engine_binary_name():
    return "realesrgan-ncnn-vulkan.exe" if platform.system() == "Windows" else "realesrgan-ncnn-vulkan"


def find_engine():
    name = engine_binary_name()
    for p in ENGINE_DIR.rglob(name):
        if p.is_file():
            return p
    return None


def make_executable(path):
    if platform.system() != "Windows":
        try:
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except Exception:  # noqa: BLE001
            pass
    if platform.system() == "Darwin":
        try:
            subprocess.run(["xattr", "-cr", str(path.parent)], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:  # noqa: BLE001
            pass


def models_dir(exe):
    """The engine looks for weights in a models/ folder beside the binary."""
    candidate = exe.parent / "models"
    if candidate.is_dir():
        return candidate
    for p in ENGINE_DIR.rglob("models"):
        if p.is_dir():
            return p
    return None


def discover_models(exe):
    """
    Build the model list from the .param files actually present on disk.

    The shipped engine stores the animation model as three files
    (realesr-animevideov3-x2/-x3/-x4) but expects the base name on the command
    line, with -s choosing the variant. So variants are folded into one entry
    whose scale list is the union of what is installed.
    """
    found = []
    mdir = models_dir(exe) if exe else None
    groups = {}
    if mdir:
        for p in sorted(mdir.glob("*.param")):
            if not p.with_suffix(".bin").is_file():
                # A .param file on its own cannot run; do not advertise it.
                continue
            m = re.match(r"^(.*)-x([234])$", p.stem)
            base = m.group(1) if m else p.stem
            scale = int(m.group(2)) if m else None
            g = groups.setdefault(base, {"scales": set(), "files": []})
            if scale:
                g["scales"].add(scale)
            g["files"].append(p)
    for stem in sorted(groups):
        meta = MODEL_CATALOG.get(stem)
        if meta:
            entry = dict(meta)
        else:
            guessed = []
            for s in (2, 3, 4):
                if f"x{s}" in stem:
                    guessed.append(s)
            entry = {
                "name": stem.replace("-", " ").replace("_", " ").title(),
                "family": "other",
                "blurb": "Found in your models folder. Safelight will run it with the settings you pick.",
                "detail": "Safelight does not have notes for this checkpoint, so the numbers below "
                          "are estimates. Try it on one image before committing to a batch.",
                "scales": guessed or [4],
                "speed": 3,
                "texture": 3,
                "good_for": ["Whatever it was trained on"],
                "avoid": [],
            }
        entry["id"] = stem
        entry["family_label"] = FAMILY_LABEL.get(entry.get("family", "other"), "Installed model")
        detected = sorted(groups[stem]["scales"])
        if detected:
            entry["scales"] = detected
        total = 0
        for param in groups[stem]["files"]:
            weight = param.with_suffix(".bin")
            if weight.is_file():
                total += weight.stat().st_size
        entry["size_bytes"] = total
        entry["installed"] = True
        found.append(entry)
    # No installed weights means no selectable models. Do not pretend metadata
    # entries are executable checkpoints.
    order = {"realesrgan-x4plus": 0, "realesrgan-x2plus": 1, "realesr-general-x4v3": 2, "realesrnet-x4plus": 3,
             "realesrgan-x4plus-anime": 3, "realesr-animevideov3": 4}
    found.sort(key=lambda m: (order.get(m["id"], 50), m["id"]))
    return found


def tiny_png(path, size=64):
    """A small gradient PNG written by hand, so the self-test needs no Pillow."""
    import struct, zlib
    rows = b""
    for y in range(size):
        rows += b"\x00" + bytes(
            v for x in range(size)
            for v in (x * 255 // size, y * 255 // size, (x + y) * 127 // size))
    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows, 6))
           + chunk(b"IEND", b""))
    path.write_bytes(png)
    return path


def probe_hardware(exe):
    """
    Two steps. First read the usage banner, then actually upscale a 64 pixel
    test image. The second step is what proves the graphics path works, and it
    is also where the engine prints which Vulkan device it picked.
    """
    lines, gpus = [], []
    creation = 0x08000000 if platform.system() == "Windows" else 0
    try:
        proc = subprocess.run([str(exe)], cwd=str(exe.parent), capture_output=True,
                              text=True, timeout=25, creationflags=creation)
        for line in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines():
            if line.strip():
                lines.append(line.rstrip())
    except Exception as e:  # noqa: BLE001
        lines.append(f"The engine did not return its usage banner ({e})")

    selftest = {"ok": False, "seconds": None, "message": "not run"}
    probe_in = DATA_DIR / "selftest_in.png"
    probe_out = DATA_DIR / "selftest_out.png"
    try:
        tiny_png(probe_in)
        started = time.time()
        installed = discover_models(exe)
        if not installed:
            raise RuntimeError("No complete .param/.bin model pairs found")
        model = installed[0]
        scale = max(model["scales"])
        proc = subprocess.run(
            [str(exe), "-i", str(probe_in), "-o", str(probe_out), "-n", model["id"],
             "-s", str(scale), "-f", "png", "-m", str(models_dir(exe)), "-v"],
            cwd=str(exe.parent), capture_output=True, text=True, timeout=180,
            creationflags=creation)
        raw = ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()
        for line in raw:
            line = line.strip()
            if not line:
                continue
            lines.append(line)
            # ncnn prints one line per device per topic, all prefixed with
            # [index Device Name]. Deduplication below keeps the first of each.
            m = re.match(r"\[(\d+)\s+([^\]]+)\]\s*(.*)", line)
            if m:
                gpus.append({"index": int(m.group(1)), "name": m.group(2).strip(),
                             "note": re.sub(r"\s+", " ", m.group(3).strip())[:70]})
        if proc.returncode == 0 and probe_out.is_file() and image_size(probe_out) == (64 * scale, 64 * scale):
            selftest = {"ok": True, "seconds": round(time.time() - started, 1),
                        "message": "A 64x64 test image went through the whole pipeline."}
        else:
            hint = next((l for l in reversed(raw) if l.strip()), "no output")
            selftest = {"ok": False, "seconds": None,
                        "message": f"The test upscale produced no file. Last line: {hint}"}
    except subprocess.TimeoutExpired:
        selftest = {"ok": False, "seconds": None,
                    "message": "The test upscale did not finish within three minutes. "
                               "That usually means there is no working Vulkan device."}
    except Exception as e:  # noqa: BLE001
        selftest = {"ok": False, "seconds": None, "message": f"The test upscale failed: {e}"}
    finally:
        probe_in.unlink(missing_ok=True)
        probe_out.unlink(missing_ok=True)

    seen, unique = set(), []
    for g in gpus:
        if g["index"] in seen:
            continue
        seen.add(g["index"])
        unique.append(g)
    return unique, lines[:60], selftest


def setup_engine():
    """Find or fetch the engine, then report models and GPUs to the interface."""
    ensure_dirs()
    system = platform.system()
    log(f"{APP_NAME} {APP_VERSION} starting on {system} {platform.release()}", "ok", "boot")
    log(f"Python {platform.python_version()} at {sys.executable}", "info", "boot")
    if PIL_OK:
        log(f"Pillow {PIL_VERSION} is available - exact sizing, sharpening and "
            f"chained scaling are enabled", "ok", "boot")
    else:
        log("Pillow is not installed, so exact-size targets, sharpening and chained "
            "scaling above 4x are switched off. Run: pip install pillow", "warn", "boot")

    exe = find_engine()
    if exe:
        log(f"Engine found at {exe}", "ok", "engine")
    else:
        if system not in ENGINE_ZIPS:
            ENGINE_STATE.update(status="error", message=f"No engine build for {system}")
            log(f"No Real-ESRGAN build is published for {system}", "error", "engine")
            push_engine()
            return
        url = RELEASE_BASE + ENGINE_ZIPS[system]
        zip_path = DATA_DIR / "engine.zip"
        try:
            ENGINE_STATE.update(status="downloading", message="Downloading the engine", progress=0)
            push_engine()
            log(f"Downloading {ENGINE_ZIPS[system]}", "info", "engine")
            req = urllib.request.Request(url, headers={"User-Agent": "safelight-upscaler"})
            with urllib.request.urlopen(req, timeout=90) as resp, open(zip_path, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                done = last = 0
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = int(done * 100 / total)
                        if pct != ENGINE_STATE["progress"]:
                            ENGINE_STATE["progress"] = pct
                            push_engine()
                        if pct >= last + 20:
                            last = pct
                            log(f"Engine download {pct}%  ({human_bytes(done)} of {human_bytes(total)})",
                                "info", "engine")
            ENGINE_STATE.update(status="extracting", message="Unpacking", progress=100)
            push_engine()
            log("Unpacking the archive", "info", "engine")
            with zipfile.ZipFile(zip_path) as zf:
                total_uncompressed = 0
                for entry in zf.infolist():
                    parts = Path(entry.filename.replace("\\", "/"))
                    if parts.is_absolute() or ".." in parts.parts:
                        raise RuntimeError("Unsafe path in engine archive")
                    if (entry.external_attr >> 16) & 0o170000 == 0o120000:
                        raise RuntimeError("Symbolic links are not allowed in engine archive")
                    total_uncompressed += entry.file_size
                    if total_uncompressed > 1_000_000_000:
                        raise RuntimeError("Engine archive exceeds the safe extraction limit")
                zf.extractall(ENGINE_DIR)
            zip_path.unlink(missing_ok=True)
            exe = find_engine()
            if not exe:
                raise RuntimeError("the binary was not in the archive")
            log("Engine unpacked", "ok", "engine")
        except Exception as e:  # noqa: BLE001
            ENGINE_STATE.update(status="error", message=f"Download failed: {e}")
            log(f"Engine download failed: {e}", "error", "engine")
            log("Check your internet connection, then restart Safelight.", "warn", "engine")
            push_engine()
            return
        finally:
            zip_path.unlink(missing_ok=True)

    make_executable(exe)
    ENGINE_STATE["path"] = str(exe)

    ENGINE_STATE.update(status="probing", message="Checking your graphics card")
    push_engine()
    models = discover_models(exe)
    ENGINE_STATE["models"] = models
    if not models:
        ENGINE_STATE.update(status="error", message="No complete model weights found")
        log("Engine found, but its models folder has no matching .param and .bin files.",
            "error", "engine")
        push_engine()
        return
    log(f"{len(models)} model{'s' if len(models) != 1 else ''} available: "
        + ", ".join(m["id"] for m in models), "ok", "engine")

    log("Running a self-test: upscaling a 64 pixel image end to end", "info", "engine")
    gpus, probe, selftest = probe_hardware(exe)
    ENGINE_STATE["gpus"] = gpus
    ENGINE_STATE["probe"] = probe
    ENGINE_STATE["selftest"] = selftest
    if gpus:
        for g in gpus:
            log(f"Graphics device {g['index']}: {g['name']}", "ok", "vulkan")
    else:
        log("No Vulkan device was named in the engine output. If upscaling is very "
            "slow or fails, that is the reason: update your graphics driver.",
            "warn", "vulkan")

    if selftest["ok"]:
        log(f"Self-test passed in {selftest['seconds']}s. {selftest['message']}", "ok", "engine")
        ENGINE_STATE.update(status="ready", message="Ready", progress=100)
    else:
        log(f"Self-test failed. {selftest['message']}", "error", "engine")
        log("Safelight will still let you try, but expect the same failure on real "
            "images. Check the Machine page for what the engine printed.", "warn", "engine")
        ENGINE_STATE.update(status="error", message="Engine self-test failed", progress=100)
    push_engine()
    log("Drop an image in to begin.", "ok", "engine")


# ===========================================================================
#  PIPELINE: plan passes, run the engine, post-process
# ===========================================================================
def plan_passes(model, target_scale):
    """Find the fewest native AI passes that meet the requested enlargement."""
    native = sorted(set(int(x) for x in model.get("scales", []) if int(x) >= 2))
    if not native:
        raise ValueError("Selected model has no supported scaling factors")
    target = max(2, int(math.ceil(float(target_scale))))
    frontier = {1: []}
    # Deduplicate equal products to avoid exponential permutation growth.
    for _ in range(16):
        next_frontier = {}
        suitable = []
        for reached_so_far, path in frontier.items():
            for factor in native:
                reached = reached_so_far * factor
                candidate = path + [factor]
                if reached >= target:
                    suitable.append((reached, tuple(candidate)))
                elif reached not in next_frontier or tuple(candidate) < tuple(next_frontier[reached]):
                    next_frontier[reached] = candidate
        if suitable:
            reached, passes = min(suitable, key=lambda item: (len(item[1]), item[0], item[1]))
            return list(passes), target / reached
        frontier = next_frontier
        if not frontier:
            break
    raise ValueError("Requested enlargement needs too many AI passes; choose a smaller target.")


def required_scale(source_dims, mode, value, scale):
    """Choose how much AI enlargement is required for an exact-size target."""
    if mode == "scale":
        return scale
    w, h = source_dims
    desired = (value / w if mode == "width" else value / h if mode == "height"
               else value / max(w, h))
    return max(2, math.ceil(desired))


def validate_options(opts, model, src_dims):
    """Validate a still-image request before placing it on the queue."""
    if not isinstance(opts, dict):
        raise ValueError("Options must be an object")
    scale = int(opts.get("scale") or 4)
    if scale not in (2, 3, 4, 6, 8, 12, 16):
        raise ValueError("Unsupported scale")
    _, scale_ratio = plan_passes(model, scale)
    if abs(scale_ratio - 1.0) > 0.00001 and not PIL_OK:
        raise ValueError("This scale needs Pillow for its final exact-size resample")
    fmt = opts.get("format", "png")
    if fmt not in ("png", "jpg", "webp"):
        raise ValueError("Unsupported output format")
    tile = int(opts.get("tile") or 0)
    if tile not in (0, 64, 128, 256, 512):
        raise ValueError("Invalid tile size")
    gpu = str(opts.get("gpu", "auto"))
    if gpu != "auto" and not re.fullmatch(r"(?:[0-9]|1[0-5])", gpu):
        raise ValueError("Invalid GPU index")
    threads = str(opts.get("threads") or SETTINGS.get("threads", "1:2:2"))
    if not re.fullmatch(r"[1-9][0-9]?(?::[1-9][0-9]?){0,2}", threads):
        raise ValueError("Invalid thread settings")
    sharpen = int(opts.get("sharpen") or 0)
    if not 0 <= sharpen <= 100:
        raise ValueError("Sharpen must be between 0 and 100")
    quality = int(opts.get("jpeg_quality") or 92)
    if not 60 <= quality <= 100:
        raise ValueError("Quality must be between 60 and 100")
    if not PIL_OK and (sharpen or (fmt in ("jpg", "webp") and quality != 92)):
        raise ValueError("Pillow is required for sharpening and output quality control")
    target_mode = opts.get("target_mode", "scale")
    if target_mode not in ("scale", "width", "height", "longest"):
        raise ValueError("Unknown target mode")
    target_value = int(opts.get("target_value") or 2048)
    if not 64 <= target_value <= 30000:
        raise ValueError("Target dimension must be 64 to 30000 pixels")
    if target_mode != "scale" and not PIL_OK:
        raise ValueError("Install Pillow to use exact-size targets")

    w, h = src_dims
    if not w or not h:
        raise ValueError("Source dimensions are not available")
    if target_mode == "scale":
        target_w, target_h = w * scale, h * scale
    elif target_mode == "width":
        target_w, target_h = target_value, max(1, round(h * target_value / w))
    elif target_mode == "height":
        target_w, target_h = max(1, round(w * target_value / h)), target_value
    elif w >= h:
        target_w, target_h = target_value, max(1, round(h * target_value / w))
    else:
        target_w, target_h = max(1, round(w * target_value / h)), target_value
    if target_w * target_h > MAX_TARGET_PIXELS:
        raise ValueError("Output would exceed 250 megapixels. Choose a smaller scale/target.")
    factor = 1
    needed = required_scale(src_dims, target_mode, target_value, scale)
    passes, _ = plan_passes(model, needed)
    for native_scale in passes:
        factor *= native_scale
        if w * h * factor * factor > MAX_WORK_PIXELS:
            raise ValueError("Intermediate image would exceed 300 megapixels. "
                             "Choose a smaller scale or source image.")
    return {"scale": scale, "format": fmt, "tile": tile, "gpu": gpu,
            "tta": bool(opts.get("tta")), "threads": threads, "sharpen": sharpen,
            "jpeg_quality": quality, "target_mode": target_mode,
            "target_value": target_value}


def build_command(exe, src, dst, model_id, scale, opts):
    cmd = [str(exe), "-i", str(src), "-o", str(dst), "-n", model_id, "-s", str(scale),
           "-f", dst.suffix.lstrip(".")]
    directory = models_dir(exe)
    if directory:
        cmd += ["-m", str(directory)]
    tile = int(opts.get("tile") or 0)
    if tile:
        cmd += ["-t", str(tile)]
    gpu = opts.get("gpu", "auto")
    if gpu not in ("auto", None, ""):
        cmd += ["-g", str(gpu)]
    if opts.get("tta"):
        cmd += ["-x"]
    threads = str(opts.get("threads") or "1:2:2")
    if re.fullmatch(r"\d+(?::\d+){0,2}", threads):
        cmd += ["-j", threads]
    cmd += ["-v"]
    return cmd


def run_engine(job, exe, src, dst, scale, pass_index, pass_total):
    """One engine invocation. Streams its output into the live console."""
    cmd = build_command(exe, src, dst, job["model"], scale, job)
    job["command"] = " ".join(f'"{c}"' if " " in c else c for c in cmd)
    log(job["command"], "cmd", "engine", job["id"])

    creation = 0x08000000 if platform.system() == "Windows" else 0
    proc = subprocess.Popen(cmd, cwd=str(exe.parent), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1,
                            creationflags=creation)
    job["_proc"] = proc
    tail = []
    base = (pass_index / pass_total) * 100
    span = 100 / pass_total

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        if job["id"] in CANCEL_FLAGS:
            proc.kill()
            break
        pct = None
        if line.endswith("%"):
            try:
                pct = float(line.rstrip("%"))
            except ValueError:
                pct = None
        if pct is not None:
            value = int(min(99, base + span * pct / 100))
            if value != job.get("progress"):
                job["progress"] = value
                job["stage"] = f"Pass {pass_index + 1} of {pass_total} at {int(pct)}%" \
                    if pass_total > 1 else f"Upscaling, {int(pct)}%"
                push_job(job)
        else:
            tail.append(line)
            level = "error" if re.search(r"fail|error|cannot|invalid", line, re.I) else "engine"
            log(line, level, "engine", job["id"])
    proc.wait()
    job.pop("_proc", None)
    return proc.returncode, tail


def post_process(job, path, ratio, destination=None):
    """Apply requested still-image changes, writing a complete file atomically.

    Failure is fatal to this job. It must never be reported as a successful
    upscale when requested sharpening, size, or output quality did not apply.
    """
    destination = Path(destination or path)
    path = Path(path)
    if not PIL_OK:
        if path != destination:
            raise RuntimeError("Pillow is required to convert the output format")
        return path
    sharpen = int(job.get("sharpen") or 0)
    need_resize = abs(ratio - 1.0) > 0.00001
    target_mode = job.get("target_mode", "scale")
    explicit = target_mode != "scale"
    if not (path != destination or need_resize or sharpen or explicit or
            job["format"] in ("jpg", "webp")):
        return path
    temp = destination.with_name(".post_" + uuid.uuid4().hex + destination.suffix)
    try:
        with Image.open(path) as original:
            original.load()
            im = original.copy()
        w, h = im.size
        if explicit:
            value = int(job.get("target_value") or 2048)
            if target_mode == "width":
                nw, nh = value, max(1, round(h * value / w))
            elif target_mode == "height":
                nw, nh = max(1, round(w * value / h)), value
            elif target_mode == "longest":
                if w >= h:
                    nw, nh = value, max(1, round(h * value / w))
                else:
                    nw, nh = max(1, round(w * value / h)), value
            else:
                raise ValueError("Invalid target mode")
        elif need_resize:
            nw, nh = max(1, round(w * ratio)), max(1, round(h * ratio))
        else:
            nw, nh = w, h
        if nw * nh > MAX_TARGET_PIXELS:
            raise ValueError("The requested output would exceed the 250 MP limit")
        if (nw, nh) != (w, h):
            log(f"Resizing {w}x{h} to {nw}x{nh}", "info", "pillow", job["id"])
            resampling = getattr(Image, "Resampling", Image)
            im = im.resize((nw, nh), resampling.LANCZOS)
        if sharpen:
            log(f"Applying {sharpen}% sharpening", "info", "pillow", job["id"])
            im = im.filter(ImageFilter.UnsharpMask(radius=1.3,
                           percent=min(200, int(sharpen * 1.5)), threshold=3))
        quality = max(60, min(100, int(job.get("jpeg_quality") or 92)))
        if job["format"] == "jpg":
            # White background instead of turning transparent pixels black.
            rgba = im.convert("RGBA")
            flattened = Image.new("RGB", rgba.size, "white")
            flattened.paste(rgba, mask=rgba.getchannel("A"))
            flattened.save(temp, "JPEG", quality=quality, subsampling=0, optimize=True)
        elif job["format"] == "webp":
            im.save(temp, "WEBP", quality=quality, method=5)
        else:
            im.save(temp, "PNG", optimize=True)
        if not temp.is_file() or temp.stat().st_size == 0:
            raise RuntimeError("Post-processing created an empty file")
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
    return destination


def run_job(job):
    if job["id"] in CANCEL_FLAGS:
        job.update(status="cancelled", stage=None, error="Stopped by you")
        push_job(job)
        return
    exe = find_engine()
    if not exe or ENGINE_STATE["status"] != "ready":
        job.update(status="error", error="The engine is not ready yet.")
        push_job(job)
        return

    model = next((m for m in ENGINE_STATE["models"] if m["id"] == job["model"]), None)
    if model is None:
        job.update(status="error", error=f"Model {job['model']} is not installed.")
        push_job(job)
        return

    job.update(status="processing", progress=0, started=time.time(),
               stage="Preparing", error=None)
    push_job(job)
    log(f"Starting {job['name']} with {model['name']} at {job['scale']}x",
        "ok", "job", job["id"])

    needed = required_scale(job["src_dims"], job.get("target_mode", "scale"),
                            int(job.get("target_value") or 2048), int(job["scale"]))
    passes, ratio = plan_passes(model, needed)
    if len(passes) > 1:
        log(f"{model['name']} tops out at {max(model['scales'])}x, so this runs "
            f"{len(passes)} passes, then resizes to the requested output dimensions.",
            "info", "job", job["id"])
    if abs(ratio - 1.0) > 0.001 and not PIL_OK:
        job.update(status="error", stage=None,
                   error="This scale requires Pillow for exact output dimensions")
        push_job(job)
        return

    ext = "jpg" if job["format"] == "jpg" else job["format"]
    stem = Path(job["name"]).stem
    mode = job.get("target_mode", "scale")
    size_tag = f"{job['scale']}x" if mode == "scale" else f"{job['target_value']}{mode[0]}"
    out_name = f"{stem}_{size_tag}_{job['id'][:6]}_{uuid.uuid4().hex[:6]}.{ext}"
    out_path = OUTPUT_DIR / out_name
    # Encode from lossless engine PNG when Pillow controls JPEG/WEBP quality.
    render_path = (OUTPUT_DIR / f".tmp_{job['id']}_render.png") \
        if PIL_OK and ext != "png" else out_path
    current = Path(job["src_path"])
    temps = []
    normalized_input = None
    if render_path != out_path:
        temps.append(render_path)

    try:
        current, normalized_input = normalize_for_engine(current)
        if normalized_input:
            temps.append(normalized_input)
            log(f"Normalized {job['name']} to PNG for engine compatibility", "info", "decode", job["id"])
        for i, s in enumerate(passes):
            if job["id"] in CANCEL_FLAGS:
                job.update(status="cancelled", error="Stopped by you", stage=None)
                push_job(job)
                return
            last = (i == len(passes) - 1)
            dst = render_path if last else (OUTPUT_DIR / f".tmp_{job['id']}_{i}.png")
            if not last:
                temps.append(dst)
            job["stage"] = f"Pass {i + 1} of {len(passes)}" if len(passes) > 1 else "Upscaling"
            push_job(job)
            code, tail = run_engine(job, exe, current, dst, s, i, len(passes))

            if job["id"] in CANCEL_FLAGS:
                job.update(status="cancelled", error="Stopped by you", stage=None)
                log(f"{job['name']} stopped", "warn", "job", job["id"])
                out_path.unlink(missing_ok=True)
                push_job(job)
                return
            if code != 0 or not dst.is_file() or dst.stat().st_size == 0:
                hint = " | ".join(dict.fromkeys(tail[-4:])) if tail else "no detail returned"
                if re.search(r"vkAllocateMemory|out of memory|failed to allocate", hint, re.I):
                    advice = ("Your graphics card ran out of memory. Open Advanced and set a "
                              "tile size of 256, or 128 if it happens again.")
                elif re.search(r"vkCreateInstance|invalid gpu device|no vulkan|vkEnumerate",
                               hint, re.I):
                    advice = ("No usable Vulkan device was found. Update your graphics driver, "
                              "or check the Machine page to see what the engine detected.")
                elif re.search(r"decode image failed|unsupported|cannot open", hint, re.I):
                    advice = ("The engine could not read this file. Re-save it as a PNG and "
                              "try again.")
                else:
                    advice = "Try a smaller tile size in Advanced, or a different model."
                job.update(status="error", error=f"{hint}. {advice}", stage=None)
                log(f"{job['name']} failed: {hint}", "error", "job", job["id"])
                push_job(job)
                return
            current = dst

        job["stage"] = "Finishing"
        push_job(job)
        if job["id"] in CANCEL_FLAGS or job.get("_removed"):
            job.update(status="cancelled", error="Stopped by you", stage=None)
            push_job(job)
            return
        post_process(job, render_path, ratio, out_path)
        if job["id"] in CANCEL_FLAGS or job.get("_removed"):
            job.update(status="cancelled", error="Stopped by you", stage=None)
            push_job(job)
            return

        dims = image_size(out_path)
        if not dims or not all(d > 0 for d in dims):
            raise RuntimeError("The output image is not readable")
        thumb = THUMB_DIR / f"{job['id']}_out.jpg"
        make_thumb(out_path, thumb)
        job.update(
            status="done", progress=100, stage=None, out_name=out_name,
            out_size=out_path.stat().st_size,
            out_dims=list(dims) if dims else None,
            out_thumb=thumb.name if thumb.is_file() else None,
            seconds=round(time.time() - job["started"], 1),
            finished=time.time(),
        )
        mp = (dims[0] * dims[1] / 1_000_000) if dims else 0
        log(f"{job['name']} finished in {job['seconds']}s at "
            f"{dims[0]}x{dims[1]} ({mp:.1f} MP, {human_bytes(job['out_size'])})"
            if dims else f"{job['name']} finished in {job['seconds']}s",
            "ok", "job", job["id"])
        record_history(job)
        push_job(job)
    except Exception as e:  # noqa: BLE001
        job.update(status="cancelled" if job["id"] in CANCEL_FLAGS else "error",
                   error="Stopped by you" if job["id"] in CANCEL_FLAGS else str(e),
                   stage=None)
        if job["status"] == "error":
            STATS["failures"] += 1
            push_stats()
        log(f"Unexpected problem on {job['name']}: {e}", "error", "job", job["id"])
        log(traceback.format_exc().strip().splitlines()[-1], "error", "job", job["id"])
        push_job(job)
    finally:
        job.pop("_proc", None)
        for t in temps:
            t.unlink(missing_ok=True)
        if job.get("status") != "done":
            out_path.unlink(missing_ok=True)
        if job.get("_removed"):
            Path(job["src_path"]).unlink(missing_ok=True)


def worker_loop():
    while True:
        with QUEUE_CV:
            while not QUEUE:
                QUEUE_CV.wait()
            job_id = QUEUE.popleft()
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job or job["status"] == "cancelled" or job_id in CANCEL_FLAGS:
            CANCEL_FLAGS.discard(job_id)
            continue
        broadcast("queue", {"remaining": len(QUEUE)})
        try:
            run_job(job)
        except Exception as exc:
            job.update(status="error", error=str(exc), stage=None)
            STATS["failures"] += 1
            push_stats()
            log(f"Worker recovered from a job error: {exc}", "error", "queue", job_id)
            push_job(job)
        finally:
            CANCEL_FLAGS.discard(job_id)
            broadcast("queue", {"remaining": len(QUEUE)})


def enqueue(ids):
    with QUEUE_CV:
        QUEUE.extend(ids)
        QUEUE_CV.notify_all()


def public_job(job):
    hidden = {"_proc", "_removed", "src_path"}
    return {k: v for k, v in job.items() if k not in hidden}


# ===========================================================================
#  HTTP LAYER
# ===========================================================================
MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".zip": "application/zip",
    ".log": "text/plain; charset=utf-8", ".json": "application/json",
}


def parse_multipart(raw, boundary):
    """Minimal multipart/form-data reader. Yields (filename, bytes) per file part."""
    out = []
    delimiter = b"--" + boundary
    if not raw.startswith(delimiter):
        return []
    for part in raw.split(b"\r\n" + delimiter) if b"\r\n" + delimiter in raw else [raw]:
        if part.startswith(delimiter):
            part = part[len(delimiter):]
        if b"\r\n\r\n" not in part:
            continue
        head, body = part.split(b"\r\n\r\n", 1)
        head_txt = head.decode("utf-8", "replace")
        m = re.search(r'filename="([^"]*)"', head_txt)
        if not m or not m.group(1):
            continue
        out.append((m.group(1), body))
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def local_request(self):
        """Deny DNS-rebinding and cross-origin browser writes to localhost."""
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "").lower() not in allowed:
            self.send_json({"error": "Only the local Safelight address is allowed"}, 403)
            return False
        origin = self.headers.get("Origin")
        if origin and origin.lower() not in {f"http://{host}" for host in allowed}:
            self.send_json({"error": "Cross-origin access is disabled"}, 403)
            return False
        return True

    # ---------------------------------------------------------------- output
    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data, ctype, download_name=None, cache=False):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path, download_name=None):
        if not path.is_file():
            self.send_error(404, "Not found")
            return
        ctype = MIME.get(path.suffix.lower(), "application/octet-stream")
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile)

    # ------------------------------------------------------------------- GET
    def do_GET(self):
        if not self.local_request():
            return
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if p in ("/", "/index.html"):
                self.send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif p == "/api/events":
                self.stream_events()
            elif p == "/api/state":
                self.send_json(full_state())
            elif p == "/api/system":
                self.send_json(system_info())
            elif p == "/api/log":
                with LOG_LOCK:
                    self.send_json({"lines": list(LOG_BUFFER)})
            elif p == "/api/log/download":
                text = LOG_PATH.read_text(encoding="utf-8") if LOG_PATH.is_file() else ""
                self.send_bytes(text.encode("utf-8"), "text/plain; charset=utf-8",
                                f"safelight-{time.strftime('%Y%m%d-%H%M')}.log")
            elif p.startswith("/files/source/"):
                self.send_file(UPLOAD_DIR / Path(unquote(p.split("/")[-1])).name)
            elif p.startswith("/files/thumb/"):
                self.send_file(THUMB_DIR / Path(unquote(p.split("/")[-1])).name)
            elif p.startswith("/files/output/"):
                name = Path(unquote(p.split("/")[-1])).name
                self.send_file(OUTPUT_DIR / name, name if q.get("download") else None)
            elif p == "/api/zip":
                self.send_zip(q.get("ids", [""])[0].split(","))
            else:
                self.send_error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            log(f"Request {p} failed: {e}", "error", "http")
            try:
                self.send_json({"error": str(e)}, 500)
            except Exception:  # noqa: BLE001
                pass

    def send_zip(self, ids):
        # ZIPs can be gigabytes; do not hold the whole archive in RAM.
        ids = list(dict.fromkeys(ids))[:500]
        count = 0
        with tempfile.NamedTemporaryFile(suffix=".zip", dir=DATA_DIR, delete=False) as temp:
            temporary = Path(temp.name)
        try:
            with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                with JOBS_LOCK:
                    snapshots = [JOBS.get(i) for i in ids]
                for j in snapshots:
                    if j and j["status"] == "done" and j.get("out_name"):
                        fp = OUTPUT_DIR / j["out_name"]
                        if fp.is_file():
                            zf.write(fp, j["out_name"])
                            count += 1
            if not count:
                self.send_json({"error": "No completed image results were found"}, 404)
                return
            log(f"Packed {count} image{'s' if count != 1 else ''} into a zip", "ok", "http")
            self.send_file(temporary, f"safelight-{time.strftime('%Y%m%d-%H%M')}.zip")
        finally:
            temporary.unlink(missing_ok=True)

    def stream_events(self):
        """Server-sent events: the console and every status change arrive here."""
        q = queue.Queue(maxsize=500)
        with SUB_LOCK:
            SUBSCRIBERS.append(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            hello = json.dumps({"kind": "hello", "data": full_state()})
            self.wfile.write(f"data: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:  # noqa: BLE001
            pass
        finally:
            with SUB_LOCK:
                if q in SUBSCRIBERS:
                    SUBSCRIBERS.remove(q)

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        if not self.local_request():
            return
        u = urlparse(self.path)
        p = u.path
        try:
            if p == "/api/upload":
                self.handle_upload()
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_JSON_BYTES:
                self.send_json({"error": "Invalid JSON request size"}, 413)
                self.close_connection = True
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                self.send_json({"error": "Expected JSON data"}, 415)
                self.close_connection = True
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.send_json({"error": "Invalid JSON"}, 400)
                return
            if not isinstance(body, dict):
                self.send_json({"error": "Expected a JSON object"}, 400)
                return
            route = {
                "/api/start": self.api_start,
                "/api/cancel": self.api_cancel,
                "/api/cancel-all": self.api_cancel_all,
                "/api/remove": self.api_remove,
                "/api/clear": self.api_clear,
                "/api/settings": self.api_settings,
                "/api/presets": self.api_presets,
                "/api/open-folder": self.api_open_folder,
                "/api/reveal": self.api_reveal,
                "/api/clear-log": self.api_clear_log,
                "/api/reset-history": self.api_reset_history,
                "/api/shutdown": self.api_shutdown,
            }.get(p)
            if route is None:
                self.send_error(404, "Not found")
                return
            route(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            log(f"Request {p} failed: {e}", "error", "http")
            try:
                self.send_json({"error": str(e)}, 500)
            except Exception:  # noqa: BLE001
                pass

    # --------------------------------------------------------------- actions

    def api_start(self, body):
        if ENGINE_STATE["status"] != "ready":
            self.send_json({"error": "The engine is not ready"}, 409)
            return
        ids = body.get("ids") or []
        opts = body.get("options") or {}
        if not isinstance(ids, list) or len(ids) > 500 or not isinstance(opts, dict):
            self.send_json({"error": "Invalid job selection or options"}, 400)
            return
        models = ENGINE_STATE["models"]
        model_id = opts.get("model") or SETTINGS["model"]
        model = next((m for m in models if m["id"] == model_id), None)
        if model is None:
            if opts.get("model"):
                self.send_json({"error": "Selected model is not installed"}, 400)
                return
            model = models[0] if models else None
        if model is None:
            self.send_json({"error": "No models are installed."}, 400)
            return
        started = []
        try:
            for i in dict.fromkeys(ids):
                if not isinstance(i, str):
                    raise ValueError("Job IDs must be strings")
                with JOBS_LOCK:
                    j = JOBS.get(i)
                if j is not None and j["status"] not in ("queued", "processing"):
                    validate_options(opts, model, j.get("src_dims") or (0, 0))
        except (ValueError, TypeError, OverflowError) as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        with JOBS_LOCK:
            for i in dict.fromkeys(ids):
                j = JOBS.get(i)
                if not j or j["status"] in ("queued", "processing"):
                    continue
                parameters = validate_options(opts, model, j["src_dims"])
                CANCEL_FLAGS.discard(i)
                j.update(
                    status="queued", progress=0, stage="Waiting in line", error=None,
                    model=model["id"], model_name=model["name"], **parameters,
                    out_name=None, out_size=None, out_dims=None, out_thumb=None,
                    seconds=None, command=None,
                )
                started.append(i)
                push_job(j)
        if started:
            enqueue(started)
            log(f"Queued {len(started)} image{'s' if len(started) != 1 else ''} "
                f"on {model['name']} at {opts.get('scale', 4)}x", "ok", "queue")
        self.send_json({"started": started})

    def api_cancel(self, body):
        i = body.get("id")
        self._cancel_one(i)
        self.send_json({"ok": True})

    def api_cancel_all(self, body):
        with JOBS_LOCK:
            targets = [j["id"] for j in JOBS.values() if j["status"] in ("queued", "processing")]
        with QUEUE_CV:
            QUEUE.clear()
        for i in targets:
            self._cancel_one(i)
        log(f"Stopped {len(targets)} job{'s' if len(targets) != 1 else ''}", "warn", "queue")
        self.send_json({"ok": True, "stopped": len(targets)})

    def _cancel_one(self, i):
        with JOBS_LOCK:
            j = JOBS.get(i)
        if not j:
            return
        CANCEL_FLAGS.add(i)
        if j["status"] == "queued":
            j.update(status="cancelled", error="Stopped before it started", stage=None)
            push_job(j)
        proc = j.get("_proc")
        if proc:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    def api_remove(self, body):
        i = body.get("id")
        with JOBS_LOCK:
            j = JOBS.pop(i, None)
        if j:
            if j["status"] in ("queued", "processing"):
                CANCEL_FLAGS.add(i)
            j["_removed"] = True
            proc = j.get("_proc")
            if proc:
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._purge_files(j)
            log(f"Removed {j['name']}", "info", "app")
        broadcast("removed", {"id": i})
        self.send_json({"ok": True})

    def api_clear(self, body):
        keep_running = body.get("keep_running", True)
        removed = 0
        with JOBS_LOCK:
            for j in list(JOBS.values()):
                if keep_running and j["status"] in ("queued", "processing"):
                    continue
                JOBS.pop(j["id"], None)
                if j["status"] in ("queued", "processing"):
                    CANCEL_FLAGS.add(j["id"])
                    j["_removed"] = True
                    if j.get("_proc"):
                        try:
                            j["_proc"].kill()
                        except OSError:
                            pass
                self._purge_files(j)
                removed += 1
        log(f"Cleared {removed} image{'s' if removed != 1 else ''} from the strip", "info", "app")
        broadcast("cleared", {"count": removed})
        self.send_json({"ok": True, "removed": removed})

    def _purge_files(self, j):
        try:
            Path(j["src_path"]).unlink(missing_ok=True)
            if j.get("thumb"):
                (THUMB_DIR / j["thumb"]).unlink(missing_ok=True)
            if j.get("out_thumb"):
                (THUMB_DIR / j["out_thumb"]).unlink(missing_ok=True)
            if j.get("out_name") and not SETTINGS.get("keep_source", True):
                (OUTPUT_DIR / j["out_name"]).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def api_settings(self, body):
        try:
            patch = validate_setting_patch(body.get("settings", {}))
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return
        changed = []
        for k, v in patch.items():
            if SETTINGS.get(k) != v:
                SETTINGS[k] = v
                changed.append(k)
        if changed:
            write_json(CONFIG_PATH, SETTINGS)
        self.send_json({"ok": True, "settings": SETTINGS})

    def api_presets(self, body):
        global PRESETS
        action = body.get("action")
        if action == "save":
            name = str(body.get("name") or "Preset").strip()[:40]
            if not isinstance(body.get("options", {}), dict):
                self.send_json({"error": "Preset options must be an object"}, 400)
                return
            PRESETS = [p for p in PRESETS if p["name"] != name]
            PRESETS.append({"name": name, "options": body.get("options") or {},
                            "at": time.time()})
            PRESETS = PRESETS[-24:]
            write_json(PRESET_PATH, PRESETS)
            log(f"Saved the preset '{name}'", "ok", "app")
        elif action == "delete":
            PRESETS = [p for p in PRESETS if p["name"] != body.get("name")]
            write_json(PRESET_PATH, PRESETS)
        self.send_json({"presets": PRESETS})

    def api_open_folder(self, body):
        which = body.get("which", "output")
        target = {"output": OUTPUT_DIR, "source": UPLOAD_DIR,
                  "data": DATA_DIR, "engine": ENGINE_DIR}.get(which, OUTPUT_DIR)
        open_folder(target)
        log(f"Opened {target}", "info", "app")
        self.send_json({"ok": True})

    def api_reveal(self, body):
        with JOBS_LOCK:
            j = JOBS.get(body.get("id"))
        if j and j.get("out_name"):
            open_folder(OUTPUT_DIR)
        self.send_json({"ok": True})

    def api_clear_log(self, body):
        with LOG_LOCK:
            LOG_BUFFER.clear()
        broadcast("log-cleared", {})
        log("Console cleared", "info", "app")
        self.send_json({"ok": True})

    def api_reset_history(self, body):
        global HISTORY
        HISTORY = []
        write_json(HISTORY_PATH, HISTORY)
        for k in STATS:
            STATS[k] = 0 if k != "seconds" else 0.0
        push_stats()
        log("Lifetime totals reset", "info", "app")
        self.send_json({"ok": True})

    def api_shutdown(self, body):
        self.send_json({"ok": True})
        log("Shutting down. You can close the tab.", "warn", "app")
        threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)), daemon=True).start()

    # ---------------------------------------------------------------- upload
    def handle_upload(self):
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype or "boundary=" not in ctype:
            self.send_json({"error": "That was not a file upload."}, 400)
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_UPLOAD_MB * 1024 * 1024 + 8192:
            self.send_json({"error": f"That file is over the {MAX_UPLOAD_MB} MB limit."}, 413)
            self.close_connection = True
            return
        boundary = ctype.split("boundary=", 1)[1].split(";")[0].strip().strip('"').encode()
        if not 1 <= len(boundary) <= 70 or not re.fullmatch(rb"[A-Za-z0-9'()+_,./:=?-]+", boundary):
            self.send_json({"error": "Invalid upload boundary"}, 400)
            self.close_connection = True
            return
        raw = self.rfile.read(length)
        parts = parse_multipart(raw, boundary)
        if not parts:
            self.send_json({"error": "No file arrived. Try dropping it again."}, 400)
            return

        created = []
        for filename, payload in parts:
            orig = safe_name(os.path.basename(filename))
            ext = Path(orig).suffix.lower()
            if ext not in ALLOWED_EXT:
                log(f"Rejected {orig}: {ext or 'no extension'} is not a supported image",
                    "warn", "upload")
                continue
            if not PIL_OK and ext not in ENGINE_NATIVE_EXT:
                log(f"Rejected {orig}: {ext.upper()} needs Pillow. Install it with 'pip install pillow'.",
                    "warn", "upload")
                continue
            job_id = uuid.uuid4().hex
            stored = f"{job_id}{ext}"
            dest = UPLOAD_DIR / stored
            if len(payload) > MAX_UPLOAD_MB * 1024 * 1024:
                log(f"Rejected {orig}: file exceeds {MAX_UPLOAD_MB} MB", "warn", "upload")
                continue
            dest.write_bytes(payload)
            animated = False
            if PIL_OK:
                try:
                    with Image.open(dest) as check:
                        animated = bool(getattr(check, "is_animated", False))
                        check.verify()
                except Exception as exc:
                    dest.unlink(missing_ok=True)
                    log(f"Rejected {orig}: Pillow could not decode this image ({exc})", "warn", "upload")
                    continue
            dims = image_size(dest)
            if not dims or dims[0] <= 0 or dims[1] <= 0:
                dest.unlink(missing_ok=True)
                log(f"Rejected {orig}: could not determine image dimensions", "warn", "upload")
                continue
            if dims[0] * dims[1] > 250_000_000:
                dest.unlink(missing_ok=True)
                log(f"Rejected {orig}: image is over the 250 MP safety limit", "warn", "upload")
                continue
            thumb = THUMB_DIR / f"{job_id}_src.jpg"
            made = make_thumb(dest, thumb)
            job = {
                "id": job_id, "name": orig, "stored": stored, "src_path": str(dest),
                "src_size": dest.stat().st_size,
                "src_dims": list(dims) if dims else None,
                "thumb": thumb.name if made else None,
                "status": "ready", "progress": 0, "stage": None, "error": None,
                "created": time.time(), "model": None, "model_name": None,
                "animated": animated,
                "scale": None, "format": None, "out_name": None, "out_dims": None,
                "out_size": None, "out_thumb": None, "seconds": None, "command": None,
            }
            with JOBS_LOCK:
                JOBS[job_id] = job
            size_txt = f"{dims[0]}x{dims[1]}" if dims else "unknown size"
            log(f"Received {orig} ({size_txt}, {human_bytes(job['src_size'])})", "ok", "upload")
            if animated:
                log(f"{orig} is animated. Only its first frame will be processed; animation is not preserved.",
                    "warn", "upload", job_id)
            push_job(job)
            created.append(public_job(job))

        if not created:
            self.send_json({"error": "None of those were images Safelight can read. "
                                     "Use PNG, JPG, WEBP, BMP or TIFF."}, 415)
            return
        self.send_json({"jobs": created})


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ===========================================================================
#  STATE SNAPSHOTS
# ===========================================================================
def full_state():
    with JOBS_LOCK:
        jobs = [public_job(j) for j in JOBS.values()]
    jobs.sort(key=lambda j: j["created"])
    return {
        "engine": ENGINE_STATE,
        "jobs": jobs,
        "settings": SETTINGS,
        "presets": PRESETS,
        "stats": stats_payload(),
        "history": HISTORY[-60:],
        "capabilities": {
            "pillow": PIL_OK, "pillow_version": PIL_VERSION,
            "max_upload_mb": MAX_UPLOAD_MB,
            "scales": [2, 3, 4, 6, 8, 12, 16] if PIL_OK else [2, 3, 4],
        },
        "queue": len(QUEUE),
        "version": APP_VERSION,
    }


def system_info():
    total_disk = free_disk = 0
    try:
        usage = shutil.disk_usage(str(DATA_DIR))
        total_disk, free_disk = usage.total, usage.free
    except Exception:  # noqa: BLE001
        pass
    out_count = len(list(OUTPUT_DIR.glob("*"))) if OUTPUT_DIR.is_dir() else 0
    out_bytes = sum(p.stat().st_size for p in OUTPUT_DIR.glob("*") if p.is_file()) \
        if OUTPUT_DIR.is_dir() else 0
    return {
        "app": {"name": APP_NAME, "version": APP_VERSION,
                "uptime": round(time.time() - START_TIME)},
        "python": {"version": platform.python_version(), "executable": sys.executable,
                   "implementation": platform.python_implementation()},
        "os": {"system": platform.system(), "release": platform.release(),
               "machine": platform.machine(),
               "processor": platform.processor() or "unknown",
               "cores": os.cpu_count() or 0},
        "engine": {"path": ENGINE_STATE.get("path"), "status": ENGINE_STATE.get("status"),
                   "models": len(ENGINE_STATE.get("models") or []),
                   "gpus": ENGINE_STATE.get("gpus") or [],
                   "probe": ENGINE_STATE.get("probe") or [],
                   "selftest": ENGINE_STATE.get("selftest")},
        "pillow": {"available": PIL_OK, "version": PIL_VERSION},
        "disk": {"total": total_disk, "free": free_disk,
                 "output_files": out_count, "output_bytes": out_bytes},
        "paths": {"data": str(DATA_DIR), "source": str(UPLOAD_DIR),
                  "output": str(OUTPUT_DIR), "engine": str(ENGINE_DIR),
                  "log": str(LOG_PATH)},
    }


# ===========================================================================
#  LAUNCH
# ===========================================================================
def open_folder(path):
    try:
        if platform.system() == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:  # noqa: BLE001
        pass


def pick_port():
    for port in [PREFERRED_PORT] + list(range(PREFERRED_PORT + 1, PREFERRED_PORT + 40)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex((HOST, port)) != 0:
                return port
    return 0


def open_in_chrome(url):
    system = platform.system()
    candidates = []
    if system == "Windows":
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome",
                                               "Application", "chrome.exe"))
                candidates.append(os.path.join(base, "Microsoft", "Edge",
                                               "Application", "msedge.exe"))
    elif system == "Darwin":
        candidates += ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                       "/Applications/Chromium.app/Contents/MacOS/Chromium",
                       "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    else:
        for n in ("google-chrome", "google-chrome-stable", "chromium",
                  "chromium-browser", "microsoft-edge"):
            w = shutil.which(n)
            if w:
                candidates.append(w)
    for c in candidates:
        if c and os.path.exists(c):
            try:
                subprocess.Popen([c, f"--app={url}", "--window-size=1500,960"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return "chrome-app"
            except Exception:  # noqa: BLE001
                try:
                    subprocess.Popen([c, url])
                    return "chrome"
                except Exception:  # noqa: BLE001
                    pass
    webbrowser.open(url)
    return "default"


BANNER = r"""
   ____         ____      _ _       _     _
  / ___|  __ _ / ___|__ _| (_) __ _| |__ | |_
  \___ \ / _` | |_  / _` | | |/ _` | '_ \| __|
   ___) | (_| |  _|| (_| | | | (_| | | | | |_
  |____/ \__,_|_|   \__, |_|_|\__, |_| |_|\__|
                    |___/     |___/
"""


def main():
    ensure_dirs()
    try:
        LOG_PATH.write_text("", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    load_state_from_disk()

    port = pick_port()
    if not port:
        print("Every port in the range is busy. Close other copies of Safelight and retry.")
        sys.exit(1)

    threading.Thread(target=setup_engine, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
    url = f"http://{HOST}:{port}/"
    print(BANNER)
    print(f"  {APP_NAME} {APP_VERSION} - a local darkroom for Real-ESRGAN")
    print(f"  Interface   {url}")
    print(f"  Files       {DATA_DIR}")
    print(f"  Pillow      {'yes, ' + str(PIL_VERSION) if PIL_OK else 'no (pip install pillow for more features)'}")
    print("  Stop        press Ctrl+C here")
    print()

    server = ThreadedServer((HOST, port), Handler)
    threading.Timer(0.9, lambda: open_in_chrome(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped. Your upscaled images are in", OUTPUT_DIR)
    finally:
        server.server_close()


# ===========================================================================
#  THE INTERFACE
#  One self-contained document: markup, styling and behaviour.
# ===========================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en" data-theme="amoled">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Safelight — AMOLED Image Studio</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><circle cx='16' cy='16' r='11' fill='%23FFB24A'/><circle cx='16' cy='16' r='5' fill='%230B1113'/></svg>">
<style>
/* =====================================================================
   1. TOKENS
   The palette is a darkroom: graphite walls, an amber safelight, and a
   cold cyan that only ever means "this pixel came out of the machine".
   ===================================================================== */
:root{
  --pitch:#0B1113; --panel:#111A1D; --raise:#17242A; --sunken:#0D1417;
  --line:#22343B; --line-soft:#1A282E;
  --text:#DCE7E9; --text-dim:#9DB2B8; --mute:#6E868D;
  --amber:#FFB24A; --amber-deep:#C9822A; --amber-glow:255,178,74;
  --cyan:#57E0D2; --cyan-deep:#2E9E94; --cyan-glow:87,224,210;
  --rose:#FF6B81; --violet:#A78BFA; --lime:#A3E635;
  --radius-s:6px; --radius-m:10px; --radius-l:18px;
  --rail:72px; --dock:348px; --strip:132px;
  --ease:cubic-bezier(.22,.61,.36,1);
  --shadow-lift:0 18px 44px -20px rgba(0,0,0,.85);
  --font-display:'Trebuchet MS','Segoe UI',system-ui,sans-serif;
  --font-body:system-ui,-apple-system,'Segoe UI',sans-serif;
  --font-mono:'SFMono-Regular',Consolas,'Liberation Mono',monospace;
}
:root[data-theme="ember"]{ --amber:#FF8A5B; --amber-deep:#C25A32; --amber-glow:255,138,91;
  --cyan:#8FD0FF; --cyan-deep:#3E86BE; --cyan-glow:143,208,255; }
:root[data-theme="ultraviolet"]{ --pitch:#0C0A14; --panel:#14101F; --raise:#1D1730;
  --sunken:#0E0B16; --line:#2C2444; --line-soft:#221B36;
  --amber:#C4A7FF; --amber-deep:#7C5BD1; --amber-glow:196,167,255;
  --cyan:#6EE7F9; --cyan-deep:#2E8FA3; --cyan-glow:110,231,249; }
:root[data-theme="graphite"]{ --amber:#E8E2D6; --amber-deep:#9B9488; --amber-glow:232,226,214;
  --cyan:#9FC3CE; --cyan-deep:#5E8894; --cyan-glow:159,195,206; }
:root[data-theme="daylight"]{
  --pitch:#EDEFEC; --panel:#F7F8F6; --raise:#FFFFFF; --sunken:#E4E8E5;
  --line:#D2D9D5; --line-soft:#E0E5E2;
  --text:#16211F; --text-dim:#43565A; --mute:#71858A;
  --amber:#B4671A; --amber-deep:#8A4E12; --amber-glow:180,103,26;
  --cyan:#0E7C74; --cyan-deep:#0A5C57; --cyan-glow:14,124,116;
  --shadow-lift:0 18px 40px -24px rgba(20,40,45,.4); }

*{box-sizing:border-box;}
html,body{height:100%;}
body{
  margin:0; background:var(--pitch); color:var(--text);
  font-family:var(--font-body); font-size:14px; line-height:1.55;
  -webkit-font-smoothing:antialiased; overflow:hidden;
  padding-top:env(safe-area-inset-top,0px);
}
button,input,select,textarea{font:inherit;color:inherit;}
button{cursor:pointer;background:none;border:none;}
a{color:var(--cyan);}
::selection{background:rgba(var(--amber-glow),.3);}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px;border-radius:4px;}
::-webkit-scrollbar{width:10px;height:10px;}
::-webkit-scrollbar-track{background:transparent;}
::-webkit-scrollbar-thumb{background:var(--line);border-radius:10px;border:3px solid var(--pitch);}
::-webkit-scrollbar-thumb:hover{background:var(--mute);}

h1,h2,h3,h4{font-family:var(--font-display);font-weight:600;margin:0;line-height:1.18;
  letter-spacing:-.018em;}
h1{font-size:26px;font-weight:800;letter-spacing:-.03em;}
h2{font-size:21px;}
h3{font-size:16px;}
p{margin:0 0 .9em;max-width:68ch;}
p:last-child{margin-bottom:0;}
small{font-size:12px;}
.dim{color:var(--text-dim);}
.mute{color:var(--mute);}
.mono{font-family:var(--font-mono);font-size:12px;letter-spacing:-.01em;}

/* =====================================================================
   2. SHELL
   ===================================================================== */
#app{display:grid;grid-template-columns:var(--rail) 1fr;height:100vh;height:100dvh;}

/* ---- the rail: an enlarger column, etched and vertical -------------- */
#rail{
  background:linear-gradient(180deg,var(--panel),var(--sunken));
  border-right:1px solid var(--line-soft);
  display:flex;flex-direction:column;align-items:center;gap:4px;padding:14px 0 10px;
  position:relative;z-index:40;
}
#rail::after{content:"";position:absolute;inset:0 0 0 auto;width:1px;
  background:linear-gradient(180deg,transparent,rgba(var(--amber-glow),.35),transparent);}
.lamp{
  width:34px;height:34px;border-radius:50%;margin-bottom:12px;flex:none;position:relative;
  background:radial-gradient(circle at 34% 30%,var(--amber),var(--amber-deep) 62%,#3A2510);
  box-shadow:0 0 0 1px rgba(var(--amber-glow),.5),0 0 26px -2px rgba(var(--amber-glow),.55);
}
.lamp::after{content:"";position:absolute;inset:11px;border-radius:50%;background:var(--pitch);
  opacity:.82;}
.lamp[data-state="busy"]{animation:breathe 1.9s var(--ease) infinite;}
.lamp[data-state="error"]{background:radial-gradient(circle at 34% 30%,var(--rose),#7A2130 70%);
  box-shadow:0 0 0 1px rgba(255,107,129,.5),0 0 24px -4px rgba(255,107,129,.6);}
@keyframes breathe{0%,100%{box-shadow:0 0 0 1px rgba(var(--amber-glow),.5),0 0 12px -2px rgba(var(--amber-glow),.35);}
  50%{box-shadow:0 0 0 1px rgba(var(--amber-glow),.7),0 0 34px 2px rgba(var(--amber-glow),.7);}}

.rail-btn{
  width:52px;height:52px;border-radius:var(--radius-m);display:grid;place-items:center;
  color:var(--mute);position:relative;transition:color .16s,background .16s;
}
.rail-btn svg{width:21px;height:21px;stroke-width:1.6;}
.rail-btn span{position:absolute;bottom:5px;font-size:9px;letter-spacing:.02em;opacity:0;
  transition:opacity .16s;}
.rail-btn:hover{color:var(--text);background:var(--raise);}
.rail-btn:hover span{opacity:.75;}
.rail-btn.on{color:var(--pitch);background:var(--amber);}
:root[data-theme="daylight"] .rail-btn.on{color:#fff;}
.rail-btn.on span{opacity:.85;}
.rail-btn .pip{position:absolute;top:8px;right:9px;width:7px;height:7px;border-radius:50%;
  background:var(--cyan);box-shadow:0 0 8px rgba(var(--cyan-glow),.9);display:none;}
.rail-btn.busy .pip{display:block;animation:breathe 1.4s infinite;}
.rail-spacer{flex:1;}

/* ---- view frame ----------------------------------------------------- */
#frame{display:flex;flex-direction:column;min-width:0;min-height:0;position:relative;}
.view{display:none;flex:1;min-height:0;}
.view.on{display:flex;flex-direction:column;}

/* ---- top bar -------------------------------------------------------- */
#topbar{
  height:58px;flex:none;display:flex;align-items:center;gap:16px;padding:0 18px;
  border-bottom:1px solid var(--line-soft);background:var(--panel);position:relative;z-index:30;
}
.wordmark{display:flex;align-items:baseline;gap:9px;font-family:var(--font-display);}
.wordmark b{font-size:19px;font-weight:800;letter-spacing:-.04em;}
.wordmark i{font-style:normal;font-size:11px;color:var(--mute);letter-spacing:.06em;
  padding:2px 6px;border:1px solid var(--line);border-radius:100px;}
.readouts{display:flex;align-items:center;gap:8px;margin-left:8px;flex-wrap:wrap;}
.readout{
  display:flex;align-items:center;gap:7px;padding:5px 11px 5px 9px;border-radius:100px;
  background:var(--sunken);border:1px solid var(--line-soft);font-size:12px;color:var(--text-dim);
  white-space:nowrap;
}
.readout b{color:var(--text);font-weight:500;}
.readout .dot{width:7px;height:7px;border-radius:50%;background:var(--mute);flex:none;}
.readout .dot.ok{background:var(--cyan);box-shadow:0 0 9px rgba(var(--cyan-glow),.8);}
.readout .dot.warn{background:var(--amber);box-shadow:0 0 9px rgba(var(--amber-glow),.8);}
.readout .dot.bad{background:var(--rose);box-shadow:0 0 9px rgba(255,107,129,.8);}
.topbar-end{margin-left:auto;display:flex;align-items:center;gap:8px;}

/* =====================================================================
   3. CONTROLS
   ===================================================================== */
.btn{
  display:inline-flex;align-items:center;justify-content:center;gap:8px;
  padding:9px 15px;border-radius:var(--radius-m);border:1px solid var(--line);
  background:var(--raise);color:var(--text);font-size:13px;font-weight:500;
  transition:border-color .15s,background .15s,transform .08s;white-space:nowrap;
}
.btn:hover:not(:disabled){border-color:var(--mute);background:var(--line-soft);}
.btn:active:not(:disabled){transform:translateY(1px);}
.btn:disabled{opacity:.36;cursor:not-allowed;}
.btn svg{width:16px;height:16px;stroke-width:1.7;flex:none;}
.btn.ghost{background:transparent;border-color:transparent;color:var(--text-dim);}
.btn.ghost:hover:not(:disabled){background:var(--raise);color:var(--text);}
.btn.quiet{background:transparent;}
.btn.small{padding:6px 11px;font-size:12px;border-radius:var(--radius-s);}
.btn.icon{padding:8px;width:34px;height:34px;}
.btn.icon.small{width:28px;height:28px;padding:5px;}
.btn.go{
  background:var(--amber);border-color:var(--amber);color:#160D02;font-weight:600;
  box-shadow:0 0 0 0 rgba(var(--amber-glow),.5);
}
.btn.go:hover:not(:disabled){background:#FFC272;border-color:#FFC272;
  box-shadow:0 0 26px -6px rgba(var(--amber-glow),.9);}
.btn.stop{border-color:rgba(255,107,129,.4);color:var(--rose);background:rgba(255,107,129,.08);}
.btn.stop:hover:not(:disabled){background:rgba(255,107,129,.16);border-color:var(--rose);}
.btn.wide{width:100%;}

.field{display:flex;flex-direction:column;gap:7px;}
.field > label{font-size:12px;color:var(--text-dim);display:flex;justify-content:space-between;
  align-items:baseline;gap:8px;}
.field > label b{color:var(--text);font-weight:500;font-variant-numeric:tabular-nums;}
select,input[type=text],input[type=number]{
  width:100%;padding:9px 11px;background:var(--sunken);border:1px solid var(--line);
  border-radius:var(--radius-s);color:var(--text);appearance:none;
}
select{background-image:linear-gradient(45deg,transparent 50%,var(--mute) 50%),
  linear-gradient(135deg,var(--mute) 50%,transparent 50%);
  background-position:calc(100% - 17px) 50%,calc(100% - 12px) 50%;
  background-size:5px 5px,5px 5px;background-repeat:no-repeat;padding-right:32px;}
select:focus,input:focus{border-color:var(--amber);outline:none;}

input[type=range]{
  -webkit-appearance:none;appearance:none;width:100%;height:22px;background:transparent;
}
input[type=range]::-webkit-slider-runnable-track{height:3px;border-radius:3px;
  background:linear-gradient(90deg,var(--amber) var(--fill,0%),var(--line) var(--fill,0%));}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:15px;height:15px;
  border-radius:50%;background:var(--text);margin-top:-6px;border:3px solid var(--panel);
  box-shadow:0 0 0 1px var(--line);transition:transform .12s;}
input[type=range]:hover::-webkit-slider-thumb{transform:scale(1.15);}
input[type=range]::-moz-range-track{height:3px;border-radius:3px;background:var(--line);}
input[type=range]::-moz-range-thumb{width:15px;height:15px;border:3px solid var(--panel);
  border-radius:50%;background:var(--text);}

.switch{display:flex;align-items:center;gap:11px;cursor:pointer;padding:3px 0;}
.switch input{position:absolute;opacity:0;pointer-events:none;}
.switch .track{width:36px;height:20px;border-radius:100px;background:var(--line);flex:none;
  position:relative;transition:background .18s var(--ease);}
.switch .track::after{content:"";position:absolute;top:3px;left:3px;width:14px;height:14px;
  border-radius:50%;background:var(--mute);transition:transform .18s var(--ease),background .18s;}
.switch input:checked + .track{background:rgba(var(--amber-glow),.28);}
.switch input:checked + .track::after{transform:translateX(16px);background:var(--amber);}
.switch input:focus-visible + .track{outline:2px solid var(--amber);outline-offset:2px;}
.switch .lbl{font-size:13px;}
.switch .lbl small{display:block;color:var(--mute);font-size:11px;line-height:1.35;}

.segmented{display:flex;gap:3px;padding:3px;background:var(--sunken);border-radius:var(--radius-m);
  border:1px solid var(--line-soft);}
.segmented button{flex:1;padding:6px 8px;border-radius:7px;font-size:12px;color:var(--text-dim);
  transition:background .14s,color .14s;white-space:nowrap;}
.segmented button:hover{color:var(--text);}
.segmented button.on{background:var(--raise);color:var(--text);
  box-shadow:inset 0 0 0 1px var(--line);}
.segmented.tight button{padding:5px 6px;font-size:11px;}

/* =====================================================================
   4. STUDIO LAYOUT
   ===================================================================== */
#studio{display:grid;grid-template-columns:1fr var(--dock);min-height:0;}
#studio.dock-closed{grid-template-columns:1fr 0;}
#stageCol{display:flex;flex-direction:column;min-width:0;min-height:0;position:relative;}

/* ---- stage header --------------------------------------------------- */
#stageHead{
  height:52px;flex:none;display:flex;align-items:center;gap:12px;padding:0 16px;
  border-bottom:1px solid var(--line-soft);background:var(--panel);min-width:0;
}
#stageTitle{min-width:0;display:flex;flex-direction:column;justify-content:center;}
#stageTitle b{font-size:14px;font-weight:600;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;display:block;max-width:38ch;}
#stageTitle span{font-size:11.5px;color:var(--mute);white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;display:block;max-width:52ch;font-variant-numeric:tabular-nums;}
.stage-tools{margin-left:auto;display:flex;align-items:center;gap:7px;}

/* ---- the light table ------------------------------------------------ */
#table{
  flex:1;min-height:0;position:relative;overflow:hidden;background:var(--sunken);
  background-image:
    radial-gradient(ellipse 70% 55% at 50% 42%,rgba(var(--amber-glow),.07),transparent 70%),
    linear-gradient(var(--line-soft) 1px,transparent 1px),
    linear-gradient(90deg,var(--line-soft) 1px,transparent 1px);
  background-size:100% 100%,44px 44px,44px 44px;
  cursor:grab;touch-action:none;
}
#table.grabbing{cursor:grabbing;}
#table.loupe-on{cursor:none;}
.plate{position:absolute;top:0;left:0;transform-origin:0 0;will-change:transform;}
.plate img{display:block;image-rendering:auto;user-select:none;-webkit-user-drag:none;}
.plate img.crisp{image-rendering:pixelated;}
#afterPlate{z-index:2;}
#beforePlate{z-index:1;}
.plate.checker{background-image:
  linear-gradient(45deg,rgba(255,255,255,.045) 25%,transparent 25%,transparent 75%,rgba(255,255,255,.045) 75%),
  linear-gradient(45deg,rgba(255,255,255,.045) 25%,transparent 25%,transparent 75%,rgba(255,255,255,.045) 75%);
  background-size:18px 18px;background-position:0 0,9px 9px;}

#handle{
  position:absolute;top:0;bottom:0;width:2px;background:var(--amber);z-index:6;
  cursor:ew-resize;touch-action:none;box-shadow:0 0 16px rgba(var(--amber-glow),.55);
}
#handle::before{
  content:"";position:absolute;left:-15px;right:-15px;top:0;bottom:0;
}
#handle .knob{
  position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);
  width:40px;height:40px;border-radius:50%;background:var(--panel);border:2px solid var(--amber);
  display:grid;place-items:center;box-shadow:var(--shadow-lift);
}
#handle .knob svg{width:20px;height:20px;color:var(--amber);}
.tag{
  position:absolute;top:14px;z-index:5;padding:4px 10px;border-radius:100px;font-size:11px;
  font-weight:500;letter-spacing:.02em;backdrop-filter:blur(6px);pointer-events:none;
}
#tagBefore{left:14px;background:rgba(var(--amber-glow),.14);color:var(--amber);
  border:1px solid rgba(var(--amber-glow),.35);}
#tagAfter{right:14px;background:rgba(var(--cyan-glow),.14);color:var(--cyan);
  border:1px solid rgba(var(--cyan-glow),.35);}

#loupe{
  position:absolute;width:190px;height:190px;border-radius:50%;pointer-events:none;z-index:8;
  border:2px solid var(--cyan);box-shadow:0 0 0 1px rgba(0,0,0,.6),var(--shadow-lift);
  overflow:hidden;display:none;background:var(--sunken);
}
#loupe.on{display:block;}
#loupe canvas{display:block;}

/* zoom cluster */
#zoomBar{
  position:absolute;left:50%;bottom:16px;transform:translateX(-50%);z-index:7;
  display:flex;align-items:center;gap:2px;padding:4px;border-radius:100px;
  background:rgba(13,20,23,.86);border:1px solid var(--line);backdrop-filter:blur(10px);
  box-shadow:var(--shadow-lift);
}
:root[data-theme="daylight"] #zoomBar{background:rgba(255,255,255,.9);}
#zoomBar button{width:32px;height:32px;border-radius:50%;display:grid;place-items:center;
  color:var(--text-dim);}
#zoomBar button:hover{background:var(--raise);color:var(--text);}
#zoomBar svg{width:16px;height:16px;}
#zoomRead{min-width:58px;text-align:center;font-family:var(--font-mono);font-size:12px;
  color:var(--text);font-variant-numeric:tabular-nums;}
#zoomBar .sep{width:1px;height:20px;background:var(--line);margin:0 4px;}

/* ---- working overlay ------------------------------------------------ */
#working{
  position:absolute;inset:auto 0 0 0;z-index:9;padding:18px 20px;
  background:linear-gradient(0deg,rgba(11,17,19,.96),rgba(11,17,19,.78) 60%,transparent);
  display:none;
}
:root[data-theme="daylight"] #working{
  background:linear-gradient(0deg,rgba(237,239,236,.97),rgba(237,239,236,.8) 60%,transparent);}
#working.on{display:block;}
#working .row{display:flex;align-items:baseline;gap:10px;margin-bottom:9px;}
#working .row b{font-family:var(--font-display);font-size:15px;}
#working .row span{font-size:12px;color:var(--text-dim);}
#working .row .pct{margin-left:auto;font-family:var(--font-mono);font-size:19px;color:var(--amber);
  font-variant-numeric:tabular-nums;}
.meter{height:5px;border-radius:5px;background:var(--line-soft);overflow:hidden;}
.meter i{display:block;height:100%;border-radius:5px;
  background:linear-gradient(90deg,var(--amber-deep),var(--amber));
  box-shadow:0 0 14px rgba(var(--amber-glow),.7);transition:width .3s var(--ease);}
.meter.indet i{width:34% !important;animation:slide 1.3s var(--ease) infinite;}
@keyframes slide{0%{transform:translateX(-100%);}100%{transform:translateX(320%);}}
#workLine{margin-top:9px;font-family:var(--font-mono);font-size:11px;color:var(--mute);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}

/* ---- empty state: the invitation ------------------------------------ */
#empty{
  position:absolute;inset:0;z-index:10;display:flex;flex-direction:column;
  align-items:center;justify-content:center;text-align:center;padding:30px;gap:6px;
}
#empty.hidden{display:none;}
#empty .halo{
  width:132px;height:132px;border-radius:50%;margin-bottom:22px;position:relative;
  display:grid;place-items:center;
  background:radial-gradient(circle,rgba(var(--amber-glow),.16),transparent 66%);
}
#empty .halo::before{content:"";position:absolute;inset:0;border-radius:50%;
  border:1px dashed rgba(var(--amber-glow),.42);animation:spin 26s linear infinite;}
#empty .halo::after{content:"";position:absolute;inset:16px;border-radius:50%;
  border:1px solid rgba(var(--amber-glow),.16);}
@keyframes spin{to{transform:rotate(360deg);}}
#empty .halo svg{width:44px;height:44px;color:var(--amber);position:relative;stroke-width:1.2;}
#empty h2{font-size:27px;font-weight:800;letter-spacing:-.035em;margin-bottom:4px;}
#empty p{color:var(--text-dim);max-width:44ch;margin-bottom:18px;}
#empty .cta{display:flex;gap:10px;flex-wrap:wrap;justify-content:center;}
#empty kbd{font-family:var(--font-mono);font-size:11px;padding:2px 6px;border-radius:5px;
  background:var(--raise);border:1px solid var(--line);border-bottom-width:2px;}
#empty .hint{margin-top:22px;font-size:12px;color:var(--mute);}

#dropVeil{
  position:absolute;inset:0;z-index:60;display:none;place-items:center;
  background:rgba(11,17,19,.86);backdrop-filter:blur(3px);
}
#dropVeil.on{display:grid;}
#dropVeil .ring{
  border:2px dashed var(--amber);border-radius:var(--radius-l);padding:52px 76px;text-align:center;
  background:rgba(var(--amber-glow),.05);
}
#dropVeil h2{color:var(--amber);font-size:24px;}
#dropVeil p{color:var(--text-dim);margin:6px 0 0;}

/* ---- filmstrip ------------------------------------------------------ */
#stripWrap{
  flex:none;height:var(--strip);border-top:1px solid var(--line-soft);background:var(--panel);
  display:flex;flex-direction:column;transition:height .24s var(--ease);
}
#stripWrap.collapsed{height:38px;}
#stripWrap.collapsed #strip{display:none;}
#stripHead{
  height:38px;flex:none;display:flex;align-items:center;gap:10px;padding:0 14px;font-size:12px;
  color:var(--text-dim);
}
#stripHead .count{color:var(--text);font-weight:500;}
#stripHead .tools{margin-left:auto;display:flex;gap:6px;align-items:center;}
#strip{
  flex:1;display:flex;gap:10px;padding:0 14px 12px;overflow-x:auto;overflow-y:hidden;
  align-items:stretch;scrollbar-width:thin;
}
.frame{
  position:relative;flex:none;width:112px;border-radius:var(--radius-m);overflow:hidden;
  background:var(--sunken);border:1px solid var(--line-soft);cursor:pointer;
  transition:border-color .16s,transform .16s var(--ease);
}
.frame:hover{border-color:var(--mute);transform:translateY(-2px);}
.frame.sel{border-color:var(--amber);box-shadow:0 0 0 1px var(--amber),
  0 0 22px -6px rgba(var(--amber-glow),.7);}
.frame .shot{height:58px;width:100%;object-fit:cover;display:block;background:var(--line-soft);}
.frame .bar{height:2px;background:var(--line-soft);}
.frame .bar i{display:block;height:100%;background:var(--amber);transition:width .3s var(--ease);}
.frame.done .bar i{background:var(--cyan);}
.frame .info{padding:6px 7px 7px;}
.frame .info b{display:block;font-size:11px;font-weight:500;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis;}
.frame .info small{display:block;font-size:10px;color:var(--mute);margin-top:1px;
  font-variant-numeric:tabular-nums;}
.frame .info small.ok{color:var(--cyan);}
.frame .info small.run{color:var(--amber);}
.frame .info small.bad{color:var(--rose);}
.frame .kill{
  position:absolute;top:5px;right:5px;width:20px;height:20px;border-radius:50%;
  background:rgba(11,17,19,.8);color:var(--text-dim);display:grid;place-items:center;
  font-size:14px;line-height:1;opacity:0;transition:opacity .14s;
}
.frame:hover .kill{opacity:1;}
.frame .kill:hover{background:var(--rose);color:#fff;}
.frame .badge{position:absolute;top:5px;left:5px;padding:1px 6px;border-radius:100px;
  font-size:9px;font-weight:600;background:rgba(var(--cyan-glow),.2);color:var(--cyan);
  border:1px solid rgba(var(--cyan-glow),.4);}
.add-frame{
  flex:none;width:112px;border:1px dashed var(--line);border-radius:var(--radius-m);
  display:grid;place-items:center;color:var(--mute);font-size:12px;gap:4px;
  transition:border-color .16s,color .16s;
}
.add-frame:hover{border-color:var(--amber);color:var(--amber);}
.add-frame svg{width:18px;height:18px;}

/* =====================================================================
   5. THE DOCK (right-hand controls)
   ===================================================================== */
#dock{
  border-left:1px solid var(--line-soft);background:var(--panel);display:flex;
  flex-direction:column;min-height:0;overflow:hidden;
}
#studio.dock-closed #dock{display:none;}
#dockScroll{flex:1;overflow-y:auto;padding:16px 16px 8px;}
.dock-foot{flex:none;padding:12px 16px 16px;border-top:1px solid var(--line-soft);
  background:var(--sunken);display:flex;flex-direction:column;gap:9px;}

.block{margin-bottom:20px;}
.block-head{display:flex;align-items:center;gap:8px;margin-bottom:11px;}
.block-head h3{font-size:13.5px;font-weight:600;}
.block-head .why{margin-left:auto;width:20px;height:20px;border-radius:50%;display:grid;
  place-items:center;color:var(--mute);border:1px solid var(--line);font-size:11px;}
.block-head .why:hover{color:var(--amber);border-color:var(--amber);}

/* model cards: a specimen list, not a card grid */
.models{display:flex;flex-direction:column;gap:2px;}
.spec{
  display:grid;grid-template-columns:auto 1fr auto;gap:10px;align-items:center;
  padding:10px;border-radius:var(--radius-m);border:1px solid transparent;text-align:left;
  transition:background .14s,border-color .14s;width:100%;
}
.spec:hover{background:var(--raise);}
.spec.on{background:var(--raise);border-color:var(--amber);}
.spec .glyph{width:30px;height:30px;border-radius:8px;display:grid;place-items:center;
  background:var(--sunken);border:1px solid var(--line-soft);color:var(--text-dim);flex:none;}
.spec.on .glyph{color:var(--amber);border-color:rgba(var(--amber-glow),.4);
  background:rgba(var(--amber-glow),.1);}
.spec .glyph svg{width:16px;height:16px;}
.spec .txt{min-width:0;}
.spec .txt b{display:block;font-size:13px;font-weight:500;}
.spec .txt small{display:block;font-size:11px;color:var(--mute);line-height:1.35;
  overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;}
.spec .scales{font-family:var(--font-mono);font-size:10px;color:var(--mute);
  padding:2px 6px;border-radius:5px;background:var(--sunken);border:1px solid var(--line-soft);}

/* scale picker shaped like a ladder */
.ladder{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;}
.rung{
  padding:10px 4px 8px;border-radius:var(--radius-s);border:1px solid var(--line-soft);
  background:var(--sunken);text-align:center;transition:border-color .14s,background .14s;
}
.rung b{display:block;font-family:var(--font-display);font-size:16px;font-weight:600;}
.rung small{display:block;font-size:9.5px;color:var(--mute);margin-top:1px;}
.rung:hover:not(:disabled){border-color:var(--mute);}
.rung.on{border-color:var(--amber);background:rgba(var(--amber-glow),.1);}
.rung.on b{color:var(--amber);}
.rung:disabled{opacity:.3;cursor:not-allowed;}

/* the projection readout: what you will actually get */
#projection{
  padding:12px;border-radius:var(--radius-m);background:var(--sunken);
  border:1px solid var(--line-soft);border-left:2px solid var(--cyan);
}
#projection .line{display:flex;align-items:baseline;gap:8px;font-family:var(--font-mono);
  font-size:12px;font-variant-numeric:tabular-nums;}
#projection .line .from{color:var(--text-dim);}
#projection .line .arrow{color:var(--mute);}
#projection .line .to{color:var(--cyan);font-weight:500;}
#projection .sub{margin-top:5px;font-size:11px;color:var(--mute);line-height:1.45;}
#projection.warn{border-left-color:var(--amber);}
#projection.warn .sub{color:var(--amber);}

details.adv{border-top:1px solid var(--line-soft);padding-top:12px;}
details.adv summary{display:flex;align-items:center;gap:8px;cursor:pointer;list-style:none;
  font-size:13px;color:var(--text-dim);padding:3px 0;}
details.adv summary::-webkit-details-marker{display:none;}
details.adv summary .chev{width:14px;height:14px;transition:transform .18s var(--ease);}
details.adv[open] summary .chev{transform:rotate(90deg);}
details.adv summary:hover{color:var(--text);}
details.adv .body{display:flex;flex-direction:column;gap:14px;padding:14px 0 4px;}

.preset-row{display:flex;gap:6px;flex-wrap:wrap;}
.chip{
  padding:4px 10px;border-radius:100px;font-size:11.5px;border:1px solid var(--line);
  background:var(--sunken);color:var(--text-dim);display:inline-flex;align-items:center;gap:6px;
}
.chip:hover{border-color:var(--amber);color:var(--text);}
.chip .x{opacity:.5;font-size:13px;line-height:1;}
.chip .x:hover{opacity:1;color:var(--rose);}

/* =====================================================================
   6. CONSOLE DRAWER
   ===================================================================== */
#console{
  position:absolute;left:0;right:0;bottom:0;height:min(58%,460px);z-index:50;
  background:var(--panel);border-top:1px solid var(--line);display:flex;flex-direction:column;
  transform:translateY(101%);transition:transform .28s var(--ease);
  box-shadow:0 -24px 48px -28px rgba(0,0,0,.9);
}
#console.on{transform:translateY(0);}
#consoleHead{
  flex:none;height:44px;display:flex;align-items:center;gap:8px;padding:0 14px;
  border-bottom:1px solid var(--line-soft);
}
#consoleHead h3{font-size:13px;}
#consoleHead .grip{width:26px;height:3px;border-radius:3px;background:var(--line);margin-right:4px;}
.filters{display:flex;gap:4px;margin-left:6px;}
.filters button{padding:3px 9px;border-radius:100px;font-size:11px;border:1px solid var(--line-soft);
  color:var(--mute);background:var(--sunken);}
.filters button.on{color:var(--text);border-color:var(--mute);}
.filters button[data-f="error"].on{color:var(--rose);border-color:var(--rose);}
.filters button[data-f="engine"].on{color:var(--cyan);border-color:var(--cyan-deep);}
.filters button[data-f="cmd"].on{color:var(--violet);border-color:var(--violet);}
#consoleHead .end{margin-left:auto;display:flex;gap:6px;align-items:center;}
#logSearch{width:150px;padding:5px 9px;font-size:12px;}
#logBody{
  flex:1;overflow-y:auto;padding:8px 0 14px;font-family:var(--font-mono);font-size:11.5px;
  line-height:1.6;background:var(--sunken);
}
.logline{display:grid;grid-template-columns:62px 68px 1fr;gap:10px;padding:1px 14px;
  border-left:2px solid transparent;}
.logline:hover{background:rgba(255,255,255,.028);}
.logline .ts{color:#4E6068;font-variant-numeric:tabular-nums;}
.logline .src{color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.logline .msg{color:var(--text-dim);white-space:pre-wrap;word-break:break-word;}
.logline.l-ok .msg{color:var(--cyan);}
.logline.l-ok{border-left-color:rgba(var(--cyan-glow),.4);}
.logline.l-warn .msg{color:var(--amber);}
.logline.l-warn{border-left-color:rgba(var(--amber-glow),.45);}
.logline.l-error .msg{color:var(--rose);}
.logline.l-error{border-left-color:var(--rose);background:rgba(255,107,129,.05);}
.logline.l-cmd .msg{color:var(--violet);}
.logline.l-cmd{border-left-color:rgba(167,139,250,.4);}
.logline.l-engine .msg{color:#8FA9B1;}
.logline mark{background:rgba(var(--amber-glow),.3);color:var(--text);border-radius:2px;}
#logEmpty{padding:26px 16px;color:var(--mute);text-align:center;}

/* =====================================================================
   7. DOCUMENT VIEWS (models, library, machine, guide, settings)
   ===================================================================== */
.sheet{flex:1;overflow-y:auto;min-height:0;}
.sheet-inner{max-width:1080px;margin:0 auto;padding:34px 34px 80px;}
.sheet-inner.narrow{max-width:760px;}
.page-head{margin-bottom:28px;padding-bottom:20px;border-bottom:1px solid var(--line-soft);}
.page-head h1{margin-bottom:6px;}
.page-head p{color:var(--text-dim);font-size:15px;max-width:62ch;}

.cards{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));}
.card{background:var(--panel);border:1px solid var(--line-soft);border-radius:var(--radius-m);
  padding:16px;}
.card h3{margin-bottom:6px;}
.card p{font-size:13px;color:var(--text-dim);}

/* model dossiers */
.dossier{
  border:1px solid var(--line-soft);border-radius:var(--radius-m);background:var(--panel);
  padding:20px;margin-bottom:14px;display:grid;grid-template-columns:1fr 210px;gap:24px;
}
.dossier .head{display:flex;align-items:center;gap:11px;margin-bottom:10px;}
.dossier .head h3{font-size:18px;}
.dossier .head .tagline{font-size:11px;padding:2px 8px;border-radius:100px;
  border:1px solid var(--line);color:var(--mute);}
.dossier .head .tagline.art{color:var(--violet);border-color:rgba(167,139,250,.4);}
.dossier .head .tagline.photo{color:var(--amber);border-color:rgba(var(--amber-glow),.4);}
.dossier .blurb{font-size:14px;color:var(--text);margin-bottom:8px;}
.dossier .detail{font-size:13px;color:var(--text-dim);}
.dossier .lists{display:flex;gap:22px;margin-top:14px;flex-wrap:wrap;}
.dossier .lists div{min-width:150px;}
.dossier .lists h4{font-size:11px;color:var(--mute);font-family:var(--font-body);
  font-weight:500;margin-bottom:5px;}
.dossier .lists li{font-size:12.5px;color:var(--text-dim);list-style:none;
  padding-left:14px;position:relative;}
.dossier .lists li::before{content:"";position:absolute;left:0;top:8px;width:5px;height:5px;
  border-radius:50%;background:var(--cyan);}
.dossier .lists .no li::before{background:var(--rose);}
.dossier .lists ul{margin:0;padding:0;}
.dossier .side{border-left:1px solid var(--line-soft);padding-left:20px;
  display:flex;flex-direction:column;gap:13px;}
.gauge label{font-size:11px;color:var(--mute);display:flex;justify-content:space-between;
  margin-bottom:5px;}
.gauge .pips{display:flex;gap:3px;}
.gauge .pips i{flex:1;height:5px;border-radius:3px;background:var(--line);}
.gauge .pips i.on{background:var(--amber);}
.gauge.cool .pips i.on{background:var(--cyan);}

/* tables */
.table{width:100%;border-collapse:collapse;font-size:13px;}
.table th{text-align:left;font-weight:500;color:var(--mute);font-size:11.5px;
  padding:0 12px 8px;border-bottom:1px solid var(--line-soft);}
.table td{padding:10px 12px;border-bottom:1px solid var(--line-soft);color:var(--text-dim);
  vertical-align:middle;}
.table td b{color:var(--text);font-weight:500;}
.table tr:hover td{background:var(--panel);}
.table td.num{font-family:var(--font-mono);font-variant-numeric:tabular-nums;}

/* stat figures */
.figures{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:1px;
  background:var(--line-soft);border:1px solid var(--line-soft);border-radius:var(--radius-m);
  overflow:hidden;margin-bottom:26px;}
.figure{background:var(--panel);padding:18px;}
.figure b{display:block;font-family:var(--font-display);font-size:30px;font-weight:600;
  letter-spacing:-.03em;line-height:1;font-variant-numeric:tabular-nums;}
.figure span{display:block;font-size:11.5px;color:var(--mute);margin-top:6px;}
.figure.accent b{color:var(--amber);}
.figure.cool b{color:var(--cyan);}

/* guide */
.guide-step{display:grid;grid-template-columns:38px 1fr;gap:16px;margin-bottom:26px;}
.guide-step .n{width:30px;height:30px;border-radius:50%;border:1px solid var(--amber);
  color:var(--amber);display:grid;place-items:center;font-family:var(--font-mono);font-size:13px;}
.guide-step h3{margin-bottom:5px;}
.guide-step p{font-size:13.5px;color:var(--text-dim);}
.faq{border-top:1px solid var(--line-soft);}
.faq details{border-bottom:1px solid var(--line-soft);}
.faq summary{padding:15px 0;cursor:pointer;font-weight:500;list-style:none;display:flex;
  align-items:center;gap:10px;}
.faq summary::-webkit-details-marker{display:none;}
.faq summary .chev{width:15px;height:15px;color:var(--mute);transition:transform .18s;}
.faq details[open] summary .chev{transform:rotate(90deg);}
.faq .ans{padding:0 0 16px 25px;color:var(--text-dim);font-size:13.5px;}
.keys{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:9px;}
.keyrow{display:flex;align-items:center;gap:10px;font-size:13px;color:var(--text-dim);}
kbd{font-family:var(--font-mono);font-size:11px;padding:3px 7px;border-radius:5px;
  background:var(--raise);border:1px solid var(--line);border-bottom-width:2px;color:var(--text);
  min-width:26px;text-align:center;}

/* =====================================================================
   8. OVERLAYS: toasts, modal, palette, tour
   ===================================================================== */
#toasts{position:fixed;right:18px;bottom:18px;z-index:200;display:flex;flex-direction:column;
  gap:9px;align-items:flex-end;pointer-events:none;}
.toast{
  pointer-events:auto;display:flex;align-items:flex-start;gap:11px;max-width:380px;
  padding:12px 15px;border-radius:var(--radius-m);background:var(--raise);
  border:1px solid var(--line);box-shadow:var(--shadow-lift);
  animation:toastIn .26s var(--ease);
}
@keyframes toastIn{from{opacity:0;transform:translateY(10px) scale(.97);}}
.toast.out{animation:toastOut .2s var(--ease) forwards;}
@keyframes toastOut{to{opacity:0;transform:translateX(16px);}}
.toast .ico{width:18px;height:18px;flex:none;margin-top:1px;}
.toast b{display:block;font-size:13px;font-weight:600;margin-bottom:2px;}
.toast p{font-size:12.5px;color:var(--text-dim);margin:0;}
.toast.ok{border-left:2px solid var(--cyan);} .toast.ok .ico{color:var(--cyan);}
.toast.warn{border-left:2px solid var(--amber);} .toast.warn .ico{color:var(--amber);}
.toast.bad{border-left:2px solid var(--rose);} .toast.bad .ico{color:var(--rose);}
.toast .close{color:var(--mute);font-size:16px;line-height:1;margin-left:auto;}

#scrim{position:fixed;inset:0;z-index:150;background:rgba(6,10,11,.7);backdrop-filter:blur(3px);
  display:none;align-items:center;justify-content:center;padding:24px;}
#scrim.on{display:flex;}
.modal{
  width:min(560px,100%);max-height:84vh;overflow-y:auto;background:var(--panel);
  border:1px solid var(--line);border-radius:var(--radius-l);box-shadow:var(--shadow-lift);
  animation:pop .22s var(--ease);
}
@keyframes pop{from{opacity:0;transform:translateY(14px) scale(.98);}}
.modal header{padding:20px 22px 0;display:flex;align-items:flex-start;gap:12px;}
.modal header h2{font-size:19px;}
.modal header .close{margin-left:auto;color:var(--mute);font-size:20px;line-height:1;}
.modal .content{padding:12px 22px 20px;color:var(--text-dim);font-size:13.5px;}
.modal footer{padding:14px 22px 20px;display:flex;gap:9px;justify-content:flex-end;}

#palette{
  position:fixed;top:14vh;left:50%;transform:translateX(-50%);width:min(540px,92vw);z-index:180;
  background:var(--panel);border:1px solid var(--line);border-radius:var(--radius-l);
  box-shadow:var(--shadow-lift);display:none;overflow:hidden;
}
#palette.on{display:block;animation:pop .18s var(--ease);}
#palette input{border:none;border-bottom:1px solid var(--line-soft);border-radius:0;
  padding:16px 18px;font-size:15px;background:transparent;}
#palette input:focus{border-color:var(--line-soft);}
#palResults{max-height:330px;overflow-y:auto;padding:6px;}
.palrow{display:flex;align-items:center;gap:11px;padding:9px 12px;border-radius:var(--radius-s);
  cursor:pointer;font-size:13.5px;}
.palrow.cur{background:var(--raise);}
.palrow svg{width:16px;height:16px;color:var(--mute);flex:none;}
.palrow .hint{margin-left:auto;font-family:var(--font-mono);font-size:10.5px;color:var(--mute);}
.palrow small{color:var(--mute);font-size:11.5px;}

/* tour */
#tour{position:fixed;inset:0;z-index:170;display:none;}
#tour.on{display:block;}
#tourHole{position:absolute;border-radius:var(--radius-m);
  box-shadow:0 0 0 9999px rgba(6,10,11,.82),0 0 0 2px var(--amber);
  transition:all .32s var(--ease);pointer-events:none;}
#tourCard{
  position:absolute;width:320px;background:var(--panel);border:1px solid var(--line);
  border-radius:var(--radius-m);padding:18px;box-shadow:var(--shadow-lift);
  transition:all .32s var(--ease);
}
#tourCard h3{margin-bottom:6px;}
#tourCard p{font-size:13px;color:var(--text-dim);margin-bottom:14px;}
#tourCard .foot{display:flex;align-items:center;gap:9px;}
#tourCard .dots{display:flex;gap:5px;margin-right:auto;}
#tourCard .dots i{width:6px;height:6px;border-radius:50%;background:var(--line);}
#tourCard .dots i.on{background:var(--amber);}

/* misc */
.row{display:flex;gap:9px;align-items:center;}
.row.wrap{flex-wrap:wrap;}
.grow{flex:1;}
.divider{height:1px;background:var(--line-soft);margin:22px 0;}
.note{padding:13px 15px;border-radius:var(--radius-m);background:var(--sunken);
  border:1px solid var(--line-soft);border-left:2px solid var(--cyan);font-size:13px;
  color:var(--text-dim);}
.note.warn{border-left-color:var(--amber);}
.note b{color:var(--text);font-weight:500;}
.empty-note{padding:46px 20px;text-align:center;color:var(--mute);}

@media (prefers-reduced-motion:reduce),(--reduced){
  *{animation-duration:.001ms !important;transition-duration:.001ms !important;}
}
:root[data-motion="off"] *{animation:none !important;transition:none !important;}

@media (max-width:1180px){
  :root{--dock:300px;}
  .dossier{grid-template-columns:1fr;}
  .dossier .side{border-left:none;border-top:1px solid var(--line-soft);padding:16px 0 0;
    flex-direction:row;flex-wrap:wrap;}
  .gauge{min-width:150px;flex:1;}
}
@media (max-width:860px){
  #studio{grid-template-columns:1fr;}
  #dock{position:absolute;right:0;top:0;bottom:0;width:300px;z-index:70;
    box-shadow:var(--shadow-lift);}
  #studio.dock-closed #dock{display:none;}
  .readouts{display:none;}
  .sheet-inner{padding:24px 18px 70px;}
}

/* ====================================================================
   SAFELIGHT 4.2 | AMOLED DESIGN SYSTEM
   Every surface uses true-black or near-black charcoal. No light theme.
   24px matched SVG icon geometry with a unified 1.8px stroke.
   ==================================================================== */
:root{
  color-scheme:dark;
  --pitch:#000000;--panel:#060607;--raise:#141416;--sunken:#020203;
  --line:#303034;--line-soft:#1b1b1e;
  --text:#f4f3f1;--text-dim:#b4b5bd;--mute:#8d909b;
  --amber:#f7ba67;--amber-deep:#c28234;--amber-glow:247,186,103;
  --cyan:#72e3d6;--cyan-deep:#429f95;--cyan-glow:114,227,214;
  --rose:#ff788f;--radius-s:9px;--radius-m:13px;--radius-l:22px;
  --rail:84px;--dock:374px;--strip:150px;
  --shadow-lift:0 20px 65px rgba(0,0,0,.75);
}
:root[data-theme="amoled"]{
  --amber:#f8be79;--amber-deep:#bf7e37;--amber-glow:248,190,121;
}
:root[data-theme="ember"]{--amber:#ff9777;--amber-deep:#be5741;--amber-glow:255,151,119;
  --cyan:#8ac5fb;--cyan-deep:#517fa6;--cyan-glow:138,197,251;}
:root[data-theme="ultraviolet"]{--amber:#bcb0ff;--amber-deep:#7564c0;--amber-glow:188,176,255;
  --cyan:#81e0ee;--cyan-deep:#4394a5;--cyan-glow:129,224,238;}
:root[data-theme="graphite"]{--amber:#eeeeee;--amber-deep:#a6a6a6;--amber-glow:238,238,238;
  --cyan:#afcfd5;--cyan-deep:#729ba1;--cyan-glow:175,207,213;}
:root[data-theme="safelight"],:root[data-theme="amoled"],:root[data-theme="ember"],
:root[data-theme="ultraviolet"],:root[data-theme="graphite"],:root[data-theme="daylight"]{
  --pitch:#000;--panel:#060607;--raise:#141416;--sunken:#020203;
  --line:#303034;--line-soft:#1b1b1e;
  --text:#f4f3f1;--text-dim:#b4b5bd;--mute:#8d909b;
  --shadow-lift:0 20px 65px rgba(0,0,0,.75);
}
html,body,#app,#frame{background:#000;}
body{font-size:13.5px;letter-spacing:.005em;}
button,select,input{transition:background-color .17s,border-color .17s,color .17s,box-shadow .17s;}
svg[data-ico]{stroke-width:1.8;stroke-linejoin:round;stroke-linecap:round;width:18px;height:18px;flex:none;}
#rail{background:#000;border-right:1px solid #202024;gap:9px;padding-top:19px;}
#rail::after{opacity:.4;}
.lamp{height:33px;width:33px;margin:2px 0 23px;}
.rail-btn{width:56px;height:57px;border-radius:15px;color:#a5a6ad;display:flex;
  flex-direction:column;align-items:center;justify-content:center;gap:4px;}
.rail-btn svg{width:20px;height:20px;stroke-width:1.8;}
.rail-btn span:not(.pip){position:static;opacity:1!important;font-size:10px;letter-spacing:.02em;line-height:1;}
.rail-btn.on{background:rgba(var(--amber-glow),.10);color:var(--amber);
  outline:1px solid rgba(var(--amber-glow),.4);}
.rail-btn:hover{background:#171719;color:#fff;}
.rail-btn.on:hover{background:rgba(var(--amber-glow),.17);color:var(--amber);}
.rail-btn .pip{top:8px;right:11px;}
#topbar{height:72px;background:#050505;border-bottom:1px solid #1e1e21;padding:0 24px;}
.wordmark b{font-size:23px;font-weight:800;letter-spacing:-.055em;}
.wordmark i{font-size:10px;border-color:#343434;color:#a6a6b0;}
.readouts{gap:10px;}
.readout{background:#0d0d0f;border:1px solid #242428;color:#c4c5cd;padding:7px 12px;}
.topbar-end{gap:8px;}
.btn{min-height:38px;padding:9px 15px;background:#141417;border-color:#323237;
  color:var(--text);border-radius:11px;font-weight:550;letter-spacing:.005em;}
.btn svg{width:17px;height:17px;stroke-width:1.8;}
.btn:hover:not(:disabled){background:#202024;border-color:#58585f;color:#fff;}
.btn:disabled{opacity:.35;filter:saturate(.5);}
.btn.go{background:var(--amber);border-color:var(--amber);color:#11100e;font-weight:750;}
.btn.go svg{color:#17100a;}
.btn.go:hover:not(:disabled){background:#ffcd8d;border-color:#ffcd8d;color:#11100e;
  box-shadow:0 5px 30px rgba(var(--amber-glow),.20);}
:root[data-theme="ultraviolet"] .btn.go:hover:not(:disabled),
:root[data-theme="graphite"] .btn.go:hover:not(:disabled),
:root[data-theme="ember"] .btn.go:hover:not(:disabled){background:var(--amber);border-color:var(--amber);}
.btn.small{min-height:32px;padding:7px 11px;}
.btn.icon{height:38px;width:38px;padding:8px;}
.btn.icon.small{height:31px;width:31px;}
.btn.ghost{color:#b7b7bf;}
.btn.stop{background:#1f1014;color:#ff90a2;border-color:#562a35;}
.btn.stop:hover:not(:disabled){background:#36171f;color:#ffacb8;}
.btn.quiet{background:#09090b;border:1px solid #222227;}
.btn:focus-visible,.rail-btn:focus-visible,.rung:focus-visible,
  .spec:focus-visible,.segmented button:focus-visible{outline:2px solid var(--amber);outline-offset:3px;}
#studio,#view-studio{background:#000;}
#studio{position:relative;flex:1;min-height:0;}
#stageCol{background:#000;}
.plate img:not([src]){display:none;}
.mobile-settings,.dock-close{display:none;}
#stageHead{background:#050506;border-bottom:1px solid #202023;padding:14px 20px;}
#stName{color:#f5f5f7;}
#table{background-color:#000!important;
 background-image:radial-gradient(ellipse 60% 55% at 50% 42%,rgba(var(--amber-glow),.055),transparent 75%),
 linear-gradient(#0c0c0d 1px,transparent 1px),
 linear-gradient(90deg,#0c0c0d 1px,transparent 1px)!important;
 background-size:100% 100%,48px 48px,48px 48px!important;}
#empty .halo{background:radial-gradient(circle,rgba(var(--amber-glow),.10),transparent 68%);
 width:124px;height:124px;margin-bottom:15px;}
#empty .halo svg{width:44px;height:44px;stroke-width:1.6;}
#empty h2{max-width:450px;font-size:clamp(25px,2.5vw,36px);letter-spacing:-.05em;}
#empty p{max-width:430px;color:#b4b4bb;line-height:1.75;}
#empty .hint{color:#888892;}
#zoomBar{background:rgba(8,8,10,.95);border-color:#303034;}
#working{background:linear-gradient(0deg,rgba(0,0,0,.98),rgba(0,0,0,.86) 65%,transparent);}
#stripWrap{background:#050506;border-color:#232326;}
#stripHead{height:44px;}
.frame{width:124px;background:#0a0a0b;border-color:#28282c;}
.frame .shot{height:67px;background:#151517;}
.frame .kill{width:25px;height:25px;opacity:.9;background:rgba(0,0,0,.88);}
.frame .kill svg{width:15px;height:15px;}
.frame.sel{box-shadow:0 0 0 1px var(--amber),0 0 18px rgba(var(--amber-glow),.13);}
.add-frame{width:112px;background:#09090a;border-color:#333337;}
#dock{background:#080809;border-left:1px solid #252529;}
#dockScroll{padding:0 21px 24px;}
.dock-intro{padding:24px 0 18px;border-bottom:1px solid #242428;margin-bottom:22px;}
.eyebrow{font:700 10px var(--font-mono);letter-spacing:.13em;color:var(--amber);}
.dock-intro .eyebrow{display:flex;align-items:center;gap:9px;}
.status-orb{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--cyan);
 box-shadow:0 0 12px rgba(var(--cyan-glow),.4);}
.dock-intro h2{font-size:23px;letter-spacing:-.05em;font-weight:750;margin:11px 0 8px;}
.title-punct{color:var(--amber);}
.dock-intro p{color:#a8a9b3;font-size:12.5px;line-height:1.65;}
.workflow-steps{display:flex;align-items:center;gap:10px;margin-top:17px;color:#d3d4d8;font-size:11px;}
.workflow-steps b{color:var(--amber);font:700 10px var(--font-mono);margin-right:4px;}
.workflow-steps .sep{color:#5e5d63;}
.block{margin-bottom:23px;}
.block-head h3{font-size:13px;font-weight:700;}
.block-head h3::before{content:"";display:inline-block;vertical-align:3px;margin-right:10px;
  width:5px;height:5px;border-radius:50%;background:var(--amber);}
.spec{padding:12px 11px;border-color:#202023;border-radius:12px;background:#0c0c0e;margin-bottom:5px;}
.spec.on{border-color:rgba(var(--amber-glow),.65);background:rgba(var(--amber-glow),.075);}
.spec .glyph{width:34px;height:34px;border-radius:10px;background:#050506;}
.spec .glyph svg{width:18px;height:18px;}
.ladder{gap:7px;}
.rung{padding:13px 4px 11px;background:#0d0d0f;border-color:#2d2d30;border-radius:11px;}
.rung.on{background:rgba(var(--amber-glow),.09);border-color:var(--amber);}
.rung b{font-size:17px;}
#projection{padding:15px;background:#060608;border:1px solid #29292c;border-left:2px solid var(--cyan);}
#projection .line{gap:9px;}
#projection .sub{font-size:11.5px;color:#989ba7;}
.segmented{background:#111113;border-color:#2b2b30;}
.segmented button{border-radius:8px;}
select,input[type=text],input[type=number]{background:#0b0b0d;border-color:#35353a;color:#f4f4f5;}
select:focus,input:focus{border-color:var(--amber);}
input[type=range]{accent-color:var(--amber);}
.dock-foot{padding:14px 20px 18px;background:#080809;border-color:#303034;gap:10px;}
.run-state{display:flex;justify-content:space-between;align-items:center;gap:6px;
  color:var(--amber);font:700 10px var(--font-mono);letter-spacing:.12em;}
.manual-tag{color:#a5a5ae;border:1px solid #34343a;border-radius:5px;padding:3px 5px;
  font-size:9px;letter-spacing:.04em;}
#runHint{font-size:11.5px;color:#a5a7b1;line-height:1.5;min-height:18px;margin:0 0 2px;}
.primary-action{height:49px;font-size:14px;border-radius:13px;}
.primary-action svg{width:20px;height:20px;}
.batch-actions{gap:8px;}
.batch-actions .btn{min-width:0;gap:6px;}
.add-more{min-height:35px;font-size:12px;color:#bcbcc4;}
#console{background:#09090a;}
#logBody{background:#020202;}
.sheet{background:#000;}
.sheet-inner{padding-top:42px;}
.page-head{border-bottom:1px solid #27272b;}
.card,.dossier{background:#0b0b0d;border-color:#2b2b30;border-radius:15px;}
.figure{background:#0a0a0b;}
.note{background:#0b0b0d;border-color:#29292c;}
.toast{background:#101013;border-color:#303034;}
#scrim{background:rgba(0,0,0,.81);}
.modal,#palette,#tourCard{background:#0b0b0d;border-color:#323237;}
.modal header .close,.toast .close{display:grid;place-items:center;width:26px;height:26px;}
.modal header .close svg,.toast .close svg{width:16px;height:16px;}
#dropVeil{background:rgba(0,0,0,.9);}
@media(max-width:1180px){:root{--dock:332px;}}
@media(max-width:860px){
 #dock{width:min(360px,87vw);top:0;bottom:0;right:0;box-shadow:-16px 0 40px #000;}
 #topbar{padding:0 13px;}
 .wordmark b{font-size:19px;}
 .mobile-settings{display:inline-flex;margin-left:auto;white-space:nowrap;}
 .dock-close{display:grid;position:absolute;right:10px;top:12px;z-index:5;}
 .dock-intro{position:relative;padding-right:20px;}
}
@media(max-width:530px){
 :root{--rail:62px;--strip:123px;}
 .rail-btn{width:48px;height:50px;}
 .rail-btn svg{width:18px;height:18px;}
 .rail-btn span:not(.pip){font-size:9px;}
 #topbar .topbar-end{gap:0;}
 #topbar{height:60px;}
 #stageHead{padding:10px 12px;}
 #stInfo{font-size:10px;}
 .sheet-inner{padding:20px 14px 60px;}
 .dossier{padding:15px;}
 .frame{width:102px;}
 .frame .shot{height:53px;}
 #empty{padding:12px;}
 #empty .halo{width:90px;height:90px;margin-bottom:4px;}
 #empty h2{font-size:25px;}
 #empty p{font-size:12px;}
 #empty .hint{margin-top:9px;font-size:10.5px;line-height:1.5;}
 #verTag,#paletteBtn,#quitBtn{display:none;}
 #topbar{gap:6px;}
 .wordmark{margin:0;}
 .wordmark b{font-size:21px;}
 #topbar .topbar-end{margin-left:auto;}
 #stripHead{gap:4px;padding:0 7px;}
 #stripHead .count{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:11px;}
 #stripHead .tools{flex:none;gap:0;margin-left:3px;}
 #zipBtn,#folderBtn{display:none;}
 #clearBtn{font-size:0;min-width:29px;padding:5px;gap:0;}
 #clearBtn svg{width:15px;height:15px;}
 #stripCollapse{width:26px;height:26px;}
 #stripHead .count{max-width:none;}
}
</style>
</head>
<body>
<!-- =====================================================================
     ICON SPRITE
     ===================================================================== -->
<svg width="0" height="0" style="position:absolute;overflow:hidden" aria-hidden="true"><defs>
<g id="i-studio"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.5"/><path d="M12 3v2m0 14v2M3 12h2m14 0h2"/></g>
<g id="i-models"><path d="m12 3 9 5-9 5-9-5 9-5ZM3 8v9l9 5 9-5V8M12 13v9"/></g>
<g id="i-library"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/></g>
<g id="i-machine"><rect x="3" y="4" width="18" height="15" rx="2"/><path d="M8 22h8M12 19v3M7 9h4M7 12h7"/></g>
<g id="i-guide"><path d="M12 7v14M3 18V5a2 2 0 0 1 2-2h4a3 3 0 0 1 3 3 3 3 0 0 1 3-3h4a2 2 0 0 1 2 2v13a2 2 0 0 1-2 2h-4a3 3 0 0 0-3 1 3 3 0 0 0-3-1H5a2 2 0 0 1-2-2Z"/></g>
<g id="i-settings"><path d="M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.89l.05.05-1.8 1.8-.05-.05A1.7 1.7 0 0 0 16.05 18l-.05.02V21h-2.6v-.08A1.7 1.7 0 0 0 12 20a1.7 1.7 0 0 0-1.4.92V21H8v-2.98A1.7 1.7 0 0 0 6.1 18l-.05.05-1.8-1.8.05-.05A1.7 1.7 0 0 0 4.6 15l-.02-.05H2v-2.6h2.58A1.7 1.7 0 0 0 4.6 10l-.05-.05 1.8-1.8.05.05A1.7 1.7 0 0 0 8 8.1V5h2.6v.1a1.7 1.7 0 0 0 2.8 0V5H16v3.1a1.7 1.7 0 0 0 1.6.1l.05-.05 1.8 1.8-.05.05a1.7 1.7 0 0 0-.3 1.9l.02.05H22v2.6h-2.58Z" transform="translate(0 -1) scale(.95) translate(.63 .63)"/></g>
<g id="i-upload"><path d="M12 16V4m0 0L7 9m5-5 5 5"/><path d="M4 16v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></g>
<g id="i-download"><path d="M12 4v12m0 0-5-5m5 5 5-5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></g>
<g id="i-play"><path d="m8 5 11 7-11 7V5Z"/></g>
<g id="i-stop"><rect x="6" y="6" width="12" height="12" rx="2"/></g>
<g id="i-plus"><path d="M12 5v14M5 12h14"/></g>
<g id="i-x"><path d="M18 6 6 18M6 6l12 12"/></g>
<g id="i-zoom-in"><circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5M10.5 7v7m-3.5-3.5h7"/></g>
<g id="i-zoom-out"><circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5M7 10.5h7"/></g>
<g id="i-fit"><path d="M4 9V6a2 2 0 0 1 2-2h3m6 0h3a2 2 0 0 1 2 2v3m0 6v3a2 2 0 0 1-2 2h-3m-6 0H6a2 2 0 0 1-2-2v-3"/></g>
<g id="i-terminal"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3m6 0h3"/></g>
<g id="i-folder"><path d="M3 8a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8Z"/></g>
<g id="i-image"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 16-5-5L5 21"/></g>
<g id="i-split"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M12 4v16"/></g>
<g id="i-layers"><path d="m12 2 9 5-9 5-9-5 9-5ZM3 12l9 5 9-5M3 17l9 5 9-5"/></g>
<g id="i-lens"><circle cx="11" cy="11" r="7"/><path d="m16 16 5 5"/></g>
<g id="i-power"><path d="M12 2v10m5.65-6.4a9 9 0 1 1-11.3 0"/></g>
<g id="i-check"><path d="m20 6-11 11-5-5"/></g>
<g id="i-alert"><circle cx="12" cy="12" r="9"/><path d="M12 8v5m0 4h.01"/></g>
<g id="i-info"><circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-8h.01"/></g>
<g id="i-chev"><path d="m9 18 6-6-6-6"/></g>
<g id="i-camera"><path d="M14 4H9l-2 3H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2-3Z"/><circle cx="12" cy="13" r="3.5"/></g>
<g id="i-pen"><path d="m13 6 5 5M4 20l4.5-1 11-11a2.12 2.12 0 0 0-3-3l-11 11L4 20Z"/></g>
<g id="i-bolt"><path d="m13 2-9 12h7l-1 8 10-12h-8l1-8Z"/></g>
<g id="i-refresh"><path d="M20 11a8 8 0 1 0-2 6m2-6V5m0 6h-6"/></g>
<g id="i-trash"><path d="M4 7h16m-10 4v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3"/></g>
<g id="i-copy"><rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/></g>
<g id="i-save"><path d="M20 21H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h12l6 6v10a2 2 0 0 1-2 2ZM6 21v-8h12v8M6 3v6h9"/></g>
<g id="i-drag"><path d="M8 6v12m8-12v12"/></g>
<g id="i-sparkles"><path d="m12 3 1.7 5.3L19 10l-5.3 1.7L12 17l-1.7-5.3L5 10l5.3-1.7L12 3ZM19 17l.7 2.3L22 20l-2.3.7L19 23l-.7-2.3L16 20l2.3-.7L19 17ZM5 2l.7 1.3L7 4l-1.3.7L5 6l-.7-1.3L3 4l1.3-.7L5 2Z"/></g>
</defs></svg>
<style>
svg[data-ico]{fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;
  stroke-linejoin:round;display:block;}
</style>

<div id="app">
  <!-- ================= RAIL ================= -->
  <nav id="rail" aria-label="Sections">
    <div class="lamp" id="lamp" data-state="busy" title="Engine status"></div>
    <button class="rail-btn on" data-view="studio" title="Studio"><svg data-ico viewBox="0 0 24 24"><use href="#i-studio"/></svg><span>Studio</span></button>
    <button class="rail-btn" data-view="models" title="Models"><svg data-ico viewBox="0 0 24 24"><use href="#i-models"/></svg><span>Models</span></button>
    <button class="rail-btn" data-view="library" title="Library"><svg data-ico viewBox="0 0 24 24"><use href="#i-library"/></svg><span>Library</span></button>
    <button class="rail-btn" data-view="machine" title="Machine"><svg data-ico viewBox="0 0 24 24"><use href="#i-machine"/></svg><span>Machine</span></button>
    <button class="rail-btn" data-view="guide" title="Guide"><svg data-ico viewBox="0 0 24 24"><use href="#i-guide"/></svg><span>Guide</span></button>
    <div class="rail-spacer"></div>
    <button class="rail-btn" id="consoleToggle" title="Console  (backtick)"><svg data-ico viewBox="0 0 24 24"><use href="#i-terminal"/></svg><span class="pip"></span></button>
    <button class="rail-btn" data-view="settings" title="Settings"><svg data-ico viewBox="0 0 24 24"><use href="#i-settings"/></svg></button>
  </nav>

  <div id="frame">
    <!-- ================= TOP BAR ================= -->
    <header id="topbar">
      <div class="wordmark"><b>Safelight</b><i id="verTag">v2.0</i></div>
      <div class="readouts">
        <div class="readout" id="engineReadout"><span class="dot"></span><span id="engineText">Checking the engine</span></div>
        <div class="readout" id="gpuReadout" style="display:none"><span class="dot ok"></span><b id="gpuText">GPU</b></div>
        <div class="readout" id="queueReadout" style="display:none"><span class="dot warn"></span><b id="queueText">0 waiting</b></div>
      </div>
      <div class="topbar-end">
        <button class="btn ghost small" id="paletteBtn" title="Command palette"><kbd>Ctrl</kbd><kbd>K</kbd></button>
        <button class="btn ghost icon" id="dockToggle" title="Hide the controls panel"><svg data-ico viewBox="0 0 24 24"><use href="#i-split"/></svg></button>
        <button class="btn ghost icon" id="quitBtn" title="Shut Safelight down"><svg data-ico viewBox="0 0 24 24"><use href="#i-power"/></svg></button>
      </div>
    </header>

    <!-- ================= STUDIO ================= -->
    <section class="view on" id="view-studio">
      <div id="studio">
        <div id="stageCol">
          <div id="stageHead">
            <div id="stageTitle"><b id="stName">Nothing loaded</b><span id="stInfo">Drop an image anywhere to begin</span></div>
            <button class="btn small mobile-settings" id="openDockMobile" aria-label="Open image options"><svg data-ico viewBox="0 0 24 24"><use href="#i-settings"/></svg>Options</button>
            <div class="stage-tools">
              <div class="segmented tight" id="compareModes" style="display:none">
                <button data-cmp="slide" class="on" title="Wipe between the two">Wipe</button>
                <button data-cmp="fade" title="Cross-fade">Fade</button>
                <button data-cmp="before" title="Source only">Source</button>
                <button data-cmp="after" title="Result only">Result</button>
                <button data-cmp="blink" title="Rapidly alternate source/result">Blink</button>
              </div>
              <button class="btn ghost icon" id="loupeBtn" title="Magnifier  (M)" style="display:none"><svg data-ico viewBox="0 0 24 24"><use href="#i-lens"/></svg></button>
              <button class="btn small" id="dlBtn" style="display:none"><svg data-ico viewBox="0 0 24 24"><use href="#i-download"/></svg>Save</button>
              <button class="btn small stop" id="cancelBtn" style="display:none"><svg data-ico viewBox="0 0 24 24"><use href="#i-stop"/></svg>Stop</button>
            </div>
          </div>

          <div id="table">
            <div class="plate" id="beforePlate"><img id="imgBefore" alt="Source image"></div>
            <div class="plate" id="afterPlate"><img id="imgAfter" alt="Upscaled result"></div>
            <div class="tag" id="tagBefore" style="display:none">Source</div>
            <div class="tag" id="tagAfter" style="display:none">Upscaled</div>
            <div id="handle" style="display:none" tabindex="0" role="slider" aria-label="Comparison wipe" aria-valuemin="0" aria-valuemax="100" aria-valuenow="50">
              <div class="knob"><svg data-ico viewBox="0 0 24 24"><use href="#i-drag"/></svg></div>
            </div>
            <div id="loupe"><canvas id="loupeCanvas" width="190" height="190"></canvas></div>

            <div id="zoomBar">
              <button id="zOut" title="Zoom out  (-)"><svg data-ico viewBox="0 0 24 24"><use href="#i-zoom-out"/></svg></button>
              <div id="zoomRead">Fit</div>
              <button id="zIn" title="Zoom in  (+)"><svg data-ico viewBox="0 0 24 24"><use href="#i-zoom-in"/></svg></button>
              <div class="sep"></div>
              <button id="zFit" title="Fit to the frame  (F)"><svg data-ico viewBox="0 0 24 24"><use href="#i-fit"/></svg></button>
              <button id="z100" title="Actual pixels  (1)" style="font-family:var(--font-mono);font-size:11px">1:1</button>
            </div>

            <div id="working">
              <div class="row"><b id="workTitle">Upscaling</b><span id="workSub"></span><span class="pct" id="workPct">0%</span></div>
              <div class="meter"><i id="workBar" style="width:0%"></i></div>
              <div id="workLine"></div>
            </div>

            <div id="empty">
              <div class="halo"><svg data-ico viewBox="0 0 24 24"><use href="#i-image"/></svg></div>
              <div class="eyebrow">YOUR PRIVATE AI DARKROOM</div>
              <h2>Every detail, on your terms.</h2>
              <p>Add your images, configure the model and output, then start when you’re ready. Local processing, no automatic runs.</p>
              <div class="cta">
                <button class="btn go" id="pickBtn"><svg data-ico viewBox="0 0 24 24"><use href="#i-upload"/></svg>Choose images</button>
                <button class="btn" id="tourBtn">Show me around</button>
              </div>
              <div class="hint">Drag files in, or paste with <kbd>Ctrl</kbd> <kbd>V</kbd>. PNG, JPG, WEBP, BMP and TIFF up to <b id="maxMb">256</b> MB.</div>
            </div>

            <div id="dropVeil"><div class="ring"><h2>Drop them here</h2><p>They stay on this machine</p></div></div>
          </div>

          <div id="stripWrap">
            <div id="stripHead">
              <button class="btn ghost icon small" id="stripCollapse" title="Collapse the strip"><svg data-ico viewBox="0 0 24 24" style="transform:rotate(90deg)"><use href="#i-chev"/></svg></button>
              <span class="count" id="stripCount">No images yet</span>
              <div class="tools">
                <button class="btn ghost small" id="zipBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-download"/></svg>Save all</button>
                <button class="btn ghost small" id="folderBtn"><svg data-ico viewBox="0 0 24 24"><use href="#i-folder"/></svg>Folder</button>
                <button class="btn ghost small" id="clearBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-trash"/></svg>Clear</button>
              </div>
            </div>
            <div id="strip"></div>
          </div>
        </div>

        <!-- ================= DOCK ================= -->
        <aside id="dock">
          <div id="dockScroll">
            <div class="dock-intro">
              <button class="btn ghost icon dock-close" id="dockCloseMobile" title="Close image options" aria-label="Close image options"><svg data-ico viewBox="0 0 24 24"><use href="#i-x"/></svg></button>
              <div class="eyebrow"><span class="status-orb"></span> CONTROL ROOM / MANUAL WORKFLOW</div>
              <h2>Dial in the details<span class="title-punct">.</span></h2>
              <p>Load a photo. Make your choices. Upscale only when you press the button.</p>
              <div class="workflow-steps"><span><b>01</b> Add</span><span class="sep">/</span>
                <span><b>02</b> Tune</span><span class="sep">/</span><span><b>03</b> Create</span></div>
            </div>
            <div class="block" id="blockModels">
              <div class="block-head"><h3>Model</h3><button class="why" data-help="model" title="How do I choose?">?</button></div>
              <div class="models" id="modelList"></div>
            </div>

            <div class="block" id="blockScale">
              <div class="block-head"><h3>Enlargement</h3><button class="why" data-help="scale" title="Which number?">?</button></div>
              <div class="ladder" id="ladder"></div>
            </div>

            <div class="block">
              <div id="projection">
                <div class="line"><span class="from" id="projFrom">-</span><span class="arrow">to</span><span class="to" id="projTo">-</span></div>
                <div class="sub" id="projSub">Pick an image to see what comes out.</div>
              </div>
            </div>

            <div class="block">
              <div class="block-head"><h3>Output</h3><button class="why" data-help="format" title="Which file type?">?</button></div>
              <div class="field" style="margin-bottom:13px">
                <div class="segmented" id="formatSeg">
                  <button data-fmt="png" class="on">PNG</button>
                  <button data-fmt="jpg">JPG</button>
                  <button data-fmt="webp">WEBP</button>
                </div>
              </div>
              <div class="field" id="qualityField" style="display:none">
                <label>Quality <b id="qualityVal">92</b></label>
                <input type="range" id="quality" min="60" max="100" value="92">
              </div>
            </div>

            <details class="adv" id="advanced">
              <summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>Advanced</summary>
              <div class="body">
                <div class="field">
                  <label>Extra sharpening <b id="sharpVal">off</b></label>
                  <input type="range" id="sharpen" min="0" max="100" step="5" value="0">
                  <small class="mute">Applied after the model. Real-ESRGAN is already sharp, so keep this low.</small>
                </div>
                <div class="field">
                  <label for="targetMode">Size target</label>
                  <select id="targetMode">
                    <option value="scale">Multiply by the enlargement</option>
                    <option value="width">Exact width</option>
                    <option value="height">Exact height</option>
                    <option value="longest">Longest side</option>
                  </select>
                </div>
                <div class="field" id="targetValField" style="display:none">
                  <label>Pixels <b id="targetValLabel">2048</b></label>
                  <input type="number" id="targetValue" value="2048" min="64" max="30000" step="64">
                </div>
                <div class="field">
                  <label for="tile">Tile size <b id="tileNote">automatic</b></label>
                  <select id="tile">
                    <option value="0">Automatic</option>
                    <option value="512">512 - safe on 8 GB cards</option>
                    <option value="256">256 - safe on 4 GB cards</option>
                    <option value="128">128 - very low memory</option>
                    <option value="64">64 - last resort</option>
                  </select>
                  <small class="mute">Splits the image into squares so it fits in video memory. Smaller tiles use less memory and run slower.</small>
                </div>
                <div class="field">
                  <label for="gpu">Graphics device</label>
                  <select id="gpu"><option value="auto">Automatic</option></select>
                </div>
                <label class="switch"><input type="checkbox" id="tta"><span class="track"></span>
                  <span class="lbl">Careful mode<small>Runs the image eight ways and averages them. Roughly eight times slower for a small gain.</small></span></label>
                <div class="field">
                  <label>Presets</label>
                  <div class="preset-row" id="presetRow"><span class="mute" style="font-size:12px">None saved yet</span></div>
                  <button class="btn small" id="savePreset" style="margin-top:7px"><svg data-ico viewBox="0 0 24 24"><use href="#i-save"/></svg>Save these settings</button>
                </div>
              </div>
            </details>
          </div>

          <div class="dock-foot">
            <div class="run-state"><span id="runState">NO FILE SELECTED</span><span class="manual-tag">MANUAL START</span></div>
            <p id="runHint">Select images to unlock the controls. Nothing starts on its own.</p>
            <button class="btn go wide primary-action" id="startBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-sparkles"/></svg><span id="startLabel">Choose an image</span></button>
            <div class="row batch-actions">
              <button class="btn small grow" id="startAllBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-layers"/></svg>Run all staged</button>
              <button class="btn small stop grow" id="stopAllBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-stop"/></svg>Stop all</button>
            </div>
            <button class="btn quiet wide add-more" id="addImagesDock"><svg data-ico viewBox="0 0 24 24"><use href="#i-plus"/></svg>Add more images</button>
          </div>
        </aside>
      </div>

      <!-- console drawer lives over the studio -->
      <div id="console">
        <div id="consoleHead">
          <div class="grip"></div>
          <h3>Console</h3>
          <div class="filters" id="logFilters">
            <button data-f="info" class="on">app</button>
            <button data-f="engine" class="on">engine</button>
            <button data-f="cmd" class="on">commands</button>
            <button data-f="warn" class="on">warnings</button>
            <button data-f="error" class="on">errors</button>
          </div>
          <div class="end">
            <input type="text" id="logSearch" placeholder="Filter lines">
            <label class="switch" title="Follow new lines"><input type="checkbox" id="autoScroll" checked><span class="track"></span></label>
            <button class="btn ghost icon small" id="copyLog" title="Copy everything"><svg data-ico viewBox="0 0 24 24"><use href="#i-copy"/></svg></button>
            <button class="btn ghost icon small" id="dlLog" title="Download the log"><svg data-ico viewBox="0 0 24 24"><use href="#i-download"/></svg></button>
            <button class="btn ghost icon small" id="clearLog" title="Clear"><svg data-ico viewBox="0 0 24 24"><use href="#i-trash"/></svg></button>
            <button class="btn ghost icon small" id="closeConsole" title="Close"><svg data-ico viewBox="0 0 24 24"><use href="#i-x"/></svg></button>
          </div>
        </div>
        <div id="logBody"><div id="logEmpty">Waiting for the first line.</div></div>
      </div>
    </section>

    <!-- ================= MODELS ================= -->
    <section class="view" id="view-models">
      <div class="sheet"><div class="sheet-inner">
        <div class="page-head">
          <h1>What each model actually does</h1>
          <p>Real-ESRGAN is not one network. Each checkpoint below learned from a different kind of picture, and picking the wrong one is the single most common reason a result looks worse than the original.</p>
        </div>
        <div id="dossiers"></div>
        <div class="divider"></div>
        <h2 style="margin-bottom:10px">Adding more models</h2>
        <p class="dim">Drop any matching <code class="mono">name.param</code> and <code class="mono">name.bin</code> pair into the engine's models folder and restart Safelight. It appears in the list automatically with the settings you choose. The general-purpose v3 checkpoints from the Real-ESRGAN releases page are the usual additions.</p>
        <div class="row" style="margin-top:14px">
          <button class="btn" id="openEngineFolder"><svg data-ico viewBox="0 0 24 24"><use href="#i-folder"/></svg>Open the engine folder</button>
        </div>
      </div></div>
    </section>

    <!-- ================= LIBRARY ================= -->
    <section class="view" id="view-library">
      <div class="sheet"><div class="sheet-inner">
        <div class="page-head">
          <h1>Everything you have run</h1>
          <p>Totals carry across restarts. Files stay in the upscaled folder until you delete them yourself.</p>
        </div>
        <div class="figures" id="figures"></div>
        <div class="row" style="margin-bottom:16px">
          <button class="btn small" id="openOutputFolder"><svg data-ico viewBox="0 0 24 24"><use href="#i-folder"/></svg>Open the folder</button>
          <button class="btn small ghost" id="resetHistory">Reset the totals</button>
        </div>
        <div id="historyWrap"></div>
      </div></div>
    </section>

    <!-- ================= MACHINE ================= -->
    <section class="view" id="view-machine">
      <div class="sheet"><div class="sheet-inner">
        <div class="page-head">
          <h1>What is under the hood</h1>
          <p>Every number here is read live from this machine. If something is going wrong, the answer is usually on this page.</p>
        </div>
        <div id="machineBody" class="empty-note">Reading the machine.</div>
      </div></div>
    </section>

    <!-- ================= GUIDE ================= -->
    <section class="view" id="view-guide">
      <div class="sheet"><div class="sheet-inner narrow">
        <div class="page-head">
          <h1>Start here</h1>
          <p>A five minute read that will save you an hour of guessing. Nothing here assumes you have used an upscaler before.</p>
        </div>

        <div class="note" style="margin-bottom:28px"><b>The short version.</b> Drag a photo in, leave the model on Photograph, press Upscale, wait, drag the wipe handle across the result to see what changed, press Save.</div>

        <h2 style="margin-bottom:18px">How it works</h2>
        <div class="guide-step"><div class="n">1</div><div>
          <h3>Bring images in</h3>
          <p>Drag them onto the window, press Choose images, or copy an image anywhere on your computer and paste with Ctrl V. You can add a hundred at once; they queue up along the bottom strip.</p></div></div>
        <div class="guide-step"><div class="n">2</div><div>
          <h3>Pick the model that matches the picture</h3>
          <p>Photograph for anything shot with a camera. Illustration for drawings, anime and game art. The gentle variant when the image has to stay literally accurate, such as a document or a product listing. Running a drawing through the photo model sprinkles fake grain over flat colour; running a photo through the illustration model makes skin look like plastic.</p></div></div>
        <div class="guide-step"><div class="n">3</div><div>
          <h3>Choose how much bigger</h3>
          <p>4x is what these networks were trained for and where they look best. 2x and 3x are available on the fast illustration model. Anything above 4x runs the network more than once, which multiplies both the time and the invented detail, so treat 8x and beyond as an effect rather than a restoration.</p></div></div>
        <div class="guide-step"><div class="n">4</div><div>
          <h3>Watch it happen</h3>
          <p>The bar at the bottom of the frame is the real progress reported by the engine. Open the console from the rail to see the exact command line, the tile grid, and every line the engine prints. Nothing is hidden from you.</p></div></div>
        <div class="guide-step"><div class="n">5</div><div>
          <h3>Compare properly</h3>
          <p>Zoom to 1:1 first. A result always looks impressive when it is shrunk to fit the screen. Drag the amber handle across the frame to wipe between source and result, or hold the magnifier over an eye, a letterform, a leaf edge. That is where an upscaler either earns its keep or gives itself away.</p></div></div>

        <div class="divider"></div>
        <h2 style="margin-bottom:6px">Questions people ask</h2>
        <div class="faq">
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>Is any of this uploaded to a server?</summary>
            <div class="ans">No. The interface is a web page because that is a comfortable way to build a window, but the server is running on your own computer and the engine is a binary on your disk. Unplug your network and everything except the one-time engine download still works.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>It failed and said something about memory.</summary>
            <div class="ans">Your graphics card ran out of room. Open Advanced and set a tile size: 512 for an 8 GB card, 256 for 4 GB, 128 if it still fails. Tiling splits the picture into squares and processes them one at a time, so memory use stops depending on how big the image is. It is a little slower and, on rare occasions, leaves faint seams.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>Why does the result invent detail that was not there?</summary>
            <div class="ans">Because that is the job. The network was trained on millions of sharp images and learned what blurred things usually look like when sharp. It is making an educated guess, not recovering lost information. On faces and text this can go visibly wrong, which is why the gentle model exists. Never use an upscaled image as evidence of what something looked like.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>What is the self-test?</summary>
            <div class="ans">On startup Safelight upscales a 64 pixel test image end to end. If that works, the whole path from your disk through the graphics card and back is proven before you waste time on a real file. If it fails, the Machine page shows exactly what the engine printed.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>How long should one image take?</summary>
            <div class="ans">On a recent dedicated graphics card, a 1000 by 1000 pixel image at 4x takes a few seconds. On integrated graphics, expect closer to a minute. A working Vulkan device is required; without one, the engine will report an error. The Machine page shows which device was found.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>PNG, JPG or WEBP?</summary>
            <div class="ans">PNG for anything you will edit again or that has transparency; it is lossless and large. JPG when you need to send it somewhere and a few megabytes matter. WEBP is a good middle ground for the web but some older software still cannot open it.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>What is careful mode?</summary>
            <div class="ans">The engine processes eight flipped and rotated copies of your image and averages the results. It slightly reduces artefacts and takes roughly eight times as long. Worth it for a single hero image, never worth it for a batch.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>Some features say they need Pillow.</summary>
            <div class="ans">Pillow is a Python imaging library. Without it Safelight still upscales perfectly well, but it cannot resize to an exact width, sharpen afterwards, control JPEG quality, or chain passes for scales above 4x. Install it with <code class="mono">pip install pillow</code> and restart.</div></details>
          <details><summary><svg data-ico class="chev" viewBox="0 0 24 24"><use href="#i-chev"/></svg>Where do my files end up?</summary>
            <div class="ans">In the upscaled folder next to this script. The Folder button under the strip opens it. Clearing the strip does not delete finished results unless you turn that off in Settings.</div></details>
        </div>

        <div class="divider"></div>
        <h2 style="margin-bottom:14px">Keyboard</h2>
        <div class="keys">
          <div class="keyrow"><kbd>O</kbd> Open images</div>
          <div class="keyrow"><kbd>Ctrl</kbd><kbd>V</kbd> Paste an image</div>
          <div class="keyrow"><kbd>Enter</kbd> Upscale selected (outside controls)</div>
          <div class="keyrow"><kbd>Esc</kbd> Stop the current job</div>
          <div class="keyrow"><kbd>[</kbd><kbd>]</kbd> Previous and next image</div>
          <div class="keyrow"><kbd>F</kbd> Fit to the frame</div>
          <div class="keyrow"><kbd>1</kbd> Actual pixels</div>
          <div class="keyrow"><kbd>+</kbd><kbd>-</kbd> Zoom</div>
          <div class="keyrow"><kbd>M</kbd> Magnifier</div>
          <div class="keyrow"><kbd>C</kbd> Cycle compare modes</div>
          <div class="keyrow"><kbd>S</kbd> Save the result</div>
          <div class="keyrow"><kbd>`</kbd> Console</div>
          <div class="keyrow"><kbd>Ctrl</kbd><kbd>K</kbd> Command palette</div>
          <div class="keyrow"><kbd>Del</kbd> Remove from the strip</div>
        </div>

        <div class="divider"></div>
        <h2 style="margin-bottom:10px">Words you will see</h2>
        <table class="table">
          <tbody>
            <tr><td><b>Tile</b></td><td>A square chunk the image is cut into so it fits in video memory.</td></tr>
            <tr><td><b>Pass</b></td><td>One complete run of the network. Scales above the model's native 4x need more than one.</td></tr>
            <tr><td><b>Vulkan</b></td><td>The graphics interface the engine uses to talk to your card. No Vulkan means no acceleration.</td></tr>
            <tr><td><b>Checkpoint</b></td><td>The trained weights. What people usually mean by "a model".</td></tr>
            <tr><td><b>Artefact</b></td><td>Something the network added that was not in the original. Waxy skin, doubled edges, invented letters.</td></tr>
            <tr><td><b>MP</b></td><td>Megapixels. A 4000 by 3000 image is 12 MP.</td></tr>
          </tbody>
        </table>
      </div></div>
    </section>

    <!-- ================= SETTINGS ================= -->
    <section class="view" id="view-settings">
      <div class="sheet"><div class="sheet-inner narrow">
        <div class="page-head"><h1>Settings</h1><p>Saved to disk and restored the next time you open Safelight.</p></div>

        <h2 style="margin-bottom:14px">Appearance · true black</h2>
        <p class="dim" style="font-size:12px;margin-bottom:16px">All palettes use pure black backgrounds and dark surfaces. Only accent colors change.</p>
        <div class="field" style="margin-bottom:16px">
          <label>Palette</label>
          <div class="segmented" id="themeSeg">
            <button data-theme="amoled" class="on">AMOLED</button>
            <button data-theme="safelight">Amber</button>
            <button data-theme="ember">Ember</button>
            <button data-theme="ultraviolet">Violet</button>
            <button data-theme="graphite">Mono</button>
          </div>
        </div>
        <label class="switch" style="margin-bottom:10px"><input type="checkbox" id="setMotion"><span class="track"></span>
          <span class="lbl">Reduce motion<small>Turns off every animation and transition.</small></span></label>
        <label class="switch" style="margin-bottom:10px"><input type="checkbox" id="setSound"><span class="track"></span>
          <span class="lbl">Sound when a job finishes<small>A single soft tone. Off by default.</small></span></label>

        <div class="divider"></div>
        <h2 style="margin-bottom:14px">Files</h2>
        <label class="switch" style="margin-bottom:14px"><input type="checkbox" id="setKeep" checked><span class="track"></span>
          <span class="lbl">Keep results after clearing the strip<small>When off, clearing also deletes the upscaled files from disk.</small></span></label>
        <label class="switch" style="margin-bottom:14px"><input type="checkbox" id="autoModel" checked><span class="track"></span>
          <span class="lbl">Smart model suggestions<small>Suggests photo/anime/denoise models from the filename. You can always override it.</small></span></label>
        <div class="field" style="margin-bottom:14px"><label>Engine thread profile</label>
          <select id="threadMode"><option value="1:2:2">Balanced · 1:2:2</option><option value="2:2:2">Fast · 2:2:2</option><option value="2:4:2">GPU-heavy · 2:4:2</option></select>
        </div>
        <div class="row wrap" style="margin-bottom:6px">
          <button class="btn small" data-folder="output"><svg data-ico viewBox="0 0 24 24"><use href="#i-folder"/></svg>Upscaled</button>
          <button class="btn small" data-folder="source"><svg data-ico viewBox="0 0 24 24"><use href="#i-image"/></svg>Sources</button>
          <button class="btn small" data-folder="engine"><svg data-ico viewBox="0 0 24 24"><use href="#i-machine"/></svg>Engine</button>
          <button class="btn small" data-folder="data"><svg data-ico viewBox="0 0 24 24"><use href="#i-library"/></svg>All data</button>
        </div>

        <div class="divider"></div>
        <h2 style="margin-bottom:10px">Session</h2>
        <div class="row wrap">
          <button class="btn small" id="restartTour"><svg data-ico viewBox="0 0 24 24"><use href="#i-info"/></svg>Replay walkthrough</button>
          <button class="btn small" id="dlLog2"><svg data-ico viewBox="0 0 24 24"><use href="#i-download"/></svg>Download the log</button>
          <button class="btn small stop" id="quitBtn2"><svg data-ico viewBox="0 0 24 24"><use href="#i-power"/></svg>Shut down</button>
        </div>
        <p class="mute" style="margin-top:16px;font-size:12px">Safelight <span id="verFoot">2.0</span>. Real-ESRGAN was created by Xintao Wang and colleagues and is used here under its BSD-3 licence. The engine binary is the ncnn-vulkan build.</p>
      </div></div>
    </section>
  </div>
</div>

<!-- ================= OVERLAYS ================= -->
<input type="file" id="fileInput" accept="image/*,.png,.jpg,.jpeg,.webp,.bmp,.tif,.tiff" multiple hidden>
<div id="toasts" aria-live="polite"></div>

<div id="scrim"><div class="modal" id="modal">
  <header><h2 id="modalTitle">Title</h2><button class="close" id="modalClose" aria-label="Close dialog"><svg data-ico viewBox="0 0 24 24"><use href="#i-x"/></svg></button></header>
  <div class="content" id="modalBody"></div>
  <footer id="modalFoot"></footer>
</div></div>

<div id="palette">
  <input type="text" id="palInput" placeholder="Type a command" autocomplete="off">
  <div id="palResults"></div>
</div>

<div id="tour">
  <div id="tourHole"></div>
  <div id="tourCard">
    <h3 id="tourTitle"></h3><p id="tourText"></p>
    <div class="foot">
      <div class="dots" id="tourDots"></div>
      <button class="btn small ghost" id="tourSkip">Skip</button>
      <button class="btn small go" id="tourNext">Next</button>
    </div>
  </div>
</div>

<script>
/* =====================================================================
   SAFELIGHT front end
   Sections: 1 state  2 plumbing  3 dock  4 strip  5 viewer  6 actions
             7 console  8 pages  9 palette + tour  10 keyboard  11 boot
   ===================================================================== */
(function(){
"use strict";

/* ---------------------------------------------------------------- 1 state */
const $  = (s,r)=> (r||document).querySelector(s);
const $$ = (s,r)=> Array.from((r||document).querySelectorAll(s));

let S = {engine:{status:"checking",message:"Starting"},jobs:[],settings:{},presets:[],
         stats:{},history:[],capabilities:{pillow:false,scales:[2,3,4]},queue:0};
let selected = null;
let logLines = [];
let logFilters = {info:true,ok:true,engine:true,cmd:true,warn:true,error:true};
let opts = {model:null,scale:4,format:"png",tile:0,gpu:"auto",tta:false,
            sharpen:0,jpeg_quality:92,target_mode:"scale",target_value:2048};
let compareMode = "slide";
let stripKey = "", stageKey = "", errorsShown = {}, warnedSelfTest = false;

/* ------------------------------------------------------------ 2 plumbing */
function api(path, body){
  const init = body === undefined
    ? {} : {method:"POST", headers:{"Content-Type":"application/json"},
            body: JSON.stringify(body)};
  return fetch(path, init).then(r=> r.ok ? r.json() : r.json().catch(()=>({error:r.statusText}))
    .then(e=>{ throw new Error(e.error || ("Request failed: "+r.status)); }));
}
function fmtBytes(n){
  if(!n && n!==0) return "-";
  if(n < 1024) return n + " B";
  const u = ["KB","MB","GB"]; let i = -1;
  do { n /= 1024; i++; } while(n >= 1024 && i < 2);
  return (n < 10 ? n.toFixed(1) : Math.round(n)) + " " + u[i];
}
function fmtDims(d){ return d ? d[0].toLocaleString() + " x " + d[1].toLocaleString() : "unknown size"; }
function fmtMP(d){ return d ? (d[0]*d[1]/1e6).toFixed(d[0]*d[1] < 1e6 ? 2 : 1) + " MP" : "-"; }
function fmtClock(ts){
  const d = new Date(ts*1000);
  return String(d.getHours()).padStart(2,"0")+":"+String(d.getMinutes()).padStart(2,"0")
       + ":"+String(d.getSeconds()).padStart(2,"0");
}
function fmtAgo(ts){
  const s = Math.max(0, Date.now()/1000 - ts);
  if(s < 60) return "just now";
  if(s < 3600) return Math.round(s/60) + " min ago";
  if(s < 86400) return Math.round(s/3600) + " h ago";
  return Math.round(s/86400) + " d ago";
}
function fmtDuration(sec){
  if(sec < 60) return sec + "s";
  const m = Math.floor(sec/60);
  if(m < 60) return m + "m " + (sec%60) + "s";
  return Math.floor(m/60) + "h " + (m%60) + "m";
}
function esc(s){ return String(s == null ? "" : s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }

/* toasts ------------------------------------------------------------- */
const ICONS = {ok:"#i-check", warn:"#i-alert", bad:"#i-alert", info:"#i-info"};
function toast(title, msg, kind){
  kind = kind || "info";
  const el = document.createElement("div");
  el.className = "toast " + kind;
  el.innerHTML = '<svg data-ico class="ico" viewBox="0 0 24 24"><use href="'
    + (ICONS[kind]||ICONS.info) + '"/></svg><div><b>' + esc(title) + '</b>'
    + (msg ? '<p>' + esc(msg) + '</p>' : '') + '</div><button class="close" aria-label="Dismiss notification"><svg data-ico viewBox="0 0 24 24"><use href="#i-x"/></svg></button>';
  const kill = ()=>{ el.classList.add("out"); setTimeout(()=> el.remove(), 220); };
  el.querySelector(".close").onclick = kill;
  $("#toasts").appendChild(el);
  setTimeout(kill, kind === "bad" ? 9000 : 5000);
  return el;
}

/* a single soft tone, only when the person asked for it ---------------- */
let audioCtx = null;
function ping(){
  if(!S.settings.sound) return;
  try{
    audioCtx = audioCtx || new (window.AudioContext||window.webkitAudioContext)();
    const o = audioCtx.createOscillator(), g = audioCtx.createGain();
    o.type = "sine"; o.frequency.value = 660;
    g.gain.setValueAtTime(0.0001, audioCtx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.09, audioCtx.currentTime + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + 0.5);
    o.connect(g); g.connect(audioCtx.destination);
    o.start(); o.stop(audioCtx.currentTime + 0.52);
  }catch(e){}
}

/* modal --------------------------------------------------------------- */
function openModal(title, html, buttons){
  $("#modalTitle").textContent = title;
  $("#modalBody").innerHTML = html;
  const foot = $("#modalFoot"); foot.innerHTML = "";
  (buttons || [{label:"Close"}]).forEach(b=>{
    const el = document.createElement("button");
    el.className = "btn small " + (b.kind || "");
    el.textContent = b.label;
    el.onclick = ()=>{ if(b.act) b.act(); if(b.keep !== true) closeModal(); };
    foot.appendChild(el);
  });
  $("#scrim").classList.add("on");
}
function closeModal(){ $("#scrim").classList.remove("on"); }
$("#modalClose").onclick = closeModal;
$("#scrim").onclick = e=>{ if(e.target.id === "scrim") closeModal(); };

/* live connection ------------------------------------------------------ */
let es = null, pollTimer = null;
function connect(){
  try{
    es = new EventSource("/api/events");
    es.onmessage = e=>{
      let m; try{ m = JSON.parse(e.data); }catch(err){ return; }
      handleEvent(m.kind, m.data);
    };
    es.onerror = ()=>{
      if(!pollTimer){
        pollTimer = setInterval(()=> api("/api/state").then(applyState).catch(()=>{}), 1500);
      }
    };
    es.onopen = ()=>{ if(pollTimer){ clearInterval(pollTimer); pollTimer = null; } };
  }catch(err){
    pollTimer = setInterval(()=> api("/api/state").then(applyState).catch(()=>{}), 1500);
  }
}
function handleEvent(kind, data){
  if(kind === "hello"){ applyState(data); loadLog(); return; }
  if(kind === "resync"){ api("/api/state").then(applyState); loadLog(); return; }
  if(kind === "log"){ addLog(data); return; }
  if(kind === "engine"){ S.engine = data; renderEngine(); renderModelList(); return; }
  if(kind === "stats"){ S.stats = data; renderFigures(); return; }
  if(kind === "queue"){ S.queue = data.remaining; renderTop(); return; }
  if(kind === "removed"){ S.jobs = S.jobs.filter(j=> j.id !== data.id); renderAll(); return; }
  if(kind === "cleared"){ api("/api/state").then(applyState); return; }
  if(kind === "log-cleared"){ logLines = []; renderLog(); return; }
  if(kind === "job"){
    const i = S.jobs.findIndex(j=> j.id === data.id);
    const was = i >= 0 ? S.jobs[i].status : null;
    if(i >= 0) S.jobs[i] = data; else S.jobs.push(data);
    if(was !== "done" && data.status === "done"){
      ping();
      toast("Finished", data.name + " came out at " + fmtDims(data.out_dims)
        + " in " + data.seconds + "s", "ok");
      if(!selected || selected === data.id) selected = data.id;
    }
    if(data.status === "error" && !errorsShown[data.id + data.error]){
      errorsShown[data.id + data.error] = 1;
      toast("That one did not work", data.error, "bad");
    }
    renderAll();
  }
}
function applyState(st){
  S = Object.assign(S, st);
  if(!opts.model || !(S.engine.models||[]).some(m=> m.id === opts.model)){
    opts.model = (S.settings && S.settings.model) || ((S.engine.models||[])[0]||{}).id || null;
  }
  applySettings();
  renderAll();
  renderEngine();
  renderModelList();
  renderPresets();
  renderFigures();
  renderDossiers();
}
function applySettings(){
  const s = S.settings || {};
  document.documentElement.dataset.theme = s.theme || "amoled";
  document.documentElement.dataset.motion = s.reduce_motion ? "off" : "on";
  $$("#themeSeg button").forEach(b=> b.classList.toggle("on", b.dataset.theme === (s.theme||"amoled")));
  $("#setMotion").checked = !!s.reduce_motion;
  $("#setSound").checked = !!s.sound;
  $("#setKeep").checked = s.keep_source !== false;
  if(s.format){ opts.format = s.format; }
  if(s.scale){ opts.scale = s.scale; }
  if(s.tile !== undefined){ opts.tile = s.tile; $("#tile").value = String(s.tile); }
  if(s.jpeg_quality){ opts.jpeg_quality = s.jpeg_quality; $("#quality").value = s.jpeg_quality; }
  if(s.sharpen !== undefined){ opts.sharpen = s.sharpen; $("#sharpen").value = s.sharpen; }
  opts.model = opts.model && (S.engine.models||[]).some(m=>m.id === opts.model)
    ? opts.model : (s.model || ((S.engine.models||[])[0]||{}).id || null);
  opts.target_mode = s.target_mode || "scale";
  opts.target_value = s.target_value || 2048;
  $("#targetMode").value = opts.target_mode;
  $("#targetValue").value = opts.target_value;
  $("#targetValField").style.display = opts.target_mode === "scale" ? "none" : "";
  $("#gpu").value = s.gpu || "auto";
  $("#tta").checked = !!s.tta;
  opts.threads = s.threads || "1:2:2";
  $("#autoModel").checked = s.auto_model !== false;
  if($("#threadMode")) $("#threadMode").value = s.threads || "1:2:2";
  $$("#formatSeg button").forEach(b=> b.classList.toggle("on", b.dataset.fmt === opts.format));
  $("#qualityField").style.display = opts.format === "png" ? "none" : "";
  $("#quality").disabled = !S.capabilities.pillow;
  $("#sharpen").disabled = !S.capabilities.pillow;
  $("#targetMode").disabled = !S.capabilities.pillow;
  if(!S.capabilities.pillow && opts.target_mode !== "scale"){
    opts.target_mode = "scale";
    $("#targetMode").value = "scale";
    $("#targetValField").style.display = "none";
  }
  $("#maxMb").textContent = (S.capabilities && S.capabilities.max_upload_mb) || 256;
  $("#verTag").textContent = "v" + (S.version || "2.0");
  $("#verFoot").textContent = S.version || "2.0";
  syncRanges();
}
function saveSettings(patch){
  S.settings = Object.assign(S.settings || {}, patch);
  applySettings();
  api("/api/settings", {settings: patch}).catch(()=>{});
}

/* ------------------------------------------------------------- 3 the dock */
function renderEngine(){
  const e = S.engine || {}, lamp = $("#lamp"), dot = $("#engineReadout .dot");
  const busy = ["checking","downloading","extracting","probing"].includes(e.status);
  lamp.dataset.state = e.status === "ready" ? "ok" : e.status === "error" ? "error" : "busy";
  dot.className = "dot " + (e.status === "ready" ? "ok" : e.status === "error" ? "bad" : "warn");
  $("#engineText").textContent = e.status === "downloading"
    ? (e.message + " " + (e.progress||0) + "%") : (e.message || e.status);
  if(e.selftest && e.selftest.ok === false && !warnedSelfTest){
    warnedSelfTest = true;
    dot.className = "dot warn";
    toast("The engine self-test did not pass",
      "A test image failed to go through. Real images will probably fail the same way. "
      + "The Machine page has the detail.", "warn");
  }
  const gpus = e.gpus || [];
  $("#gpuReadout").style.display = gpus.length ? "" : "none";
  if(gpus.length) $("#gpuText").textContent = gpus[0].name
    + (gpus.length > 1 ? " +" + (gpus.length-1) : "");
  const sel = $("#gpu");
  if(sel.options.length <= 1 && gpus.length){
    gpus.forEach(g=>{
      const o = document.createElement("option");
      o.value = String(g.index); o.textContent = g.index + ": " + g.name;
      sel.appendChild(o);
    });
  }
  const requestedGpu = S.settings.gpu || "auto";
  if(requestedGpu !== "auto" && !gpus.some(g=>String(g.index) === String(requestedGpu))){
    sel.value = "auto";
    if(S.settings.gpu !== "auto"){
      saveSettings({gpu:"auto"});
      toast("Saved GPU is unavailable", "Safelight switched to automatic GPU selection.", "warn");
    }
  } else {
    sel.value = requestedGpu;
  }
  renderTop();
}
function renderTop(){
  const q = S.queue || 0;
  $("#queueReadout").style.display = q > 0 ? "" : "none";
  $("#queueText").textContent = q + " waiting";
  const running = S.jobs.some(j=> j.status === "processing" || j.status === "queued");
  $("#consoleToggle").classList.toggle("busy", running);
}

const GLYPH = {photo:"#i-camera", art:"#i-pen", other:"#i-layers"};
function renderModelList(){
  const models = S.engine.models || [], wrap = $("#modelList");
  if(!models.length){ wrap.innerHTML = '<div class="mute" style="font-size:12px">'
    + 'Waiting for the engine.</div>'; return; }
  if(!opts.model) opts.model = models[0].id;
  wrap.innerHTML = "";
  models.forEach(m=>{
    const b = document.createElement("button");
    b.className = "spec" + (m.id === opts.model ? " on" : "");
    b.innerHTML = '<span class="glyph"><svg data-ico viewBox="0 0 24 24"><use href="'
      + (GLYPH[m.family]||GLYPH.other) + '"/></svg></span>'
      + '<span class="txt"><b>' + esc(m.name) + '</b><small>' + esc(m.blurb) + '</small></span>'
      + '<span class="scales">' + m.scales.map(s=> s+"x").join(" ") + '</span>';
    b.onclick = ()=>{
      opts.model = m.id; saveSettings({model:m.id});
      renderModelList(); renderLadder(); renderProjection();
    };
    wrap.appendChild(b);
  });
  renderLadder();
}

function currentModel(){
  return (S.engine.models||[]).find(m=> m.id === opts.model) || null;
}
function suggestModelFor(job){
  if(!job || !S.settings.auto_model) return;
  const models = S.engine.models || [];
  const name = (job.name||"").toLowerCase();
  const art = /anime|manga|comic|cartoon|illustration|sprite|drawing|lineart/.test(name);
  const noisy = /noisy|grain|low.?light|denois(e|ing)|heavy.?compression|compressed/.test(name);
  let preferred = art ? "realesrgan-x4plus-anime" : noisy ? "realesr-general-wdn-x4v3" : "realesrgan-x4plus";
  if(!models.some(m=>m.id===preferred)) preferred = models[0] && models[0].id;
  if(preferred && preferred !== opts.model){
    opts.model = preferred; renderModelList(); renderLadder();
  }
}
function renderLadder(){
  const m = currentModel(), wrap = $("#ladder");
  const allowed = S.capabilities.pillow
    ? [2,3,4,6,8,12,16] : ((m && m.scales) || []);
  const shown = [2,3,4,6,8,12,16].filter(s=>allowed.includes(s));
  if(!shown.length){ wrap.innerHTML = '<span class="mute">No compatible scales</span>'; return; }
  if(!shown.includes(opts.scale)) opts.scale = shown.includes(4) ? 4 : shown[shown.length-1];
  wrap.innerHTML = "";
  shown.forEach(s=>{
    const native = m && m.scales.includes(s);
    const b = document.createElement("button");
    b.className = "rung" + (s === opts.scale ? " on" : "");
    b.innerHTML = "<b>" + s + "x</b><small>" + (native ? "native" :
      (m && s < Math.max(...m.scales) ? "resized" : "chained")) + "</small>";
    b.title = native ? "The model produces this directly"
      : "Runs the model more than once, then resizes to land exactly on " + s + "x";
    b.onclick = ()=>{ opts.scale = s; saveSettings({scale:s}); renderLadder(); renderProjection(); };
    wrap.appendChild(b);
  });
  renderProjection();
}

function estimatePasses(native, target){
  native = [...new Set((native || []).map(Number).filter(x=>x >= 2))].sort((a,b)=>a-b);
  if(!native.length) return [];
  target = Math.max(2, Math.ceil(Number(target) || 2));
  let frontier = new Map([[1, []]]);
  for(let depth=0; depth<16; depth++){
    const next = new Map(), found = [];
    for(const [product, path] of frontier){
      for(const factor of native){
        const reached = product * factor, candidate = path.concat(factor);
        if(reached >= target) found.push({reached, path:candidate});
        else if(!next.has(reached)) next.set(reached, candidate);
      }
    }
    if(found.length){
      found.sort((a,b)=>a.reached-b.reached);
      return found[0].path;
    }
    frontier = next;
    if(!frontier.size) break;
  }
  return [];
}
function renderProjection(){
  const j = S.jobs.find(x=> x.id === selected);
  const box = $("#projection"), m = currentModel();
  box.classList.remove("warn");
  if(!j || !j.src_dims){
    $("#projFrom").textContent = "-"; $("#projTo").textContent = "-";
    $("#projSub").textContent = "Select an image to see what comes out.";
    return;
  }
  let w = j.src_dims[0], h = j.src_dims[1], nw, nh, note = "";
  if(opts.target_mode === "scale"){
    nw = w * opts.scale; nh = h * opts.scale;
  } else {
    const v = opts.target_value;
    if(opts.target_mode === "width"){ nw = v; nh = Math.round(h*v/w); }
    else if(opts.target_mode === "height"){ nh = v; nw = Math.round(w*v/h); }
    else if(w >= h){ nw = v; nh = Math.round(h*v/w); }
    else { nh = v; nw = Math.round(w*v/h); }
    note = "Exact target determines how many model passes run. ";
  }
  $("#projFrom").textContent = w.toLocaleString() + " x " + h.toLocaleString();
  $("#projTo").textContent = nw.toLocaleString() + " x " + nh.toLocaleString();
  const mp = nw*nh/1e6;
  const rough = Math.round(nw*nh*(opts.format === "png" ? 2.1 : opts.format === "webp" ? 0.42 : 0.48));
  let sub = note + mp.toFixed(1) + " MP, roughly " + fmtBytes(rough) + " as "
    + opts.format.toUpperCase() + ".";
  if(m){
    const wanted = opts.target_mode === "scale" ? opts.scale
      : Math.max(2, Math.ceil(Math.max(nw / w, nh / h)));
    const plan = estimatePasses(m.scales || [], wanted);
    if(plan.length){
      const reached = plan.reduce((a,b)=>a*b,1);
      sub += " " + m.name + " uses " + plan.length + " AI pass"
        + (plan.length === 1 ? "" : "es") + " (" + plan.join(" × ") + ").";
      if(reached !== wanted) sub += " A final resample lands on the exact requested size.";
      if(plan.length > 2 || reached > wanted) box.classList.add("warn");
    }
  }
  if(mp > 250){ sub += " This exceeds the 250 MP output limit."; box.classList.add("warn"); }
  else if(mp > 120){ sub += " That is very large and may take a long time."; box.classList.add("warn"); }
  $("#projSub").textContent = sub;
}

function syncRanges(){
  $$("input[type=range]").forEach(r=>{
    const pct = (r.value - r.min) / (r.max - r.min) * 100;
    r.style.setProperty("--fill", pct + "%");
  });
  $("#qualityVal").textContent = $("#quality").value;
  const sv = +$("#sharpen").value;
  $("#sharpVal").textContent = sv ? sv + "%" : "off";
  $("#targetValLabel").textContent = (+$("#targetValue").value).toLocaleString();
  const t = $("#tile").value;
  $("#tileNote").textContent = t === "0" ? "automatic" : t + " px";
}

/* ------------------------------------------------------------ 4 the strip */
function statusLine(j){
  switch(j.status){
    case "ready":      return ["Ready", ""];
    case "queued":     return ["Waiting", "run"];
    case "processing": return [(j.progress||0) + "%", "run"];
    case "done":       return [fmtDims(j.out_dims), "ok"];
    case "error":      return ["Failed", "bad"];
    case "cancelled":  return ["Stopped", "bad"];
  }
  return ["", ""];
}
function thumbFor(j){
  if(j.status === "done" && j.out_thumb) return "/files/thumb/" + encodeURIComponent(j.out_thumb);
  if(j.status === "done" && j.out_name) return "/files/output/" + encodeURIComponent(j.out_name);
  if(j.thumb) return "/files/thumb/" + encodeURIComponent(j.thumb);
  return "/files/source/" + encodeURIComponent(j.stored);
}
function renderStrip(){
  const key = JSON.stringify(S.jobs.map(j=> [j.id, j.status, j.progress, j.out_thumb])) + selected;
  if(key === stripKey) return;
  stripKey = key;
  const strip = $("#strip");
  strip.innerHTML = "";
  S.jobs.forEach(j=>{
    const [txt, cls] = statusLine(j);
    const el = document.createElement("div");
    el.className = "frame" + (j.id === selected ? " sel" : "") + (j.status === "done" ? " done" : "");
    el.tabIndex = 0;
    const pct = j.status === "processing" ? j.progress : j.status === "done" ? 100 : 0;
    el.innerHTML =
      '<img class="shot" src="' + thumbFor(j) + '" alt="" loading="lazy">'
      + (j.status === "done" ? '<span class="badge">' + j.scale + 'x</span>' : '')
      + '<div class="bar"><i style="width:' + pct + '%"></i></div>'
      + '<div class="info"><b title="' + esc(j.name) + '">' + esc(j.name) + '</b>'
      + '<small class="' + cls + '">' + esc(txt) + '</small></div>'
      + '<button class="kill" title="Remove image" aria-label="Remove image"><svg data-ico viewBox="0 0 24 24"><use href="#i-x"/></svg></button>';
    el.onclick = ev=>{ if(ev.target.classList.contains("kill")) return; select(j.id); };
    el.onkeydown = ev=>{ if(ev.key === "Enter") select(j.id); };
    el.querySelector(".kill").onclick = ev=>{
      ev.stopPropagation();
      api("/api/remove", {id:j.id}).catch(()=>{});
    };
    strip.appendChild(el);
  });
  const add = document.createElement("button");
  add.className = "add-frame";
  add.innerHTML = '<svg data-ico viewBox="0 0 24 24"><use href="#i-plus"/></svg>Add';
  add.onclick = ()=> $("#fileInput").click();
  strip.appendChild(add);
  const sel = strip.querySelector(".frame.sel");
  if(sel) sel.scrollIntoView({block:"nearest", inline:"nearest"});
}
function select(id){
  selected = id;
  suggestModelFor(S.jobs.find(x=>x.id===id)); stripKey = ""; stageKey = "";
  renderAll(); renderProjection();
}
function neighbour(dir){
  if(!S.jobs.length) return;
  const i = S.jobs.findIndex(j=> j.id === selected);
  const n = Math.max(0, Math.min(S.jobs.length-1, (i < 0 ? 0 : i) + dir));
  select(S.jobs[n].id);
}

/* ------------------------------------------------------------- 5 the view */
const V = {z:1, x:0, y:0, fit:true, w:0, h:0, split:.5, crisp:false};
const table = $("#table");
const imgBefore = $("#imgBefore"), imgAfter = $("#imgAfter");
const beforePlate = $("#beforePlate"), afterPlate = $("#afterPlate");

function renderStage(){
  const j = S.jobs.find(x=> x.id === selected);
  $("#empty").classList.toggle("hidden", !!j);
  $("#compareModes").style.display = j && j.status === "done" ? "" : "none";
  $("#loupeBtn").style.display = j && j.status === "done" ? "" : "none";
  if(!j){
    $("#stName").textContent = "Nothing loaded";
    $("#stInfo").textContent = "Drop an image anywhere to begin";
    $("#dlBtn").style.display = "none"; $("#cancelBtn").style.display = "none";
    $("#working").classList.remove("on");
    $("#handle").style.display = "none";
    $("#tagBefore").style.display = $("#tagAfter").style.display = "none";
    imgBefore.removeAttribute("src"); imgAfter.removeAttribute("src");
    return;
  }
  const done = j.status === "done";
  const busy = j.status === "processing" || j.status === "queued";
  $("#stName").textContent = j.name;
  $("#stInfo").textContent = done
    ? fmtDims(j.src_dims) + "  to  " + fmtDims(j.out_dims) + "   ·   "
      + fmtBytes(j.src_size) + " to " + fmtBytes(j.out_size) + "   ·   "
      + j.seconds + "s on " + (j.model_name || j.model)
    : fmtDims(j.src_dims) + "   ·   " + fmtBytes(j.src_size) + "   ·   "
      + (j.status === "ready" ? "Ready for your settings" : fmtMP(j.src_dims));
  $("#dlBtn").style.display = done ? "" : "none";
  $("#cancelBtn").style.display = busy ? "" : "none";

  const w = $("#working");
  w.classList.toggle("on", busy);
  if(busy){
    const queued = j.status === "queued";
    $("#workTitle").textContent = queued ? "Waiting in line" : "Upscaling";
    $("#workSub").textContent = j.stage || "";
    $("#workPct").textContent = queued ? "" : (j.progress||0) + "%";
    $("#workBar").style.width = (queued ? 100 : (j.progress||0)) + "%";
    $("#workBar").parentNode.classList.toggle("indet", queued);
    $("#workLine").textContent = j.command || "";
  }

  const key = j.id + ":" + j.status + ":" + (j.out_name||"");
  if(key === stageKey) return;
  stageKey = key;

  // TIFF, HEIF and JXL are not consistently supported by browsers. Only the
  // preview uses a small JPEG; the engine still receives the full input.
  const canDisplay = /\.(png|jpe?g|webp|gif|bmp|avif)$/i.test(j.stored);
  const sourcePreview = !canDisplay && j.thumb
    ? "/files/thumb/" + encodeURIComponent(j.thumb)
    : "/files/source/" + encodeURIComponent(j.stored);
  imgBefore.src = sourcePreview + "?v=" + (j.created||Date.now());
  if(!canDisplay && j.thumb) $("#stInfo").textContent += " · preview shown for this format";
  if(done && j.out_name){
    imgAfter.src = "/files/output/" + encodeURIComponent(j.out_name) + "?v=" + (j.finished||Date.now());
    $("#tagBefore").style.display = $("#tagAfter").style.display = "";
    V.w = (j.out_dims||j.src_dims||[1000,1000])[0];
    V.h = (j.out_dims||j.src_dims||[1000,1000])[1];
  } else {
    imgAfter.removeAttribute("src");
    $("#handle").style.display = "none";
    $("#tagBefore").style.display = $("#tagAfter").style.display = "none";
    V.w = (j.src_dims||[1000,1000])[0];
    V.h = (j.src_dims||[1000,1000])[1];
  }
  afterPlate.style.display = done ? "" : "none";
  V.split = .5;
  setCompare(done ? compareMode : "before");
  fitView();
}

function layout(){
  if(!V.w) return;
  [imgBefore, imgAfter].forEach(im=>{
    im.style.width = V.w + "px"; im.style.height = V.h + "px";
    im.classList.toggle("crisp", V.z >= 2.6);
  });
  const t = "translate(" + V.x + "px," + V.y + "px) scale(" + V.z + ")";
  beforePlate.style.transform = t; afterPlate.style.transform = t;
  $("#zoomRead").textContent = V.fit ? "Fit " + Math.round(V.z*100) + "%"
                                     : Math.round(V.z*100) + "%";
  applyCompare();
}
function fitView(){
  const r = table.getBoundingClientRect();
  if(!V.w || !r.width) return;
  V.z = Math.min(r.width/V.w, (r.height-20)/V.h) * .92;
  V.x = (r.width - V.w*V.z)/2; V.y = (r.height - V.h*V.z)/2;
  V.fit = true; layout();
}
function zoomAt(f, cx, cy){
  const nz = Math.min(24, Math.max(.02, V.z*f));
  V.x = cx - (cx - V.x)*(nz/V.z);
  V.y = cy - (cy - V.y)*(nz/V.z);
  V.z = nz; V.fit = false; layout();
}
function centerZoom(f){ const r = table.getBoundingClientRect(); zoomAt(f, r.width/2, r.height/2); }
function zoomTo(z){
  const r = table.getBoundingClientRect();
  zoomAt(z/V.z, r.width/2, r.height/2);
}
$("#zIn").onclick = ()=> centerZoom(1.4);
$("#zOut").onclick = ()=> centerZoom(1/1.4);
$("#zFit").onclick = fitView;
$("#z100").onclick = ()=> zoomTo(1);
window.addEventListener("resize", ()=>{ if(V.fit) fitView(); else layout(); });
table.addEventListener("wheel", e=>{
  e.preventDefault();
  const r = table.getBoundingClientRect();
  zoomAt(e.deltaY < 0 ? 1.13 : 1/1.13, e.clientX - r.left, e.clientY - r.top);
}, {passive:false});

let pan = null;
table.addEventListener("pointerdown", e=>{
  if(e.target.closest("#handle") || e.target.closest("#zoomBar")
     || e.target.closest("#empty") || e.target.closest("#working")) return;
  pan = {x:e.clientX, y:e.clientY, ox:V.x, oy:V.y};
  table.classList.add("grabbing");
  try{ table.setPointerCapture(e.pointerId); }catch(err){}
});
table.addEventListener("pointermove", e=>{
  if(pan){
    V.x = pan.ox + (e.clientX - pan.x); V.y = pan.oy + (e.clientY - pan.y);
    V.fit = false; layout();
  }
  if(loupeOn) moveLoupe(e);
});
table.addEventListener("pointerup", ()=>{ pan = null; table.classList.remove("grabbing"); });
table.addEventListener("pointerleave", ()=>{ pan = null; table.classList.remove("grabbing"); });
table.addEventListener("dblclick", fitView);

/* compare modes -------------------------------------------------------- */
function setCompare(mode){
  compareMode = mode;
  const effective = mode;
  $$("#compareModes button").forEach(b=> b.classList.toggle("on", b.dataset.cmp === effective));
  table.dataset.cmp = effective;
  applyCompare();
}
let blinkTimer = null;
function applyCompare(){
  const mode = table.dataset.cmp || "slide";
  const r = table.getBoundingClientRect();
  const imageLeft = V.x;
  const imageWidth = V.w * V.z;
  // The old implementation measured the wipe from the whole table while the
  // image itself was centered/zoomed. That made the handle drift away from
  // the actual image. The wipe is now expressed in image-local coordinates.
  const x = imageLeft + imageWidth * V.split;
  const handle = $("#handle");
  const hasAfter = !!imgAfter.getAttribute("src");
  if(blinkTimer){ clearInterval(blinkTimer); blinkTimer = null; }
  handle.style.display = (mode === "slide" || mode === "fade") && hasAfter ? "" : "none";
  handle.style.left = x + "px";
  handle.setAttribute("aria-valuenow", Math.round(V.split*100));
  $("#tagBefore").style.display = hasAfter && mode !== "after" ? "" : "none";
  $("#tagAfter").style.display = hasAfter && mode !== "before" ? "" : "none";
  if(!hasAfter){ afterPlate.style.opacity = "0"; afterPlate.style.clipPath = "none"; return; }
  if(mode === "slide"){
    afterPlate.style.mixBlendMode = "normal";
    afterPlate.style.opacity = "1";
    // clipPath is local to afterPlate, so percentages are stable at every zoom.
    afterPlate.style.clipPath = "inset(0 0 0 " + (V.split*100) + "%)";
  } else if(mode === "fade"){
    afterPlate.style.mixBlendMode = "normal";
    afterPlate.style.clipPath = "none";
    afterPlate.style.opacity = String(V.split);
  } else if(mode === "before"){
    afterPlate.style.mixBlendMode = "normal";
    afterPlate.style.opacity = "0"; afterPlate.style.clipPath = "none";
  } else if(mode === "blink"){
    afterPlate.style.mixBlendMode = "normal";
    afterPlate.style.clipPath = "none"; afterPlate.style.opacity = "1";
    let showAfter = true;
    blinkTimer = setInterval(()=>{ showAfter=!showAfter; afterPlate.style.opacity=showAfter?"1":"0"; }, 650);
  } else if(mode === "side"){
    afterPlate.style.opacity="1"; afterPlate.style.clipPath="inset(0 0 0 50%)";
    afterPlate.style.mixBlendMode="normal";
  } else if(mode === "diff"){
    afterPlate.style.opacity="1"; afterPlate.style.clipPath="none";
    afterPlate.style.mixBlendMode="difference";
  } else {
    afterPlate.style.opacity = "1"; afterPlate.style.clipPath = "none";
    afterPlate.style.mixBlendMode="normal";
  }
}
$$("#compareModes button").forEach(b=> b.onclick = ()=> setCompare(b.dataset.cmp));

let dragging = false;
const handle = $("#handle");
handle.addEventListener("pointerdown", e=>{
  dragging = true; e.stopPropagation();
  try{ handle.setPointerCapture(e.pointerId); }catch(err){}
});
handle.addEventListener("pointermove", e=>{
  if(!dragging) return;
  const r = table.getBoundingClientRect();
  const imageLeft = V.x;
  const imageWidth = Math.max(1, V.w * V.z);
  V.split = Math.min(1, Math.max(0, (e.clientX - r.left - imageLeft)/imageWidth));
  applyCompare();
});
handle.addEventListener("pointerup", ()=> dragging = false);
handle.addEventListener("keydown", e=>{
  if(e.key === "ArrowLeft"){ V.split = Math.max(0, V.split - .04); applyCompare(); }
  if(e.key === "ArrowRight"){ V.split = Math.min(1, V.split + .04); applyCompare(); }
});

/* magnifier ------------------------------------------------------------ */
let loupeOn = false;
const loupe = $("#loupe"), lctx = $("#loupeCanvas").getContext("2d");
function toggleLoupe(force){
  loupeOn = force === undefined ? !loupeOn : force;
  loupe.classList.toggle("on", loupeOn);
  table.classList.toggle("loupe-on", loupeOn);
  $("#loupeBtn").classList.toggle("go", loupeOn);
}
$("#loupeBtn").onclick = ()=> toggleLoupe();
function moveLoupe(e){
  const r = table.getBoundingClientRect();
  const lx = e.clientX - r.left, ly = e.clientY - r.top;
  loupe.style.left = (lx - 95) + "px";
  loupe.style.top  = (ly - 95) + "px";
  const px = (lx - V.x)/V.z, py = (ly - V.y)/V.z;
  const src = imgAfter.getAttribute("src") ? imgAfter : imgBefore;
  const nat = src === imgAfter ? [imgAfter.naturalWidth, imgAfter.naturalHeight]
                               : [imgBefore.naturalWidth, imgBefore.naturalHeight];
  if(!nat[0]) return;
  const kx = nat[0]/V.w, ky = nat[1]/V.h;
  lctx.imageSmoothingEnabled = false;
  lctx.clearRect(0,0,190,190);
  try{
    lctx.drawImage(src, px*kx - 95, py*ky - 95, 190, 190, 0, 0, 190, 190);
  }catch(err){}
  lctx.strokeStyle = "rgba(87,224,210,.5)"; lctx.lineWidth = 1;
  lctx.beginPath(); lctx.moveTo(95,80); lctx.lineTo(95,110);
  lctx.moveTo(80,95); lctx.lineTo(110,95); lctx.stroke();
}

/* -------------------------------------------------------------- 6 actions */
function currentOptions(){
  return {
    model: opts.model, scale: opts.scale, format: opts.format,
    tile: +$("#tile").value, gpu: $("#gpu").value, tta: $("#tta").checked,
    sharpen: +$("#sharpen").value, jpeg_quality: +$("#quality").value,
    target_mode: $("#targetMode").value, target_value: +$("#targetValue").value,
    threads: opts.threads || S.settings.threads || "1:2:2"
  };
}
function startIds(ids){
  if(!ids.length) return Promise.resolve();
  if(S.engine.status !== "ready"){
    toast("The engine is not ready", S.engine.message || "Give it a moment.", "warn");
    return Promise.resolve();
  }
  return api("/api/start", {ids: ids, options: currentOptions()})
    .catch(e=> toast("Could not start", e.message, "bad"));
}
function pendingIds(){
  // Batch run means staged images only. Finished results are never re-run silently.
  return S.jobs.filter(j=> j.status === "ready").map(j=> j.id);
}

$("#startBtn").onclick = ()=>{
  const j = S.jobs.find(x=> x.id === selected);
  if(j && !["queued","processing"].includes(j.status)) startIds([j.id]);
};
$("#startAllBtn").onclick = ()=> startIds(pendingIds());
$("#stopAllBtn").onclick = ()=> api("/api/cancel-all", {}).catch(()=>{});
$("#cancelBtn").onclick = ()=> selected && api("/api/cancel", {id:selected}).catch(()=>{});
$("#clearBtn").onclick = ()=>{
  openModal("Clear the strip?",
    "<p>This removes every image from the strip. Finished files stay on disk"
    + (S.settings.keep_source === false ? ", except that you have turned that off in Settings, so they will be deleted too" : "")
    + ".</p>",
    [{label:"Keep them"}, {label:"Clear", kind:"stop", act:()=> api("/api/clear", {keep_running:true})}]);
};
$("#zipBtn").onclick = ()=>{
  const ids = S.jobs.filter(j=> j.status === "done").map(j=> j.id).join(",");
  if(ids) location.href = "/api/zip?ids=" + ids;
};
$("#folderBtn").onclick = ()=> api("/api/open-folder", {which:"output"});
$("#openOutputFolder").onclick = ()=> api("/api/open-folder", {which:"output"});
$("#openEngineFolder").onclick = ()=> api("/api/open-folder", {which:"engine"});
$$("[data-folder]").forEach(b=> b.onclick = ()=> api("/api/open-folder", {which:b.dataset.folder}));
$("#dlBtn").onclick = ()=>{
  const j = S.jobs.find(x=> x.id === selected);
  if(j && j.out_name) location.href = "/files/output/" + encodeURIComponent(j.out_name) + "?download=1";
};
$("#resetHistory").onclick = ()=>{
  openModal("Reset the totals?", "<p>The counters go back to zero. Your files are untouched.</p>",
    [{label:"Cancel"}, {label:"Reset", kind:"stop", act:()=> api("/api/reset-history", {})
      .then(()=> api("/api/state").then(applyState))}]);
};
function quit(){
  openModal("Shut Safelight down?",
    "<p>The server stops and anything still running is lost. Run the script again to come back.</p>",
    [{label:"Stay"}, {label:"Shut down", kind:"stop", act:()=>{
      api("/api/shutdown", {}).catch(()=>{});
      setTimeout(()=>{
        document.body.innerHTML = '<div style="display:flex;height:100vh;align-items:center;'
          + 'justify-content:center;flex-direction:column;gap:8px;font-family:var(--font-display);'
          + 'color:var(--mute)"><div style="font-size:22px;color:var(--text)">Safelight has stopped'
          + '</div><div>You can close this tab.</div></div>';
      }, 300);
    }}]);
}
$("#quitBtn").onclick = quit;
$("#quitBtn2").onclick = quit;

/* uploading ------------------------------------------------------------ */
let uploading = 0;
function uploadFiles(files){
  const list = Array.from(files).filter(f=> f.size > 0);
  if(!list.length) return;
  const max = (S.capabilities.max_upload_mb || 256) * 1024 * 1024;
  const total = list.length;
  const note = toast("Importing " + total + " image" + (total>1?"s":""), "", "info");
  let done = 0, ok = [];
  const next = ()=>{
    if(!list.length){
      note.classList.add("out"); setTimeout(()=> note.remove(), 200);
      uploading = 0;
      if(ok.length){
        select(ok[ok.length-1]);
        showView("studio");
        toast("Images ready to configure", "Choose your model, size and format, then press Upscale.", "ok");
      }
      return;
    }
    const f = list.shift();
    if(f.size > max){
      toast("Too big", f.name + " is " + fmtBytes(f.size) + ", over the "
        + (S.capabilities.max_upload_mb||256) + " MB limit.", "warn");
      return next();
    }
    const fd = new FormData(); fd.append("file", f, f.name);
    fetch("/api/upload", {method:"POST", body:fd})
      .then(async r=>{ const data=await r.json(); if(!r.ok) throw new Error(data.error||"Upload failed"); return data; })
      .then(res=>{
        if(res.error){ toast("Could not load " + f.name, res.error, "bad"); }
        else if(res.jobs){ res.jobs.forEach(j=>{
          if(!S.jobs.some(x=> x.id === j.id)) S.jobs.push(j);
          ok.push(j.id);
        }); renderAll(); }
      })
      .catch(e=> toast("Upload failed", e.message, "bad"))
      .finally(()=>{ done++; note.querySelector("b").textContent =
        "Importing images · " + done + " of " + total; next(); });
  };
  uploading = list.length;
  next();
}
$("#fileInput").onchange = e=>{ uploadFiles(e.target.files); e.target.value = ""; };
$("#pickBtn").onclick = ()=> $("#fileInput").click();
$("#addImagesDock").onclick = ()=> $("#fileInput").click();

let dragDepth = 0;
window.addEventListener("dragenter", e=>{
  if(!e.dataTransfer || !Array.from(e.dataTransfer.types||[]).includes("Files")) return;
  e.preventDefault(); dragDepth++; $("#dropVeil").classList.add("on");
});
window.addEventListener("dragover", e=> e.preventDefault());
window.addEventListener("dragleave", e=>{
  dragDepth = Math.max(0, dragDepth-1);
  if(!dragDepth) $("#dropVeil").classList.remove("on");
});
window.addEventListener("drop", e=>{
  e.preventDefault(); dragDepth = 0; $("#dropVeil").classList.remove("on");
  if(e.dataTransfer && e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
});
window.addEventListener("paste", e=>{
  const items = (e.clipboardData||{}).items || [];
  const files = [];
  for(let i=0;i<items.length;i++){
    if(items[i].kind === "file"){
      const f = items[i].getAsFile();
      if(f) files.push(new File([f], "pasted-" + Date.now() + "." +
        (f.type.split("/")[1]||"png").replace("jpeg","jpg"), {type:f.type}));
    }
  }
  if(files.length) uploadFiles(files);
});

/* dock chrome ---------------------------------------------------------- */
$$("#formatSeg button").forEach(b=> b.onclick = ()=>{
  opts.format = b.dataset.fmt;
  $$("#formatSeg button").forEach(x=> x.classList.toggle("on", x === b));
  $("#qualityField").style.display = opts.format === "png" ? "none" : "";
  saveSettings({format: opts.format});
  renderProjection();
});
$("#quality").oninput = ()=>{ syncRanges(); renderProjection(); };
$("#quality").onchange = ()=> saveSettings({jpeg_quality:+$("#quality").value});
$("#sharpen").oninput = syncRanges;
$("#sharpen").onchange = ()=> saveSettings({sharpen:+$("#sharpen").value});
$("#tile").onchange = ()=>{ syncRanges(); saveSettings({tile:+$("#tile").value}); };
$("#targetMode").onchange = ()=>{
  const m = $("#targetMode").value;
  opts.target_mode = m;
  $("#targetValField").style.display = m === "scale" ? "none" : "";
  if(m !== "scale" && !S.capabilities.pillow){
    toast("Needs Pillow", "Exact size targets need Pillow. Run pip install pillow and restart.", "warn");
    opts.target_mode = "scale";
    $("#targetMode").value = "scale";
    $("#targetValField").style.display = "none";
  }
  saveSettings({target_mode:opts.target_mode});
  renderProjection();
};
$("#targetValue").oninput = ()=>{ opts.target_value = +$("#targetValue").value;
  syncRanges(); renderProjection(); };
$("#targetValue").onchange = ()=> saveSettings({target_value:Math.max(64,Math.min(30000,+$("#targetValue").value||2048))});
$("#gpu").onchange = ()=> saveSettings({gpu:$("#gpu").value});
$("#tta").onchange = ()=> saveSettings({tta:$("#tta").checked});
$("#setMotion").onchange = ()=> saveSettings({reduce_motion: $("#setMotion").checked});
$("#setSound").onchange = ()=>{ saveSettings({sound: $("#setSound").checked}); if($("#setSound").checked) ping(); };
$("#setKeep").onchange = ()=> saveSettings({keep_source: $("#setKeep").checked});
$("#autoModel").onchange = ()=> saveSettings({auto_model: $("#autoModel").checked});
if($("#threadMode")) $("#threadMode").onchange = ()=> { opts.threads=$("#threadMode").value; saveSettings({threads:opts.threads}); };
$$("#themeSeg button").forEach(b=> b.onclick = ()=> saveSettings({theme:b.dataset.theme}));
$("#dockToggle").onclick = ()=> $("#studio").classList.toggle("dock-closed");
$("#openDockMobile").onclick = ()=> $("#studio").classList.remove("dock-closed");
$("#dockCloseMobile").onclick = ()=> $("#studio").classList.add("dock-closed");
$("#stripCollapse").onclick = ()=>{
  $("#stripWrap").classList.toggle("collapsed");
  setTimeout(()=>{ if(V.fit) fitView(); }, 260);
};

/* presets -------------------------------------------------------------- */
function renderPresets(){
  const row = $("#presetRow");
  row.innerHTML = "";
  if(!(S.presets||[]).length){
    row.innerHTML = '<span class="mute" style="font-size:12px">None saved yet</span>';
    return;
  }
  S.presets.forEach(p=>{
    const c = document.createElement("span");
    c.className = "chip";
    c.innerHTML = esc(p.name) + ' <span class="x" title="Delete">&times;</span>';
    c.onclick = ev=>{
      if(ev.target.classList.contains("x")){
        ev.stopPropagation();
        api("/api/presets", {action:"delete", name:p.name})
          .then(r=>{ S.presets = r.presets; renderPresets(); });
        return;
      }
      applyPreset(p.options);
      toast("Applied " + p.name, "", "ok");
    };
    row.appendChild(c);
  });
}
function applyPreset(o){
  opts = Object.assign(opts, o);
  $("#tile").value = String(o.tile || 0);
  $("#gpu").value = o.gpu || "auto";
  $("#tta").checked = !!o.tta;
  $("#sharpen").value = o.sharpen || 0;
  $("#quality").value = o.jpeg_quality || 92;
  $("#targetMode").value = o.target_mode || "scale";
  $("#targetValue").value = o.target_value || 2048;
  $("#targetValField").style.display = (o.target_mode||"scale") === "scale" ? "none" : "";
  $$("#formatSeg button").forEach(x=> x.classList.toggle("on", x.dataset.fmt === opts.format));
  syncRanges(); renderModelList(); renderLadder();
  saveSettings(currentOptions());
}
$("#savePreset").onclick = ()=>{
  openModal("Name this preset",
    '<input type="text" id="presetName" placeholder="Portraits, print size" maxlength="40">',
    [{label:"Cancel"}, {label:"Save", kind:"go", act:()=>{
      const name = ($("#presetName").value || "Preset").trim();
      api("/api/presets", {action:"save", name:name, options:currentOptions()})
        .then(r=>{ S.presets = r.presets; renderPresets(); toast("Saved " + name, "", "ok"); });
    }}]);
  setTimeout(()=> $("#presetName") && $("#presetName").focus(), 60);
};

/* help popovers -------------------------------------------------------- */
const HELP = {
  model: ["Choosing a model",
    "<p>Match the model to the kind of picture, not to how good you want the result to be. "
    + "A photo model on a drawing adds fake grain to flat colour. A drawing model on a photo "
    + "smooths skin into plastic.</p><p>If you are unsure, run one image through two models "
    + "and wipe between them. Two minutes of testing beats an hour of regret on a batch.</p>"],
  scale: ["How much bigger",
    "<p>The available native enlargement depends on the installed model. "
    + "Some models run natively at 2x or 3x; most are 4x checkpoints. "
    + "Safelight uses Pillow to resample when you choose a non-native scale.</p>"
    + "<p>Higher targets may require several AI passes and a final resize. "
    + "Every pass can amplify invented texture, so test 8x or 16x carefully.</p>"],
  format: ["Which file type",
    "<p><b>PNG</b> keeps every pixel exactly and supports transparency. Large files. Use it if "
    + "the image is going into an editor.</p><p><b>JPG</b> throws away detail your eye is bad at "
    + "noticing. A quality of 92 is visually indistinguishable at a fraction of the size.</p>"
    + "<p><b>WEBP</b> is smaller than JPG at the same quality and handles transparency, but some "
    + "older software still cannot open it.</p>"]
};
$$("[data-help]").forEach(b=> b.onclick = ()=>{
  const h = HELP[b.dataset.help];
  if(h) openModal(h[0], h[1]);
});

/* -------------------------------------------------------------- 7 console */
const logBody = $("#logBody");
function loadLog(){
  api("/api/log").then(r=>{ logLines = r.lines || []; renderLog(); }).catch(()=>{});
}
function addLog(entry){
  logLines.push(entry);
  if(logLines.length > 4000) logLines.splice(0, 500);
  if(!$("#console").classList.contains("on")) return;
  if(!passesFilter(entry)) return;
  const el = lineEl(entry);
  const empty = $("#logEmpty"); if(empty) empty.remove();
  logBody.appendChild(el);
  if($("#autoScroll").checked) logBody.scrollTop = logBody.scrollHeight;
}
function passesFilter(e){
  const bucket = e.level === "ok" ? "info" : e.level;
  if(logFilters[bucket] === false) return false;
  const q = ($("#logSearch").value || "").toLowerCase();
  if(q && !(e.text + " " + e.source).toLowerCase().includes(q)) return false;
  return true;
}
function lineEl(e){
  const d = document.createElement("div");
  d.className = "logline l-" + e.level;
  const q = ($("#logSearch").value || "").trim();
  let text = esc(e.text);
  if(q){
    try{
      text = text.replace(new RegExp("(" + q.replace(/[.*+?^${}()|[\]\\]/g,"\\$&") + ")","ig"),
        "<mark>$1</mark>");
    }catch(err){}
  }
  d.innerHTML = '<span class="ts">' + fmtClock(e.t) + '</span>'
    + '<span class="src">' + esc(e.source) + '</span>'
    + '<span class="msg">' + text + '</span>';
  return d;
}
function renderLog(){
  const rows = logLines.filter(passesFilter);
  logBody.innerHTML = "";
  if(!rows.length){
    logBody.innerHTML = '<div id="logEmpty">Nothing matches. Adjust the filters above.</div>';
    return;
  }
  const frag = document.createDocumentFragment();
  rows.slice(-1200).forEach(e=> frag.appendChild(lineEl(e)));
  logBody.appendChild(frag);
  if($("#autoScroll").checked) logBody.scrollTop = logBody.scrollHeight;
}
function toggleConsole(force){
  const on = force === undefined ? !$("#console").classList.contains("on") : force;
  $("#console").classList.toggle("on", on);
  $("#consoleToggle").classList.toggle("on", on);
  if(on) renderLog();
}
$("#consoleToggle").onclick = ()=>{ showView("studio"); toggleConsole(); };
$("#closeConsole").onclick = ()=> toggleConsole(false);
$$("#logFilters button").forEach(b=> b.onclick = ()=>{
  const f = b.dataset.f;
  logFilters[f] = !logFilters[f];
  if(f === "info") logFilters.ok = logFilters.info;
  b.classList.toggle("on", logFilters[f]);
  renderLog();
});
$("#logSearch").oninput = renderLog;
$("#copyLog").onclick = ()=>{
  const text = logLines.map(e=> fmtClock(e.t) + "  " + e.source + "  " + e.text).join("\n");
  navigator.clipboard.writeText(text)
    .then(()=> toast("Copied", logLines.length + " lines are on your clipboard", "ok"))
    .catch(()=> toast("Could not copy", "Your browser blocked clipboard access", "warn"));
};
$("#dlLog").onclick = ()=> location.href = "/api/log/download";
$("#dlLog2").onclick = ()=> location.href = "/api/log/download";
$("#clearLog").onclick = ()=> api("/api/clear-log", {});

/* ---------------------------------------------------------------- 8 pages */
function showView(name){
  $$(".view").forEach(v=> v.classList.toggle("on", v.id === "view-" + name));
  $$(".rail-btn[data-view]").forEach(b=> b.classList.toggle("on", b.dataset.view === name));
  if(name === "machine") loadMachine();
  if(name === "library") renderHistory();
  if(name === "models") renderDossiers();
  if(name === "studio" && V.fit) setTimeout(fitView, 30);
}
$$(".rail-btn[data-view]").forEach(b=> b.onclick = ()=> showView(b.dataset.view));

function gauge(label, value, max, cool){
  let pips = "";
  for(let i=1;i<=max;i++) pips += '<i class="' + (i <= value ? "on" : "") + '"></i>';
  return '<div class="gauge' + (cool ? " cool" : "") + '"><label>' + esc(label)
    + '<span>' + value + '/' + max + '</span></label><div class="pips">' + pips + '</div></div>';
}
function renderDossiers(){
  const wrap = $("#dossiers");
  const models = S.engine.models || [];
  if(!models.length){ wrap.innerHTML = '<div class="empty-note">Waiting for the engine to report '
    + 'which models are installed.</div>'; return; }
  wrap.innerHTML = models.map(m=>
    '<article class="dossier"><div><div class="head"><h3>' + esc(m.name) + '</h3>'
    + '<span class="tagline ' + esc(m.family) + '">' + esc(m.family_label || "Model") + '</span>'
    + '<span class="tagline mono">' + esc(m.id) + '</span></div>'
    + '<p class="blurb">' + esc(m.blurb) + '</p>'
    + '<p class="detail">' + esc(m.detail) + '</p>'
    + '<div class="lists"><div><h4>Reach for it when</h4><ul>'
    + (m.good_for||[]).map(x=> '<li>' + esc(x) + '</li>').join("")
    + '</ul></div>' + ((m.avoid||[]).length ? '<div class="no"><h4>Look elsewhere for</h4><ul>'
    + m.avoid.map(x=> '<li>' + esc(x) + '</li>').join("") + '</ul></div>' : '')
    + '</div></div><div class="side">'
    + gauge("Speed", m.speed||3, 5)
    + gauge("Invented texture", m.texture||3, 5, true)
    + '<div class="gauge"><label>Native scales</label><div class="mono" style="color:var(--text)">'
    + m.scales.map(s=> s+"x").join("   ") + '</div></div>'
    + (m.size_bytes ? '<div class="gauge"><label>Weights on disk</label>'
      + '<div class="mono" style="color:var(--text)">' + fmtBytes(m.size_bytes) + '</div></div>' : '')
    + '<button class="btn small" data-use="' + esc(m.id) + '">Use this model</button>'
    + '</div></article>').join("");
  $$("[data-use]", wrap).forEach(b=> b.onclick = ()=>{
    opts.model = b.dataset.use; saveSettings({model:opts.model});
    renderModelList(); showView("studio");
    toast("Switched to " + (currentModel()||{}).name, "", "ok");
  });
}

function renderFigures(){
  const s = S.stats || {};
  $("#figures").innerHTML =
    fig(s.images || 0, "Images upscaled", "accent")
    + fig((s.megapixels_added || 0).toLocaleString() + " MP", "Pixels added", "cool")
    + fig(fmtDuration(Math.round(s.seconds || 0)), "Engine time")
    + fig((s.avg_seconds || 0) + "s", "Average per image")
    + fig(fmtBytes(s.bytes_out || 0), "Written to disk");
}
function fig(value, label, cls){
  return '<div class="figure ' + (cls||"") + '"><b>' + esc(value) + '</b><span>'
    + esc(label) + '</span></div>';
}
function renderHistory(){
  const h = (S.history || []).slice().reverse();
  const wrap = $("#historyWrap");
  if(!h.length){
    wrap.innerHTML = '<div class="empty-note">Nothing yet. Once you upscale something it '
      + 'is listed here with what it cost.</div>';
    return;
  }
  wrap.innerHTML = '<table class="table"><thead><tr><th>Image</th><th>Model</th>'
    + '<th>Scale</th><th>Result</th><th>Size</th><th>Took</th><th>When</th><th></th></tr></thead>'
    + '<tbody>' + h.map(r=>
      '<tr><td><b>' + esc(r.name) + '</b></td>'
      + '<td>' + esc((MODEL_NAMES[r.model] || r.model || "-")) + '</td>'
      + '<td class="num">' + (r.scale||"-") + 'x</td>'
      + '<td class="num">' + (r.pixels_out ? (r.pixels_out/1e6).toFixed(1) + " MP" : "-") + '</td>'
      + '<td class="num">' + fmtBytes(r.bytes_out) + '</td>'
      + '<td class="num">' + (r.seconds||0) + 's</td>'
      + '<td>' + fmtAgo(r.at) + '</td>'
      + '<td>' + (r.out_name ? '<a href="/files/output/' + encodeURIComponent(r.out_name)
        + '?download=1">Save</a>' : '') + '</td></tr>').join("")
    + '</tbody></table>';
}
let MODEL_NAMES = {};

function loadMachine(){
  api("/api/system").then(d=>{
    const g = d.engine.gpus || [];
    $("#machineBody").innerHTML =
      '<div class="cards" style="margin-bottom:24px">'
      + card("Graphics", g.length
          ? g.map(x=> '<b>' + esc(x.name) + '</b><br><span class="mute mono">device '
              + x.index + (x.note ? " · " + esc(x.note) : "") + '</span>').join("<br><br>")
          : '<span class="mute">No Vulkan device was reported. This NCNN build requires '
            + 'a working Vulkan device; check drivers and the self-test.</span>')
      + card("Self-test", d.engine.selftest
          ? (d.engine.selftest.ok
              ? '<b style="color:var(--cyan)">Passed in ' + d.engine.selftest.seconds + 's</b>'
                + '<br><span class="mute">' + esc(d.engine.selftest.message) + '</span>'
              : '<b style="color:var(--rose)">Failed</b><br><span class="mute">'
                + esc(d.engine.selftest.message) + '</span>')
          : '<span class="mute">Not run yet.</span>')
      + card("Engine", d.engine.status === "ready"
          ? '<b>Ready</b><br><span class="mute">' + d.engine.models + ' models installed</span>'
            + '<br><span class="mono mute" style="word-break:break-all">' + esc(d.engine.path||"") + '</span>'
          : '<b>' + esc(d.engine.status) + '</b>')
      + card("Python", '<b>' + esc(d.python.version) + '</b> ' + esc(d.python.implementation)
          + '<br><span class="mono mute" style="word-break:break-all">' + esc(d.python.executable) + '</span>')
      + card("System", '<b>' + esc(d.os.system) + ' ' + esc(d.os.release) + '</b><br>'
          + '<span class="mute">' + esc(d.os.machine) + ' · ' + d.os.cores + ' cores</span>')
      + card("Pillow", d.pillow.available
          ? '<b style="color:var(--cyan)">' + esc(d.pillow.version) + '</b><br>'
            + '<span class="mute">Exact sizing, sharpening and chained scaling are available.</span>'
          : '<b style="color:var(--amber)">Not installed</b><br><span class="mute">Run '
            + '<code class="mono">pip install pillow</code> and restart for exact sizes, '
            + 'sharpening and scales above 4x.</span>')
      + card("Disk", '<b>' + fmtBytes(d.disk.free) + ' free</b><br><span class="mute">'
          + d.disk.output_files + ' files using ' + fmtBytes(d.disk.output_bytes)
          + ' in the upscaled folder</span>')
      + '</div>'
      + '<h2 style="margin-bottom:12px">Where things live</h2>'
      + '<table class="table"><tbody>'
      + Object.keys(d.paths).map(k=> '<tr><td><b>' + esc(k) + '</b></td><td class="mono">'
          + esc(d.paths[k]) + '</td></tr>').join("")
      + '</tbody></table>'
      + '<h2 style="margin:26px 0 12px">What the engine said on startup</h2>'
      + (d.engine.probe && d.engine.probe.length
        ? '<div class="note mono" style="white-space:pre-wrap;line-height:1.7">'
          + esc(d.engine.probe.join("\n")) + '</div>'
        : '<div class="note warn">The engine did not print a device banner. That is normal on '
          + 'some builds and does not mean anything is wrong.</div>')
      + '<div class="divider"></div>'
      + '<div class="row wrap"><button class="btn small" id="refreshMachine">'
      + '<svg data-ico viewBox="0 0 24 24"><use href="#i-refresh"/></svg>Read again</button>'
      + '<button class="btn small ghost" id="openConsoleFromMachine">Open the console</button></div>';
    $("#refreshMachine").onclick = loadMachine;
    $("#openConsoleFromMachine").onclick = ()=>{ showView("studio"); toggleConsole(true); };
  }).catch(e=>{
    $("#machineBody").innerHTML = '<div class="note warn">Could not read the machine: '
      + esc(e.message) + '</div>';
  });
}
function card(title, html){
  return '<div class="card"><h3>' + esc(title) + '</h3><p>' + html + '</p></div>';
}

/* --------------------------------------------------- 9 palette and tour */
const COMMANDS = [
  {label:"Open images", hint:"O", icon:"#i-upload", act:()=> $("#fileInput").click()},
  {label:"Upscale the selected image", hint:"Enter", icon:"#i-play",
    act:()=> $("#startBtn").click()},
  {label:"Run everything in the strip", icon:"#i-play", act:()=> $("#startAllBtn").click()},
  {label:"Stop every job", icon:"#i-stop", act:()=> $("#stopAllBtn").click()},
  {label:"Save the current result", hint:"S", icon:"#i-download", act:()=> $("#dlBtn").click()},
  {label:"Save everything as a zip", icon:"#i-download", act:()=> $("#zipBtn").click()},
  {label:"Open the upscaled folder", icon:"#i-folder",
    act:()=> api("/api/open-folder",{which:"output"})},
  {label:"Toggle the console", hint:"`", icon:"#i-terminal", act:()=> { showView("studio"); toggleConsole(); }},
  {label:"Fit the image to the frame", hint:"F", icon:"#i-fit", act:fitView},
  {label:"Zoom to actual pixels", hint:"1", icon:"#i-zoom-in", act:()=> zoomTo(1)},
  {label:"Magnifier", hint:"M", icon:"#i-lens", act:()=> toggleLoupe()},
  {label:"Go to Studio", icon:"#i-studio", act:()=> showView("studio")},
  {label:"Go to Models", icon:"#i-models", act:()=> showView("models")},
  {label:"Go to Library", icon:"#i-library", act:()=> showView("library")},
  {label:"Go to Machine", icon:"#i-machine", act:()=> showView("machine")},
  {label:"Go to the Guide", icon:"#i-guide", act:()=> showView("guide")},
  {label:"Go to Settings", icon:"#i-settings", act:()=> showView("settings")},
  {label:"Replay the walkthrough", icon:"#i-info", act:()=> startTour()},
  {label:"Clear the strip", icon:"#i-trash", act:()=> $("#clearBtn").click()},
  {label:"Shut Safelight down", icon:"#i-power", act:quit}
];
let palIndex = 0, palRows = [];
function openPalette(){
  $("#palette").classList.add("on");
  $("#palInput").value = ""; palIndex = 0;
  fillPalette(); $("#palInput").focus();
}
function closePalette(){ $("#palette").classList.remove("on"); }
function fillPalette(){
  const q = $("#palInput").value.toLowerCase();
  const models = (S.engine.models||[]).map(m=> ({
    label:"Switch to " + m.name, hint:"model", icon:"#i-models",
    act:()=>{ opts.model = m.id; saveSettings({model:m.id}); renderModelList(); }
  }));
  const scales = [2,3,4,6,8,16].map(s=> ({
    label:"Set enlargement to " + s + "x", hint:"scale", icon:"#i-layers",
    act:()=>{ opts.scale = s; saveSettings({scale:s}); renderLadder(); }
  }));
  palRows = COMMANDS.concat(models, scales)
    .filter(c=> !q || c.label.toLowerCase().includes(q)).slice(0, 40);
  if(palIndex >= palRows.length) palIndex = 0;
  $("#palResults").innerHTML = palRows.map((c,i)=>
    '<div class="palrow' + (i === palIndex ? " cur" : "") + '" data-i="' + i + '">'
    + '<svg data-ico viewBox="0 0 24 24"><use href="' + c.icon + '"/></svg>'
    + '<span>' + esc(c.label) + '</span>'
    + (c.hint ? '<span class="hint">' + esc(c.hint) + '</span>' : '') + '</div>').join("")
    || '<div class="palrow"><small>Nothing matches that.</small></div>';
  $$("#palResults .palrow").forEach(r=> r.onclick = ()=>{
    const c = palRows[+r.dataset.i]; closePalette(); if(c && c.act) c.act();
  });
}
$("#palInput").oninput = ()=>{ palIndex = 0; fillPalette(); };
$("#palInput").onkeydown = e=>{
  if(e.key === "ArrowDown"){ palIndex = Math.min(palRows.length-1, palIndex+1); fillPalette(); e.preventDefault(); }
  else if(e.key === "ArrowUp"){ palIndex = Math.max(0, palIndex-1); fillPalette(); e.preventDefault(); }
  else if(e.key === "Enter"){ const c = palRows[palIndex]; closePalette(); if(c && c.act) c.act(); }
  else if(e.key === "Escape"){ closePalette(); }
};
$("#paletteBtn").onclick = openPalette;
document.addEventListener("click", e=>{
  if($("#palette").classList.contains("on") && !e.target.closest("#palette")
     && !e.target.closest("#paletteBtn")) closePalette();
});

/* walkthrough ---------------------------------------------------------- */
const TOUR = [
  {el:"#empty", title:"Start by adding images",
   text:"Drop images or select them from your computer. Images stay staged until you explicitly press Upscale."},
  {el:"#blockModels", title:"Pick a model that matches the picture",
   text:"Photograph for camera shots, Illustration for drawings. This choice matters more than any other setting here."},
  {el:"#blockScale", title:"Then choose how much bigger",
   text:"4x is what these networks were trained for. Anything higher runs the model more than once, so it takes longer and invents more."},
  {el:"#startBtn", title:"You decide when to start",
   text:"Choose model, scale, format and advanced settings first. Press Upscale selected image or Run all staged to start processing."},
  {el:"#consoleToggle", title:"Nothing is hidden",
   text:"The console shows the exact command line, every line the engine prints, and what went wrong when something does."},
  {el:"#stripWrap", title:"The strip holds your batch",
   text:"Add as many as you like. They queue up and run one at a time so your graphics card is not overwhelmed."}
];
let tourStep = 0;
function startTour(){
  showView("studio"); tourStep = 0; $("#tour").classList.add("on"); drawTour();
}
function drawTour(){
  const s = TOUR[tourStep];
  const el = $(s.el);
  const r = el ? el.getBoundingClientRect() : {top:100,left:100,width:200,height:100};
  const pad = 8;
  const hole = $("#tourHole");
  hole.style.top = (r.top-pad) + "px"; hole.style.left = (r.left-pad) + "px";
  hole.style.width = (r.width+pad*2) + "px"; hole.style.height = (r.height+pad*2) + "px";
  const card = $("#tourCard");
  $("#tourTitle").textContent = s.title;
  $("#tourText").textContent = s.text;
  let top = r.bottom + 16, left = r.left;
  if(top + 190 > window.innerHeight) top = Math.max(16, r.top - 200);
  if(left + 340 > window.innerWidth) left = Math.max(16, window.innerWidth - 348);
  card.style.top = top + "px"; card.style.left = left + "px";
  $("#tourDots").innerHTML = TOUR.map((_,i)=> '<i class="' + (i === tourStep ? "on":"") + '"></i>').join("");
  $("#tourNext").textContent = tourStep === TOUR.length-1 ? "Got it" : "Next";
}
function endTour(){
  $("#tour").classList.remove("on");
  saveSettings({tour_done:true});
}
$("#tourNext").onclick = ()=>{
  if(tourStep === TOUR.length-1){ endTour(); return; }
  tourStep++; drawTour();
};
$("#tourSkip").onclick = endTour;
$("#tourBtn").onclick = startTour;
$("#restartTour").onclick = startTour;
window.addEventListener("resize", ()=>{ if($("#tour").classList.contains("on")) drawTour(); });

/* ------------------------------------------------------------ 10 keyboard */
document.addEventListener("keydown", e=>{
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
  if((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k"){
    e.preventDefault(); openPalette(); return;
  }
  if(e.key === "Escape"){
    if($("#palette").classList.contains("on")) return closePalette();
    if($("#scrim").classList.contains("on")) return closeModal();
    if($("#tour").classList.contains("on")) return endTour();
    if(selected){
      const j = S.jobs.find(x=> x.id === selected);
      if(j && (j.status === "processing" || j.status === "queued")) $("#cancelBtn").click();
    }
    return;
  }
  if(typing) return;
  const k = e.key.toLowerCase();
  if(k === "o"){ e.preventDefault(); $("#fileInput").click(); }
  else if(e.key === "Enter" && !e.target.closest("button,a,[role=button]")){
    if(!$("#startBtn").disabled) $("#startBtn").click();
  }
  else if(k === "f"){ fitView(); }
  else if(k === "1"){ zoomTo(1); }
  else if(k === "+" || k === "="){ centerZoom(1.3); }
  else if(k === "-"){ centerZoom(1/1.3); }
  else if(k === "m"){ toggleLoupe(); }
  else if(k === "s"){ $("#dlBtn").click(); }
  else if(k === "c"){
    const order = ["slide","fade","before","after","blink"];
    const cur = table.dataset.cmp || "slide";
    setCompare(order[(order.indexOf(cur)+1) % order.length]);
  }
  else if(e.key === "["){ neighbour(-1); }
  else if(e.key === "]"){ neighbour(1); }
  else if(e.key === "`"){ showView("studio"); toggleConsole(); }
  else if(e.key === "Delete" || e.key === "Backspace"){
    if(selected) api("/api/remove", {id:selected}).catch(()=>{});
  }
  else if(k === "?"){ showView("guide"); }
});

/* ---------------------------------------------------------------- 11 boot */
function renderAll(){
  S.jobs.sort((a,b)=> a.created - b.created);
  if(selected && !S.jobs.some(j=> j.id === selected)) selected = null;
  if(!selected && S.jobs.length) selected = S.jobs[S.jobs.length-1].id;

  MODEL_NAMES = {};
  (S.engine.models||[]).forEach(m=> MODEL_NAMES[m.id] = m.name);

  const done = S.jobs.filter(j=> j.status === "done").length;
  const pending = pendingIds().length;
  const busy = S.jobs.some(j=> j.status === "queued" || j.status === "processing");
  const ready = S.engine.status === "ready";
  const sel = S.jobs.find(j=> j.id === selected);
  const canRunSelected = !!sel && !["queued","processing"].includes(sel.status);

  $("#startBtn").disabled = !ready || !canRunSelected;
  $("#startLabel").textContent = !sel ? "Choose an image" : sel.status === "done"
    ? "Upscale again" : sel.status === "error" || sel.status === "cancelled"
    ? "Retry selected image" : sel.status === "queued" || sel.status === "processing"
    ? "Upscaling in progress" : "Upscale selected image";
  $("#startAllBtn").disabled = !ready || pending === 0;
  $("#runHint").textContent = !sel
    ? "Select images to unlock the controls. Nothing starts on its own."
    : busy && sel.status === "processing" ? "Your selected image is being processed."
    : sel.status === "queued" ? "Your selected image is waiting in the queue."
    : sel.status === "done" ? "Result saved. Adjust settings to run this image again."
    : !ready ? "Preparing the image engine. Your files remain staged."
    : pending > 1 ? pending + " images staged · use Run all to process the batch."
    : "Ready when you are · review the options before you upscale.";
  $("#runState").textContent = !sel ? "NO FILE SELECTED"
    : sel.status === "processing" ? "PROCESSING" : sel.status === "queued" ? "QUEUED"
    : sel.status === "done" ? "COMPLETE" : "READY TO RUN";
  $("#stopAllBtn").disabled = !busy;
  $("#zipBtn").disabled = done < 1;
  $("#clearBtn").disabled = S.jobs.length === 0;
  $("#stripCount").textContent = S.jobs.length
    ? S.jobs.length + " image" + (S.jobs.length > 1 ? "s" : "")
      + (done ? ", " + done + " finished" : "")
      + (busy ? ", working" : "")
    : "No images yet";

  renderStrip(); renderStage(); renderTop(); renderProjection();
}

function boot(){
  // The configuration drawer must not cover the entire interface on phones.
  if(window.innerWidth <= 860) $("#studio").classList.add("dock-closed");
  syncRanges();
  connect();
  api("/api/state").then(st=>{
    applyState(st);
    loadLog();
    // The walkthrough is opt-in. Never obstruct the first image or configuration.
  }).catch(()=>{
    toast("Cannot reach the local server", "Is the script still running in your terminal?", "bad");
  });
  setInterval(()=>{ if(!es || es.readyState === 2) api("/api/state").then(applyState).catch(()=>{}); }, 4000);
}
boot();

})();

</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
