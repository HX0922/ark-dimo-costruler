"""Build standalone Emulator-branch binaries into ``dist/`` using PyInstaller.

Outputs (distinguished from PC builds via ``-emulator`` suffix):
- Windows: ``dist/ark-dimo-costruler-emulator.exe`` (single-file windowed HUD executable)
- macOS:   ``dist/ark-dimo-costruler-emulator.app`` + ``dist/ark-dimo-costruler-emulator-macos.zip``

Usage:
    python scripts/build_emulator_dist.py
    python scripts/build_emulator_dist.py --console   # keep terminal open for diagnostics
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "ark-dimo-costruler-emulator"
ENTRY_SCRIPT = ROOT / "scripts" / "launch_mumu_ruler.py"
PROFILES_DIR = ROOT / "configs" / "profiles"
LUT_DIR = ROOT / "configs" / "lut"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build" / "emulator"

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
    "dxcam",
    "win32com",
    "pythoncom",
)


def _archive_macos_app(app_path: Path, zip_path: Path) -> None:
    """Package a macOS ``.app`` bundle preserving symlinks & executable permissions."""
    if zip_path.exists():
        zip_path.unlink()
    if shutil.which("codesign"):
        subprocess.run(
            ["codesign", "--force", "--deep", "--sign", "-", str(app_path)],
            check=False,
        )
    if shutil.which("ditto"):
        subprocess.run(
            ["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app_path), str(zip_path)],
            check=True,
        )
        return
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(app_path.rglob("*")):
            if item.is_file():
                zf.write(item, item.relative_to(app_path.parent))


def build(*, console: bool = False, clean: bool = True) -> Path:
    sep = ";" if os.name == "nt" else ":"
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    cmd: list[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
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
        "pystray._win32" if sys.platform == "win32" else "pystray._darwin",
    ]
    if clean:
        cmd.append("--clean")

    if sys.platform == "darwin":
        # macOS standard distributable .app bundle
        cmd.extend(
            [
                "--onedir",
                "--windowed",
                "--osx-bundle-identifier",
                "com.arkdimo.costruler.emulator",
            ]
        )
    else:
        # Windows single-file .exe
        cmd.append("--onefile")
        if console:
            cmd.append("--console")
        else:
            cmd.append("--windowed")

    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])

    cmd.append(str(ENTRY_SCRIPT))
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    if sys.platform == "darwin":
        app_path = DIST_DIR / f"{APP_NAME}.app"
        zip_path = DIST_DIR / f"{APP_NAME}-macos.zip"
        if app_path.is_dir():
            _archive_macos_app(app_path, zip_path)
            size_mb = zip_path.stat().st_size / (1024 * 1024)
            print(f"Built macOS bundle: {app_path}")
            print(f"Built macOS archive: {zip_path} ({size_mb:.1f} MB)")
        return app_path

    exe_path = DIST_DIR / (f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME)
    size_mb = exe_path.stat().st_size / (1024 * 1024) if exe_path.is_file() else 0.0
    print(f"Built executable: {exe_path} ({size_mb:.1f} MB)")
    return exe_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build ark-dimo-costruler-emulator binary into dist/.")
    parser.add_argument("--console", action="store_true", help="Attach console window (Windows diagnostics).")
    parser.add_argument("--no-clean", action="store_true", help="Reuse previous PyInstaller cache.")
    args = parser.parse_args()
    build(console=args.console, clean=not args.no_clean)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
