"""Build standalone Official PC Client binary into ``dist/`` using PyInstaller.

Output:
- Windows: ``dist/ark-dimo-costruler-pc.exe`` (single-file windowed HUD executable,
  defaulting to 2560x1440 ``pc_1440p`` with bundled profiles and calibrated LUTs).

Usage:
    python scripts/build_pc_dist.py
    python scripts/build_pc_dist.py --console   # keep terminal open for diagnostics
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "ark-dimo-costruler-pc"
ENTRY_SCRIPT = ROOT / "scripts" / "launch_pc_ruler.py"
PROFILES_DIR = ROOT / "configs" / "profiles"
LUT_DIR = ROOT / "configs" / "lut"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build" / "pc"

EXCLUDED_MODULES: tuple[str, ...] = (
    "PySide6",
    "PyQt5",
    "PyQt6",
    "scipy",
    "matplotlib",
    "cv2",
    "pytest",
    "playwright",
    "frida",
    "frida_tools",
    "pyghidra",
    "jpype",
    "capstone",
    "pefile",
    "imageio",
    "imageio_ffmpeg",
    "customtkinter",
    "pypdf",
    "websockets",
    "psutil",
    "win32com",
    "pythoncom",
)


def build(*, console: bool = False, clean: bool = True) -> Path:
    sep = ";" if os.name == "nt" else ":"
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    cmd: list[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onefile",
        "--name",
        APP_NAME,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(BUILD_DIR),
        "--specpath",
        str(BUILD_DIR),
        "--paths",
        str(ROOT / "src"),
        "--add-data",
        f"{PROFILES_DIR}{sep}configs/profiles",
        "--add-data",
        f"{LUT_DIR}{sep}configs/lut",
        "--hidden-import",
        "pystray._win32" if sys.platform == "win32" else "pystray._xorg",
    ]
    if clean:
        cmd.append("--clean")
    cmd.append("--console" if console else "--windowed")

    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])

    cmd.append(str(ENTRY_SCRIPT))
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    exe_path = DIST_DIR / (f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME)
    size_mb = exe_path.stat().st_size / (1024 * 1024) if exe_path.is_file() else 0.0
    print(f"Built executable: {exe_path} ({size_mb:.1f} MB)")
    return exe_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build ark-dimo-costruler-pc binary into dist/.")
    parser.add_argument("--console", action="store_true", help="Attach console window (Windows diagnostics).")
    parser.add_argument("--no-clean", action="store_true", help="Reuse previous PyInstaller cache.")
    args = parser.parse_args()
    build(console=args.console, clean=not args.no_clean)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
