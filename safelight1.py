#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
===============================================================================
  SAFELIGHT  -  a local darkroom for Real-ESRGAN image upscaling
===============================================================================

  Run:      python upscaler.py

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

import base64
import http.server
import io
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
APP_VERSION = "4.0.0 Ultimate Suite"

# ---------------------------------------------------------------------------
# Optional Pillow
# ---------------------------------------------------------------------------
try:
    from PIL import Image, ImageFilter, ImageEnhance, ImageOps  # type: ignore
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
DATA_DIR = APP_DIR / "safelight_data"
ENGINE_DIR = DATA_DIR / "engine"
UPLOAD_DIR = DATA_DIR / "source"
OUTPUT_DIR = DATA_DIR / "upscaled"
THUMB_DIR = DATA_DIR / "thumbs"
PROJECT_DIR = DATA_DIR / "projects"
VIDEO_DIR = DATA_DIR / "video"
TOOLS_DIR = DATA_DIR / "tools"
WATCH_STATE_PATH = DATA_DIR / "watch_state.json"
CONFIG_PATH = DATA_DIR / "settings.json"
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
MAX_UPLOAD_MB = 256
MAX_LOG_LINES = 4000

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
    "auto_start": True,
    "theme": "safelight",
    "sound": False,
    "reduce_motion": False,
    "concurrency": 1,
    "threads": "1:2:2",
    "auto_model": True,
    "safe_mode": True,
    "keep_source": True,
    "tour_done": False,
    "pipeline_denoise": 0,
    "pipeline_deblur": 0,
    "pipeline_brightness": 0,
    "pipeline_contrast": 0,
    "pipeline_saturation": 0,
    "jpeg_cleanup": 0,
    "auto_pipeline": True,
    "watch_enabled": False,
    "watch_input": "",
    "watch_output": "",
    "watch_interval": 3,
    "privacy_autoclean": True,
    "default_preset": "Photo Restore",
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
ULTIMATE_STATE = {
    "watch": {"enabled": False, "input": "", "output": "", "seen": 0},
    "video_jobs": {},
    "last_quality": None,
}
WATCH_THREAD_STARTED = False
TOOLS_STATE = {"status":"checking", "pillow":PIL_OK, "ffmpeg":False, "ffmpeg_path":"", "message":"Checking required tools"}
TOOLS_LOCK = threading.Lock()


