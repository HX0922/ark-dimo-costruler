"""Read whether the seal bar is rising or falling from how it looks, without seeing it move.

A still bar of width w fits two frames, one rising and one falling, so a lock made while paused
cannot tell them apart from the width alone. The HUD draws the two phases differently
(Global client 1920x1080 UI 90%, recordings 2026-12-18 and 2026-12-20):

- the frame around the bar has no glow early in rising, glows gold late in rising and red while
  falling (green/red ratio ~0.95 vs ~0.2; pausing halves the brightness but keeps the ratio);
- the end markers are absent early in rising, pulse late in rising and stay lit while falling.

Skill effects and dragged cards can cover parts of the frame, so the glow is decided by a vote
across the bar's columns: a column only counts when it is warm (red clearly above blue), and a
phase is reported only when the voting columns cover enough of the bar and nearly all agree.
Anything short of that is reported as unknown; callers MUST then fall back to motion.
"""

from __future__ import annotations

from ark_costruler.config import DirectionCueConfig
from ark_costruler.core.color import extract_row_rgb
from ark_costruler.types import Direction, Frame, Rect

# Per-column glow, summed over the glow rows
GLOW_MIN_RED_PER_ROW = 25  # darker than this (even paused, at half brightness) is not glow
GLOW_MIN_WARMTH = 0.25  # (red - blue) / red: grey or blue effects do not vote
GOLD_MIN_GREEN_RATIO = 0.75  # gold ~0.95, red ~0.2
RED_MAX_GREEN_RATIO = 0.45
# Vote across columns
VOTE_MIN_COVER = 0.40  # voting columns must span this much of the bar
VOTE_MIN_AGREE = 0.80  # and this share of them must agree
NO_GLOW_MAX_WARM = 0.10  # early rising: almost no warm column at all
# End markers, as the brightest neutral pixels relative to the bar's own red (pause-invariant)
MARKER_TOP_K = 10
MARKER_LIT_MIN = 0.55  # lit: falling 0.66..1.0 (paused 0.70)
MARKER_DARK_MAX = 0.50  # absent: early rising <= 0.40


def cue_rois(seal_roi: Rect, cfg: DirectionCueConfig | None) -> tuple[Rect, ...]:
    """Every scanline ``read_direction_cue`` samples, in order: glow rows, bar row, left, right.

    ROI-only capture backends (WGC / DXGI / ADB ROI mode) copy just the rows they are given, so
    they MUST register these alongside ``seal_bar_roi`` (see ``capture.registry``).
    """
    if cfg is None:
        return ()
    width = seal_roi.width
    centre_y = seal_roi.y + seal_roi.height // 2
    right_x = seal_roi.x + width
    glow = tuple(Rect(x=seal_roi.x, y=seal_roi.y + dy, width=width, height=1) for dy in cfg.glow_rows)
    return glow + (
        Rect(x=seal_roi.x, y=centre_y, width=width, height=1),
        Rect(x=seal_roi.x + cfg.marker_left[0], y=centre_y, width=cfg.marker_left[1] - cfg.marker_left[0], height=1),
        Rect(x=right_x + cfg.marker_right[0], y=centre_y, width=cfg.marker_right[1] - cfg.marker_right[0], height=1),
    )


def _marker_level(row: list[tuple[int, int, int]], bar_red: int) -> float | None:
    if not row or bar_red <= 0:
        return None
    lows = sorted(min(px) for px in row)[-MARKER_TOP_K:]
    return (sum(lows) / len(lows)) / bar_red


def read_direction_cue(frame: Frame, seal_roi: Rect, cfg: DirectionCueConfig | None) -> Direction | None:
    """Return RISING or FALLING when the bar's look decides it, else None."""
    if cfg is None:
        return None
    rois = cue_rois(seal_roi, cfg)
    n_glow = len(cfg.glow_rows)
    width = seal_roi.width
    cols = [[0, 0, 0] for _ in range(width)]
    for roi in rois[:n_glow]:
        row = extract_row_rgb(frame, roi)
        if len(row) != width:
            return None  # not captured (an ROI-only backend that was not given this row)
        for i, (r, g, b) in enumerate(row):
            c = cols[i]
            c[0] += r
            c[1] += g
            c[2] += b
    rows_read = n_glow
    if rows_read == 0:
        return None

    gold = red = warm = 0
    for r, g, b in cols:
        if r < GLOW_MIN_RED_PER_ROW * rows_read or (r - b) < GLOW_MIN_WARMTH * r:
            continue
        warm += 1
        ratio = g / r
        if ratio >= GOLD_MIN_GREEN_RATIO:
            gold += 1
        elif ratio <= RED_MAX_GREEN_RATIO:
            red += 1

    bar_row, left_row, right_row = (extract_row_rgb(frame, roi) for roi in rois[n_glow:])
    bar_red = max((px[0] for px in bar_row), default=0)
    left = _marker_level(left_row, bar_red)
    right = _marker_level(right_row, bar_red)
    marker = None if left is None or right is None else min(left, right)

    voted = gold + red
    if voted >= VOTE_MIN_COVER * width:
        if red >= VOTE_MIN_AGREE * voted and marker is not None and marker >= MARKER_LIT_MIN:
            return Direction.FALLING
        if gold >= VOTE_MIN_AGREE * voted:
            return Direction.RISING
        return None
    if warm < NO_GLOW_MAX_WARM * width and marker is not None and marker < MARKER_DARK_MAX:
        return Direction.RISING
    return None
