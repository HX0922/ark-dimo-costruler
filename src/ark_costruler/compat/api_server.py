"""Local HTTP (and optional WebSocket) compatibility server on 127.0.0.1:2606."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from ark_costruler.capture.emulator.roi_probe import probe_frame_rois
from ark_costruler.compat.api_protocol import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    build_api_v2_snapshot,
    dispatch_api_command,
)
from ark_costruler.core.color import extract_patch_rgb, is_costbar_white, is_orange
from ark_costruler.core.engine import RulerEngine
from ark_costruler.core.frontend import extract_runs
from ark_costruler.types import Frame, PlatformKind, Rect


def _build_debug_probe(engine: RulerEngine) -> dict[str, Any]:
    """Capture one full frame safely (without contending with live WGC D3D11 context) and inspect ROIs."""
    profile = engine.profile
    frame: Frame | None = None
    capture_err: str | None = None

    if profile.platform == PlatformKind.PC:
        try:
            from ark_costruler.capture.pc.bitblt import BitBltCaptureBackend

            win = getattr(engine.backend, "_window", None)
            hwnd = int(win.hwnd) if win is not None else getattr(engine.backend, "hwnd", None)
            probe_be = BitBltCaptureBackend(
                hwnd=hwnd,
                title_patterns=profile.capture.window_title_patterns,
                process_names=profile.capture.process_names,
                copy_frame=True,
            )
            with probe_be:
                frame = probe_be.grab_frame()
        except Exception as exc:
            capture_err = str(exc)
    else:
        try:
            frame = engine.backend.grab_frame()
        except Exception as exc:
            capture_err = str(exc)

    if frame is None:
        return {"ok": False, "error": capture_err or "Failed to grab full probe frame."}

    report = probe_frame_rois(frame, profile, auto_scan=True)

    # Scan detailed rows around active seal_bar_roi (y-12..bottom+14, x-80..right+80) to find exact bar edges
    sroi = engine.clock.active_seal_roi
    sx0 = max(0, sroi.x - 80)
    sx1 = min(frame.width, sroi.right + 80)
    sy0 = max(0, sroi.y - 12)
    sy1 = min(frame.height, sroi.bottom + 14)
    seal_patch = extract_patch_rgb(frame, Rect(sx0, sy0, sx1 - sx0, sy1 - sy0))
    seal_rows_summary: list[dict[str, Any]] = []
    for r_idx, row in enumerate(seal_patch):
        y = sy0 + r_idx
        runs = extract_runs(row, fill_gap_tol=12)
        if runs:
            abs_runs = [[sx0 + r.start, sx0 + r.right_edge, r.length] for r in runs[:4]]
            sample_mid = row[(runs[0].start + runs[0].right_edge) // 2]
            seal_rows_summary.append({"y": y, "runs_abs": abs_runs, "mid_rgb": list(sample_mid)})

    # Scan detailed rows around active cost_bar_roi (y-12..bottom+12, x-60..right)
    croi = engine.clock.active_cost_roi
    cx0 = max(0, croi.x - 60)
    cx1 = min(frame.width, croi.right)
    cy0 = max(0, croi.y - 12)
    cy1 = min(frame.height, croi.bottom + 12)
    cost_patch = extract_patch_rgb(frame, Rect(cx0, cy0, cx1 - cx0, cy1 - cy0))
    cost_rows_summary: list[dict[str, Any]] = []
    for r_idx, row in enumerate(cost_patch):
        y = cy0 + r_idx
        abs_runs = []
        s_idx = None
        last_w = -1
        for x_i, px in enumerate(row):
            if is_costbar_white(px):
                if s_idx is None:
                    s_idx = x_i
                last_w = x_i
            elif s_idx is not None and (x_i - last_w) > 2:
                if (last_w - s_idx + 1) >= 4:
                    abs_runs.append([cx0 + s_idx, cx0 + last_w + 1, last_w - s_idx + 1])
                s_idx = None
        if s_idx is not None and (last_w - s_idx + 1) >= 4:
            abs_runs.append([cx0 + s_idx, cx0 + last_w + 1, last_w - s_idx + 1])
        if abs_runs:
            cost_rows_summary.append({"y": y, "runs_abs": abs_runs[:4]})

    # Also compare live WGC cached seal_row if available
    wgc_cached_runs: list[list[int]] | None = None
    cached_rows = getattr(engine.backend, "_cached_rows", None)
    if isinstance(cached_rows, dict) and sroi in cached_rows:
        w_runs = extract_runs(cached_rows[sroi], fill_gap_tol=12)
        wgc_cached_runs = [[r.start, r.right_edge, r.length] for r in w_runs[:4]]

    return {
        "ok": True,
        "profile": profile.name,
        "backend": getattr(engine.backend, "active_mode_label", engine.backend.name),
        "frame_size": [frame.width, frame.height],
        "resolution_matches": report.resolution_matches_profile,
        "in_battle": report.in_battle,
        "is_paused": report.is_paused,
        "configured_seal_roi": [sroi.x, sroi.y, sroi.width, sroi.height],
        "configured_cost_roi": [croi.x, croi.y, croi.width, croi.height],
        "active_ui_scaler": engine.clock.active_ui_scaler,
        "seal_candidates_px": list(report.seal_candidates_px),
        "seal_median_rgb": list(report.seal_median_rgb) if report.seal_median_rgb else None,
        "cost_white_px": report.cost_white_px,
        "battle_orange_px": report.battle_orange_px,
        "detected_seal_band": (
            [
                report.detected_seal_band.x,
                report.detected_seal_band.y,
                report.detected_seal_band.width,
                report.detected_seal_band.height,
            ]
            if report.detected_seal_band is not None
            else None
        ),
        "detected_cost_band": (
            [
                report.detected_cost_band.x,
                report.detected_cost_band.y,
                report.detected_cost_band.width,
                report.detected_cost_band.height,
            ]
            if report.detected_cost_band is not None
            else None
        ),
        "seal_rows": seal_rows_summary,
        "cost_rows": cost_rows_summary,
        "wgc_cached_seal_runs": wgc_cached_runs,
    }


def _build_cursor_burst(engine: RulerEngine, *, count: int = 55) -> dict[str, Any]:
    """Capture ``count`` consecutive 2D cursor patches (16x36) around the live seal edge."""
    import time as _time

    profile = engine.profile
    if profile.platform != PlatformKind.PC:
        return {"ok": False, "error": "cursor_burst is only supported on PC profiles."}

    from ark_costruler.capture.pc.bitblt import BitBltCaptureBackend
    from ark_costruler.core.color import extract_row_rgb
    from ark_costruler.core.frontend import extract_candidates

    win = getattr(engine.backend, "_window", None)
    hwnd = int(win.hwnd) if win is not None else getattr(engine.backend, "hwnd", None)
    probe_be = BitBltCaptureBackend(
        hwnd=hwnd,
        title_patterns=profile.capture.window_title_patterns,
        process_names=profile.capture.process_names,
        copy_frame=False,
    )
    sroi = profile.seal_bar_roi
    croi = profile.cost_bar_roi
    pad = profile.solver.scan_pad
    y0 = max(0, sroi.y - 10)
    h = 38  # covers y=121..158 on pc_1440p (seal is y=131..142)

    frames_out: list[dict[str, Any]] = []
    with probe_be:
        t_start = _time.perf_counter()
        for _ in range(max(1, min(120, int(count)))):
            frame = probe_be.grab_frame()
            if frame is None:
                continue
            seal_row = extract_row_rgb(frame, sroi)
            cands = extract_candidates(
                seal_row,
                fill_gap_tol=profile.solver.fill_gap_tol,
                scan_pad=pad,
                max_candidates=2,
            )
            cost_row = extract_row_rgb(frame, croi)
            cb = 0
            seen_w = False
            gap = 0
            for idx, px in enumerate(cost_row):
                if is_costbar_white(px):
                    if not seen_w and idx > 4:
                        break
                    seen_w = True
                    gap = 0
                    cb = idx + 1
                elif seen_w:
                    gap += 1
                    if gap >= 3:
                        break
            raw_right = max(0, cands[0] - pad) if cands else 0
            x0 = max(4, min(frame.width - 12, sroi.x + raw_right))
            patch = extract_patch_rgb(frame, Rect(x=x0 - 4, y=y0, width=14, height=h))
            # Store compact luma + core RGB row so JSON stays tiny
            luma_rows = [[round((p[0] + p[1] + p[2]) / 3.0, 1) for p in row] for row in patch]
            core_idx = sroi.center_y - y0
            core_rgb = [list(p) for p in patch[core_idx]] if 0 <= core_idx < len(patch) else []
            frames_out.append(
                {
                    "t": round(_time.perf_counter() - t_start, 4),
                    "fill": cands[0] if cands else 0,
                    "raw_right": raw_right,
                    "x0": x0,
                    "cb": cb,
                    "core_rgb": core_rgb,
                    "luma": luma_rows,
                }
            )
    return {
        "ok": True,
        "profile": profile.name,
        "seal_roi": [sroi.x, sroi.y, sroi.width, sroi.height],
        "y0": y0,
        "dx_from_x0": -4,
        "count": len(frames_out),
        "frames": frames_out,
    }


class CompatApiServer:
    """Zero-dependency local HTTP snapshot/command server compatible with ArknightsCostBarRuler.

    - ``GET /`` returns the API v2 snapshot JSON (identical to ArknightsCostBarRuler's HTTP fallback).
    - ``POST /`` accepts API v2 JSON commands (e.g. ``resetTimer``, ``toggleLapTimer``).
    - Note: Full WebSocket push on the same port can be wired via ``websockets`` / ``aiohttp``
      when optional extras are installed.
    """

    def __init__(
        self,
        engine: RulerEngine,
        *,
        host: str = DEFAULT_API_HOST,
        port: int = DEFAULT_API_PORT,
    ) -> None:
        self.engine = engine
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._httpd is None:
            return self.port
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        engine = self.engine

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/debug/trace":
                    qs = parse_qs(parsed.query)
                    changes_only = qs.get("changes_only", ["0"])[0] in ("1", "true", "yes")
                    limit = int(qs.get("limit", ["2000"])[0])
                    if qs.get("clear", ["0"])[0] in ("1", "true", "yes"):
                        engine.clear_trace()
                    recs = engine.get_trace(changes_only=changes_only, limit=limit)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "profile": engine.profile.name,
                            "backend": getattr(engine.backend, "active_mode_label", engine.backend.name),
                            "count": len(recs),
                            "records": recs,
                        },
                    )
                    return
                if parsed.path == "/debug/probe":
                    try:
                        payload = _build_debug_probe(engine)
                    except Exception as exc:
                        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    self._send_json(200, payload)
                    return
                if parsed.path == "/debug/cursor_burst":
                    qs = parse_qs(parsed.query)
                    n = int(qs.get("n", ["55"])[0])
                    try:
                        payload = _build_cursor_burst(engine, count=n)
                    except Exception as exc:
                        payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    self._send_json(200, payload)
                    return
                self._send_json(200, build_api_v2_snapshot(engine))

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    cmd = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"type": "error", "ok": False, "error": str(exc)})
                    return
                result = dispatch_api_command(cmd, engine)
                self._send_json(200 if result.get("ok", True) else 400, result)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="ark-costruler-compat-api",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
