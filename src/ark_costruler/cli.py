"""Command-line interface for ark-dimo-costruler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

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


def _cmd_doctor(_args: argparse.Namespace) -> int:
    print("== ark-dimo-costruler doctor ==")
    print(f"Python:   {sys.version.split()[0]} ({sys.platform})")
    print(f"PySide6:  {'available' if is_pyside6_available() else 'not installed (pip install -e .[ui])'}")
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
        backend = create_backend(args.backend, profile=profile)

    engine = RulerEngine(profile=profile, backend=backend)

    api_server: CompatApiServer | None = None
    if args.api_port > 0:
        api_server = CompatApiServer(engine, port=args.api_port)
        api_server.start()
        print(f"Compat API v2 listening on http://127.0.0.1:{api_server.bound_port}/")

    try:
        if args.ui:
            return launch_overlay(engine, refresh_hz=profile.capture.target_hz)

        with backend:
            count = 0
            while args.ticks <= 0 or count < args.ticks:
                snap = engine.tick()
                if snap is None:
                    break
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
        backend = create_backend(args.backend, profile=profile)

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ark-costruler",
        description="Arknights seal-bar & DP-bar frame ruler (Emulator + PC unified framework).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check environment, profiles, and backend availability.")
    p_doc.set_defaults(func=_cmd_doctor)

    p_list = sub.add_parser("list-targets", help="Discover emulator instances and PC client windows.")
    p_list.add_argument("--platform", choices=["emulator", "pc", "replay"], default=None)
    p_list.set_defaults(func=_cmd_list_targets)

    p_run = sub.add_parser("run", help="Run the ruler in headless CLI mode or PySide6 overlay HUD.")
    p_run.add_argument("--profile", default="pc_1440p", help="Profile name or YAML path.")
    p_run.add_argument("--backend", default="replay", help="Backend: auto|mumu|ldplayer|adb|wgc|bitblt|replay|dir_replay")
    p_run.add_argument("--replay-dir", default=None, help="Image directory when --backend dir_replay.")
    p_run.add_argument("--ui", action="store_true", help="Launch PySide6 always-on-top overlay window.")
    p_run.add_argument("--ticks", type=int, default=60, help="Number of ticks in headless mode (<=0 unlimited).")
    p_run.add_argument("--print-every", type=int, default=10, help="Print interval in headless mode.")
    p_run.add_argument(
        "--api-port",
        type=int,
        default=0,
        help="Start ArknightsCostBarRuler API v2 compat server on port (e.g. 2606; 0 disables).",
    )
    p_run.set_defaults(func=_cmd_run)

    p_cal = sub.add_parser("calibrate", help="Run 2-cycle wall-clock self-calibration and save local LUT.")
    p_cal.add_argument("--profile", default="pc_1440p", help="Profile name or YAML path.")
    p_cal.add_argument("--backend", default="replay", help="Capture backend name.")
    p_cal.add_argument("--from-trace", default=None, help="Offline JSON trace file to calibrate from.")
    p_cal.add_argument("--max-samples", type=int, default=5000, help="Safety cap on calibration samples.")
    p_cal.add_argument("--no-save", action="store_true", help="Do not write calibrated LUT JSON to disk.")
    p_cal.set_defaults(func=_cmd_calibrate)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