def ensure_dirs():
    for d in (DATA_DIR, ENGINE_DIR, UPLOAD_DIR, OUTPUT_DIR, THUMB_DIR, PROJECT_DIR, VIDEO_DIR, TOOLS_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Logging: every line is broadcast to the browser console panel live
# ---------------------------------------------------------------------------
def log(message, level="info", source="app", job=None):
    """Record a line and push it to every connected browser immediately."""
    SEQ["n"] += 1
    entry = {
        "seq": SEQ["n"],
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
    """Fan an event out to all server-sent-event listeners."""
    msg = json.dumps({"kind": kind, "data": payload})
    dead = []
    with SUB_LOCK:
        subs = list(SUBSCRIBERS)
    for q in subs:
        try:
            q.put_nowait(msg)
        except queue.Full:
            dead.append(q)
    if dead:
        with SUB_LOCK:
            for q in dead:
                if q in SUBSCRIBERS:
                    SUBSCRIBERS.remove(q)


def push_job(job):
    broadcast("job", public_job(job))


def push_engine():
    broadcast("engine", ENGINE_STATE)


def push_stats():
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
    keep = "".join(c if (c.isalnum() or c in "._- ") else "_" for c in name)
    return keep.strip() or "image"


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
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"Could not save {path.name}: {e}", "error", "disk")
        return False


def load_state_from_disk():
    global SETTINGS, PRESETS, HISTORY
    stored = read_json(CONFIG_PATH, {})
    merged = dict(DEFAULT_SETTINGS)
    merged.update({k: v for k, v in stored.items() if k in DEFAULT_SETTINGS})
    SETTINGS = merged
    PRESETS = read_json(PRESET_PATH, [])
    HISTORY = read_json(HISTORY_PATH, [])[-400:]
    for h in HISTORY:
        STATS["images"] += 1
        STATS["pixels_in"] += h.get("pixels_in", 0)
        STATS["pixels_out"] += h.get("pixels_out", 0)
        STATS["seconds"] += h.get("seconds", 0)
        STATS["bytes_out"] += h.get("bytes_out", 0)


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
                return im.size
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
                    marker = f.read(2)
                    if len(marker) < 2 or marker[0] != 0xFF:
                        return None
                    if marker[1] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                                     0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        f.read(3)
                        h = int.from_bytes(f.read(2), "big")
                        w = int.from_bytes(f.read(2), "big")
                        return w, h
                    seglen = int.from_bytes(f.read(2), "big")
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
        return src, None
    if not PIL_OK:
        raise RuntimeError(f"{src.suffix.upper()} input needs Pillow. Install Pillow and retry.")
    normalized = UPLOAD_DIR / f".normalized_{uuid.uuid4().hex}.png"
    try:
        with Image.open(src) as im:
            # Keep alpha where present; avoid palette/GIF surprises.
            if getattr(im, "is_animated", False):
                im.seek(0)
            if im.mode not in ("RGB", "RGBA", "L", "LA"):
                im = im.convert("RGBA" if "transparency" in im.info else "RGB")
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
            im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            im.thumbnail((box, box))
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
    if not found:
        for stem, meta in MODEL_CATALOG.items():
            if stem in ("realesr-general-x4v3", "realesr-general-wdn-x4v3"):
                continue
            e = dict(meta)
            e.update(id=stem, installed=False, size_bytes=0,
                     family_label=FAMILY_LABEL.get(meta["family"], "Installed model"))
            found.append(e)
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
        proc = subprocess.run(
            [str(exe), "-i", str(probe_in), "-o", str(probe_out), "-s", "4", "-v"],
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
        if probe_out.is_file() and probe_out.stat().st_size > 0:
            selftest = {"ok": True, "seconds": round(time.time() - started, 1),
                        "message": "A 64 pixel test image went through the whole pipeline."}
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

    make_executable(exe)
    ENGINE_STATE["path"] = str(exe)

    ENGINE_STATE.update(status="probing", message="Checking your graphics card")
    push_engine()
    models = discover_models(exe)
    ENGINE_STATE["models"] = models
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
        ENGINE_STATE.update(status="ready", message="Ready, self-test failed", progress=100)
    push_engine()
    log("Drop an image in to begin.", "ok", "engine")


# ===========================================================================
#  PIPELINE: plan passes, run the engine, post-process
# ===========================================================================
def plan_passes(model, target_scale):
    """
    Work out how to reach the requested enlargement.
    A 4x-only model reaching 8x runs twice (16x) then shrinks back to 8x.
    """
    native = sorted(model["scales"])
    best = native[-1]
    if target_scale in native:
        return [target_scale], 1.0
    reached, passes = 1, []
    while reached < target_scale and len(passes) < 3:
        passes.append(best)
        reached *= best
    if not passes:
        passes = [best]
        reached = best
    return passes, target_scale / reached


def build_command(exe, src, dst, model_id, scale, opts):
    cmd = [str(exe), "-i", str(src), "-o", str(dst), "-n", model_id, "-s", str(scale),
           "-f", dst.suffix.lstrip(".")]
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


def post_process(job, path, ratio):
    """Optional Pillow stage: exact sizing, sharpening, format and quality."""
    if not PIL_OK:
        return path
    sharpen = int(job.get("sharpen") or 0)
    need_resize = abs(ratio - 1.0) > 0.001
    target_mode = job.get("target_mode", "scale")
    explicit = target_mode != "scale"
    if not (need_resize or sharpen or explicit or job["format"] == "jpg"):
        return path
    try:
        with Image.open(path) as im:  # type: ignore[union-attr]
            im = im.convert("RGB") if job["format"] == "jpg" else im.convert("RGBA") \
                if im.mode == "P" else im
            w, h = im.size
            if explicit:
                value = max(16, int(job.get("target_value") or 2048))
                if target_mode == "width":
                    nw, nh = value, max(1, round(h * value / w))
                elif target_mode == "height":
                    nw, nh = max(1, round(w * value / h)), value
                else:
                    if w >= h:
                        nw, nh = value, max(1, round(h * value / w))
                    else:
                        nw, nh = max(1, round(w * value / h)), value
                if (nw, nh) != (w, h):
                    log(f"Resizing {w}x{h} to {nw}x{nh} for the size target",
                        "info", "pillow", job["id"])
                    im = im.resize((nw, nh), Image.LANCZOS)
            elif need_resize:
                nw, nh = max(1, round(w * ratio)), max(1, round(h * ratio))
                log(f"Shrinking {w}x{h} to {nw}x{nh} to land on exactly {job['scale']}x",
                    "info", "pillow", job["id"])
                im = im.resize((nw, nh), Image.LANCZOS)
            denoise = int(job.get("pipeline_denoise") or 0)
            if denoise:
                im = im.filter(ImageFilter.MedianFilter(size=5 if denoise > 55 else 3))
            deblur = int(job.get("pipeline_deblur") or 0)
            if deblur:
                im = im.filter(ImageFilter.UnsharpMask(radius=1.1, percent=int(70 + deblur * 1.6),
                                                       threshold=2))
            brightness = int(job.get("pipeline_brightness") or 0)
            contrast = int(job.get("pipeline_contrast") or 0)
            saturation = int(job.get("pipeline_saturation") or 0)
            if brightness:
                im = ImageEnhance.Brightness(im).enhance(max(.05, 1 + brightness/100))
            if contrast:
                im = ImageEnhance.Contrast(im).enhance(max(.05, 1 + contrast/100))
            if saturation:
                im = ImageEnhance.Color(im).enhance(max(0, 1 + saturation/100))
            cleanup = int(job.get("jpeg_cleanup") or 0)
            if cleanup:
                im = im.filter(ImageFilter.SMOOTH_MORE if cleanup > 60 else ImageFilter.SMOOTH)
            if sharpen:
                amount = 1 + sharpen / 100 * 1.4
                log(f"Applying {sharpen}% sharpening", "info", "pillow", job["id"])
                im = im.filter(ImageFilter.UnsharpMask(radius=1.6, percent=int(sharpen * 1.2),
                                                       threshold=3))
                im = ImageEnhance.Sharpness(im).enhance(amount)
            if job["format"] == "jpg":
                im.convert("RGB").save(path, "JPEG", quality=int(job.get("jpeg_quality") or 92),
                                       subsampling=0, optimize=True)
            elif job["format"] == "webp":
                im.save(path, "WEBP", quality=int(job.get("jpeg_quality") or 92), method=5)
            else:
                im.save(path, "PNG", optimize=True)
    except Exception as e:  # noqa: BLE001
        log(f"Post-processing skipped: {e}", "warn", "pillow", job["id"])
    return path


def run_job(job):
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
    push_job(job)    log(f"Starting {job['name']} with {model['name']} at {job['scale']}x",
        "ok", "job", job["id"])

    passes, ratio = plan_passes(model, int(job["scale"]))
    if len(passes) > 1:
        log(f"{model['name']} tops out at {max(model['scales'])}x, so this runs "
            f"{len(passes)} passes then scales down to land on {job['scale']}x.",
            "info", "job", job["id"])
    if abs(ratio - 1.0) > 0.001 and not PIL_OK:
        log("Install Pillow for an exact final size. Without it the result keeps the "
            "raw engine size.", "warn", "job", job["id"])
        ratio = 1.0

    ext = "jpg" if job["format"] == "jpg" else job["format"]
    stem = Path(job["name"]).stem
    out_name = f"{stem}_{job['scale']}x_{job['id'][:6]}.{ext}"
    out_path = OUTPUT_DIR / out_name
    current = Path(job["src_path"])
    temps = []
    normalized_input = None

    try:
        current, normalized_input = normalize_for_engine(current)
        if normalized_input:
            temps.append(normalized_input)
            log(f"Normalized {job['name']} to PNG for engine compatibility", "info", "decode", job["id"])
        for i, s in enumerate(passes):
            last = (i == len(passes) - 1)
            dst = out_path if last else (OUTPUT_DIR / f".tmp_{job['id']}_{i}.png")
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
            if code != 0 or not dst.exists():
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
        post_process(job, out_path, ratio)

        dims = image_size(out_path)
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
        job.update(status="error", error=str(e), stage=None)
        STATS["failures"] += 1
        log(f"Unexpected problem on {job['name']}: {e}", "error", "job", job["id"])
        log(traceback.format_exc().strip().splitlines()[-1], "error", "job", job["id"])
        push_job(job)
    finally:
        job.pop("_proc", None)
        for t in temps:
            t.unlink(missing_ok=True)


def worker_loop():
    while True:
        with QUEUE_CV:
            while not QUEUE:
                QUEUE_CV.wait()
            job_id = QUEUE.popleft()
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job or job["status"] == "cancelled" or job_id in CANCEL_FLAGS:
            continue
        broadcast("queue", {"remaining": len(QUEUE)})
        run_job(job)
        broadcast("queue", {"remaining": len(QUEUE)})


def enqueue(ids):
    with QUEUE_CV:
        QUEUE.extend(ids)
        QUEUE_CV.notify_all()


def public_job(job):
    hidden = {"_proc", "src_path"}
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
    for part in raw.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, body = part.split(b"\r\n\r\n", 1)
        head_txt = head.decode("utf-8", "replace")
        m = re.search(r'filename="([^"]*)"', head_txt)
        if not m or not m.group(1):
            continue
        if body.endswith(b"\r\n"):
            body = body[:-2]
        out.append((m.group(1), body))
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ---------------------------------------------------------------- output
    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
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
        buf = io.BytesIO()
        count = 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            with JOBS_LOCK:
                for i in ids:
                    j = JOBS.get(i)
                    if j and j["status"] == "done" and j.get("out_name"):
                        fp = OUTPUT_DIR / j["out_name"]
                        if fp.exists():
                            zf.write(fp, j["out_name"])
                            count += 1
        log(f"Packed {count} image{'s' if count != 1 else ''} into a zip", "ok", "http")
        self.send_bytes(buf.getvalue(), "application/zip",
                        f"safelight-{time.strftime('%Y%m%d-%H%M')}.zip")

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
        u = urlparse(self.path)
        p = u.path
        try:
            if p == "/api/upload":
                self.handle_upload()
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                body = {}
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
                "/api/ultimate": self.api_ultimate,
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

    def api_ultimate(self, body):
        action = body.get("action", "")
        try:
            if action == "analyze":
                path = Path(body.get("path", ""))
                if not path.is_file():
                    self.send_json({"error": "File not found"}, 400); return
                self.send_json(quality_analysis(path)); return
            if action == "scan_folder":
                folder = Path(body.get("path", "")).expanduser()
                if not folder.is_dir():
                    self.send_json({"error": "Folder does not exist"}, 400); return
                files = scan_media_folder(folder, bool(body.get("recursive", True)))
                self.send_json({"files": files, "count": len(files)}); return
            if action == "save_project":
                name = safe_name(body.get("name") or "Safelight Project")[:80]
                data = body.get("project") or {}
                data.update({"name": name, "saved_at": time.time(), "app_version": APP_VERSION})
                fp = PROJECT_DIR / (name + ".safelight.json")
                write_json(fp, data)
                self.send_json({"ok": True, "file": str(fp)}); return
            if action == "list_projects":
                rows = []
                for fp in sorted(PROJECT_DIR.glob("*.safelight.json"),
                                 key=lambda x: x.stat().st_mtime, reverse=True):
                    rows.append({"name": fp.stem.replace(".safelight",""),
                                 "file": str(fp), "modified": fp.stat().st_mtime,
                                 "size": fp.stat().st_size})
                self.send_json({"projects": rows[:100]}); return
            if action == "load_project":
                fp = Path(body.get("file",""))
                if not fp.is_file() or fp.parent.resolve() != PROJECT_DIR.resolve():
                    self.send_json({"error":"Project is not inside Safelight projects folder"},400); return
                self.send_json(read_json(fp, {})); return
            if action == "delete_project":
                fp = Path(body.get("file",""))
                if fp.is_file() and fp.parent.resolve() == PROJECT_DIR.resolve():
                    fp.unlink()
                self.send_json({"ok":True}); return
            if action == "watch":
                enabled = bool(body.get("enabled"))
                inp = str(body.get("input") or "").strip()
                out = str(body.get("output") or "").strip()
                if enabled and not Path(inp).is_dir():
                    self.send_json({"error":"Watch input folder does not exist"},400); return
                if enabled:
                    Path(out or (Path(inp)/"enhanced")).mkdir(parents=True, exist_ok=True)
                ULTIMATE_STATE["watch"] = {"enabled":enabled, "input":inp, "output":out, "seen":0}
                SETTINGS.update(watch_enabled=enabled, watch_input=inp, watch_output=out)
                write_json(CONFIG_PATH, SETTINGS)
                self.send_json({"ok":True,"watch":ULTIMATE_STATE["watch"]}); return
            if action == "video_info":
                p = ffmpeg_path()
                self.send_json({"ffmpeg": bool(p), "path": p or "", "tools": dict(TOOLS_STATE),
                                 "note":"Safelight can install Pillow and FFmpeg automatically; no admin install is required in the normal Python build."}); return
            if action == "install_tools":
                threading.Thread(target=ensure_media_tools, daemon=True, name="safelight-tool-repair").start()
                self.send_json({"ok":True,"tools":dict(TOOLS_STATE)}); return
            if action == "process_video":
                src = Path(body.get("path","")).expanduser()
                if not src.is_file():
                    self.send_json({"error":"Video file not found"},400); return
                if not ffmpeg_path():
                    if not ensure_media_tools():
                        self.send_json({"error":"Safelight could not install FFmpeg automatically. Open Video Upscaling → Repair Tools for details."},400); return
                vid = uuid.uuid4().hex[:12]
                job = {"id":vid,"name":src.name,"status":"queued","progress":0,
                       "started":time.time(),"source":str(src)}
                ULTIMATE_STATE["video_jobs"][vid]=job
                threading.Thread(target=process_video_job, args=(job, body), daemon=True).start()
                self.send_json({"ok":True,"job":job}); return
            if action == "process_gif":
                src = Path(body.get("path","")).expanduser()
                if not src.is_file() or not PIL_OK:
                    self.send_json({"error":"GIF processing needs a readable GIF and Pillow."},400); return
                vid = uuid.uuid4().hex[:12]
                job={"id":vid,"name":src.name,"status":"queued","progress":0,
                     "started":time.time(),"source":str(src)}
                ULTIMATE_STATE["video_jobs"][vid]=job
                threading.Thread(target=process_gif_job, args=(job, body), daemon=True).start()
                self.send_json({"ok":True,"job":job}); return
            if action == "video_jobs":
                self.send_json({"jobs":list(ULTIMATE_STATE["video_jobs"].values())[-50:]}); return
            if action == "privacy_clean":
                self.send_json({"ok":True,"removed":privacy_cleanup()}); return
            if action == "system_metrics":
                self.send_json(ultimate_system_metrics()); return
            if action == "import_model":
                result = import_model_files(Path(body.get("path","")).expanduser())
                self.send_json(result, 200 if result.get("ok") else 400); return
            if action == "remove_model":
                mid = safe_name(body.get("model",""))
                mdir = models_dir(find_engine())
                if not mdir:
                    self.send_json({"error":"Models directory unavailable"},400); return
                removed=0
                for f in mdir.glob(mid+".*"):
                    if f.suffix.lower() in (".param",".bin"):
                        f.unlink(missing_ok=True); removed+=1
                self.send_json({"ok":removed>0,"removed":removed}); return
            self.send_json({"error":"Unknown ultimate action"},400)
        except Exception as e:
            log(f"Ultimate tool '{action}' failed: {e}", "error", "ultimate")
            self.send_json({"error":str(e)},500)

    def api_start(self, body):
        ids = body.get("ids") or []
        opts = body.get("options") or {}
        models = ENGINE_STATE["models"]
        model_id = opts.get("model") or SETTINGS["model"]
        model = next((m for m in models if m["id"] == model_id), None)
        if model is None:
            model = models[0] if models else None
        if model is None:
            self.send_json({"error": "No models are installed."}, 400)
            return

        scale = int(opts.get("scale") or 4)
        if scale not in (2, 3, 4, 6, 8, 12, 16):
            scale = 4
        if scale not in model["scales"] and not PIL_OK:
            scale = max(s for s in model["scales"])
            log(f"Without Pillow this model can only do {scale}x, so that is what will run.",
                "warn", "job")

        fmt = opts.get("format", "png")
        if fmt not in ("png", "jpg", "webp"):
            fmt = "png"
        started = []
        with JOBS_LOCK:
            for i in ids:
                j = JOBS.get(i)
                if not j or j["status"] in ("queued", "processing"):
                    continue
                CANCEL_FLAGS.discard(i)
                j.update(
                    status="queued", progress=0, stage="Waiting in line", error=None,
                    model=model["id"], model_name=model["name"], scale=scale, format=fmt,
                    tile=max(0, int(opts.get("tile") or 0)),
                    gpu=opts.get("gpu", "auto"), tta=bool(opts.get("tta")),
                    threads=str(opts.get("threads") or SETTINGS.get("threads", "1:2:2")),
                    sharpen=int(opts.get("sharpen") or 0),
                    jpeg_quality=int(opts.get("jpeg_quality") or 92),
                    pipeline_denoise=int(opts.get("pipeline_denoise") or 0),
                    pipeline_deblur=int(opts.get("pipeline_deblur") or 0),
                    pipeline_brightness=int(opts.get("pipeline_brightness") or 0),
                    pipeline_contrast=int(opts.get("pipeline_contrast") or 0),
                    pipeline_saturation=int(opts.get("pipeline_saturation") or 0),
                    jpeg_cleanup=int(opts.get("jpeg_cleanup") or 0),
                    target_mode=opts.get("target_mode", "scale"),
                    target_value=int(opts.get("target_value") or 2048),
                    out_name=None, out_size=None, out_dims=None, out_thumb=None,
                    seconds=None, command=None,
                )
                started.append(i)
                push_job(j)
        if started:
            enqueue(started)
            log(f"Queued {len(started)} image{'s' if len(started) != 1 else ''} "
                f"on {model['name']} at {scale}x", "ok", "queue")
        self.send_json({"started": started})

    def api_cancel(self, body):
        i = body.get("id")
        self._cancel_one(i)
        self.send_json({"ok": True})

    def api_cancel_all(self, body):
        with JOBS_LOCK:
            targets = [j["id"] for j in JOBS.values() if j["status"] in ("queued", "processing")]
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
            CANCEL_FLAGS.add(i)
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
        patch = body.get("settings") or {}
        changed = []
        for k, v in patch.items():
            if k in DEFAULT_SETTINGS and SETTINGS.get(k) != v:
                SETTINGS[k] = v
                changed.append(k)
        if changed:
            write_json(CONFIG_PATH, SETTINGS)
        self.send_json({"ok": True, "settings": SETTINGS})

    def api_presets(self, body):
        global PRESETS
        action = body.get("action")
        if action == "save":
            name = (body.get("name") or "Preset").strip()[:40]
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
        if length > MAX_UPLOAD_MB * 1024 * 1024:
            self.send_json({"error": f"That file is over the {MAX_UPLOAD_MB} MB limit."}, 413)
            return
        boundary = ctype.split("boundary=", 1)[1].split(";")[0].strip().strip('"').encode()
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
            job_id = uuid.uuid4().hex
            stored = f"{job_id}{ext}"
            dest = UPLOAD_DIR / stored
            if len(payload) > MAX_UPLOAD_MB * 1024 * 1024:
                log(f"Rejected {orig}: file exceeds {MAX_UPLOAD_MB} MB", "warn", "upload")
                continue
            dest.write_bytes(payload)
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
                "scale": None, "format": None, "out_name": None, "out_dims": None,
                "out_size": None, "out_thumb": None, "seconds": None, "command": None,
            }
            with JOBS_LOCK:
                JOBS[job_id] = job
            size_txt = f"{dims[0]}x{dims[1]}" if dims else "unknown size"
            log(f"Received {orig} ({size_txt}, {human_bytes(job['src_size'])})", "ok", "upload")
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


# ===========================================================================
#  SAFELIGHT ULTIMATE ENGINE NOTES
#  This section intentionally documents the product contract so future edits
#  do not reintroduce the comparison, queue, format, or GPU bugs fixed above.
# ===========================================================================
ULTIMATE_FEATURES = {
    "comparison": ["image-local wipe geometry", "fade", "source", "result", "blink", "keyboard accessible handle"],
    "input": ["PNG", "JPEG", "WEBP", "BMP", "TIFF", "GIF first frame", "AVIF when Pillow decoder exists", "HEIF when decoder exists", "JXL when decoder exists", "clipboard", "drag and drop", "batch upload"],
    "output": ["PNG", "JPEG", "WEBP", "exact target sizing", "sharpening", "quality control", "ZIP export"],
    "models": ["installed NCNN discovery", "custom .param/.bin discovery", "official Real-ESRGAN model metadata", "smart model suggestion", "photo", "gentle", "anime", "video", "general", "denoised general"],
    "reliability": ["startup self-test", "Vulkan probing", "OOM advice", "input normalization", "pixel safety limit", "history", "structured logs", "cancellation", "temporary-file cleanup"],
    "workflow": ["presets", "command palette", "tour", "machine diagnostics", "zoom/pan", "loupe", "queue", "persistent settings"],
}

# Official Real-ESRGAN's model zoo lists x4plus, x2plus, RealESRNet x4plus,
# general x4v3, anime 6B and anime-video variants. The portable NCNN build
# currently bundled by Safelight officially documents four directly runnable
# model names; additional checkpoints are therefore advertised as compatible
# metadata/custom-pack targets rather than pretending the bundled binary can
# execute a PyTorch .pth file.


BUILD_MANIFEST = {
    "app": APP_NAME, "version": APP_VERSION,
    "python": ">=3.8", "engine": "Real-ESRGAN ncnn-vulkan",
    "browser": "Chromium/Chrome/Edge or default browser",
    "portable_data": "safelight_data beside the executable",
}



def scan_media_folder(folder, recursive=True):
    exts = ALLOWED_EXT | {".mp4",".mkv",".webm",".avi",".mov",".gif",".apng"}
    it = folder.rglob("*") if recursive else folder.glob("*")
    out=[]
    for p in it:
        if p.is_file() and p.suffix.lower() in exts:
            try:
                out.append({"path":str(p),"name":p.name,"size":p.stat().st_size,
                             "modified":p.stat().st_mtime,"type":p.suffix.lower().lstrip(".")})
            except OSError: pass
    out.sort(key=lambda x:x["path"].lower())
    return out

def quality_analysis(path):
    result={"file":str(path),"name":path.name,"format":path.suffix.lower().lstrip("."),
            "width":0,"height":0,"pixels":0,"file_bytes":path.stat().st_size,
            "megapixels":0,"sharpness":"Unknown","noise":"Unknown",
            "jpeg_artifacts":"Unknown","faces_detected":0,"quality_label":"Unknown"}
    if not PIL_OK:
        result["note"]="Install Pillow for quality analysis."
        return result
    with Image.open(path) as im:
        rgb=im.convert("RGB"); w,h=rgb.size
        result.update(width=w,height=h,pixels=w*h,megapixels=round(w*h/1e6,2))
        gray=rgb.convert("L"); small=gray.resize((min(512,w),min(512,h)))
        vals=list(small.getdata()); mean=sum(vals)/max(1,len(vals))
        variance=sum((v-mean)**2 for v in vals)/max(1,len(vals))
        edge=gray.filter(ImageFilter.FIND_EDGES)
        ev=list(edge.resize((min(512,w),min(512,h))).getdata())
        edge_mean=sum(ev)/max(1,len(ev))
        result["sharpness"]="High" if edge_mean>42 else "Medium" if edge_mean>18 else "Low"
        result["noise"]="High" if variance>3500 else "Medium" if variance>1300 else "Low"
        result["jpeg_artifacts"]="Likely" if path.suffix.lower() in (".jpg",".jpeg") and variance>1800 else "Low/Unknown"
        try:
            import cv2, numpy as np
            detector=cv2.CascadeClassifier(cv2.data.haarcascades+"haarcascade_frontalface_default.xml")
            arr=cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2GRAY)
            result["faces_detected"]=int(len(detector.detectMultiScale(arr,1.1,5,minSize=(32,32))))
        except Exception:
            pass
        result["quality_label"]="Needs restoration" if w*h<300000 or result["sharpness"]=="Low" else (
            "Needs cleanup" if result["noise"]=="High" or result["jpeg_artifacts"]=="Likely" else "Good source")
        result["quality_note"]="Heuristic measurements only; not an objective universal quality score."
    return result

