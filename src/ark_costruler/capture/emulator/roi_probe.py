"""Single-frame ROI probe and empirical verification helper for Emulator frames."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from ark_costruler.config import ProfileConfig
from ark_costruler.core.battle_state import BattleStateDetector
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.color import extract_row_rgb, is_costbar_white, is_orange
from ark_costruler.core.frontend import extract_candidates, extract_runs
from ark_costruler.types import ClockReading, Frame, Rect


@dataclass(frozen=True, slots=True)
class RoiProbeReport:
    """Diagnostic summary of configured profile ROIs + auto-detected bar bounds on one frame."""

    frame_width: int
    frame_height: int
    profile_name: str
    resolution_matches_profile: bool
    seal_candidates_px: tuple[int, ...]
    seal_median_rgb: tuple[int, int, int] | None
    cost_white_px: int
    battle_orange_px: int
    in_battle: bool
    is_paused: bool
    clock_reading: ClockReading
    detected_seal_band: Rect | None = None
    detected_cost_band: Rect | None = None


def _auto_detect_seal_band(frame: Frame, *, fill_gap_tol: int = 12) -> Rect | None:
    """Scan the upper 22% of a frame for the widest horizontal orange seal-bar band."""
    max_y = min(frame.height, max(40, int(frame.height * 0.22)))
    min_run_len = max(40, int(frame.width * 0.05))
    # Restrict horizontal scan to central 70% to ignore side stage torches/borders
    scan_x0 = int(frame.width * 0.18)
    scan_w = int(frame.width * 0.64)

    hits: list[tuple[int, int, int]] = []  # (y, x_start, x_end)
    for y in range(0, max_y):
        row = extract_row_rgb(frame, Rect(x=scan_x0, y=y, width=scan_w, height=1))
        runs = extract_runs(row, fill_gap_tol=fill_gap_tol)
        if runs and runs[0].length >= min_run_len:
            hits.append((y, scan_x0 + runs[0].start, scan_x0 + runs[0].right_edge))

    if not hits:
        return None

    # Group contiguous y rows and keep the band with the widest median run
    bands: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [hits[0]]
    for item in hits[1:]:
        if item[0] <= cur[-1][0] + 2:
            cur.append(item)
        else:
            bands.append(cur)
            cur = [item]
    bands.append(cur)

    best = max(bands, key=lambda b: (median(x1 - x0 for _, x0, x1 in b), len(b)))
    y_top = best[0][0]
    y_bot = best[-1][0]
    x_left = int(median(x0 for _, x0, _ in best))
    x_right = int(median(x1 for _, _, x1 in best))
    return Rect(x=x_left, y=y_top, width=max(1, x_right - x_left), height=y_bot - y_top + 1)


def _auto_detect_cost_band(frame: Frame) -> Rect | None:
    """Scan the lower-right DP HUD region for the horizontal white DP progress bar.

    Distinguishes the solid single-run DP progress bar from the multi-stroke DP numeral
    above it and the operator-limit text below it by requiring a single contiguous white
    run per row whose start/end x stay constant across consecutive rows.
    """
    x0 = int(frame.width * 0.85)
    scan_w = frame.width - x0
    y_start = int(frame.height * 0.72)
    y_end = int(frame.height * 0.82)

    hits: list[tuple[int, int, int]] = []
    for y in range(y_start, min(frame.height, y_end)):
        row = extract_row_rgb(frame, Rect(x=x0, y=y, width=scan_w, height=1))
        runs: list[tuple[int, int]] = []
        cur_s: int | None = None
        for idx, px in enumerate(row):
            if is_costbar_white(px):
                if cur_s is None:
                    cur_s = idx
            else:
                if cur_s is not None:
                    runs.append((cur_s, idx))
                    cur_s = None
        if cur_s is not None:
            runs.append((cur_s, len(row)))

        # The DP progress bar is a single crisp horizontal white bar on its scanline
        if len(runs) == 1 and (runs[0][1] - runs[0][0]) >= 8:
            hits.append((y, x0 + runs[0][0], x0 + runs[0][1]))

    if not hits:
        return None

    bands: list[list[tuple[int, int, int]]] = []
    cur: list[tuple[int, int, int]] = [hits[0]]
    for item in hits[1:]:
        if item[0] == cur[-1][0] + 1 and abs(item[1] - cur[-1][1]) <= 1 and abs(item[2] - cur[-1][2]) <= 1:
            cur.append(item)
        else:
            bands.append(cur)
            cur = [item]
    bands.append(cur)

    # DP bar has exact uniform width across 4..12 consecutive rows
    best = max(bands, key=lambda b: (len(b) >= 4, len(b), median(x1 - x0 for _, x0, x1 in b)))
    y_top = best[0][0]
    y_bot = best[-1][0]
    x_left = int(median(x0 for _, x0, _ in best))
    return Rect(x=x_left, y=y_top, width=max(1, frame.width - x_left), height=y_bot - y_top + 1)


def probe_frame_rois(
    frame: Frame,
    profile: ProfileConfig,
    *,
    auto_scan: bool = True,
) -> RoiProbeReport:
    """Evaluate a profile's ROIs and OrangeClock against a single captured frame."""
    seal_row = extract_row_rgb(frame, profile.seal_bar_roi)
    candidates = extract_candidates(
        seal_row,
        fill_gap_tol=profile.solver.fill_gap_tol,
        scan_pad=profile.solver.scan_pad,
        max_candidates=profile.solver.max_candidates,
    )
    orange_pixels = [p for p in seal_row if is_orange(p)]
    seal_median_rgb: tuple[int, int, int] | None = None
    if orange_pixels:
        seal_median_rgb = (
            int(median(p[0] for p in orange_pixels)),
            int(median(p[1] for p in orange_pixels)),
            int(median(p[2] for p in orange_pixels)),
        )

    cost_row = extract_row_rgb(frame, profile.cost_bar_roi)
    cost_white_px = sum(1 for p in cost_row if is_costbar_white(p))

    battle_row = extract_row_rgb(frame, profile.battle_indicator_roi)
    battle_orange_px = sum(1 for p in battle_row if is_orange(p))

    detector = BattleStateDetector(
        battle_indicator_roi=profile.battle_indicator_roi,
        pause_indicator_roi=profile.pause_indicator_roi,
    )
    state = detector.detect(frame, has_seal_candidates=bool(candidates), seal_row=seal_row)

    clock = OrangeClock(profile)
    reading = clock.tick(frame)

    detected_seal = (
        _auto_detect_seal_band(frame, fill_gap_tol=profile.solver.fill_gap_tol)
        if auto_scan
        else None
    )
    detected_cost = _auto_detect_cost_band(frame) if auto_scan else None

    return RoiProbeReport(
        frame_width=frame.width,
        frame_height=frame.height,
        profile_name=profile.name,
        resolution_matches_profile=(
            frame.width == profile.native_resolution.width
            and frame.height == profile.native_resolution.height
        ),
        seal_candidates_px=tuple(candidates),
        seal_median_rgb=seal_median_rgb,
        cost_white_px=cost_white_px,
        battle_orange_px=battle_orange_px,
        in_battle=state.in_battle,
        is_paused=state.is_paused,
        clock_reading=reading,
        detected_seal_band=detected_seal,
        detected_cost_band=detected_cost,
    )
