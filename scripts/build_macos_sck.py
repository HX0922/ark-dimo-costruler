"""Compile ``native/macos/ark_sck.m`` into ``libark_sck.dylib`` on macOS 12.3+."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = ROOT / "native" / "macos" / "ark_sck.m"
DEFAULT_OUTPUT = ROOT / "build" / "macos" / "libark_sck.dylib"


def build_sck_dylib(
    *,
    output_path: Path = DEFAULT_OUTPUT,
    min_macos: str = "12.3",
    arch: str | None = None,
) -> Path:
    if sys.platform != "darwin":
        raise RuntimeError("build_sck_dylib requires macOS (darwin) with Xcode Command Line Tools.")
    if not SOURCE_PATH.is_file():
        raise FileNotFoundError(f"Native ScreenCaptureKit source not found: {SOURCE_PATH}")
    clang = shutil.which("clang")
    if clang is None:
        raise RuntimeError("`clang` not found. Install Xcode Command Line Tools (`xcode-select --install`).")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        clang,
        "-shared",
        "-fobjc-arc",
        "-fvisibility=hidden",
        "-O2",
        "-Wall",
        "-Wextra",
        f"-mmacosx-version-min={min_macos}",
        "-install_name",
        "@rpath/libark_sck.dylib",
    ]
    if arch:
        cmd.extend(["-arch", arch])
    cmd.extend(
        [
            "-framework",
            "Foundation",
            "-framework",
            "ScreenCaptureKit",
            "-framework",
            "CoreMedia",
            "-framework",
            "CoreVideo",
            "-framework",
            "CoreGraphics",
            str(SOURCE_PATH),
            "-o",
            str(output_path),
        ]
    )
    print("Compiling ScreenCaptureKit helper:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)
    print(f"Built ScreenCaptureKit dylib: {output_path} ({output_path.stat().st_size / 1024:.1f} KiB)")
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build native macOS ScreenCaptureKit helper dylib.")
    parser.add_argument("--out", default=str(DEFAULT_OUTPUT), help="Output dylib path.")
    parser.add_argument("--min-macos", default="12.3", help="Minimum macOS deployment target.")
    parser.add_argument("--arch", default=None, help="Optional target architecture (e.g. arm64, x86_64).")
    args = parser.parse_args()
    build_sck_dylib(output_path=Path(args.out), min_macos=args.min_macos, arch=args.arch)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
