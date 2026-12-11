"""One-click launcher for the Emulator floating seal-bar cost ruler HUD.

Supports both source execution (``python scripts/launch_mumu_ruler.py``) and
PyInstaller frozen executables (``ark-dimo-costruler-emulator.exe`` / ``.app``).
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


def _build_argv(raw_args: list[str], *, default_profile: str | None = None) -> list[str]:
    known_subcommands = {"doctor", "list-targets", "run", "calibrate", "probe-roi", "mumu-hud"}
    if raw_args and raw_args[0] in known_subcommands:
        return raw_args
    has_profile = any(a == "--profile" or a.startswith("--profile=") for a in raw_args)
    profile_args = ["--profile", default_profile] if (default_profile and not has_profile) else []
    if sys.platform == "darwin" and "--backend" not in raw_args:
        from ark_costruler.capture.emulator.adb_roi import find_roi_dex, resolve_cross_platform_adb
        from ark_costruler.capture.macos.sck import find_sck_dylib

        mac_profile = default_profile or "emulator_1440p"
        if find_roi_dex() is not None and resolve_cross_platform_adb() is not None:
            mac_backend = "adb_roi"
        elif find_sck_dylib() is not None:
            mac_backend = "sck"
        else:
            mac_backend = "adb"
        return [
            "run",
            *([] if has_profile else ["--profile", mac_profile]),
            "--backend",
            mac_backend,
            "--ui",
            "--api-port",
            "2606",
            *raw_args,
        ]
    return ["mumu-hud", *profile_args, *raw_args]


def _report_frozen_crash(exc: BaseException) -> None:
    tb = traceback.format_exc()
    log_path = Path(sys.executable).resolve().parent / "data" / "mumu_ruler_crash.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(tb, encoding="utf-8")
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            msg = f"启动失败：{exc}\n\n详细日志已写入：\n{log_path}"
            ctypes.windll.user32.MessageBoxW(None, msg, "Arknights DiMo Cost Ruler", 0x10)
        except Exception:
            pass


def main_entry(raw_args: list[str] | None = None, *, default_profile: str | None = None) -> int:
    argv = list(sys.argv[1:] if raw_args is None else raw_args)
    try:
        return int(main(_build_argv(argv, default_profile=default_profile)))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except Exception as exc:
        if getattr(sys, "frozen", False):
            _report_frozen_crash(exc)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main_entry())
