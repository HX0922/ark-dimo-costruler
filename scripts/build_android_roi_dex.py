"""Compile ``native/android/ArkRoiServer.java`` into ``ark_roi_server.dex``.

Requires JDK ``javac`` and an Android SDK (``android.jar`` + ``d8``), both pre-installed
on GitHub Actions ``ubuntu-latest`` / ``macos-latest`` / ``windows-latest`` runners.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = ROOT / "native" / "android" / "ArkRoiServer.java"
DEFAULT_OUTPUT = ROOT / "build" / "android" / "ark_roi_server.dex"


def find_android_sdk(explicit_sdk: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if explicit_sdk:
        candidates.append(Path(explicit_sdk))
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(Path(val))
    home = Path.home()
    candidates.extend(
        [
            home / "Library" / "Android" / "sdk",
            home / "Android" / "Sdk",
            home / "AppData" / "Local" / "Android" / "Sdk",
            Path("/usr/local/lib/android/sdk"),
            Path("/opt/homebrew/share/android-commandlinetools"),
        ]
    )
    for path in candidates:
        if path.is_dir() and (path / "platforms").is_dir():
            return path
    return None


def _pick_latest_android_jar(sdk_dir: Path) -> Path:
    platforms = sorted(
        (p for p in (sdk_dir / "platforms").iterdir() if p.is_dir() and (p / "android.jar").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    if not platforms:
        raise FileNotFoundError(f"No android.jar found under {sdk_dir / 'platforms'}")
    return platforms[0] / "android.jar"


def _pick_latest_d8(sdk_dir: Path) -> Path:
    bt_dir = sdk_dir / "build-tools"
    if not bt_dir.is_dir():
        raise FileNotFoundError(f"No build-tools directory found under {sdk_dir}")
    exe_names = ("d8.bat", "d8") if os.name == "nt" else ("d8",)
    versions = sorted((p for p in bt_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    for ver in versions:
        for name in exe_names:
            cand = ver / name
            if cand.is_file():
                return cand
    raise FileNotFoundError(f"No d8 tool found under {bt_dir}")


def build_android_roi_dex(
    *,
    output_path: Path = DEFAULT_OUTPUT,
    sdk_dir: Path | None = None,
) -> Path:
    if not SOURCE_PATH.is_file():
        raise FileNotFoundError(f"Java source not found: {SOURCE_PATH}")
    javac = shutil.which("javac")
    if javac is None:
        raise RuntimeError("`javac` not found in PATH. Install JDK 11+ / 17+.")

    resolved_sdk = find_android_sdk(sdk_dir)
    if resolved_sdk is None:
        raise RuntimeError(
            "Android SDK not found. Set ANDROID_HOME or ANDROID_SDK_ROOT (with platforms/ + build-tools/)."
        )

    android_jar = _pick_latest_android_jar(resolved_sdk)
    d8 = _pick_latest_d8(resolved_sdk)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        classes_dir = tmp_path / "classes"
        dex_dir = tmp_path / "dex"
        classes_dir.mkdir()
        dex_dir.mkdir()

        javac_cmd = [
            javac,
            "-source",
            "8",
            "-target",
            "8",
            "-Xlint:-options",
            "-cp",
            str(android_jar),
            "-d",
            str(classes_dir),
            str(SOURCE_PATH),
        ]
        print("Compiling Java:", " ".join(javac_cmd))
        subprocess.run(javac_cmd, check=True)

        class_files = sorted(str(p) for p in classes_dir.rglob("*.class"))
        d8_cmd = [
            str(d8),
            "--min-api",
            "26",
            "--lib",
            str(android_jar),
            "--output",
            str(dex_dir),
            *class_files,
        ]
        print("Converting to DEX:", " ".join(d8_cmd))
        subprocess.run(d8_cmd, check=True)

        built_dex = dex_dir / "classes.dex"
        if not built_dex.is_file():
            raise RuntimeError("d8 succeeded but classes.dex was not produced.")
        shutil.copy2(built_dex, output_path)

    print(f"Built Android ROI daemon DEX: {output_path} ({output_path.stat().st_size / 1024:.1f} KiB)")
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Compile ArkRoiServer.java into ark_roi_server.dex.")
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT), help="Output .dex path.")
    parser.add_argument("--sdk", default=None, help="Explicit Android SDK root directory.")
    args = parser.parse_args()
    build_android_roi_dex(output_path=Path(args.out), sdk_dir=Path(args.sdk) if args.sdk else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