def ultimate_system_metrics():
    total_out=sum((p.stat().st_size for p in OUTPUT_DIR.glob("*") if p.is_file()),0)
    return {"cpu_count":os.cpu_count() or 1,"platform":platform.platform(),
            "free_disk":shutil.disk_usage(DATA_DIR).free,"output_bytes":total_out,
            "output_files":len(list(OUTPUT_DIR.glob("*"))),"gpu":ENGINE_STATE.get("gpus") or [],
            "engine":ENGINE_STATE.get("status"),"models":len(ENGINE_STATE.get("models") or []),
            "uptime":round(time.time()-START_TIME)}

def privacy_cleanup():
    removed=0
    for root in (UPLOAD_DIR, THUMB_DIR):
        for p in root.glob(".normalized_*"):
            try:p.unlink();removed+=1
            except OSError:pass
    for p in DATA_DIR.glob("selftest_*.png"):
        try:p.unlink();removed+=1
        except OSError:pass
    for p in OUTPUT_DIR.glob(".tmp_*"):
        try:p.unlink();removed+=1
        except OSError:pass
    return removed

def import_model_files(folder):
    exe=find_engine()
    if not exe: return {"ok":False,"error":"Engine is not installed yet."}
    mdir=models_dir(exe)
    if not mdir: return {"ok":False,"error":"Engine models directory not found."}
    if not folder.is_dir(): return {"ok":False,"error":"Model folder not found."}
    copied=[]
    for p in folder.iterdir():
        if p.is_file() and p.suffix.lower() in (".param",".bin"):
            shutil.copy2(p,mdir/p.name); copied.append(p.name)
    ENGINE_STATE["models"]=discover_models(exe); push_engine()
    return {"ok":bool(copied),"copied":copied,"models":ENGINE_STATE["models"]}

