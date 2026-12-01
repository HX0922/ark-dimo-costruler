"""One-click launcher for the Emulator floating seal-bar cost ruler HUD.

Supports both source execution (``python scripts/launch_mumu_ruler.py``) and
PyInstaller frozen executables (``ark-dimo-costruler-emulator.exe`` / ``.app``).
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    ROOT = Path(__file__).resolve().parents[1]
    SRC = ROOT / "src"
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))

from ark_costruler.cli import main  # noqa: E402


def _build_argv(raw_args: list[str]) -> list[str]:
    known_subcommands = {"doctor", "list-targets", "run", "calibrate", "probe-roi", "mumu-hud"}
    if raw_args and raw_args[0] in known_subcommands:
        return raw_args
    if sys.platform == "darwin" and "--backend" not in raw_args:
        return [
            "run",
            "--profile",
            "emulator_1440p",
            "--backend",
            "adb",
            "--ui",
            "--api-port",
            "2606",
            *raw_args,
        ]
    return ["mumu-hud", *raw_args]


if __name__ == "__main__":
    raise SystemExit(main(_build_argv(sys.argv[1:])))
