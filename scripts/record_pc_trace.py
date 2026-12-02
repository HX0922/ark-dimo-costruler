"""100% read-only passive high-FPS PC seal-bar & cost-bar trace recorder.

Captures live Arknights PC frames via zero-copy ``BitBltCaptureBackend`` (~58 Hz) with ZERO
synthetic mouse or keyboard injection so the player retains full manual control at all times.
Saved JSON traces plug directly into ``ark-costruler calibrate --profile pc_1080p --from-trace``.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ark_costruler.capture.registry import create_backend  # noqa: E402
from ark_costruler.cli import _auto_select_pc_profile  # noqa: E402
from ark_costruler.config import resolve_profile  # noqa: E402
from ark_costruler.core.calibration import SelfCalibrator  # noqa: E402
from ark_costruler.core.color import extract_row_rgb, is_orange  # noqa: E402
from ark_costruler.core.engine import RulerEngine  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only passive PC capture & live diagnostic trace recorder.",
    )
    parser.add_argument(
        "--profile",
        default="auto",
        help="Profile name (default: 'auto' detects 1080p/1440p from live Arknights.exe).",
    )
    parser.add_argument(
        "--backend",
        default="bitblt",
        help="PC capture backend: bitblt|wgc|auto (default: bitblt).",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=95.0,
        help="Max recording duration in seconds (default: 95s, covers >2 full 1X cycles).",
    )
    parser.add_argument(
        "--target-hz",
        type=float,
        default=60.0,
        help="Target polling rate in Hz (default: 60.0).",
    )
    parser.add_argument(
        "--stop-after-cycles",
        type=int,
        default=2,
        help="Stop automatically once N complete falling->rising wrap cycles are recorded (0=disable).",
    )
    parser.add_argument(
        "--out",
        default="data/captures/pc_passive_trace.json",
        help="Output JSON trace path.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    profile_name = _auto_select_pc_profile(requested_profile=args.profile)
    profile = resolve_profile(profile_name)
    backend = create_backend(args.backend, profile=profile)
    engine = RulerEngine(profile=profile, backend=backend)
    cal_monitor = SelfCalibrator(
        period_frames=profile.lut.period_frames,
        entry_offset=profile.lut.entry_offset,
        required_cycles=max(1, args.stop_after_cycles),
    )

    records: list[dict[str, object]] = []
    period_s = 1.0 / max(1.0, args.target_hz)
    peak_raw = 0
    pad = profile.solver.scan_pad
    stop_reason = "duration_reached"

    print(f"[record-pc-trace] READ-ONLY passive capture: profile={profile.name} backend={backend.name}")
    print(f"[record-pc-trace] Duration cap={args.duration:.1f}s | target={args.target_hz:.0f}Hz | Ctrl+C to save early")

    t_start = time.perf_counter()
    last_print = t_start

    try:
        with backend:
            while True:
                tick_t0 = time.perf_counter()
                elapsed = tick_t0 - t_start
                if elapsed >= args.duration:
                    break

                frame = backend.grab_frame()
                if frame is None:
                    time.sleep(0.01)
                    continue

                snap = engine.step_frame(frame)
                r = snap.reading
                seal_row = extract_row_rgb(frame, profile.seal_bar_roi)
                orange_reds = [px[0] for px in seal_row if is_orange(px)]
                med_r = float(median(orange_reds)) if orange_reds else 0.0
                fill_px = r.selected_px if r.selected_px is not None else (r.candidates_px[0] if r.candidates_px else 0)
                raw_px = max(0, fill_px - pad) if fill_px >= pad else 0
                if raw_px > peak_raw:
                    peak_raw = raw_px

                if r.in_battle and not r.is_paused:
                    cal_monitor.add_sample(fill_px=fill_px, wall_time_s=elapsed)

                records.append(
                    {
                        "t": round(elapsed, 4),
                        "raw": raw_px,
                        "fill": fill_px,
                        "cands": list(r.candidates_px),
                        "med_r": round(med_r, 1),
                        "cb_px": r.costbar_px if r.costbar_px is not None else -1,
                        "in_battle": r.in_battle,
                        "is_paused": r.is_paused,
                        "frame": r.total_frame,
                        "oc": r.oc,
                        "cycle": r.cycle,
                        "dir": r.direction.value,
                        "flaky": r.is_flaky,
                        "note": r.note,
                    }
                )

                now = time.perf_counter()
                if now - last_print >= 2.0:
                    hz_avg = len(records) / max(1e-3, elapsed)
                    cycles_done = len(cal_monitor.split_by_wraps(cal_monitor._samples))
                    print(
                        f"  t={elapsed:5.1f}s n={len(records):4d} ({hz_avg:4.1f}Hz) "
                        f"raw={raw_px:3d} peak={peak_raw:3d} cb={r.costbar_px} "
                        f"f={r.total_frame} oc={r.oc} dir={r.direction.value:<7s} "
                        f"paused={int(r.is_paused)} cycles={cycles_done}"
                    )
                    last_print = now
                    if args.stop_after_cycles > 0 and cycles_done >= args.stop_after_cycles:
                        stop_reason = f"reached_{cycles_done}_cycles"
                        break

                sleep_s = period_s - (time.perf_counter() - tick_t0)
                if sleep_s > 0.0005:
                    time.sleep(sleep_s)
    except KeyboardInterrupt:
        stop_reason = "user_interrupt"
    finally:
        total_s = max(1e-3, time.perf_counter() - t_start)
        cycles_done = len(cal_monitor.split_by_wraps(cal_monitor._samples))
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "profile": profile.name,
            "backend": backend.name,
            "resolution": [profile.native_resolution.width, profile.native_resolution.height],
            "stop_reason": stop_reason,
            "duration_s": round(total_s, 3),
            "sample_count": len(records),
            "avg_hz": round(len(records) / total_s, 2),
            "peak_raw": peak_raw,
            "cycles_detected": cycles_done,
            "records": records,
        }
        out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(
            f"[record-pc-trace] Saved {len(records)} samples ({len(records)/total_s:.1f}Hz, "
            f"peak_raw={peak_raw}, cycles={cycles_done}, reason={stop_reason}) -> {out_path}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
