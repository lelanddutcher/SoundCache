# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Sound Cache desktop app (macOS, arm64, onedir .app).

Build:  ~/venvs/sound-vault/bin/pyinstaller packaging/SoundCache.spec \
            --distpath dist --workpath build/pyi --noconfirm
Then sign + notarize with packaging/sign_and_notarize.sh.
"""
import os
import tomllib
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).resolve().parent          # packaging/ -> repo root
SRC = ROOT / "src"
# One version for the bundle, Info.plist and the running app: pyproject's [project].
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]

datas = []
binaries = []
hiddenimports = []

# App resources are loaded at runtime via Path(__file__).parent / {fonts,assets},
# so they must land at sound_vault/ui/{fonts,assets} in the frozen tree.
datas += [
    (str(SRC / "sound_vault" / "ui" / "fonts"), "sound_vault/ui/fonts"),
    (str(SRC / "sound_vault" / "ui" / "assets"), "sound_vault/ui/assets"),
]

# Node assets for the TikTok login + capture (Playwright's JS driver). At runtime
# tiktok_auth/factory resolve these from sys._MEIPASS when frozen.
#
# Chromium IS bundled (see below). Relying on the shared ~/Library/Caches/ms-playwright
# cache meant capture broke in two ways: a fresh Mac has no browser at all, and any other
# tool installing a newer Playwright prunes the exact revision we need. Both surface only
# as "Executable doesn't exist" at capture time.
for _cjs in ("tiktok_login.cjs", "youtube_login.cjs", "capture_tiktok_audio.cjs", "capture_usage_count.cjs", "launch_chromium.cjs"):
    datas += [(str(ROOT / "scripts" / _cjs), "scripts")]
datas += [(str(ROOT / "package.json"), ".")]
# Ship our dist-info so importlib.metadata reports the real version in the frozen app
# (otherwise sound_vault/__init__.py falls back to its literal).
try:
    datas += copy_metadata("sound-vault-desktop")
except Exception as exc:  # not pip-installed in this venv: the literal fallback applies
    print(f"[spec] copy_metadata skipped: {exc}")

# Chromium is NOT added here. PyInstaller runs every Mach-O it collects through
# process_collected_binary(), which ad-hoc re-signs it — that fails outright on
# Chromium's nested "Google Chrome for Testing.app". The browser is copied into the
# built .app afterwards by packaging/add_browser.sh, before signing.
if (ROOT / "node_modules").is_dir():
    datas += [(str(ROOT / "node_modules"), "node_modules")]

# Portable node + ffmpeg + ffprobe (arm64) so the app needs no Homebrew.
# ensure_media_tools_on_path() prepends this dir (sys._MEIPASS/bin) to PATH when frozen.
_vendor_bin = ROOT / "packaging" / "vendor" / "bin"
if _vendor_bin.is_dir():
    datas += [(str(_vendor_bin), "bin")]

# Native / data-carrying deps that PyInstaller's static analysis under-collects
# (ctranslate2 + PyAV ffmpeg dylibs, mlx's Metal lib, whisper VAD assets, etc.).
for pkg in ("faster_whisper", "ctranslate2", "av", "mlx", "mlx_whisper",
            "qwen3_asr_mlx", "soundfile",
            "tokenizers", "huggingface_hub", "yt_dlp", "certifi"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception as exc:  # a missing optional dep should not abort the build
        print(f"[spec] collect_all({pkg}) skipped: {exc}")

# Our own package: collect submodules (many are imported lazily) but drop the
# server-only relay/agent trees so we don't drag fastapi/uvicorn/psycopg in.
hiddenimports += [
    m for m in collect_submodules("sound_vault")
    if not m.startswith(("sound_vault.relay", "sound_vault.agent"))
]
hiddenimports += ["Foundation"]  # pyobjc: macOS app-menu-name patch in app.py
hiddenimports += ["sniffio"]     # optional/delayed httpx+anyio dep the graph misses

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(SRC)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter", "matplotlib", "PyQt5", "PyQt6", "IPython", "pytest",
        "fastapi", "uvicorn", "starlette", "psycopg", "psycopg2",
        # torch is only referenced by the optional dependency-diagnostics probe; the real
        # ASR path is ctranslate2 + mlx, so drop the whole torch family (~300MB) + friends.
        "torch", "torchvision", "torchaudio", "torchgen", "functorch",
        "triton", "tensorboard",
        # Qt modules the app never imports (it uses only QtCore/Gui/Widgets/Multimedia/Network)
        "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
        "PySide6.QtWebChannel", "PySide6.QtQuick3D", "PySide6.QtCharts",
        "PySide6.QtDataVisualization", "PySide6.Qt3DCore", "PySide6.Qt3DRender",
        "PySide6.Qt3DExtras", "PySide6.QtPdf", "PySide6.QtPdfWidgets", "PySide6.QtDesigner",
        "PySide6.QtHelp", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtBluetooth",
        "PySide6.QtPositioning", "PySide6.QtSensors", "PySide6.QtSerialPort",
        "PySide6.QtWebSockets",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Sound Cache",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # GUI / windowed
    disable_windowed_traceback=False,
    argv_emulation=False,   # avoid Carbon/Qt event-loop contention at launch
    target_arch=None,       # match the running interpreter (arm64)
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, upx_exclude=[], name="Sound Cache")

app = BUNDLE(
    coll,
    name="Sound Cache.app",
    icon=str(SRC / "sound_vault" / "ui" / "assets" / "AppIcon.icns"),
    bundle_identifier="io.soundcache.app",
    version=VERSION,
    info_plist={
        "CFBundleName": "Sound Cache",
        "CFBundleDisplayName": "Sound Cache",
        "CFBundleShortVersionString": VERSION,
        "CFBundleVersion": VERSION,
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "12.0",
        "LSApplicationCategoryType": "public.app-category.music",
        "NSRequiresAquaSystemAppearance": False,
        "CFBundleURLTypes": [
            {"CFBundleURLName": "io.soundcache.deeplink", "CFBundleURLSchemes": ["soundcache"]},
        ],
    },
)
