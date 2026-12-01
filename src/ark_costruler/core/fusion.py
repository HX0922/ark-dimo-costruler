"""Dual-source sub-frame fuser: red seal-bar primary anchor + white DP cost-bar plateau resolver."""

from __future__ import annotations

from dataclasses import dataclass

from ark_costruler.core.lut import SealBarLUT
from ark_costruler.types import Direction


@dataclass(frozen=True, slots=True)
class FusionResult:
    subframe_offset: int
    max_subframe: int
    dp_delta_px: int
    fusion_used: bool


class DualSourceFuser:
    """Fuses primary red seal-bar pixel anchors with secondary DP cost-bar pixel increments.

    Core invariants:
    1. The top red/orange seal bar is the sole absolute phase & cycle master.
    2. Whenever the red bar advances to a new integer width ``px``, ``subframe_offset``
       resets to ``0`` and snaps immediately to ``lut.rise_oc[px]``.
    3. When the red bar sits on a multi-frame integer-pixel plateau (``span >= 2``) during
       unpaused rising tracking, a smooth positive DP cost-bar increment (``1..max_dp_step_px``
       or clean DP wrap) advances ``subframe_offset`` strictly inside ``[0, span - 1]``.
    4. Because ``rise_oc[px] + subframe_offset <= rise_oc[px + 1] - 1``, fused output is
       strictly monotonic non-decreasing and can NEVER drift past the next red-bar pixel.
    """

    def __init__(self, *, max_dp_step_px: int = 8) -> None:
        self.max_dp_step_px = max(1, max_dp_step_px)
        self._last_seal_px: int | None = None
        self._last_cycle: int | None = None
        self._last_direction: Direction | None = None
        self._last_costbar_px: int | None = None
        self._subframe_offset: int = 0

    def reset(self) -> None:
        self._last_seal_px = None
        self._last_cycle = None
        self._last_direction = None
        self._last_costbar_px = None
        self._subframe_offset = 0

    def _compute_dp_delta(self, costbar_px: int, costbar_total_px: int) -> int:
        if self._last_costbar_px is None or costbar_total_px <= 0:
            return 0
        raw_delta = costbar_px - self._last_costbar_px
        if raw_delta >= 0:
            return raw_delta
        # Handle clean DP bar wrap (e.g. near full -> near empty on +1 DP)
        if (
            self._last_costbar_px >= int(costbar_total_px * 0.80)
            and costbar_px <= int(costbar_total_px * 0.20)
        ):
            return (costbar_total_px - self._last_costbar_px) + costbar_px
        return raw_delta

    def update(
        self,
        *,
        lut: SealBarLUT,
        seal_px: int | None,
        cycle: int,
        direction: Direction,
        is_paused: bool,
        frozen: bool,
        costbar_px: int | None,
        costbar_total_px: int,
    ) -> FusionResult:
        """Compute bounded sub-frame offset ``[0, span - 1]`` for the current tick."""
        if seal_px is None or frozen or direction == Direction.FALLING:
            self._subframe_offset = 0
            if costbar_px is not None:
                self._last_costbar_px = costbar_px
            if seal_px is not None:
                self._last_seal_px = seal_px
                self._last_cycle = cycle
                self._last_direction = direction
            return FusionResult(0, 0, 0, False)

        clamped_seal = max(0, min(int(seal_px), lut.full_px))
        max_subframe = max(0, lut.rise_pixel_span(clamped_seal) - 1)
        dp_delta = (
            self._compute_dp_delta(costbar_px, costbar_total_px)
            if costbar_px is not None
            else 0
        )

        # Anchor changed to a new red-bar pixel / cycle / direction -> snap cleanly to offset 0
        if (
            self._last_seal_px != clamped_seal
            or self._last_cycle != cycle
            or self._last_direction != direction
        ):
            self._subframe_offset = 0
            self._last_seal_px = clamped_seal
            self._last_cycle = cycle
            self._last_direction = direction
            if costbar_px is not None:
                self._last_costbar_px = costbar_px
            return FusionResult(0, max_subframe, dp_delta, False)

        # Same red-bar pixel: if on a multi-frame plateau and unpaused, use smooth DP tick
        fusion_used = False
        if (
            not is_paused
            and max_subframe > 0
            and self._subframe_offset < max_subframe
            and 1 <= dp_delta <= self.max_dp_step_px
        ):
            self._subframe_offset = min(max_subframe, self._subframe_offset + 1)
            fusion_used = True

        if costbar_px is not None:
            self._last_costbar_px = costbar_px

        return FusionResult(
            subframe_offset=self._subframe_offset,
            max_subframe=max_subframe,
            dp_delta_px=dp_delta,
            fusion_used=fusion_used or self._subframe_offset > 0,
        )
