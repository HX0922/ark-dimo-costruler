"""One-click launcher for the Official PC Client floating seal-bar cost ruler HUD.

Defaults to the 2560x1440 PC profile (``pc_1440p``) and supports both source execution
(``python scripts/launch_pc_ruler.py``) and PyInstaller frozen executables
(``ark-dimo-costruler-pc.exe`` / ``.app``).
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

if not getattr(sys, "frozen", False):
    ROOT = Path(__file__).resolve().parents[1]
    SRC = ROOT / "src"
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))

from ark_costruler.cli import main  # noqa: E402


def _build_argv(raw_args: list[str]) -> list[str]:
    known_subcommands = {"doctor", "list-targets", "run", "calibrate", "probe-roi", "mumu-hud", "pc-hud"}
    if raw_args and raw_args[0] in known_subcommands:
        return raw_args
    if sys.platform == "darwin" and "--backend" not in raw_args:
        return [
            "pc-hud",
            "--profile",
            "pc_1440p",
            "--backend",
            "replay",
            *raw_args,
        ]
    return ["pc-hud", *raw_args]


def _report_frozen_crash(exc: BaseException) -> None:
    tb = traceback.format_exc()
    log_path = Path(sys.executable).resolve().parent / "data" / "pc_ruler_crash.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(tb, encoding="utf-8")
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            msg = f"启动失败：{exc}\n\n详细日志已写入：\n{log_path}"
            ctypes.windll.user32.MessageBoxW(None, msg, "Arknights DiMo Cost Ruler (PC)", 0x10)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        raise SystemExit(main(_build_argv(sys.argv[1:])))
    except SystemExit:
        raise
    except Exception as exc:
        if getattr(sys, "frozen", False):
            _report_frozen_crash(exc)
            raise SystemExit(1) from None
        raise
