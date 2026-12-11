"""Build standalone Official PC Client binaries into ``dist/`` using PyInstaller.

Outputs:
- Windows: ``dist/ark-dimo-costruler-pc.exe`` (single-file windowed HUD executable,
  defaulting to 2560x1440 ``pc_1440p`` with bundled profiles and calibrated LUTs).
- macOS:   ``dist/ark-dimo-costruler-pc.app`` + ``dist/ark-dimo-costruler-pc-macos.zip``

Usage:
    python scripts/build_pc_dist.py
    python scripts/build_pc_dist.py --console   # keep terminal open for diagnostics
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "ark-dimo-costruler-pc"
DEFAULT_PROFILE = "auto"
ENTRY_SCRIPT = ROOT / "scripts" / "launch_pc_ruler.py"
PROFILES_DIR = ROOT / "configs" / "profiles"
LUT_DIR = ROOT / "configs" / "lut"
DIST_DIR = ROOT / "dist"
BUILD_ROOT = ROOT / "build"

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


def _patch_macos_info_plist(app_path: Path) -> None:
    """Add ScreenCaptureKit usage description to macOS ``.app`` Info.plist."""
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return
    try:
        with plist_path.open("rb") as f:
            info = plistlib.load(f)
        info.setdefault(
            "NSScreenCaptureUsageDescription",
            "需要录屏权限以通过 ScreenCaptureKit 捕获《明日方舟》游戏窗口的印章与费用进度条。",
        )
        info.setdefault("LSMinimumSystemVersion", "12.3")
        with plist_path.open("wb") as f:
            plistlib.dump(info, f)
    except Exception as exc:
        print(f"Warning: could not patch Info.plist ({exc})")


def _archive_macos_app(app_path: Path, zip_path: Path) -> None:
    """Package a macOS ``.app`` bundle preserving symlinks & executable permissions."""
    if zip_path.exists():
        zip_path.unlink()
    _patch_macos_info_plist(app_path)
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


def _write_profile_entry(build_dir: Path, profile: str) -> Path:
    """Generate a thin profile-locked PyInstaller entry shim so renaming the binary keeps its profile."""
    entry_path = build_dir / f"entry_{profile}.py"
    entry_path.write_text(
        f'"""Auto-generated profile-locked entry for {profile}."""\n'
        "from launch_pc_ruler import main_entry\n\n"
        'if __name__ == "__main__":\n'
        f"    raise SystemExit(main_entry(default_profile={profile!r}))\n",
        encoding="utf-8",
    )
    return entry_path


def build(
    *,
    profile: str = DEFAULT_PROFILE,
    app_name: str | None = None,
    console: bool = False,
    clean: bool = True,
) -> Path:
    sep = ";" if os.name == "nt" else ":"
    if app_name:
        resolved_name = app_name
    elif profile == "auto":
        resolved_name = APP_NAME
    else:
        slug = profile.replace("_", "-")
        resolved_name = f"ark-dimo-costruler-{slug}"
    build_dir = BUILD_ROOT / ("pc" if profile == "auto" else profile)
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    build_dir.mkdir(parents=True, exist_ok=True)
    entry_script = _write_profile_entry(build_dir, profile)

    cmd: list[str] = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--name",
        resolved_name,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(build_dir),
        "--specpath",
        str(build_dir),
        "--paths",
        str(ROOT / "src"),
        "--paths",
        str(ROOT / "scripts"),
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
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from build_macos_sck import build_sck_dylib

        sck_dylib = build_sck_dylib(output_path=BUILD_ROOT / "macos" / "libark_sck.dylib")
        bundle_suffix = "pc" if profile == "auto" else profile.replace("_", "")
        cmd.extend(
            [
                "--onedir",
                "--windowed",
                "--add-binary",
                f"{sck_dylib}{sep}native/macos",
                "--osx-bundle-identifier",
                f"com.arkdimo.costruler.{bundle_suffix}",
            ]
        )
    else:
        cmd.append("--onefile")
        cmd.append("--console" if console else "--windowed")

    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])

    cmd.append(str(entry_script))
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    if sys.platform == "darwin":
        app_path = DIST_DIR / f"{resolved_name}.app"
        zip_path = DIST_DIR / f"{resolved_name}-macos.zip"
        if app_path.is_dir():
            _archive_macos_app(app_path, zip_path)
            size_mb = zip_path.stat().st_size / (1024 * 1024)
            print(f"Built macOS bundle: {app_path}")
            print(f"Built macOS archive: {zip_path} ({size_mb:.1f} MB)")
        return app_path

    exe_path = DIST_DIR / (f"{resolved_name}.exe" if sys.platform == "win32" else resolved_name)
    size_mb = exe_path.stat().st_size / (1024 * 1024) if exe_path.is_file() else 0.0
    print(f"Built executable: {exe_path} ({size_mb:.1f} MB)")
    return exe_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone PC cost-ruler binary into dist/.")
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        choices=("auto", "pc_1440p", "pc_1080p"),
        help=f"Target PC profile ('auto' builds unified 1080p/1440p binary; default: {DEFAULT_PROFILE}).",
    )
    parser.add_argument("--name", default=None, help="Override output executable/bundle base name.")
    parser.add_argument("--console", action="store_true", help="Attach console window (Windows diagnostics).")
    parser.add_argument("--no-clean", action="store_true", help="Reuse previous PyInstaller cache.")
    args = parser.parse_args()
    build(profile=args.profile, app_name=args.name, console=args.console, clean=not args.no_clean)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
