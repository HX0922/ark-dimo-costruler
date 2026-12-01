"""Stage 2: Two-segment seal-bar lookup table (LUT) and native-resolution guard."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from ark_costruler.types import Direction, Resolution

PERIOD_FRAMES = 1200
RISE_FRAMES = 1139
PEAK_FRAMES = 1
ORANGE_ENTRY_OFFSET = 541

SUPPORTED_NATIVE_RESOLUTIONS: frozenset[Resolution] = frozenset(
    {
        Resolution(1920, 1080),
        Resolution(2560, 1440),
    }
)

NATIVE_DEFAULT_FULL_PX: dict[Resolution, int] = {
    Resolution(1920, 1080): 831,
    Resolution(2560, 1440): 1108,
}


def is_native_resolution(resolution: Resolution) -> bool:
    """Only native 1080p and 2K (1440p) resolutions enable the orange seal-bar clock."""
    return resolution in SUPPORTED_NATIVE_RESOLUTIONS


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


@dataclass(frozen=True, slots=True)
class SealBarLUT:
    """Two-segment pixel-to-frame lookup table for one 1200-frame seal-bar cycle.

    - ``rise_oc[px]``: conservative earliest frame at which rising width reaches ``px``.
    - ``fall_oc[px]``: nearest-center calibration frame during the rapid falling segment.
    """

    full_px: int
    rise_oc: tuple[int, ...]
    fall_oc: tuple[int, ...]
    period_frames: int = PERIOD_FRAMES
    entry_offset: int = ORANGE_ENTRY_OFFSET
    native_width: int = 2560
    native_height: int = 1440
    profile: str = "nominal"
    calibrated: bool = False
    created_at: str = ""

    def __post_init__(self) -> None:
        expected = self.full_px + 1
        if len(self.rise_oc) != expected:
            raise ValueError(f"rise_oc length {len(self.rise_oc)} != full_px + 1 ({expected})")
        if len(self.fall_oc) != expected:
            raise ValueError(f"fall_oc length {len(self.fall_oc)} != full_px + 1 ({expected})")

    def lookup(self, fill_px: int, direction: Direction) -> int:
        """Map a clamped pixel width and direction to cycle-internal frame ``oc`` (0..period-1)."""
        clamped = clamp(int(fill_px), 0, self.full_px)
        if direction == Direction.FALLING:
            return self.fall_oc[clamped]
        return self.rise_oc[clamped]

    def rise_pixel_bounds(self, fill_px: int) -> tuple[int, int]:
        """Return inclusive ``(first_oc, last_oc)`` frame envelope for rising width ``fill_px``."""
        clamped = clamp(int(fill_px), 0, self.full_px)
        start_oc = self.rise_oc[clamped]
        if clamped < self.full_px:
            next_oc = self.rise_oc[clamped + 1]
            if next_oc > start_oc:
                return (start_oc, next_oc - 1)
            return (start_oc, start_oc)
        fall_start = self.fall_oc[self.full_px]
        end_oc = max(start_oc, fall_start - 1) if fall_start > start_oc else start_oc
        return (start_oc, end_oc)

    def rise_pixel_span(self, fill_px: int) -> int:
        """Number of logic frames represented by integer rising width ``fill_px`` (>= 1)."""
        lo, hi = self.rise_pixel_bounds(fill_px)
        return max(1, hi - lo + 1)

    def rising_plateau_span(self, fill_px: int) -> int:
        """Return how many consecutive logical frames map to ``fill_px`` during rising (>=1)."""
        clamped = clamp(int(fill_px), 0, self.full_px)
        if clamped >= self.full_px:
            return 1
        return max(1, self.rise_oc[clamped + 1] - self.rise_oc[clamped])

    def to_dict(self) -> dict[str, object]:
        return {
            "version": 1,
            "profile": self.profile,
            "native_width": self.native_width,
            "native_height": self.native_height,
            "full_px": self.full_px,
            "period_frames": self.period_frames,
            "entry_offset": self.entry_offset,
            "rise_oc": list(self.rise_oc),
            "fall_oc": list(self.fall_oc),
            "calibrated": self.calibrated,
            "created_at": self.created_at or datetime.now(timezone.utc).isoformat(),
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> SealBarLUT:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            full_px=int(raw["full_px"]),
            rise_oc=tuple(int(v) for v in raw["rise_oc"]),
            fall_oc=tuple(int(v) for v in raw["fall_oc"]),
            period_frames=int(raw.get("period_frames", PERIOD_FRAMES)),
            entry_offset=int(raw.get("entry_offset", ORANGE_ENTRY_OFFSET)),
            native_width=int(raw.get("native_width", 2560)),
            native_height=int(raw.get("native_height", 1440)),
            profile=str(raw.get("profile", "loaded")),
            calibrated=bool(raw.get("calibrated", True)),
            created_at=str(raw.get("created_at", "")),
        )


def nominal_fill_px_for_oc(
    oc: int,
    *,
    full_px: int = 1108,
    period_frames: int = PERIOD_FRAMES,
    rise_frames: int = RISE_FRAMES,
    peak_frames: int = PEAK_FRAMES,
    bar_width: float | None = None,
    bar_offset: float = 0.0,
    scan_pad: int = 2,
) -> int:
    """Ideal piecewise-linear signal model matching the technical report & Unity Canvas scaling.

    When ``bar_width`` is provided (e.g. ``1109.333333`` = ``832 * 4/3`` for 2K MuMu 12 with
    ``rise_frames=1140, peak_frames=0, bar_offset=2.0``), computes the exact Unity sub-pixel
    rounding ``raw = max(0, round(bar_width * progress - bar_offset))`` and adds ``scan_pad``
    for non-zero reads.
    """
    oc_mod = oc % period_frames
    if bar_width is not None:
        if oc_mod <= rise_frames:
            progress = oc_mod / max(1, rise_frames)
        elif oc_mod < rise_frames + peak_frames:
            progress = 1.0
        else:
            fall_start = rise_frames + peak_frames
            fall_span = max(1, period_frames - fall_start)
            progress = max(0.0, (period_frames - oc_mod) / fall_span)
        raw = max(0, int(round(bar_width * progress - bar_offset)))
        if raw <= 0:
            return 0
        return clamp(raw + scan_pad, 0, full_px)

    if oc_mod <= rise_frames:
        return int(round(full_px * (oc_mod / rise_frames)))
    if oc_mod < rise_frames + peak_frames:
        return full_px
    fall_start = rise_frames + peak_frames
    fall_span = max(1, period_frames - 1 - fall_start)
    progress = (oc_mod - fall_start) / fall_span
    return clamp(int(round(full_px * (1.0 - progress))), 0, full_px)


def build_lut_from_cycle_profile(
    oc_to_px: Mapping[int, float] | Sequence[float],
    *,
    full_px: int | None = None,
    period_frames: int = PERIOD_FRAMES,
    entry_offset: int = ORANGE_ENTRY_OFFSET,
    native_width: int = 2560,
    native_height: int = 1440,
    profile: str = "calibrated",
    calibrated: bool = True,
) -> SealBarLUT:
    """Invert a per-frame ``oc -> fill_px`` curve into conservative ``rise_oc`` and nearest ``fall_oc``.

    Rules from Technical Report §2.2:
    - Rising segment: conservative first-frame rule (smallest ``oc`` that reaches ``px``).
    - Falling segment: oversampled region, map each pixel ``px`` to the nearest calibrated frame.
    """
    if isinstance(oc_to_px, Mapping):
        samples = [float(oc_to_px[oc]) for oc in range(period_frames)]
    else:
        if len(oc_to_px) != period_frames:
            raise ValueError(f"Expected {period_frames} frame samples, got {len(oc_to_px)}")
        samples = [float(v) for v in oc_to_px]

    peak_px = max(samples)
    resolved_full_px = int(round(peak_px)) if full_px is None else int(full_px)
    if resolved_full_px <= 0:
        raise ValueError("full_px must be positive")

    # Find peak frame index (earliest frame reaching near peak)
    peak_idx = max(range(period_frames), key=lambda i: samples[i])
    # Walk back while still at peak to locate the end of rising segment
    rise_end = peak_idx
    while rise_end > 0 and round(samples[rise_end - 1]) >= resolved_full_px:
        rise_end -= 1

    # Walk forward past peak hold to locate start of falling segment
    fall_start = peak_idx
    while fall_start + 1 < period_frames and round(samples[fall_start + 1]) >= resolved_full_px:
        fall_start += 1

    # 1. Conservative rising LUT: smallest oc reaching each integer pixel width
    rise_first: list[int | None] = [None] * (resolved_full_px + 1)
    for oc in range(0, rise_end + 1):
        px = clamp(int(round(samples[oc])), 0, resolved_full_px)
        if rise_first[px] is None:
            rise_first[px] = oc

    # Fill any unvisited pixels conservatively by carrying forward the previous (smaller) frame
    rise_oc: list[int] = [0] * (resolved_full_px + 1)
    last_known = 0
    for px in range(resolved_full_px + 1):
        if rise_first[px] is not None:
            last_known = rise_first[px]  # type: ignore[assignment]
        rise_oc[px] = last_known

    # 2. Nearest-center falling LUT across oversampled falling points
    falling_points = [
        (oc, clamp(int(round(samples[oc])), 0, resolved_full_px))
        for oc in range(fall_start, period_frames)
    ]
    if not falling_points:
        falling_points = [(period_frames - 1, 0)]

    fall_oc: list[int] = [period_frames - 1] * (resolved_full_px + 1)
    for px in range(resolved_full_px + 1):
        best_oc = min(falling_points, key=lambda pair: (abs(pair[1] - px), pair[0]))[0]
        fall_oc[px] = best_oc

    return SealBarLUT(
        full_px=resolved_full_px,
        rise_oc=tuple(rise_oc),
        fall_oc=tuple(fall_oc),
        period_frames=period_frames,
        entry_offset=entry_offset,
        native_width=native_width,
        native_height=native_height,
        profile=profile,
        calibrated=calibrated,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def build_nominal_lut(
    *,
    full_px: int = 1108,
    period_frames: int = PERIOD_FRAMES,
    rise_frames: int = RISE_FRAMES,
    peak_frames: int = PEAK_FRAMES,
    bar_width: float | None = None,
    bar_offset: float = 0.0,
    scan_pad: int = 2,
    entry_offset: int = ORANGE_ENTRY_OFFSET,
    native_width: int = 2560,
    native_height: int = 1440,
    profile: str = "nominal",
) -> SealBarLUT:
    """Build a baseline nominal LUT from the piecewise-linear model (until on-device calibration)."""
    curve = [
        float(
            nominal_fill_px_for_oc(
                oc,
                full_px=full_px,
                period_frames=period_frames,
                rise_frames=rise_frames,
                peak_frames=peak_frames,
                bar_width=bar_width,
                bar_offset=bar_offset,
                scan_pad=scan_pad,
            )
        )
        for oc in range(period_frames)
    ]
    return build_lut_from_cycle_profile(
        curve,
        full_px=full_px,
        period_frames=period_frames,
        entry_offset=entry_offset,
        native_width=native_width,
        native_height=native_height,
        profile=profile,
        calibrated=False,
    )
