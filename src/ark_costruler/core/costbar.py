"""DP white cost-bar reader serving both non-native fallback and secondary frame-advance assist."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from statistics import median

from ark_costruler.core.color import extract_row_rgb, is_costbar_white
from ark_costruler.types import Frame, Rect


@dataclass(frozen=True, slots=True)
class CostBarReading:
    white_px: int
    total_px: int
    ratio: float
    estimated_subframe: int
    delta_px: int = 0
    wrapped: bool = False
    step_frames: int = 0
    prev_px: int | None = None


class CostBarFallback:
    """Bottom-right white DP bar reader (fallback + secondary assist for ``OrangeClock``).

    Two roles:
    1. **Fallback mode** (non-native resolution or pre-entry): estimates sub-frames from
       white-bar ratio and full-to-empty wraps.
    2. **Secondary criterion** (``observe_step``): while the orange seal bar is master,
       tracks frame-by-frame white-bar pixel movement (and learns the live ``px_per_frame``
       rate under normal / 2-debuff / 3-debuff / Closure 1/8-speed) so brief vacuums
       (full-bar peak, empty trough, quantization plateaus, transient occlusions) still
       advance monotonically frame-by-frame until the master seal bar verifies & overwrites.
    """

    def __init__(self, cost_bar_roi: Rect, *, frames_per_dp: int = 30, lead_px: float = 0.0) -> None:
        self.cost_bar_roi = cost_bar_roi
        # Fill of each DP that lies before the ROI's first bright pixel (profile cost_bar_lead_px).
        self.lead_px = max(0.0, float(lead_px))
        self.frames_per_dp = max(1, frames_per_dp)
        self._dp_wraps: int = 0
        self._vanished_from_px: int | None = None
        self._last_ratio: float | None = None
        self._last_white_px: int | None = None
        self._px_per_frame_samples: deque[float] = deque(maxlen=24)
        self._frame_carry: float = 0.0
        # Unbiased slow-bar rate: white px gained between seal commits / seal frames committed
        # (the median above only samples commits where the bar moved, so it reads >= 1 px/frame
        # for a 0.7 px/frame bar).
        self._px_since_commit: int = 0
        self._rate_pairs: deque[tuple[int, int]] = deque(maxlen=24)
        self._zero_px_run_frames: int = 0

    def reset(self) -> None:
        self._dp_wraps = 0
        self._last_ratio = None
        self._last_white_px = None
        self._vanished_from_px = None
        self._px_per_frame_samples.clear()
        self._frame_carry = 0.0
        self._px_since_commit = 0
        self._rate_pairs.clear()
        self._zero_px_run_frames = 0

    def forget_rate(self) -> None:
        """Drop the learned px/frame window (the DP regen rate may differ after a long pause)."""
        self._rate_pairs.clear()
        self._frame_carry = 0.0
        self._px_since_commit = 0
        self._zero_px_run_frames = 0

    @property
    def mean_px_per_frame(self) -> float | None:
        """Ratio-of-sums white-bar rate over recent seal commits (None until >= 12 frames seen)."""
        frames = sum(f for _, f in self._rate_pairs)
        if sum(1 for px, _ in self._rate_pairs if px > 0) < 3 or frames < 12:
            return None
        return sum(px for px, _ in self._rate_pairs) / frames

    @property
    def estimated_px_per_frame(self) -> float | None:
        if len(self._px_per_frame_samples) < 3:
            return None
        return float(median(self._px_per_frame_samples))

    def _measure_white_px(self, frame: Frame) -> tuple[int, int]:
        row = extract_row_rgb(frame, self.cost_bar_roi)
        total_px = len(row)
        if total_px == 0:
            return 0, 0

        # Measure contiguous white bar anchored near the left edge (x=0..3) so stray
        # white HUD sparkles on the right cannot spoof a progress jump.
        white_px = 0
        seen_white = False
        gap = 0
        for idx, px in enumerate(row):
            if is_costbar_white(px):
                if not seen_white and idx > 4:
                    break
                seen_white = True
                gap = 0
                white_px = idx + 1
            elif seen_white:
                gap += 1
                if gap >= 3:
                    break
        return white_px, total_px

    def _subframe(self, white_px: int, total_px: int) -> int:
        """Frames into the current DP: the fill runs over ``lead_px + total_px`` px per DP."""
        if white_px <= 0 or total_px <= 0:
            return 0
        phase = (white_px + self.lead_px) / (total_px + self.lead_px)
        return int(round(min(1.0, phase) * self.frames_per_dp))

    def read(self, frame: Frame) -> CostBarReading:
        """Fallback absolute sub-frame estimate when seal bar is not master."""
        white_px, total_px = self._measure_white_px(frame)
        if total_px == 0:
            return CostBarReading(white_px=0, total_px=0, ratio=0.0, estimated_subframe=0)

        ratio = white_px / total_px
        wrapped = False
        if self._last_ratio is not None and self._last_ratio > 0.75 and ratio < 0.25:
            self._dp_wraps += 1
            wrapped = True
        self._last_ratio = ratio
        self._last_white_px = white_px

        subframe = self._subframe(white_px, total_px)
        total_est = self._dp_wraps * self.frames_per_dp + subframe
        return CostBarReading(
            white_px=white_px,
            total_px=total_px,
            ratio=ratio,
            estimated_subframe=total_est,
            wrapped=wrapped,
        )

    def moved_since_last(self, frame: Frame) -> bool:
        """Whether the white bar differs from the last observed tick (read-only, no state change)."""
        if self._last_white_px is None:
            return False
        white_px, total_px = self._measure_white_px(frame)
        return total_px > 0 and white_px != self._last_white_px

    def observe_step(
        self,
        frame: Frame,
        *,
        master_committed_delta: int = 0,
    ) -> CostBarReading:
        """Observe one tick of the white DP bar as a secondary frame-advance criterion.

        Returns a ``CostBarReading`` whose ``step_frames`` is > 0 only when the white bar
        shows a clean, physically plausible forward advance (or full->empty wrap).
        """
        white_px, total_px = self._measure_white_px(frame)
        if total_px == 0:
            return CostBarReading(white_px=0, total_px=0, ratio=0.0, estimated_subframe=0)

        ratio = white_px / total_px
        prev_px = self._last_white_px
        self._last_white_px = white_px
        self._last_ratio = ratio

        # A bar short of a wrap that reads 0 and later comes back at the very same length had
        # vanished (screen dimmed / HUD hidden), not restarted: read the return as no movement.
        if white_px == 0 and prev_px is not None and 0 < prev_px < int(total_px * 0.80):
            self._vanished_from_px = prev_px
        elif white_px > 0 and self._vanished_from_px is not None:
            if prev_px == 0 and white_px == self._vanished_from_px:
                prev_px = white_px
            self._vanished_from_px = None

        if prev_px is None:
            return CostBarReading(
                white_px=white_px,
                total_px=total_px,
                ratio=ratio,
                estimated_subframe=self._subframe(white_px, total_px),
            )

        delta_px = white_px - prev_px
        wrapped = prev_px >= int(total_px * 0.80) and white_px <= int(total_px * 0.20)
        if wrapped:
            self._dp_wraps += 1

        # Learn live white-bar px/frame rate whenever master seal bar commits a clean step
        raw_cap = max(14, int(total_px * 0.14))
        if master_committed_delta > 0 and not wrapped and 0 < delta_px <= raw_cap:
            rate = delta_px / master_committed_delta
            if 0.25 <= rate <= raw_cap:
                self._px_per_frame_samples.append(rate)

        if wrapped or delta_px < 0:
            self._px_since_commit = 0
            self._rate_pairs.clear()
        elif delta_px > 0:
            self._px_since_commit += delta_px
        if master_committed_delta > 0:
            if not wrapped and delta_px >= 0:
                if self._px_since_commit > 0:
                    self._zero_px_run_frames = 0
                else:
                    self._zero_px_run_frames += master_committed_delta
                if self._zero_px_run_frames > 6:
                    # Bar stalled (post-wrap dead zone, full DP): not a rate >= 0.2 px/frame.
                    self._rate_pairs.clear()
                else:
                    self._rate_pairs.append((self._px_since_commit, master_committed_delta))
            self._px_since_commit = 0
        if master_committed_delta > 0 or wrapped or delta_px < 0:
            self._frame_carry = 0.0

        step_frames = 0
        if wrapped:
            step_frames = 1
        elif delta_px > 0:
            est_rate = self.estimated_px_per_frame
            max_step = (
                max(4, int(round(est_rate * 3.0)))
                if est_rate is not None
                else raw_cap
            )
            if delta_px <= max_step:
                if est_rate is not None and est_rate >= 1.5 and delta_px >= est_rate * 1.75:
                    step_frames = min(3, int(round(delta_px / est_rate)))
                elif (slow_rate := self.mean_px_per_frame) is not None and 0.2 <= slow_rate < 0.95:
                    # Slow DP bar (< 1 px per logic frame): each pixel covers 1/rate frames.
                    # Counting every move as 1 frame undercounts while bridging an occluded seal
                    # bar (~30% at 0.7 px/frame, e.g. 2X running); carry the fractional remainder.
                    exact = delta_px / slow_rate + self._frame_carry
                    step_frames = max(1, min(int(exact), max_step))
                    self._frame_carry = max(0.0, min(exact - step_frames, 1.0))
                else:
                    step_frames = 1

        return CostBarReading(
            white_px=white_px,
            total_px=total_px,
            ratio=ratio,
            estimated_subframe=self._dp_wraps * self.frames_per_dp + self._subframe(white_px, total_px),
            delta_px=delta_px,
            wrapped=wrapped,
            prev_px=prev_px,
            step_frames=step_frames,
        )