def _set_tools(**kw):
    with TOOLS_LOCK:
        TOOLS_STATE.update(kw)
        state = dict(TOOLS_STATE)
    broadcast("tools", state)
    return state


def _pip_install(package):
    """Install a missing Python runtime dependency into the current interpreter."""
    log(f"Installing Python dependency: {package}", "info", "bootstrap")
    cmd=[sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", package]
    cp=subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or "pip install failed")[-1200:])


def ffmpeg_path():
    """Return a usable FFmpeg executable, preferring the bundled Python package."""
    p=shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg  # type: ignore
        p=imageio_ffmpeg.get_ffmpeg_exe()
        if p and Path(p).exists():
            return p
    except Exception:
        pass
    return ""


def ensure_media_tools(force=False):
    """Automatically make video/GIF dependencies available without admin rights."""
    try:
        _set_tools(status="installing", message="Preparing video tools…")
        global PIL_OK, Image, ImageFilter, ImageEnhance, ImageOps, PIL_VERSION
        if not PIL_OK:
            _pip_install("Pillow>=10.0")
            from PIL import Image as _Image, ImageFilter as _ImageFilter, ImageEnhance as _ImageEnhance, ImageOps as _ImageOps
            Image, ImageFilter, ImageEnhance, ImageOps = _Image, _ImageFilter, _ImageEnhance, _ImageOps
            PIL_OK=True
            PIL_VERSION=getattr(Image,"__version__","installed")
        p=ffmpeg_path()
        if not p:
            _pip_install("imageio-ffmpeg>=0.5.1")
            p=ffmpeg_path()
        if not p:
            raise RuntimeError("FFmpeg could not be installed automatically")
        _set_tools(status="ready", pillow=True, ffmpeg=True, ffmpeg_path=p, message="Video tools ready")
        log(f"Video tools ready: FFmpeg={p}", "ok", "bootstrap")
        return True
    except Exception as e:
        _set_tools(status="error", message=str(e), pillow=PIL_OK, ffmpeg=bool(ffmpeg_path()), ffmpeg_path=ffmpeg_path())
        log(f"Automatic tool setup failed: {e}", "error", "bootstrap")
        return False


def start_media_tools_bootstrap():
    threading.Thread(target=ensure_media_tools, daemon=True, name="safelight-media-tools").start()


def _video_update(job, **kw):
    job.update(kw); broadcast("ultimate_video", job)

def _run_single_frame(src, dst, body):
    exe=find_engine()
    if not exe: raise RuntimeError("Real-ESRGAN engine is not ready")
    models=ENGINE_STATE.get("models") or []
    model=next((m for m in models if m["id"]==body.get("model")), models[0] if models else None)
    if not model: raise RuntimeError("No installed Real-ESRGAN model")
    scale=int(body.get("scale") or 2)    if scale not in model["scales"]: scale=max(model["scales"])
    cmd=build_command(exe,src,dst,model["id"],scale,
                      {"tile":int(body.get("tile") or 0),"gpu":body.get("gpu","auto"),
                       "tta":bool(body.get("tta",False)),"threads":body.get("threads","1:2:2")})
    cp=subprocess.run(cmd,cwd=str(exe.parent),capture_output=True,text=True,timeout=600)
    if cp.returncode!=0 or not dst.is_file(): raise RuntimeError((cp.stdout+cp.stderr)[-800:])
    return dst

def process_video_job(job, body):
    root=VIDEO_DIR/job["id"]; frames=root/"in"; outs=root/"out"
    try:
        root.mkdir(parents=True,exist_ok=True); frames.mkdir(); outs.mkdir()
        ff=ffmpeg_path()
        if not ff:
            raise RuntimeError("FFmpeg is not ready. Safelight will try to install it automatically.")
        _video_update(job,status="processing",stage="Extracting frames",progress=1)
        subprocess.run([ff,"-y","-i",job["source"],str(frames/"%08d.png")],
                       capture_output=True,text=True,timeout=3600,check=True)
        inputs=sorted(frames.glob("*.png")); total=len(inputs)
        if not total: raise RuntimeError("No video frames were extracted")
        for i,p in enumerate(inputs):
            _run_single_frame(p,outs/p.name,body)
            _video_update(job,progress=int((i+1)/total*90),stage=f"Upscaling frame {i+1}/{total}")
        fps=""
        # ffprobe is optional. Prefer it when available; otherwise derive FPS from FFmpeg output.
        probe=shutil.which("ffprobe")
        if probe:
            pr=subprocess.run([probe,"-v","error","-select_streams","v:0",
                               "-show_entries","stream=r_frame_rate","-of","default=noprint_wrappers=1:nokey=1",
                               job["source"]],capture_output=True,text=True,timeout=30)
            fps=(pr.stdout or "").strip()
        if not fps:
            pr=subprocess.run([ff,"-i",job["source"]],capture_output=True,text=True,timeout=30)
            m=re.search(r"(\d+(?:\.\d+)?)\s*fps", (pr.stderr or ""), re.I)
            fps=m.group(1) if m else "30"
        out=OUTPUT_DIR/(Path(job["source"]).stem+"_safelight_upscaled.mp4")
        cmd=[ff,"-y","-framerate",fps,"-i",str(outs/"%08d.png"),"-i",job["source"],
             "-map","0:v:0","-map","1:a?","-c:v","libx264","-crf",str(body.get("crf",18)),
             "-preset",str(body.get("preset","medium")),"-pix_fmt","yuv420p","-c:a","copy",str(out)]
        subprocess.run(cmd,capture_output=True,text=True,timeout=3600,check=True)
        _video_update(job,status="done",progress=100,stage="Finished",output=str(out),
                      bytes=out.stat().st_size,seconds=round(time.time()-job["started"],1))
    except Exception as e:
        _video_update(job,status="error",progress=100,stage="Failed",error=str(e))
    finally: shutil.rmtree(root,ignore_errors=True)

def process_gif_job(job, body):
    root=VIDEO_DIR/job["id"]; root.mkdir(parents=True,exist_ok=True)
    try:
        if not PIL_OK: raise RuntimeError("Pillow is required for GIF processing")
        src=Path(job["source"])
        with Image.open(src) as im:
            n=getattr(im,"n_frames",1); durations=[]
            for i in range(n):
                im.seek(i); durations.append(im.info.get("duration",100))
                im.convert("RGB").save(root/f"in_{i:06d}.png")
        outs=[]
        for i in range(n):
            outp=root/f"out_{i:06d}.png"; _run_single_frame(root/f"in_{i:06d}.png",outp,body); outs.append(outp)
            _video_update(job,progress=int((i+1)/n*95),stage=f"Upscaling frame {i+1}/{n}")
        frames=[Image.open(p).convert("RGB") for p in outs]
        out=OUTPUT_DIR/(src.stem+"_safelight.gif")
        frames[0].save(out,save_all=True,append_images=frames[1:],duration=durations,loop=0,optimize=False)
        for f in frames:f.close()
        _video_update(job,status="done",progress=100,stage="Finished",output=str(out),
                      bytes=out.stat().st_size,seconds=round(time.time()-job["started"],1))
    except Exception as e:
        _video_update(job,status="error",progress=100,stage="Failed",error=str(e))
    finally: shutil.rmtree(root,ignore_errors=True)

