"""Fallback DP cost-bar progress estimator used when seal bar is unavailable."""

from __future__ import annotations

from dataclasses import dataclass

from ark_costruler.core.color import extract_row_rgb, is_costbar_white
from ark_costruler.types import Frame, Rect


@dataclass(frozen=True, slots=True)
class CostBarReading:
    white_px: int
    total_px: int
    ratio: float
    estimated_subframe: int


class CostBarFallback:
    """Fallback white-pixel DP bar reader (Technical Report Part I & §2.5).

    Supports configurable frames-per-DP (e.g., 30 for normal, 60 for 50% DP-down,
    120 for 75% DP-down, 240 for 87.5% DP-down) when the orange seal bar cannot
    serve as master clock (non-native resolution or pre-entry).
    """

    def __init__(self, cost_bar_roi: Rect, *, frames_per_dp: int = 30) -> None:
        self.cost_bar_roi = cost_bar_roi
        self.frames_per_dp = max(1, frames_per_dp)
        self._dp_wraps: int = 0
        self._last_ratio: float | None = None

    def reset(self) -> None:
        self._dp_wraps = 0
        self._last_ratio = None

    def read(self, frame: Frame) -> CostBarReading:
        row = extract_row_rgb(frame, self.cost_bar_roi)
        total_px = len(row)
        if total_px == 0:
            return CostBarReading(white_px=0, total_px=0, ratio=0.0, estimated_subframe=0)

        # Find rightmost contiguous white bar front edge
        white_px = 0
        for idx, px in enumerate(row):
            if is_costbar_white(px):
                white_px = idx + 1

        ratio = white_px / total_px
        if self._last_ratio is not None and self._last_ratio > 0.75 and ratio < 0.25:
            self._dp_wraps += 1
        self._last_ratio = ratio

        subframe = int(round(ratio * self.frames_per_dp))
        total_est = self._dp_wraps * self.frames_per_dp + subframe
        return CostBarReading(
            white_px=white_px,
            total_px=total_px,
            ratio=ratio,
            estimated_subframe=total_est,
        )
