"""Record the exact scanlines OrangeClock samples from a screen recording into a compact fixture.

OrangeClock only ever reads the vertical-center scanline of each ROI (``extract_row_rgb``), so a
recording can be reduced to those rows per video frame. The output (gzip JSON, rows de-duplicated)
replays through ``Frame.row_sampler`` with the standard library alone, which keeps core regression
tests runnable without NumPy / FFmpeg (see ``tests/scanline_fixture.py``).

Requires ``ffmpeg`` on PATH and NumPy. Example::

    python scripts/build_scanline_fixture.py rec.mp4 tests/data/global_1080p.json.gz \
        --profile pc_1080p --segment pause_onset_2x:540:700 --segment slowmo_0p2x:1290:1600
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ark_costruler.config import resolve_profile  # noqa: E402
from ark_costruler.core.clock import OrangeClock  # noqa: E402
from ark_costruler.types import Frame, Rect  # noqa: E402


def _iter_frames(video: str, width: int, height: int, start: int, stop: int):
    cmd = ["ffmpeg", "-v", "error", "-i", video, "-f", "rawvideo", "-pix_fmt", "rgb24", "-vsync", "passthrough", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=width * height * 3 * 2)
    size = width * height * 3
    try:
        idx = 0
        while idx < stop:
            buf = proc.stdout.read(size)
            if len(buf) < size:
                break
            if idx >= start:
                yield idx, np.frombuffer(buf, dtype=np.uint8).reshape(height, width, 3)
            idx += 1
    finally:
        proc.kill()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("video")
    ap.add_argument("out")
    ap.add_argument("--profile", default="pc_1080p")
    ap.add_argument("--fps", type=float, default=60.0)
    ap.add_argument("--segment", action="append", required=True, help="name:start_vf:stop_vf (stop exclusive)")
    ap.add_argument("--note", default="")
    args = ap.parse_args(argv)

    profile = resolve_profile(args.profile)
    width, height = profile.native_resolution.width, profile.native_resolution.height
    rows: list[str] = []
    row_index: dict[bytes, int] = {}
    rois: list[list[int]] = []
    roi_index: dict[tuple[int, int, int, int], int] = {}
    segments = []

    for spec in args.segment:
        name, start_s, stop_s = spec.split(":")
        start, stop = int(start_s), int(stop_s)
        clock = OrangeClock(profile)  # records whatever ROIs the live clock asks for
        frames = []
        for vf, arr in _iter_frames(args.video, width, height, start, stop):
            used: dict[int, int] = {}

            def sampler(roi: Rect, _arr=arr, _used=used) -> list[tuple[int, int, int]]:
                key = (roi.x, roi.y, roi.width, roi.height)
                if key not in roi_index:
                    roi_index[key] = len(rois)
                    rois.append(list(key))
                y = max(0, min(roi.center_y, height - 1))
                x0, x1 = max(0, roi.x), min(width, roi.right)
                raw = _arr[y, x0:x1].tobytes()
                if raw not in row_index:
                    row_index[raw] = len(rows)
                    rows.append(base64.b64encode(raw).decode("ascii"))
                _used[roi_index[key]] = row_index[raw]
                return [tuple(p) for p in _arr[y, x0:x1].tolist()]

            clock.tick(Frame(width=width, height=height, timestamp_s=vf / args.fps, row_sampler=sampler))
            frames.append({str(k): v for k, v in sorted(used.items())})
        segments.append({"name": name, "start_vf": start, "frames": frames})
        print(f"{name}: {len(frames)} frames")

    payload = {
        "version": 1,
        "profile": args.profile,
        "fps": args.fps,
        "width": width,
        "height": height,
        "note": args.note,
        "rois": rois,
        "rows": rows,
        "segments": segments,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(payload, fh, separators=(",", ":"))
    print(f"rows={len(rows)} rois={len(rois)} size={out.stat().st_size} bytes -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