def watch_loop():
    seen=set()
    while True:
        try:
            w=ULTIMATE_STATE["watch"]
            if w.get("enabled") and Path(w.get("input","")).is_dir():
                inp=Path(w["input"]); out=Path(w.get("output") or inp/"enhanced")
                out.mkdir(parents=True,exist_ok=True)
                for f in scan_media_folder(inp,False):
                    p=Path(f["path"])
                    if p in seen or p.parent.resolve()==out.resolve(): continue
                    seen.add(p)
                    jid=uuid.uuid4().hex[:12]
                    stored=UPLOAD_DIR/(safe_name(p.stem)+"_"+jid+p.suffix.lower())
                    shutil.copy2(p,stored)
                    j={"id":jid,"name":p.name,"src_path":str(stored),"src_size":stored.stat().st_size,
                       "src_dims":list(image_size(stored) or (0,0)),"status":"ready","created":time.time(),
                       "stored":stored.name,"thumb":None}
                    mdl=next((m for m in ENGINE_STATE.get("models",[]) if m["id"]==SETTINGS.get("model")),
                             (ENGINE_STATE.get("models") or [{}])[0])
                    j.update(model=mdl.get("id"),model_name=mdl.get("name"),scale=int(SETTINGS.get("scale") or 4),
                             format=SETTINGS.get("format") or "png",tile=int(SETTINGS.get("tile") or 0),
                             gpu=SETTINGS.get("gpu","auto"),tta=bool(SETTINGS.get("tta")),
                             threads=SETTINGS.get("threads","1:2:2"),sharpen=int(SETTINGS.get("sharpen") or 0),
                             jpeg_quality=int(SETTINGS.get("jpeg_quality") or 92),
                             target_mode=SETTINGS.get("target_mode","scale"),
                             target_value=int(SETTINGS.get("target_value") or 2048),
                             pipeline_denoise=int(SETTINGS.get("pipeline_denoise") or 0),
                             pipeline_deblur=int(SETTINGS.get("pipeline_deblur") or 0),
                             pipeline_brightness=int(SETTINGS.get("pipeline_brightness") or 0),
                             pipeline_contrast=int(SETTINGS.get("pipeline_contrast") or 0),
                             pipeline_saturation=int(SETTINGS.get("pipeline_saturation") or 0),
                             jpeg_cleanup=int(SETTINGS.get("jpeg_cleanup") or 0))
                    with JOBS_LOCK:JOBS[jid]=j
                    enqueue([jid])
                    def mirror(jobid=jid,dest=out,original=p.name):
                        for _ in range(720):
                            time.sleep(1)
                            with JOBS_LOCK: jj=JOBS.get(jobid)
                            if not jj:return
                            if jj.get("status")=="done" and jj.get("out_name"):
                                try: shutil.copy2(OUTPUT_DIR/jj["out_name"],dest/(Path(original).stem+"_enhanced"+Path(jj["out_name"]).suffix))
                                except Exception: pass
                                return
                            if jj.get("status")=="error":return
                    threading.Thread(target=mirror,daemon=True).start()
        except Exception as e: log(f"Watch folder: {e}","warn","watch")
        time.sleep(max(1,int(SETTINGS.get("watch_interval",3))))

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

    start_media_tools_bootstrap()
    threading.Thread(target=setup_engine, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
    global WATCH_THREAD_STARTED
    ULTIMATE_STATE["watch"]={"enabled":bool(SETTINGS.get("watch_enabled",False)),
                             "input":SETTINGS.get("watch_input",""),
                             "output":SETTINGS.get("watch_output",""),"seen":0}
    if not WATCH_THREAD_STARTED:
        WATCH_THREAD_STARTED=True
        threading.Thread(target=watch_loop,daemon=True).start()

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
<html lang="en" data-theme="safelight">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Safelight - Real-ESRGAN darkroom</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,400;12..96,600;12..96,800&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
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
  --font-display:'Bricolage Grotesque','Trebuchet MS',system-ui,sans-serif;
  --font-body:'Inter',system-ui,-apple-system,'Segoe UI',sans-serif;
  --font-mono:'JetBrains Mono','SF Mono',Consolas,'Liberation Mono',monospace;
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
</style>
</head>
<body>
<!-- =====================================================================
     ICON SPRITE
     ===================================================================== -->
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<g id="i-studio"><circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/></g>
<g id="i-models"><path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3z"/><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5"/></g>
<g id="i-library"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 15l5-4 4 3 3-2 6 4"/><circle cx="9" cy="9" r="1.4"/></g>
<g id="i-machine"><rect x="3" y="5" width="18" height="12" rx="2"/><path d="M8 21h8M12 17v4M7 9h4M7 12h7"/></g>
<g id="i-guide"><path d="M4 5.5A2.5 2.5 0 016.5 3H11v17H6.5A2.5 2.5 0 004 22V5.5z"/><path d="M20 5.5A2.5 2.5 0 0017.5 3H13v17h4.5a2.5 2.5 0 012.5 2V5.5z"/></g>
<g id="i-settings"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.6 1.6 0 00-1.8-.3 1.6 1.6 0 00-1 1.5V21a2 2 0 11-4 0v-.1A1.6 1.6 0 008 19.4a1.6 1.6 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.6 1.6 0 00.3-1.8 1.6 1.6 0 00-1.5-1H2a2 2 0 110-4h.1A1.6 1.6 0 003.6 8a1.6 1.6 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.6 1.6 0 001.8.3H8a1.6 1.6 0 001-1.5V2a2 2 0 114 0v.1a1.6 1.6 0 001 1.5 1.6 1.6 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.6 1.6 0 00-.3 1.8V8a1.6 1.6 0 001.5 1H22a2 2 0 110 4h-.1a1.6 1.6 0 00-1.5 1z"/></g>
<g id="i-upload"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><path d="M17 8l-5-5-5 5M12 3v12"/></g>
<g id="i-download"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><path d="M7 10l5 5 5-5M12 15V3"/></g>
<g id="i-play"><path d="M6 4l14 8-14 8V4z"/></g>
<g id="i-stop"><rect x="6" y="6" width="12" height="12" rx="1.5"/></g>
<g id="i-plus"><path d="M12 5v14M5 12h14"/></g>
<g id="i-x"><path d="M18 6L6 18M6 6l12 12"/></g>
<g id="i-zoom-in"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5M11 8v6M8 11h6"/></g>
<g id="i-zoom-out"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5M8 11h6"/></g>
<g id="i-fit"><path d="M3 8V5a2 2 0 012-2h3M16 3h3a2 2 0 012 2v3M21 16v3a2 2 0 01-2 2h-3M8 21H5a2 2 0 01-2-2v-3"/></g>
<g id="i-terminal"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3M13 15h4"/></g>
<g id="i-folder"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"/></g>
<g id="i-image"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 16l-5-5L5 20"/></g>
<g id="i-split"><path d="M12 3v18"/><rect x="3" y="5" width="18" height="14" rx="2"/></g>
<g id="i-layers"><path d="M12 3l9 5-9 5-9-5 9-5z"/><path d="M3 13l9 5 9-5M3 17l9 5 9-5"/></g>
<g id="i-lens"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></g>
<g id="i-power"><path d="M12 3v9M6.3 6.3a9 9 0 1011.4 0"/></g>
<g id="i-check"><path d="M20 6L9 17l-5-5"/></g>
<g id="i-alert"><path d="M12 9v4M12 17h.01"/><circle cx="12" cy="12" r="9"/></g>
<g id="i-info"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></g>
<g id="i-chev"><path d="M9 6l6 6-6 6"/></g>
<g id="i-camera"><path d="M3 8a2 2 0 012-2h2l1.5-2h7L17 6h2a2 2 0 012 2v10a2 2 0 01-2 2H5a2 2 0 01-2-2V8z"/><circle cx="12" cy="13" r="3.5"/></g>
<g id="i-pen"><path d="M12 19l7-7-4-4-7 7-1 5 5-1z"/><path d="M15 5l4 4"/></g>
<g id="i-bolt"><path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/></g>
<g id="i-refresh"><path d="M21 12a9 9 0 11-3-6.7L21 8"/><path d="M21 3v5h-5"/></g>
<g id="i-trash"><path d="M4 7h16M10 11v6M14 11v6M5 7l1 13a2 2 0 002 2h8a2 2 0 002-2l1-13M9 7V4h6v3"/></g>
<g id="i-copy"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 01-2-2V4a2 2 0 012-2h9a2 2 0 012 2v1"/></g>
<g id="i-save"><path d="M19 21H5a2 2 0 01-2-2V5a2 2 0 012-2h11l5 5v11a2 2 0 01-2 2z"/><path d="M17 21v-8H7v8M7 3v5h8"/></g>
<g id="i-drag"><path d="M8 6v12M16 6v12"/></g>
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
        <button class="btn ghost small" id="videoTopBtn" title="Video Upscaling">🎞 Video</button>
        <button class="btn ghost small" id="paletteBtn" title="Command palette"><kbd>Ctrl</kbd><kbd>K</kbd></button>
        <button class="btn ghost icon" id="dockToggle" title="Hide the controls panel"><svg data-ico viewBox="0 0 24 24"><use href="#i-split"/></svg></button>
        <button class="btn ghost icon" id="quitBtn" title="Shut Safelight down"><svg data-ico viewBox="0 0 24 24"><use href="#i-power"/></svg></button>
      </div>
    </header>

    <!-- ================= STUDIO ================= -->
    <section class="view on" id="view-studio">
      <div id="studio">
        <div id="stageCol">
          <div id="stageHead">            <div id="stageTitle"><b id="stName">Nothing loaded</b><span id="stInfo">Drop an image anywhere to begin</span></div>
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
              <h2>Put an image under the lamp</h2>
              <p>Safelight runs Real-ESRGAN on your own machine. Nothing is uploaded anywhere, and the original file is never altered.</p>
              <div class="cta">
                <button class="btn go" id="pickBtn"><svg data-ico viewBox="0 0 24 24"><use href="#i-upload"/></svg>Choose images</button>
                <button class="btn" id="tourBtn">Show me around</button>
              </div>
              <div class="hint">Drag files in, or paste with <kbd>Ctrl</kbd> <kbd>V</kbd>. PNG, JPG, WEBP, BMP and TIFF up to <b id="maxMb">256</b> MB. · Ultimate Suite: <kbd>Ctrl</kbd> <kbd>Alt</kbd> <kbd>U</kbd></div>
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
                <label class="switch"><input type="checkbox" id="autoStart" checked><span class="track"></span>
                  <span class="lbl">Start on drop<small>Begin as soon as an image lands.</small></span></label>
                <div class="field">
                  <label>Presets</label>
                  <div class="preset-row" id="presetRow"><span class="mute" style="font-size:12px">None saved yet</span></div>
                  <button class="btn small" id="savePreset" style="margin-top:7px"><svg data-ico viewBox="0 0 24 24"><use href="#i-save"/></svg>Save these settings</button>
                </div>
              </div>
            </details>
          </div>

          <div class="dock-foot">
            <button class="btn go wide" id="startBtn" disabled><svg data-ico viewBox="0 0 24 24"><use href="#i-play"/></svg><span id="startLabel">Upscale</span></button>
            <div class="row">
              <button class="btn small grow" id="startAllBtn" disabled>Run everything</button>
              <button class="btn small stop grow" id="stopAllBtn" disabled>Stop all</button>
            </div>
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
            <div class="ans">On a recent dedicated graphics card, a 1000 by 1000 pixel image at 4x takes a few seconds. On integrated graphics, expect closer to a minute. Without a Vulkan device at all it falls back to the processor and can take several minutes. The Machine page shows which device was found.</div></details>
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
          <div class="keyrow"><kbd>Enter</kbd> Upscale the selection</div>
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

        <h2 style="margin-bottom:14px">Appearance</h2>
        <div class="field" style="margin-bottom:16px">
          <label>Palette</label>
          <div class="segmented" id="themeSeg">
            <button data-theme="safelight" class="on">Safelight</button>
            <button data-theme="ember">Ember</button>
            <button data-theme="ultraviolet">Ultraviolet</button>
            <button data-theme="graphite">Graphite</button>
            <button data-theme="daylight">Daylight</button>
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
          <button class="btn small" data-folder="source">Sources</button>
          <button class="btn small" data-folder="engine">Engine</button>
          <button class="btn small" data-folder="data">All data</button>
        </div>

        <div class="divider"></div>
        <h2 style="margin-bottom:10px">Session</h2>
        <div class="row wrap">
          <button class="btn small" id="restartTour">Replay the walkthrough</button>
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
  <header><h2 id="modalTitle">Title</h2><button class="close" id="modalClose">&times;</button></header>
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
    + (msg ? '<p>' + esc(msg) + '</p>' : '') + '</div><button class="close">&times;</button>';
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
  document.documentElement.dataset.theme = s.theme || "safelight";
  document.documentElement.dataset.motion = s.reduce_motion ? "off" : "on";
  $$("#themeSeg button").forEach(b=> b.classList.toggle("on", b.dataset.theme === (s.theme||"safelight")));
  $("#setMotion").checked = !!s.reduce_motion;
  $("#setSound").checked = !!s.sound;
  $("#setKeep").checked = s.keep_source !== false;
  $("#autoStart").checked = s.auto_start !== false;
  if(s.format){ opts.format = s.format; }
  if(s.scale){ opts.scale = s.scale; }
  if(s.tile !== undefined){ opts.tile = s.tile; $("#tile").value = String(s.tile); }
  if(s.jpeg_quality){ opts.jpeg_quality = s.jpeg_quality; $("#quality").value = s.jpeg_quality; }
  if(s.sharpen !== undefined){ opts.sharpen = s.sharpen; $("#sharpen").value = s.sharpen; }
  opts.threads = s.threads || "1:2:2";
  $("#autoModel").checked = s.auto_model !== false;
  if($("#threadMode")) $("#threadMode").value = s.threads || "1:2:2";
  $$("#formatSeg button").forEach(b=> b.classList.toggle("on", b.dataset.fmt === opts.format));
  $("#qualityField").style.display = opts.format === "png" ? "none" : "";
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
  const noisy = /noisy|night|low.?light|grain|compressed|jpeg|jpg/.test(name);
  let preferred = art ? "realesrgan-x4plus-anime" : noisy ? "realesr-general-wdn-x4v3" : "realesrgan-x4plus";
  if(!models.some(m=>m.id===preferred)) preferred = models[0] && models[0].id;
  if(preferred && preferred !== opts.model){
    opts.model = preferred; renderModelList(); renderLadder();
  }
}
function renderLadder(){
  const m = currentModel(), wrap = $("#ladder");
  const allowed = (S.capabilities && S.capabilities.scales) || [2,3,4];
  const shown = [2,3,4,6,8,16].filter(s=> allowed.includes(s)).slice(0,8);
  if(!shown.includes(opts.scale)) opts.scale = shown.includes(4) ? 4 : shown[shown.length-1];
  wrap.innerHTML = "";
  shown.forEach(s=>{
    const native = m && m.scales.includes(s);
    const b = document.createElement("button");
    b.className = "rung" + (s === opts.scale ? " on" : "");
    b.innerHTML = "<b>" + s + "x</b><small>" + (native ? "native" : "chained") + "</small>";
    b.title = native ? "The model produces this directly"
      : "Runs the model more than once, then resizes to land exactly on " + s + "x";
    b.onclick = ()=>{ opts.scale = s; saveSettings({scale:s}); renderLadder(); renderProjection(); };
    wrap.appendChild(b);
  });
  renderProjection();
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
    note = "Size target is on, so the enlargement number is only used to get there. ";
  }
  $("#projFrom").textContent = w.toLocaleString() + " x " + h.toLocaleString();
  $("#projTo").textContent = nw.toLocaleString() + " x " + nh.toLocaleString();
  const mp = nw*nh/1e6;
  const rough = Math.round(nw*nh*(opts.format === "png" ? 2.1 : opts.format === "webp" ? 0.42 : 0.48));
  let sub = note + mp.toFixed(1) + " MP, roughly " + fmtBytes(rough) + " as "
    + opts.format.toUpperCase() + ".";
  if(m && !m.scales.includes(opts.scale) && opts.target_mode === "scale"){
    const passes = Math.ceil(Math.log(opts.scale)/Math.log(Math.max.apply(null, m.scales)));
    sub += " " + m.name + " runs " + passes + " times to reach this.";
    box.classList.add("warn");
  }
  if(mp > 120){ sub += " That is very large and may take a long time."; box.classList.add("warn"); }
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
      + '<button class="kill" title="Remove">&times;</button>';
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
    : fmtDims(j.src_dims) + "   ·   " + fmtBytes(j.src_size) + "   ·   " + fmtMP(j.src_dims);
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

  imgBefore.src = "/files/source/" + encodeURIComponent(j.stored) + "?v=" + (j.created||Date.now());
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
  if(e.key === "ArrowRight"){ V.split = Math.min(1, V.split + .04); applyCompare(); }});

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
  return S.jobs.filter(j=> j.status !== "queued" && j.status !== "processing").map(j=> j.id);
}

