"""Command-line interface for ark-dimo-costruler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from ark_costruler.capture.emulator.mumu import MuMuCaptureBackend
from ark_costruler.capture.emulator.roi_probe import probe_frame_rois
from ark_costruler.capture.pc.window import PCWindowLocator, get_window_monitor_resolution
from ark_costruler.capture.registry import (
    create_backend,
    discover_all_targets,
    list_registered_backends,
)
from ark_costruler.capture.replay import SyntheticScenario, SyntheticSealReplayBackend
from ark_costruler.compat.api_server import CompatApiServer
from ark_costruler.config import list_profiles, resolve_profile
from ark_costruler.core.calibration import SelfCalibrator
from ark_costruler.core.engine import RulerEngine
from ark_costruler.types import PlatformKind
from ark_costruler.ui.overlay import is_pyside6_available, launch_overlay
from ark_costruler.ui.tk_overlay import is_tkinter_available


def _cmd_doctor(_args: argparse.Namespace) -> int:
    print("== ark-dimo-costruler doctor ==")
    print(f"Python:   {sys.version.split()[0]} ({sys.platform})")
    print(f"PySide6:  {'available' if is_pyside6_available() else 'not installed (pip install -e .[ui])'}")
    print(f"Tk HUD:   {'available (built-in zero-dep overlay)' if is_tkinter_available() else 'not available'}")
    print(f"Profiles: {', '.join(list_profiles())}")
    print("\nRegistered Capture Backends:")
    for name, (platform, ok, detail) in list_registered_backends().items():
        mark = "OK  " if ok else "UNAV"
        print(f"  [{mark}] {name:<10s} ({platform.value:<8s}) - {detail}")
    return 0


def _cmd_list_targets(args: argparse.Namespace) -> int:
    platform = PlatformKind(args.platform) if args.platform else None
    targets = discover_all_targets(platform=platform)
    if not targets:
        print("No live targets discovered.")
        return 0
    for target in targets:
        res = f"{target.resolution.width}x{target.resolution.height}" if target.resolution else "unknown"
        print(f"{target.target_id:<22s} | {target.platform.value:<8s} | {target.backend_name:<10s} | {res:<10s} | {target.title}")
    return 0


def _build_replay_backend(profile_name: str, *, total_ticks: int, loop: bool) -> SyntheticSealReplayBackend:
    profile = resolve_profile(profile_name)
    scenario = SyntheticScenario(
        resolution=profile.native_resolution,
        full_px=profile.lut.native_full_px,
        start_oc=profile.lut.entry_offset,
        total_ticks=total_ticks,
        hz=profile.capture.target_hz,
    )
    return SyntheticSealReplayBackend(
        scenario,
        seal_roi=profile.seal_bar_roi,
        cost_roi=profile.cost_bar_roi,
        loop=loop,
    )


def _emulator_backend_kwargs(backend_name: str, args: argparse.Namespace) -> dict[str, object]:
    """Extract only the emulator-relevant CLI kwargs for the selected backend."""
    key = backend_name.lower()
    kwargs: dict[str, object] = {}
    if key == "mumu":
        if getattr(args, "mumu_dir", None):
            kwargs["install_dir"] = args.mumu_dir
        if getattr(args, "instance_index", None) is not None:
            kwargs["instance_index"] = int(args.instance_index)
        if getattr(args, "display_id", None) is not None:
            kwargs["display_id"] = int(args.display_id)
    elif key == "maa":
        if getattr(args, "adb_path", None):
            kwargs["adb_path"] = args.adb_path
        if getattr(args, "serial", None):
            kwargs["serial"] = args.serial
        if getattr(args, "instance_index", None) is not None:
            kwargs["instance_index"] = int(args.instance_index)
    elif key in ("adb", "adb_roi"):
        if getattr(args, "adb_path", None):
            kwargs["adb_path"] = args.adb_path
        if getattr(args, "serial", None):
            kwargs["serial"] = args.serial
    elif key == "ldplayer":
        if getattr(args, "instance_index", None) is not None:
            kwargs["instance_index"] = int(args.instance_index)
    elif key == "sck":
        if getattr(args, "window_id", None) is not None:
            kwargs["window_id"] = int(args.window_id)
        if getattr(args, "crop_top", None) is not None:
            kwargs["crop_top_px"] = int(args.crop_top)
    return kwargs


def _cmd_server(args: argparse.Namespace) -> int:
    from ark_costruler.server import SERVERS, load_server, save_server, server_label, settings_path

    if args.choice is not None:
        target = save_server(None if args.choice == "none" else args.choice)
        print(f"区服已记录：{server_label(load_server(target))}（{target}）")
        return 0
    current = load_server()
    print(f"当前区服：{current or 'null'}  {server_label(current)}")
    print(f"记录文件：{settings_path()}")
    print("可选：" + "  ".join(f"{sid}={label}" for sid, label in SERVERS) + "  none=清除")
    return 0


def _print_server_warning_once(engine: RulerEngine, state: dict[str, bool]) -> None:
    if state.get("checked"):
        return
    from ark_costruler.server import server_status

    status = server_status(engine.backend)
    if status["serverWarning"]:
        print(f"警告：{status['serverWarning']}（ark-costruler server <cn|tc|en|jp|kr> 可改）", file=sys.stderr)
    state["checked"] = True


def _cmd_run(args: argparse.Namespace) -> int:
    profile = resolve_profile(args.profile)
    if args.backend == "replay":
        backend = _build_replay_backend(
            args.profile,
            total_ticks=args.ticks,
            loop=bool(args.ui),
        )
    elif args.backend == "dir_replay":
        if not args.replay_dir:
            print("--replay-dir is required when --backend dir_replay", file=sys.stderr)
            return 2
        backend = create_backend("dir_replay", directory=Path(args.replay_dir), hz=profile.capture.target_hz)
    else:
        backend = create_backend(
            args.backend,
            profile=profile,
            **_emulator_backend_kwargs(args.backend, args),
        )

    engine = RulerEngine(profile=profile, backend=backend)

    api_server: CompatApiServer | None = None
    if args.api_port > 0:
        api_server = CompatApiServer(engine, port=args.api_port)
        api_server.start()
        print(f"Compat API v2 listening on http://127.0.0.1:{api_server.bound_port}/")

    try:
        if args.ui:
            return launch_overlay(
                engine,
                refresh_hz=profile.capture.target_hz,
                toolkit=getattr(args, "ui_toolkit", "auto"),
                api_port=api_server.bound_port if api_server is not None else 0,
                follow_mumu=bool(getattr(args, "follow_mumu", False)),
            )

        with backend:
            count = 0
            server_check: dict[str, bool] = {}
            while args.ticks <= 0 or count < args.ticks:
                snap = engine.tick()
                if snap is None:
                    break
                _print_server_warning_once(engine, server_check)
                r = snap.reading
                if count % max(1, args.print_every) == 0:
                    print(
                        f"tick={count:04d} frame={str(snap.adjusted_total_frame):>5s} "
                        f"source={r.source.value:<16s} dir={r.direction.value:<7s} "
                        f"C{r.cycle}:oc={str(r.oc):>4s} note={r.note}"
                    )
                count += 1
        return 0
    finally:
        if api_server is not None:
            api_server.stop()


def _cmd_calibrate(args: argparse.Namespace) -> int:
    profile = resolve_profile(args.profile)

    if args.from_trace:
        trace_raw = json.loads(Path(args.from_trace).read_text(encoding="utf-8"))
        records = trace_raw.get("records", trace_raw) if isinstance(trace_raw, dict) else trace_raw
        cal = SelfCalibrator(
            period_frames=profile.lut.period_frames,
            entry_offset=profile.lut.entry_offset,
        )
        pad = profile.solver.scan_pad
        for rec in records:
            raw_px = int(rec.get("raw", rec.get("raw_right", rec.get("fill_px", 0))))
            t_s = float(rec.get("t", rec.get("wall_time_s", 0.0)))
            fill_px = raw_px + pad if raw_px > 0 else 0
            cal.add_sample(fill_px=fill_px, wall_time_s=t_s)
        save_path = None if args.no_save else Path(profile.lut.local_lut_path)
        result = cal.finalize(
            resolution=profile.native_resolution,
            profile_name=profile.name,
            save_path=save_path,
        )
        print(result.message)
        if result.ok and not args.no_save:
            print(f"Saved LUT -> {profile.lut.local_lut_path}")
        return 0 if result.ok else 1

    if args.backend == "replay":
        # 3 cycles at 1 frame/tick so 2 full wraps are guaranteed cleanly
        backend = _build_replay_backend(
            args.profile,
            total_ticks=profile.lut.period_frames * 3,
            loop=False,
        )
    else:
        backend = create_backend(
            args.backend,
            profile=profile,
            **_emulator_backend_kwargs(args.backend, args),
        )

    engine = RulerEngine(profile=profile, backend=backend, auto_load_local_lut=False)
    engine.start_calibration()

    with backend:
        for _ in range(args.max_samples):
            snap = engine.tick()
            if snap is None:
                break
            if engine._calibrator is not None and engine._calibrator.has_enough_cycles():
                break

    result = engine.finish_calibration(save=not args.no_save)
    print(result.message)
    if result.ok and not args.no_save:
        print(f"Saved LUT -> {profile.lut.local_lut_path}")
    return 0 if result.ok else 1


def _cmd_probe_roi(args: argparse.Namespace) -> int:
    profile = resolve_profile(args.profile)
    if args.backend == "replay":
        backend = _build_replay_backend(args.profile, total_ticks=2, loop=False)
    elif args.backend == "dir_replay":
        if not args.replay_dir:
            print("--replay-dir is required when --backend dir_replay", file=sys.stderr)
            return 2
        backend = create_backend("dir_replay", directory=Path(args.replay_dir), hz=profile.capture.target_hz)
    else:
        extra_kwargs = _emulator_backend_kwargs(args.backend, args)
        if args.backend.lower() in ("wgc", "dxgi", "auto") and profile.platform == PlatformKind.PC and not args.no_auto_scan:
            extra_kwargs["full_frame"] = True
        backend = create_backend(
            args.backend,
            profile=profile,
            **extra_kwargs,
        )

    with backend:
        frame = backend.grab_frame()
    if frame is None:
        print("Failed to grab a frame from backend.", file=sys.stderr)
        return 1

    report = probe_frame_rois(frame, profile, auto_scan=not args.no_auto_scan)
    print(f"== ROI Probe ({report.profile_name} @ {report.frame_width}x{report.frame_height}) ==")
    print(f"Resolution matches profile: {report.resolution_matches_profile}")
    print(f"In battle: {report.in_battle} | Paused: {report.is_paused}")
    print(f"Configured seal_bar_roi:    {profile.seal_bar_roi}")
    print(f"  Seal candidates (px):     {list(report.seal_candidates_px)}")
    print(f"  Seal median RGB:          {report.seal_median_rgb}")
    print(f"Configured cost_bar_roi:    {profile.cost_bar_roi} -> white_px={report.cost_white_px}")
    print(f"Configured battle_roi:      {profile.battle_indicator_roi} -> orange_px={report.battle_orange_px}")
    r = report.clock_reading
    print(f"OrangeClock reading:        source={r.source.value} frame={r.total_frame} oc={r.oc} dir={r.direction.value} note={r.note}")
    if report.detected_seal_band is not None:
        print(f"Auto-detected seal band:    {report.detected_seal_band}")
    if report.detected_cost_band is not None:
        print(f"Auto-detected cost band:    {report.detected_cost_band}")
    return 0


def _auto_select_mumu_profile(
    *,
    requested_profile: str | None,
    install_dir: str | None,
    instance_index: int,
    display_id: int,
) -> str:
    """Choose ``emulator_1440p`` or ``emulator_1080p`` from live MuMu resolution when auto."""
    if requested_profile and requested_profile.lower() != "auto":
        return requested_profile
    probe_backend = MuMuCaptureBackend(
        install_dir=install_dir,
        instance_index=instance_index,
        display_id=display_id,
    )
    try:
        probe_backend.start()
        w, h = probe_backend._buf_width, probe_backend._buf_height
    except Exception:
        return "emulator_1440p"
    finally:
        probe_backend.stop()

    if (w, h) == (1920, 1080):
        return "emulator_1080p"
    return "emulator_1440p"


def _cmd_mumu_hud(args: argparse.Namespace) -> int:
    profile_name = _auto_select_mumu_profile(
        requested_profile=args.profile,
        install_dir=args.mumu_dir,
        instance_index=args.instance_index,
        display_id=args.display_id,
    )
    profile = resolve_profile(profile_name)
    backend = create_backend(
        "mumu",
        profile=profile,
        **_emulator_backend_kwargs("mumu", args),
    )
    engine = RulerEngine(profile=profile, backend=backend)

    api_server: CompatApiServer | None = None
    if args.api_port > 0:
        try:
            api_server = CompatApiServer(engine, port=args.api_port)
            api_server.start()
            print(f"Compat API v2 listening on http://127.0.0.1:{api_server.bound_port}/")
        except OSError as exc:
            print(
                f"Warning: could not bind Compat API port {args.api_port} ({exc}); continuing without API server.",
                file=sys.stderr,
            )
            api_server = None

    try:
        return launch_overlay(
            engine,
            refresh_hz=profile.capture.target_hz,
            toolkit=args.ui_toolkit,
            api_port=api_server.bound_port if api_server is not None else 0,
            follow_mumu=bool(args.follow_mumu),
            auto_reconnect=True,
        )
    finally:
        if api_server is not None:
            api_server.stop()


def _auto_select_pc_profile(
    *,
    requested_profile: str | None,
    hwnd: int | None = None,
) -> str:
    """Choose ``pc_1440p`` or ``pc_1080p`` from live Arknights window or monitor resolution."""
    if requested_profile and requested_profile.lower() != "auto":
        return requested_profile
    target_hwnd = hwnd
    try:
        windows = PCWindowLocator().find_windows()
        win = None
        if hwnd is not None:
            win = next((w for w in windows if w.hwnd == hwnd), None)
        if win is None and windows:
            win = windows[0]
        if win is not None:
            target_hwnd = win.hwnd
            res = (win.resolution.width, win.resolution.height)
            if res == (2560, 1440):
                return "pc_1440p"
            if res == (1920, 1080):
                return "pc_1080p"
    except Exception:
        pass
    try:
        mon = get_window_monitor_resolution(target_hwnd)
        if mon is not None and (mon.width, mon.height) == (2560, 1440):
            return "pc_1440p"
        if mon is not None:
            return "pc_1080p"
    except Exception:
        pass
    return "pc_1440p"


def _cmd_pc_hud(args: argparse.Namespace) -> int:
    is_unified_auto = not args.profile or str(args.profile).lower() == "auto"
    profile_name = _auto_select_pc_profile(
        requested_profile=args.profile,
        hwnd=args.hwnd,
    )
    profile = resolve_profile(profile_name)
    if args.backend == "replay":
        backend = _build_replay_backend(profile_name, total_ticks=profile.lut.period_frames * 2, loop=True)
    elif args.backend == "dir_replay":
        if not args.replay_dir:
            print("--replay-dir is required when --backend dir_replay", file=sys.stderr)
            return 2
        backend = create_backend("dir_replay", directory=Path(args.replay_dir), hz=profile.capture.target_hz)
    else:
        backend_kwargs: dict[str, object] = {}
        if args.backend.lower() == "sck":
            if getattr(args, "window_id", None) is not None:
                backend_kwargs["window_id"] = int(args.window_id)
            if getattr(args, "crop_top", None) is not None:
                backend_kwargs["crop_top_px"] = int(args.crop_top)
        elif args.hwnd is not None:
            backend_kwargs["hwnd"] = int(args.hwnd)
        backend = create_backend(args.backend, profile=profile, **backend_kwargs)
    engine = RulerEngine(profile=profile, backend=backend)

    profile_switcher = None
    if is_unified_auto and args.backend not in ("replay", "dir_replay"):
        def _switch_pc_profile(frame_res: tuple[int, int]):
            if frame_res == (2560, 1440):
                target_name = "pc_1440p"
            elif frame_res == (1920, 1080):
                target_name = "pc_1080p"
            else:
                return None
            if engine.profile.name == target_name:
                return None
            new_profile = resolve_profile(target_name)
            sw_kwargs: dict[str, object] = {}
            if args.backend.lower() == "sck":
                if getattr(args, "window_id", None) is not None:
                    sw_kwargs["window_id"] = int(args.window_id)
                if getattr(args, "crop_top", None) is not None:
                    sw_kwargs["crop_top_px"] = int(args.crop_top)
            elif args.hwnd is not None:
                sw_kwargs["hwnd"] = int(args.hwnd)
            new_backend = create_backend(args.backend, profile=new_profile, **sw_kwargs)
            return new_profile, new_backend

        profile_switcher = _switch_pc_profile

    api_server: CompatApiServer | None = None
    if args.api_port > 0:
        try:
            api_server = CompatApiServer(engine, port=args.api_port)
            api_server.start()
            print(f"Compat API v2 listening on http://127.0.0.1:{api_server.bound_port}/")
        except OSError as exc:
            print(
                f"Warning: could not bind Compat API port {args.api_port} ({exc}); continuing without API server.",
                file=sys.stderr,
            )
            api_server = None

    try:
        return launch_overlay(
            engine,
            refresh_hz=profile.capture.target_hz,
            toolkit=args.ui_toolkit,
            api_port=api_server.bound_port if api_server is not None else 0,
            follow_mumu=bool(args.follow_window),
            auto_reconnect=True,
            profile_switcher=profile_switcher,
            unified_pc=is_unified_auto,
        )
    finally:
        if api_server is not None:
            api_server.stop()


def _add_emulator_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mumu-dir", default=None, help="MuMu Player 12 install directory (auto-detected if omitted).")
    parser.add_argument("--instance-index", type=int, default=0, help="Emulator multi-instance index (default: 0).")
    parser.add_argument("--display-id", type=int, default=0, help="MuMu display ID (default: 0).")
    parser.add_argument("--serial", default=None, help="ADB/MAA device address (e.g. 127.0.0.1:16384).")
    parser.add_argument("--adb-path", default=None, help="Explicit adb executable path.")
    parser.add_argument("--window-id", type=int, default=None, help="macOS ScreenCaptureKit CGWindowID (auto-matched if omitted).")
    parser.add_argument("--crop-top", type=int, default=None, help="macOS SCK top titlebar crop in pixels (auto-detected if omitted).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ark-costruler",
        description="Arknights seal-bar & DP-bar frame ruler (Emulator + PC unified framework).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check environment, profiles, and backend availability.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_srv = sub.add_parser("server", help="Show or record the game server (区服) shared with embedding programs.")
    p_srv.add_argument("choice", nargs="?", choices=["cn", "tc", "en", "jp", "kr", "none"], default=None)
    p_srv.set_defaults(func=_cmd_server)

    p_list = sub.add_parser("list-targets", help="Discover emulator instances and PC client windows.")
    p_list.add_argument("--platform", choices=["emulator", "pc", "replay"], default=None)
    p_list.set_defaults(func=_cmd_list_targets)

    p_run = sub.add_parser("run", help="Run the ruler in headless CLI mode or PySide6 overlay HUD.")
    p_run.add_argument("--profile", default="pc_1440p", help="Profile name or YAML path.")
    p_run.add_argument("--backend", default="replay", help="Backend: auto|mumu|maa|ldplayer|adb|adb_roi|sck|wgc|bitblt|dxgi|replay|dir_replay")
    p_run.add_argument("--replay-dir", default=None, help="Image directory when --backend dir_replay.")
    p_run.add_argument("--ui", action="store_true", help="Launch always-on-top floating HUD overlay.")
    p_run.add_argument(
        "--ui-toolkit",
        choices=["auto", "tk", "qt"],
        default="auto",
        help="Overlay UI toolkit (auto prefers PySide6 and falls back to built-in Tkinter).",
    )
    p_run.add_argument(
        "--follow-mumu",
        action="store_true",
        help="Keep floating HUD docked to the MuMu 12 window when it moves.",
    )
    p_run.add_argument("--ticks", type=int, default=60, help="Number of ticks in headless mode (<=0 unlimited).")
    p_run.add_argument("--print-every", type=int, default=10, help="Print interval in headless mode.")
    p_run.add_argument(
        "--api-port",
        type=int,
        default=0,
        help="Start ArknightsCostBarRuler API v2 compat server on port (e.g. 2606; 0 disables).",
    )
    _add_emulator_args(p_run)
    p_run.set_defaults(func=_cmd_run)

    p_cal = sub.add_parser("calibrate", help="Run 2-cycle wall-clock self-calibration and save local LUT.")
    p_cal.add_argument("--profile", default="pc_1440p", help="Profile name or YAML path.")
    p_cal.add_argument("--backend", default="replay", help="Capture backend name.")
    p_cal.add_argument("--from-trace", default=None, help="Offline JSON trace file to calibrate from.")
    p_cal.add_argument("--max-samples", type=int, default=5000, help="Safety cap on calibration samples.")
    p_cal.add_argument("--no-save", action="store_true", help="Do not write calibrated LUT JSON to disk.")
    _add_emulator_args(p_cal)
    p_cal.set_defaults(func=_cmd_calibrate)

    p_probe = sub.add_parser("probe-roi", help="Capture one frame and inspect profile ROI alignment.")
    p_probe.add_argument("--profile", default="emulator_1440p", help="Profile name or YAML path.")
    p_probe.add_argument("--backend", default="mumu", help="Capture backend name.")
    p_probe.add_argument("--replay-dir", default=None, help="Image directory when --backend dir_replay.")
    p_probe.add_argument("--no-auto-scan", action="store_true", help="Skip full-frame auto band scan.")
    _add_emulator_args(p_probe)
    p_probe.set_defaults(func=_cmd_probe_roi)

    p_mumu = sub.add_parser(
        "mumu-hud",
        help="One-click floating HUD for MuMu 12 (auto-detects 2K/1080p profile + API v2).",
    )
    p_mumu.add_argument(
        "--profile",
        default="auto",
        help="Profile name ('auto' probes live MuMu 2K/1080p resolution).",
    )
    p_mumu.add_argument(
        "--api-port",
        type=int,
        default=2606,
        help="Compat API v2 port (default: 2606; 0 disables).",
    )
    p_mumu.add_argument(
        "--ui-toolkit",
        choices=["auto", "tk", "qt"],
        default="auto",
        help="Overlay UI toolkit.",
    )
    p_mumu.add_argument(
        "--follow-mumu",
        action="store_true",
        help="Keep floating HUD docked to MuMu 12 window when moved.",
    )
    _add_emulator_args(p_mumu)
    p_mumu.set_defaults(func=_cmd_mumu_hud)

    p_pc = sub.add_parser(
        "pc-hud",
        help="One-click floating HUD for official Arknights PC client (auto-detects 2K/1080p + API v2).",
    )
    p_pc.add_argument(
        "--profile",
        default="auto",
        help="Profile name (default: 'auto' detects 2560x1440/1920x1080; or explicit 'pc_1440p'/'pc_1080p').",
    )
    p_pc.add_argument(
        "--backend",
        default="auto",
        help="PC capture backend: auto|wgc|bitblt|dxgi|sck|replay|dir_replay (auto uses per-HWND GPU ROI wgc, falls back to per-HWND bitblt).",
    )
    p_pc.add_argument("--replay-dir", default=None, help="Image directory when --backend dir_replay.")
    p_pc.add_argument(
        "--hwnd",
        type=int,
        default=None,
        help="Explicit Arknights PC client HWND (auto-detected if omitted).",
    )
    p_pc.add_argument(
        "--window-id",
        type=int,
        default=None,
        help="macOS ScreenCaptureKit CGWindowID when --backend sck.",
    )
    p_pc.add_argument(
        "--crop-top",
        type=int,
        default=None,
        help="macOS SCK top titlebar crop in pixels when --backend sck.",
    )
    p_pc.add_argument(
        "--api-port",
        type=int,
        default=2606,
        help="Compat API v2 port (default: 2606; 0 disables).",
    )
    p_pc.add_argument(
        "--ui-toolkit",
        choices=["auto", "tk", "qt"],
        default="auto",
        help="Overlay UI toolkit (auto uses built-in zero-dep Tkinter on Windows when PySide6 is absent).",
    )
    p_pc.add_argument(
        "--follow-window",
        action="store_true",
        help="Keep floating HUD docked to the Arknights PC client window when moved.",
    )
    p_pc.set_defaults(func=_cmd_pc_hud)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # CJK labels on cp950 / cp936 consoles
        except (AttributeError, ValueError):
            pass
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
