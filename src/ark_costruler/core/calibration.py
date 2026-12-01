"""Wall-clock + 0.2x slow-motion bucket-median self-calibration (Technical Report §3.4)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Sequence

from ark_costruler.core.lut import PERIOD_FRAMES, SealBarLUT, build_lut_from_cycle_profile
from ark_costruler.types import Resolution


@dataclass(frozen=True, slots=True)
class CalibrationSample:
    fill_px: int
    wall_time_s: float


@dataclass(frozen=True, slots=True)
class CalibrationResult:
    ok: bool
    lut: SealBarLUT | None
    cycles_detected: int
    cross_check_error_px: float
    message: str


class SelfCalibrator:
    """Rebuilds a machine-specific ``SealBarLUT`` from 2 full slow-motion seal cycles.

    Preconditions in-game: in battle + paused + 0.2x bullet-time, sampled every ~30ms.
    Algorithm:
    1. Split ``(fill_px, wall_time_s)`` stream into full cycles using falling-to-rising wraps.
    2. For each cycle, map timestamps linearly into 1200 frame buckets (``delta = dur / 1200``)
       to absorb local machine drift, and take per-frame medians to reject spikes.
    3. Cross-check Cycle A vs Cycle B; abort if mean/percentile discrepancy exceeds ``tol_px``.
    4. Merge buckets across validated cycles, invert into ``SealBarLUT``, and optionally persist.
    """

    def __init__(
        self,
        *,
        period_frames: int = PERIOD_FRAMES,
        entry_offset: int = 541,
        required_cycles: int = 2,
        armed_ratio: float = 0.70,
        near_empty_px: int = 25,
        cross_check_tol_px: float = 3.0,
    ) -> None:
        self.period_frames = period_frames
        self.entry_offset = entry_offset
        self.required_cycles = required_cycles
        self.armed_ratio = armed_ratio
        self.near_empty_px = near_empty_px
        self.cross_check_tol_px = cross_check_tol_px

        self._samples: list[CalibrationSample] = []

    def reset(self) -> None:
        self._samples.clear()

    def add_sample(self, fill_px: int, wall_time_s: float) -> None:
        self._samples.append(CalibrationSample(fill_px=int(fill_px), wall_time_s=float(wall_time_s)))

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    def split_by_wraps(
        self,
        samples: Sequence[CalibrationSample],
    ) -> list[list[CalibrationSample]]:
        """Detect falling-to-rising wrap boundaries and return complete cycle slices."""
        if len(samples) < 10:
            return []

        peak_px = max(s.fill_px for s in samples)
        if peak_px <= self.near_empty_px * 2:
            return []

        armed_px = int(peak_px * self.armed_ratio)
        wrap_indices: list[int] = []
        seen_high = False
        in_trough = False
        trough_px = 0
        trough_idx = 0

        for idx, sample in enumerate(samples):
            if sample.fill_px >= armed_px:
                seen_high = True
                in_trough = False
                continue

            if not seen_high:
                continue

            if not in_trough:
                if sample.fill_px <= self.near_empty_px:
                    in_trough = True
                    trough_px = sample.fill_px
                    trough_idx = idx
            else:
                if sample.fill_px <= trough_px:
                    trough_px = sample.fill_px
                    trough_idx = idx
                elif sample.fill_px > trough_px:
                    # First clear upward tick after hitting the near-empty trough
                    wrap_indices.append(trough_idx)
                    seen_high = False
                    in_trough = False

        cycles: list[list[CalibrationSample]] = []
        for start_idx, end_idx in zip(wrap_indices, wrap_indices[1:]):
            segment = list(samples[start_idx:end_idx])
            if len(segment) >= 30 and (segment[-1].wall_time_s - segment[0].wall_time_s) > 0:
                cycles.append(segment)
        return cycles

    def _bucketize_cycle(self, cycle: Sequence[CalibrationSample]) -> dict[int, float]:
        start_t = cycle[0].wall_time_s
        duration = cycle[-1].wall_time_s - start_t
        if duration <= 0:
            return {}
        delta = duration / self.period_frames
        buckets: dict[int, list[int]] = {}
        for sample in cycle:
            oc = int(math.floor((sample.wall_time_s - start_t) / delta))
            oc = max(0, min(self.period_frames - 1, oc))
            buckets.setdefault(oc, []).append(sample.fill_px)
        return {oc: float(median(pxs)) for oc, pxs in buckets.items()}

    def _interpolate_missing(self, sparse: dict[int, float]) -> list[float]:
        """Fill any sparsely sampled frames linearly between neighboring median buckets."""
        if not sparse:
            return [0.0] * self.period_frames
        keys = sorted(sparse.keys())
        dense = [0.0] * self.period_frames
        for oc in range(self.period_frames):
            if oc in sparse:
                dense[oc] = sparse[oc]
            elif oc < keys[0]:
                dense[oc] = sparse[keys[0]]
            elif oc > keys[-1]:
                dense[oc] = sparse[keys[-1]]
            else:
                # Binary search neighbor keys
                lo, hi = 0, len(keys) - 1
                while lo + 1 < hi:
                    mid = (lo + hi) // 2
                    if keys[mid] < oc:
                        lo = mid
                    else:
                        hi = mid
                k0, k1 = keys[lo], keys[hi]
                t = (oc - k0) / (k1 - k0)
                dense[oc] = sparse[k0] * (1.0 - t) + sparse[k1] * t
        return dense

    def cross_check_error(self, cycle_a: dict[int, float], cycle_b: dict[int, float]) -> float:
        """Compute mean absolute pixel difference across overlapping buckets of two cycles."""
        shared = sorted(set(cycle_a.keys()) & set(cycle_b.keys()))
        if not shared:
            return float("inf")
        # Ignore a thin band around the rapid falling cliff where 1-bucket jitter is ~15px
        diffs = [abs(cycle_a[oc] - cycle_b[oc]) for oc in shared]
        diffs.sort()
        # Use trimmed mean (drop top 5% cliff-edge buckets) for robustness against wrap jitter
        cutoff = max(1, int(len(diffs) * 0.95))
        return sum(diffs[:cutoff]) / cutoff

    def has_enough_cycles(self) -> bool:
        return len(self.split_by_wraps(self._samples)) >= self.required_cycles

    def finalize(
        self,
        *,
        resolution: Resolution,
        profile_name: str,
        save_path: str | Path | None = None,
    ) -> CalibrationResult:
        """Validate two complete cycles, build the local LUT, and optionally save to disk."""
        cycles = self.split_by_wraps(self._samples)
        if len(cycles) < self.required_cycles:
            return CalibrationResult(
                ok=False,
                lut=None,
                cycles_detected=len(cycles),
                cross_check_error_px=float("inf"),
                message=f"Need {self.required_cycles} complete cycles, only detected {len(cycles)}.",
            )

        cycle_a = self._bucketize_cycle(cycles[-2])
        cycle_b = self._bucketize_cycle(cycles[-1])
        err = self.cross_check_error(cycle_a, cycle_b)
        if err > self.cross_check_tol_px:
            return CalibrationResult(
                ok=False,
                lut=None,
                cycles_detected=len(cycles),
                cross_check_error_px=err,
                message=(
                    f"Cross-check failed (error={err:.2f}px > tol={self.cross_check_tol_px:.2f}px); "
                    "discarding polluted calibration."
                ),
            )

        # Merge validated cycles by per-frame median
        merged_sparse: dict[int, float] = {}
        for oc in range(self.period_frames):
            vals: list[float] = []
            if oc in cycle_a:
                vals.append(cycle_a[oc])
            if oc in cycle_b:
                vals.append(cycle_b[oc])
            if vals:
                merged_sparse[oc] = float(median(vals))

        dense_curve = self._interpolate_missing(merged_sparse)
        lut = build_lut_from_cycle_profile(
            dense_curve,
            period_frames=self.period_frames,
            entry_offset=self.entry_offset,
            native_width=resolution.width,
            native_height=resolution.height,
            profile=profile_name,
            calibrated=True,
        )

        if save_path is not None:
            lut.save(save_path)

        return CalibrationResult(
            ok=True,
            lut=lut,
            cycles_detected=len(cycles),
            cross_check_error_px=err,
            message=f"Calibration succeeded (full_px={lut.full_px}, cross_check={err:.2f}px).",
        )