$("#startBtn").onclick = ()=>{
  const j = S.jobs.find(x=> x.id === selected);
  startIds(j && j.status !== "queued" && j.status !== "processing" ? [j.id] : pendingIds());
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
  const note = toast("Loading " + list.length + " file" + (list.length>1?"s":""), "", "info");
  let done = 0, ok = [];
  const next = ()=>{
    if(!list.length){
      note.classList.add("out"); setTimeout(()=> note.remove(), 200);
      uploading = 0;
      if(ok.length && (S.settings.auto_start !== false)) startIds(ok);
      if(ok.length) select(ok[ok.length-1]);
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
      .then(r=> r.json())
      .then(res=>{
        if(res.error){ toast("Could not load " + f.name, res.error, "bad"); }
        else if(res.jobs){ res.jobs.forEach(j=>{
          if(!S.jobs.some(x=> x.id === j.id)) S.jobs.push(j);
          ok.push(j.id);
        }); renderAll(); }
      })
      .catch(e=> toast("Upload failed", e.message, "bad"))
      .finally(()=>{ done++; note.querySelector("b").textContent =
        "Loading " + (done + list.length) + " files, " + done + " in"; next(); });
  };
  uploading = list.length;
  next();
}
$("#fileInput").onchange = e=>{ uploadFiles(e.target.files); e.target.value = ""; };
$("#pickBtn").onclick = ()=> $("#fileInput").click();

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
  }
  renderProjection();
};
$("#targetValue").oninput = ()=>{ opts.target_value = +$("#targetValue").value;
  syncRanges(); renderProjection(); };
$("#autoStart").onchange = ()=> saveSettings({auto_start: $("#autoStart").checked});
$("#setMotion").onchange = ()=> saveSettings({reduce_motion: $("#setMotion").checked});
$("#setSound").onchange = ()=>{ saveSettings({sound: $("#setSound").checked}); if($("#setSound").checked) ping(); };
$("#setKeep").onchange = ()=> saveSettings({keep_source: $("#setKeep").checked});
$("#autoModel").onchange = ()=> saveSettings({auto_model: $("#autoModel").checked});
if($("#threadMode")) $("#threadMode").onchange = ()=> { opts.threads=$("#threadMode").value; saveSettings({threads:opts.threads}); };
$$("#themeSeg button").forEach(b=> b.onclick = ()=> saveSettings({theme:b.dataset.theme}));
$("#dockToggle").onclick = ()=> $("#studio").classList.toggle("dock-closed");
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
    "<p>4x is the number these networks were trained on and where they look their best. "
    + "2x and 3x are genuinely native only on the fast illustration model; elsewhere they are "
    + "produced by enlarging to 4x and shrinking back, which is still a good result.</p>"
    + "<p>Above 4x the model runs more than once. Every pass compounds whatever it invented in "
    + "the pass before, so 16x is an effect, not a restoration.</p>"],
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
          : '<span class="mute">No Vulkan device was reported. The engine will fall back to the '
            + 'processor, which works but is slow.</span>')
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
  {el:"#empty", title:"This is the light table",
   text:"Drop images anywhere in the window, or press Choose images. Everything stays on this computer; nothing is sent anywhere."},
  {el:"#blockModels", title:"Pick a model that matches the picture",
   text:"Photograph for camera shots, Illustration for drawings. This choice matters more than any other setting here."},
  {el:"#blockScale", title:"Then choose how much bigger",
   text:"4x is what these networks were trained for. Anything higher runs the model more than once, so it takes longer and invents more."},
  {el:"#startBtn", title:"Press this and watch",
   text:"Progress along the bottom of the frame is the real number the engine reports, not an estimate."},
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
  else if(e.key === "Enter"){ $("#startBtn").click(); }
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
  const pending = S.jobs.filter(j=> j.status !== "queued" && j.status !== "processing").length;
  const busy = S.jobs.some(j=> j.status === "queued" || j.status === "processing");
  const ready = S.engine.status === "ready";
  const sel = S.jobs.find(j=> j.id === selected);

  $("#startBtn").disabled = !ready || pending === 0;
  $("#startLabel").textContent =
    sel && sel.status !== "queued" && sel.status !== "processing"
      ? (sel.status === "done" ? "Upscale again" : "Upscale this image")
      : pending > 1 ? "Upscale " + pending + " images" : "Upscale";
  $("#startAllBtn").disabled = !ready || pending === 0;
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
  syncRanges();
  connect();
  api("/api/state").then(st=>{
    applyState(st);
    loadLog();
    if(!(st.settings||{}).tour_done){
      setTimeout(()=>{ if(!S.jobs.length) startTour(); }, 900);
    }
  }).catch(()=>{
    toast("Cannot reach the local server", "Is the script still running in your terminal?", "bad");
  });
  setInterval(()=>{ if(!es || es.readyState === 2) api("/api/state").then(applyState).catch(()=>{}); }, 4000);
}
boot();

})();

