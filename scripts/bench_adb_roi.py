"""Benchmark live ADB resident ROI capture latency, FPS, and OrangeClock tracking.

Run on macOS (MuMuPlayer Pro), Windows, or Linux with an active ADB emulator:
    python scripts/bench_adb_roi.py --profile emulator_1440p --duration 8
    python scripts/bench_adb_roi.py --profile emulator_1440p --compare-raw --duration 6
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ark_costruler.capture.emulator.adb_roi import AdbRoiCaptureBackend  # noqa: E402
from ark_costruler.config import resolve_profile  # noqa: E402
from ark_costruler.core.clock import OrangeClock  # noqa: E402


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _run_bench(
    *,
    label: str,
    profile_name: str,
    serial: str | None,
    adb_path: str | None,
    dex_path: str | None,
    duration_s: float,
    target_fps: int,
    force_raw: bool,
) -> None:
    profile = resolve_profile(profile_name)
    rois = (
        profile.seal_bar_roi,
        profile.cost_bar_roi,
        profile.battle_indicator_roi,
        profile.pause_indicator_roi,
    )
    backend = AdbRoiCaptureBackend(
        serial=serial,
        adb_path=adb_path,
        rois=rois,
        target_fps=target_fps,
        dex_path=dex_path,
        fallback_to_raw_screencap=True,
        force_raw_screencap=force_raw,
    )
    clock = OrangeClock(profile)

    print(f"\n=== Benchmark: {label} (profile={profile.name}, target={target_fps}Hz, dur={duration_s:.1f}s) ===")
    t_connect0 = time.perf_counter()
    backend.start()
    connect_ms = (time.perf_counter() - t_connect0) * 1000.0
    print(
        f"Connected in {connect_ms:.1f} ms | mode={backend.active_mode_label}"
        + (f" | fallback_reason={backend.fallback_reason}" if backend.fallback_reason else "")
    )

    unique_intervals_ms: list[float] = []
    android_intervals_ms: list[float] = []
    grab_call_ms: list[float] = []
    payload_sizes: list[int] = []
    last_seq = -1
    last_host_ts: float | None = None
    last_android_ns: int | None = None
    last_res: tuple[int, int] | None = None
    reanchors = 0
    readings = 0
    last_reading = None

    t_start = time.perf_counter()
    try:
        while time.perf_counter() - t_start < duration_s:
            g0 = time.perf_counter()
            frame = backend.grab_frame()
            g1 = time.perf_counter()
            if frame is None:
                time.sleep(0.002)
                continue

            seq = int(frame.metadata.get("frame_seq", 0))
            if force_raw or seq != last_seq:
                grab_call_ms.append((g1 - g0) * 1000.0)
                last_res = (frame.width, frame.height)
                payload_sizes.append(int(frame.metadata.get("payload_bytes", 0)))
                if last_host_ts is not None:
                    unique_intervals_ms.append((frame.timestamp_s - last_host_ts) * 1000.0)
                last_host_ts = frame.timestamp_s

                a_ns = int(frame.metadata.get("android_ns", 0))
                if a_ns > 0:
                    if last_android_ns is not None and a_ns > last_android_ns:
                        android_intervals_ms.append((a_ns - last_android_ns) / 1e6)
                    last_android_ns = a_ns
                last_seq = seq

                rd = clock.tick(frame)
                readings += 1
                last_reading = rd
                if "reanchor" in rd.note:
                    reanchors += 1
            else:
                time.sleep(0.001)
    finally:
        backend.stop()

    elapsed = max(1e-3, time.perf_counter() - t_start)
    fps = readings / elapsed
    unique_intervals_ms.sort()
    android_intervals_ms.sort()
    grab_call_ms.sort()
    avg_bytes = int(statistics.mean(payload_sizes)) if payload_sizes else 0

    print(f"Native frame size : {last_res[0]}x{last_res[1]}" if last_res else "Native frame size : N/A")
    print(f"Unique frames     : {readings} in {elapsed:.2f}s -> {fps:.1f} FPS | avg payload={avg_bytes} B")
    if unique_intervals_ms:
        print(
            f"Host frame dt     : p50={_percentile(unique_intervals_ms, 50):.2f}ms "
            f"p95={_percentile(unique_intervals_ms, 95):.2f}ms "
            f"max={unique_intervals_ms[-1]:.2f}ms"
        )
    if android_intervals_ms:
        print(
            f"Android render dt : p50={_percentile(android_intervals_ms, 50):.2f}ms "
            f"p95={_percentile(android_intervals_ms, 95):.2f}ms "
            f"max={android_intervals_ms[-1]:.2f}ms"
        )
    if grab_call_ms:
        print(
            f"Python grab_frame : p50={_percentile(grab_call_ms, 50):.2f}ms "
            f"p95={_percentile(grab_call_ms, 95):.2f}ms"
        )
    if last_reading is not None:
        print(
            f"OrangeClock       : source={last_reading.source.value} battle={last_reading.in_battle} "
            f"paused={last_reading.is_paused} frame={last_reading.total_frame} oc={last_reading.oc} "
            f"reanchors={reanchors} note={last_reading.note}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark ADB resident ROI stream latency & FPS.")
    parser.add_argument("--profile", default="emulator_1440p", help="Target profile (default: emulator_1440p).")
    parser.add_argument("--serial", default=None, help="Explicit ADB serial (e.g. 127.0.0.1:16384).")
    parser.add_argument("--adb-path", default=None, help="Explicit adb executable path.")
    parser.add_argument("--dex", default=None, help="Explicit path to ark_roi_server.dex.")
    parser.add_argument("--duration", type=float, default=6.0, help="Benchmark duration in seconds.")
    parser.add_argument("--fps", type=int, default=60, help="Target stream FPS (default: 60).")
    parser.add_argument(
        "--compare-raw",
        action="store_true",
        help="Also benchmark uncompressed `adb exec-out screencap` baseline for comparison.",
    )
    args = parser.parse_args(argv)

    _run_bench(
        label="ADB Resident ROI Stream (dex_stream)",
        profile_name=args.profile,
        serial=args.serial,
        adb_path=args.adb_path,
        dex_path=args.dex,
        duration_s=args.duration,
        target_fps=args.fps,
        force_raw=False,
    )
    if args.compare_raw:
        _run_bench(
            label="Baseline Uncompressed `adb exec-out screencap`",
            profile_name=args.profile,
            serial=args.serial,
            adb_path=args.adb_path,
            dex_path=args.dex,
            duration_s=min(args.duration, 4.0),
            target_fps=args.fps,
            force_raw=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