/* SAFELIGHT ULTIMATE SUITE 4.0 — local-only tools, no API key */
(()=>{
const q=s=>document.querySelector(s), escU=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const uapi=(action,data={})=>fetch("/api/ultimate",{method:"POST",headers:{"Content-Type":"application/json"},
 body:JSON.stringify(Object.assign({action},data))}).then(async r=>{const d=await r.json();if(!r.ok||d.error)throw Error(d.error||"Request failed");return d});
const st=document.createElement("style");st.textContent=`
#ultimatePanel{position:fixed;z-index:190;inset:7vh 5vw;display:none;background:var(--panel);border:1px solid var(--line);border-radius:18px;box-shadow:0 28px 90px rgba(0,0,0,.6);overflow:hidden}
#ultimatePanel.on{display:grid;grid-template-rows:auto 1fr}#ultimatePanel .uh{padding:18px 20px;border-bottom:1px solid var(--line-soft);display:flex;align-items:center;gap:12px}.uclose{margin-left:auto}
#ultimateBody{display:grid;grid-template-columns:190px 1fr;min-height:0}#uNav{padding:12px;border-right:1px solid var(--line-soft);overflow:auto}
#uNav button{width:100%;text-align:left;padding:10px 11px;margin-bottom:4px;background:transparent;color:var(--text-dim);border:0;border-radius:7px;cursor:pointer}
#uNav button.on,#uNav button:hover{background:var(--raise);color:var(--text)}#uContent{overflow:auto;padding:20px}.uview{display:none}.uview.on{display:block}
.ucards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}.ucard{padding:14px;border:1px solid var(--line-soft);background:var(--sunken);border-radius:10px}.ucard b{font-size:20px}.ucard small{display:block;color:var(--text-dim);margin-top:5px}
.ufields{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}.ufields label{display:flex;flex-direction:column;gap:6px;color:var(--text-dim);font-size:12px}.ufields input,.ufields select{background:var(--sunken);border:1px solid var(--line);color:var(--text);border-radius:7px;padding:9px}
.urow{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.uout{margin-top:14px;white-space:pre-wrap}.upreset{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:9px;margin-top:12px}.upreset button{padding:11px;border:1px solid var(--line);background:var(--raise);color:var(--text);border-radius:8px;cursor:pointer}
@media(max-width:760px){#ultimatePanel{inset:2vh 2vw}#ultimateBody{grid-template-columns:1fr}#uNav{display:flex;overflow:auto;border-right:0;border-bottom:1px solid var(--line-soft)}#uNav button{white-space:nowrap;width:auto}}`;
document.head.appendChild(st);
const p=document.createElement("div");p.id="ultimatePanel";p.innerHTML=`
<div class="uh"><div><h2>Safelight Ultimate Suite</h2><small class="mute">Local tools · no API key · no cloud AI</small></div><button class="btn ghost icon uclose">×</button></div>
<div id="ultimateBody"><nav id="uNav"><button class="on" data-uv="dashboard">📊 Dashboard</button><button data-uv="pipeline">✨ Pipeline</button><button data-uv="batch">📦 Batch & Watch</button><button data-uv="video">🎞 Video / GIF</button><button data-uv="compare">🖼 Compare Lab</button><button data-uv="print">🖨 Print & Social</button><button data-uv="projects">📁 Projects</button><button data-uv="models">🤖 Model Center</button><button data-uv="privacy">🔐 Privacy</button></nav>
<main id="uContent">
<section class="uview on" id="uv-dashboard"><h2>Performance dashboard</h2><div class="ucards" id="uStats"></div><div class="urow" style="margin-top:15px"><button class="btn small" id="uRefresh">Refresh</button><button class="btn small ghost" id="uAnalyze">Analyze selected image</button></div><div class="uout" id="uAnalyzeOut"></div></section>
<section class="uview" id="uv-pipeline"><h2>Local enhancement pipeline</h2><p class="mute">Deterministic Pillow filters + installed Real-ESRGAN. No API key.</p><div class="ufields"><label>Preset<select id="upPreset"><option value="photo">Old Photo Restore</option><option value="clean">Clean Detail</option><option value="color">Color Boost</option><option value="document">Document Cleanup</option></select></label><label>Denoise<input id="upDenoise" type="range" min="0" max="100" value="0"></label><label>Deblur/detail<input id="upDeblur" type="range" min="0" max="100" value="0"></label><label>JPEG cleanup<input id="upJPEG" type="range" min="0" max="100" value="0"></label><label>Brightness<input id="upBright" type="range" min="-30" max="30" value="0"></label><label>Contrast<input id="upContrast" type="range" min="-30" max="30" value="0"></label><label>Saturation<input id="upSat" type="range" min="-30" max="30" value="0"></label><label>Final sharpening<input id="upSharp" type="range" min="0" max="100" value="0"></label></div><div class="upreset"><button data-upreset="photo">Old photos</button><button data-upreset="clean">Clean detail</button><button data-upreset="color">Color boost</button><button data-upreset="document">Document</button></div><div class="urow" style="margin-top:14px"><button class="btn go" id="uApplyPipeline">Apply to selected</button><button class="btn small ghost" id="uSavePipeline">Save as preset</button></div></section>
<section class="uview" id="uv-batch"><h2>Batch Processor & Watch Folder</h2><div class="ufields"><label>Folder path<input id="uFolder" placeholder="D:\\Photos"></label><label>Output folder<input id="uOutFolder" placeholder="D:\\Enhanced"></label></div><div class="urow" style="margin-top:12px"><button class="btn small" id="uScan">Scan folder</button><label><input id="uRecursive" type="checkbox" checked> Recursive</label><button class="btn small go" id="uWatch">Start watch folder</button><button class="btn small stop" id="uStopWatch">Stop watch</button></div><div id="uBatchOut" class="uout"></div></section>
<section class="uview" id="uv-video"><h2>Video / Animated image lab</h2><p class="mute">FFmpeg on PATH is required for video. GIF uses Pillow. Frames stay local.</p><div class="ufields"><label>Input path<input id="uVideoPath" placeholder="D:\\video.mp4 or D:\\anim.gif"></label><label>Scale<select id="uVideoScale"><option>2</option><option>3</option><option>4</option></select></label><label>CRF<input id="uCRF" type="number" value="18" min="10" max="35"></label><label>Preset<select id="uVPreset"><option>medium</option><option>fast</option><option>slow</option></select></label></div><div class="urow" style="margin-top:12px"><button class="btn small" id="uFF">Check / Install FFmpeg</button><button class="btn go" id="uVideoRun">Upscale video</button><button class="btn" id="uGifRun">Upscale GIF</button></div><div id="uToolStatus" class="uout" style="margin-top:10px">Checking FFmpeg…</div><div id="uVideoOut" class="uout"></div></section>
<section class="uview" id="uv-compare"><h2>Compare Lab</h2><p class="mute">Studio comparison already uses image-local coordinates so the wipe stays aligned during zoom/pan.</p><div class="urow"><button class="btn small" data-cmode="slide">Wipe</button><button class="btn small" data-cmode="side">Side</button><button class="btn small" data-cmode="diff">Difference</button><button class="btn small" data-cmode="blink">Blink</button></div></section>
<section class="uview" id="uv-print"><h2>Print & Social Presets</h2><div class="upreset"><button data-print="instagram">Instagram 1080</button><button data-print="story">Story 1080×1920</button><button data-print="youtube">YouTube 4K</button><button data-print="thumbnail">Thumbnail</button><button data-print="whatsapp">WhatsApp</button><button data-print="wallpaper">Wallpaper 4K</button><button data-print="a4">A4 @300 DPI</button><button data-print="a3">A3 @300 DPI</button><button data-print="4x6">4×6 @300 DPI</button><button data-print="5x7">5×7 @300 DPI</button><button data-print="8x10">8×10 @300 DPI</button></div><div id="uPrintOut" class="uout"></div></section>
<section class="uview" id="uv-projects"><h2>Projects</h2><p class="mute">Stored locally in safelight_data/projects.</p><div class="urow"><input id="uProjectName" placeholder="Project name"><button class="btn small go" id="uSaveProject">Save current project</button><button class="btn small" id="uListProjects">Refresh projects</button></div><div id="uProjects" class="uout"></div></section>
<section class="uview" id="uv-models"><h2>Model Center</h2><p class="mute">Import local .param/.bin model pairs. No API key required.</p><div class="urow"><input id="uModelFolder" placeholder="Folder containing .param + .bin"><button class="btn small go" id="uImportModel">Import models</button></div><div id="uModels" class="uout"></div></section>
<section class="uview" id="uv-privacy"><h2>Privacy & Maintenance</h2><p>Temporary files only are removed here; original photos and finished outputs are preserved.</p><div class="urow"><button class="btn small" id="uClean">Clean temporary files</button><button class="btn small" id="uOpenData">Open data folder</button></div><div id="uPrivacyOut" class="uout"></div></section>
</main></div>`;document.body.appendChild(p);
function showU(v){document.querySelectorAll("#uNav button").forEach(b=>b.classList.toggle("on",b.dataset.uv===v));document.querySelectorAll("#uContent .uview").forEach(x=>x.classList.toggle("on",x.id==="uv-"+v))}
document.querySelectorAll("#uNav button").forEach(b=>b.onclick=()=>showU(b.dataset.uv));p.querySelector(".uclose").onclick=()=>p.classList.remove("on");
const top=document.createElement("button");top.className="btn ghost small";top.textContent="Ultimate";top.title="Ultimate Suite";const te=document.querySelector(".topbar-end");if(te)te.insertBefore(top,te.firstChild);top.onclick=()=>{p.classList.add("on");uRefresh()};
const videoTop=document.getElementById("videoTopBtn");if(videoTop)videoTop.onclick=()=>{p.classList.add("on");showU("video");uVideoTools()};
function current(){return(S.jobs||[]).find(j=>j.id===selected)}
function uRefresh(){uapi("system_metrics").then(d=>q("#uStats").innerHTML=`<div class="ucard"><b>${d.models}</b><small>Installed models</small></div><div class="ucard"><b>${d.output_files}</b><small>Output files</small></div><div class="ucard"><b>${fmtBytes(d.output_bytes)}</b><small>Output data</small></div><div class="ucard"><b>${fmtBytes(d.free_disk)}</b><small>Free disk</small></div><div class="ucard"><b>${d.cpu_count}</b><small>CPU threads</small></div><div class="ucard"><b>${escU((d.gpu||[])[0]?.name||"CPU / Vulkan unknown")}</b><small>Graphics</small></div>`).catch(e=>toast("Ultimate",e.message,"bad"))}
q("#uRefresh").onclick=uRefresh;q("#uAnalyze").onclick=()=>{const j=current();if(!j)return toast("Analyze","Select an image first","warn");uapi("analyze",{path:j.src_path||""}).then(d=>q("#uAnalyzeOut").innerHTML=`<b>${escU(d.name)}</b><br>${d.width}×${d.height} · ${d.megapixels} MP · ${fmtBytes(d.file_bytes)}<br>Sharpness: <b>${d.sharpness}</b> · Noise: <b>${d.noise}</b> · JPEG artifacts: <b>${d.jpeg_artifacts}</b> · Faces detected: ${d.faces_detected}<br><span class="mute">${escU(d.quality_label)} — ${escU(d.quality_note||"")}</span>`).catch(e=>toast("Analyze",e.message,"bad"))};
function pipe(k){const a={photo:[35,20,35,0,8,0,15],clean:[10,30,5,0,8,5,35],color:[5,10,0,5,12,20,25],document:[45,25,60,-5,15,-20,30]}[k]||[0,0,0,0,0,0,0];["#upDenoise","#upDeblur","#upJPEG","#upBright","#upContrast","#upSat","#upSharp"].forEach((s,i)=>q(s).value=a[i])}
document.querySelectorAll("[data-upreset]").forEach(b=>b.onclick=()=>pipe(b.dataset.upreset));q("#upPreset").onchange=e=>pipe(e.target.value);
q("#uApplyPipeline").onclick=()=>{const j=current();if(!j)return toast("Pipeline","Select an image first","warn");const o={model:(S.settings||{}).model,scale:(S.settings||{}).scale||4,format:(S.settings||{}).format||"png",pipeline_denoise:+q("#upDenoise").value,pipeline_deblur:+q("#upDeblur").value,pipeline_brightness:+q("#upBright").value,pipeline_contrast:+q("#upContrast").value,pipeline_saturation:+q("#upSat").value,jpeg_cleanup:+q("#upJPEG").value,sharpen:+q("#upSharp").value};api("/api/start",{ids:[j.id],options:o}).then(()=>toast("Pipeline","Queued with local enhancement stages","ok")).catch(e=>toast("Pipeline",e.message,"bad"))};
q("#uSavePipeline").onclick=()=>{const n=prompt("Preset name","My Enhancement");if(!n)return;api("/api/presets",{action:"save",name:n,options:{pipeline_denoise:+q("#upDenoise").value,pipeline_deblur:+q("#upDeblur").value,pipeline_brightness:+q("#upBright").value,pipeline_contrast:+q("#upContrast").value,pipeline_saturation:+q("#upSat").value,jpeg_cleanup:+q("#upJPEG").value,sharpen:+q("#upSharp").value}}).then(()=>toast("Preset","Saved locally","ok"))};
q("#uScan").onclick=()=>uapi("scan_folder",{path:q("#uFolder").value,recursive:q("#uRecursive").checked}).then(d=>q("#uBatchOut").innerHTML=`Found <b>${d.count}</b> media files.<br>${d.files.slice(0,80).map(x=>escU(x.path)).join("<br>")}${d.count>80?"<br>…":""}`).catch(e=>toast("Batch",e.message,"bad"));
q("#uWatch").onclick=()=>uapi("watch",{enabled:true,input:q("#uFolder").value,output:q("#uOutFolder").value}).then(()=>toast("Watch folder","Monitoring started","ok")).catch(e=>toast("Watch",e.message,"bad"));q("#uStopWatch").onclick=()=>uapi("watch",{enabled:false,input:q("#uFolder").value,output:q("#uOutFolder").value}).then(()=>toast("Watch folder","Stopped","ok"));
function uVideoTools(){uapi("video_info").then(d=>{const t=d.tools||{};const status=q("#uToolStatus");const out=q("#uVideoOut");if(status)status.textContent=t.status==="ready"?"✓ FFmpeg ready":(t.status==="installing"?"Installing FFmpeg…":"FFmpeg needs repair");if(out)out.textContent=t.status==="ready"?"FFmpeg ready: "+(d.path||"bundled executable"):(t.message||"Preparing required tools…");}).catch(e=>{const out=q("#uVideoOut");if(out)out.textContent=e.message;});}
q("#uFF").onclick=()=>{const out=q("#uVideoOut");const status=q("#uToolStatus");if(status)status.textContent="Installing / checking FFmpeg…";if(out)out.textContent="Automatic tool installation started…";uapi("install_tools").then(()=>uVideoTools()).catch(e=>{if(out)out.textContent=e.message;if(status)status.textContent="✗ FFmpeg setup failed";});};uVideoTools();
q("#uVideoRun").onclick=()=>{const path=q("#uVideoPath").value;if(!path)return toast("Video","Enter a local video path","warn");uapi("process_video",{path,scale:+q("#uVideoScale").value,crf:+q("#uCRF").value,preset:q("#uVPreset").value,model:(S.settings||{}).model}).then(d=>{q("#uVideoOut").textContent="Video job "+d.job.id+" started…";const timer=setInterval(()=>uapi("video_jobs").then(x=>{const j=x.jobs.find(z=>z.id===d.job.id);if(!j)return;q("#uVideoOut").textContent=`${j.stage||j.status} · ${j.progress||0}%`+(j.output?`\nOutput: ${j.output}`:"");if(j.status==="done"||j.status==="error")clearInterval(timer)}),1000)}).catch(e=>toast("Video",e.message,"bad"))};
q("#uGifRun").onclick=()=>{const path=q("#uVideoPath").value;if(!path)return toast("GIF","Enter a local GIF path","warn");uapi("process_gif",{path,scale:+q("#uVideoScale").value,model:(S.settings||{}).model}).then(d=>q("#uVideoOut").textContent="GIF job "+d.job.id+" started.").catch(e=>toast("GIF",e.message,"bad"))};
document.querySelectorAll("[data-cmode]").forEach(b=>b.onclick=()=>{showView("studio");setTimeout(()=>setCompare(b.dataset.cmode),80);p.classList.remove("on")});
const pm={instagram:[1080,1080],story:[1080,1920],youtube:[3840,2160],thumbnail:[1280,720],whatsapp:[1600,1200],wallpaper:[3840,2160],a4:[3508,2480],a3:[4961,3508],"4x6":[1800,1200],"5x7":[2100,1500],"8x10":[3000,2400]};
document.querySelectorAll("[data-print]").forEach(b=>b.onclick=()=>{const [w,h]=pm[b.dataset.print];q("#uPrintOut").innerHTML=`<b>${b.textContent}</b><br>Target: ${w.toLocaleString()} × ${h.toLocaleString()} px`;opts.target_mode="width";opts.target_value=w;saveSettings({target_mode:"width",target_value:w});renderProjection()});
q("#uSaveProject").onclick=()=>{const name=q("#uProjectName").value.trim()||"Safelight Project";uapi("save_project",{name,project:{settings:Object.assign({},S.settings),selected,job_ids:(S.jobs||[]).map(j=>j.id)}}).then(()=>toast("Project","Saved locally","ok")).catch(e=>toast("Project",e.message,"bad"))};
q("#uListProjects").onclick=()=>uapi("list_projects").then(d=>q("#uProjects").innerHTML=d.projects.map(x=>`<div class="ucard"><b>${escU(x.name)}</b><small>${new Date(x.modified*1000).toLocaleString()} · ${fmtBytes(x.size)}</small></div>`).join("")||"No projects yet.");
q("#uImportModel").onclick=()=>uapi("import_model",{path:q("#uModelFolder").value}).then(d=>toast("Models",`Imported ${d.copied.length} files`,"ok")).catch(e=>toast("Models",e.message,"bad"));
q("#uClean").onclick=()=>uapi("privacy_clean").then(d=>q("#uPrivacyOut").textContent=`Removed ${d.removed} temporary files. Originals and outputs were kept.`);q("#uOpenData").onclick=()=>api("/api/open-folder",{which:"data"});
window.addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.altKey&&e.key.toLowerCase()==="u"){e.preventDefault();p.classList.toggle("on")}});
})();

</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()