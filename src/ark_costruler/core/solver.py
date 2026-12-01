"""Stage 4: Physically constrained monotonic solver for noisy/occluded multi-candidate reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ark_costruler.core.direction import DirectionSnapshot, DirectionStateMachine
from ark_costruler.core.lut import SealBarLUT
from ark_costruler.types import Direction

CONFIRM_ADVANCE = 8


def max_forward_for(hz: float) -> int:
    """Sampling-rate adaptive max logic frames allowed per tick during normal rising."""
    if hz >= 45.0:
        return 5
    if hz >= 20.0:
        return 10
    return 15


def tight_forward_for(hz: float) -> int:
    """Tightened per-tick frame upper bound for paused or rapid falling states (§3.1c)."""
    if hz >= 45.0:
        return 2
    if hz >= 20.0:
        return 4
    return 6


@dataclass(frozen=True, slots=True)
class TentativeSolution:
    fill_px: int
    oc: int
    cycle: int
    total_frame: int
    delta: int
    direction: Direction
    fsm_snapshot: DirectionSnapshot

    @property
    def rising(self) -> bool:
        return self.direction != Direction.FALLING


@dataclass(frozen=True, slots=True)
class SolverStepResult:
    total_frame: int | None
    oc: int | None
    cycle: int
    direction: Direction
    selected_px: int | None
    committed: bool
    frozen: bool
    net_advance: int
    ticks_since_sync: int
    note: str = ""


class MonotonicSolver:
    """Turns a list of noisy right-edge pixel candidates into a monotonic frame estimate.

    Implements the four core guards from Technical Report §2.4 & §3.1:
    - Gate ①: Trajectory direction consistency (blocks fade-in shrinking misread as advancing).
    - Gate ②: Physical upper bound ``cap * ticks_since_sync`` (tightened for paused/falling).
    - Two-tier preference: unpaused prefers smallest positive Δ (kills static VFX residue);
      paused allows Δ == 0 first.
    - Net-advance confirmation (``CONFIRM_ADVANCE = 8``) before committing a re-anchor after
      freeze/desync or large jumps, so static false sources (net advance = 0) never hijack.
    """

    def __init__(
        self,
        lut: SealBarLUT,
        fsm: DirectionStateMachine,
        *,
        confirm_advance: int = CONFIRM_ADVANCE,
        require_initial_confirm: bool = False,
    ) -> None:
        self.lut = lut
        self.fsm = fsm
        self.confirm_advance = confirm_advance
        self.require_initial_confirm = require_initial_confirm

        self._anchor_frame: int | None = None
        self._anchor_oc: int | None = None
        self._anchor_fill_px: int | None = None
        self._ticks_since_sync: int = 0
        self._lost_sync: bool = False

        # Tentative re-anchor accumulator
        self._pending_start_frame: int | None = None
        self._pending_latest: TentativeSolution | None = None
        self._pending_rising: bool | None = None

        # Short-term fill trajectory for Gate ① (fade-in shrink detection)
        self._traj_last_fill: int | None = None

    def reset(self) -> None:
        self.fsm.reset()
        self._anchor_frame = None
        self._anchor_oc = None
        self._anchor_fill_px = None
        self._ticks_since_sync = 0
        self._lost_sync = False
        self._clear_pending()
        self._traj_last_fill = None

    def update_lut(self, lut: SealBarLUT) -> None:
        self.lut = lut

    @property
    def current_total_frame(self) -> int | None:
        return self._anchor_frame

    @property
    def ticks_since_sync(self) -> int:
        return self._ticks_since_sync

    @property
    def net_advance(self) -> int:
        if self._pending_start_frame is None or self._pending_latest is None:
            return 0
        return max(0, self._pending_latest.total_frame - self._pending_start_frame)

    def _clear_pending(self) -> None:
        self._pending_start_frame = None
        self._pending_latest = None
        self._pending_rising = None

    def _to_total_frame(self, oc: int, cycle: int) -> int:
        return cycle * self.lut.period_frames + oc - self.lut.entry_offset

    def _solve_tentative(self, fill_px: int) -> list[TentativeSolution]:
        """Generate candidate interpretations for a single right-edge pixel width."""
        clamped = max(0, min(int(fill_px), self.lut.full_px))
        snap = self.fsm.peek(clamped)
        oc = self.lut.lookup(clamped, snap.direction)
        total = self._to_total_frame(oc, snap.cycle)
        delta = 0 if self._anchor_frame is None else (total - self._anchor_frame)
        solutions = [
            TentativeSolution(
                fill_px=clamped,
                oc=oc,
                cycle=snap.cycle,
                total_frame=total,
                delta=delta,
                direction=snap.direction,
                fsm_snapshot=snap,
            )
        ]

        # Also consider cycle wrap when recovering across empty while currently FALLING
        if (
            self.fsm.direction == Direction.FALLING
            and snap.direction == Direction.FALLING
            and self.fsm.last_fill_px is not None
            and self.fsm.last_fill_px <= self.fsm.near_empty_px * 3
            and clamped > 0
        ):
            wrap_snap = DirectionSnapshot(
                direction=Direction.RISING,
                cycle=self.fsm.cycle + 1,
                last_fill_px=clamped,
            )
            wrap_oc = self.lut.lookup(clamped, Direction.RISING)
            wrap_total = self._to_total_frame(wrap_oc, wrap_snap.cycle)
            wrap_delta = 0 if self._anchor_frame is None else (wrap_total - self._anchor_frame)
            solutions.append(
                TentativeSolution(
                    fill_px=clamped,
                    oc=wrap_oc,
                    cycle=wrap_snap.cycle,
                    total_frame=wrap_total,
                    delta=wrap_delta,
                    direction=Direction.RISING,
                    fsm_snapshot=wrap_snap,
                )
            )

        return solutions

    def _gate_trajectory_consistent(self, cand: TentativeSolution) -> bool:
        """Gate ①: candidate direction must match observed fill trajectory."""
        ref_fill = (
            self._pending_latest.fill_px
            if self._pending_latest is not None
            else self._anchor_fill_px
        )
        if ref_fill is None:
            return True

        if cand.rising:
            # Wrapping from FALLING -> RISING (cycle + 1) legitimately jumps from near-empty upward.
            if self.fsm.direction == Direction.FALLING and cand.cycle > self.fsm.cycle:
                return True
            # During RISING, a clear contraction (e.g. operator detail-page fade-in) fails Gate ①.
            if cand.fill_px < ref_fill - 2:
                return False
            # Also reject if local short-term trajectory is strictly shrinking.
            if self._traj_last_fill is not None and cand.fill_px < self._traj_last_fill - 3:
                return False
            return True

        # Falling segment: pixel width should not jump significantly upward.
        if cand.fill_px > ref_fill + 2:
            return False
        return True

    @staticmethod
    def _is_better(
        cand: TentativeSolution,
        current_best: TentativeSolution | None,
        *,
        is_paused: bool,
    ) -> bool:
        if current_best is None:
            return True
        if is_paused:
            # Paused frame: Δ == 0 is preferred first (screen is stationary).
            return (cand.delta != 0, cand.delta) < (current_best.delta != 0, current_best.delta)
        # Unpaused frame: smallest strictly positive Δ wins; Δ == 0 is only a last-resort fallback.
        cand_key = (0 if cand.delta > 0 else 1, cand.delta)
        best_key = (0 if current_best.delta > 0 else 1, current_best.delta)
        return cand_key < best_key

    def _commit(self, sol: TentativeSolution) -> None:
        self._anchor_frame = sol.total_frame
        self._anchor_oc = sol.oc
        self._anchor_fill_px = sol.fill_px
        self.fsm.apply(sol.fsm_snapshot)
        self._ticks_since_sync = 0
        self._lost_sync = False
        self._traj_last_fill = sol.fill_px
        self._clear_pending()

    def _keep_last(self, note: str) -> SolverStepResult:
        return SolverStepResult(
            total_frame=self._anchor_frame,
            oc=self._anchor_oc,
            cycle=self.fsm.cycle,
            direction=self.fsm.direction,
            selected_px=None,
            committed=False,
            frozen=True,
            net_advance=self.net_advance,
            ticks_since_sync=self._ticks_since_sync,
            note=note,
        )

    def observe(
        self,
        candidates: Sequence[int],
        *,
        is_paused: bool,
        hz: float = 60.0,
    ) -> SolverStepResult:
        """Process one tick's multi-candidate right edges and return the monotonic frame reading."""
        self._ticks_since_sync += 1

        if not candidates:
            # Natural 1-frame empty trough at the bottom of FALLING (oc = period - 1):
            # advance smoothly to fill=0 without triggering _lost_sync / 8-frame reanchor lag,
            # while still freezing immediately if paused (guards §3.1c portrait full-cover)
            # or if emptiness persists beyond a brief trough window.
            trough_tick_limit = max(4, int(hz * 0.12))
            if (
                not is_paused
                and self._anchor_frame is not None
                and self.fsm.direction == Direction.FALLING
                and self.fsm.last_fill_px is not None
                and 0 < self.fsm.last_fill_px <= self.fsm.near_empty_px
                and self._ticks_since_sync <= trough_tick_limit
            ):
                trough_oc = self.lut.lookup(0, Direction.FALLING)
                trough_total = self._to_total_frame(trough_oc, self.fsm.cycle)
                if trough_total >= self._anchor_frame:
                    trough_snap = DirectionSnapshot(
                        direction=Direction.FALLING,
                        cycle=self.fsm.cycle,
                        last_fill_px=0,
                    )
                    trough_sol = TentativeSolution(
                        fill_px=0,
                        oc=trough_oc,
                        cycle=self.fsm.cycle,
                        total_frame=trough_total,
                        delta=trough_total - self._anchor_frame,
                        direction=Direction.FALLING,
                        fsm_snapshot=trough_snap,
                    )
                    self._commit(trough_sol)
                    return SolverStepResult(
                        total_frame=self._anchor_frame,
                        oc=self._anchor_oc,
                        cycle=self.fsm.cycle,
                        direction=self.fsm.direction,
                        selected_px=0,
                        committed=True,
                        frozen=False,
                        net_advance=0,
                        ticks_since_sync=self._ticks_since_sync,
                        note="falling_trough_zero",
                    )
            if (
                not is_paused
                and self._anchor_frame is not None
                and self.fsm.direction == Direction.FALLING
                and self.fsm.last_fill_px == 0
                and self._ticks_since_sync <= trough_tick_limit
            ):
                # Still sitting on the same 1-frame empty trough between 60-100Hz capture ticks
                return SolverStepResult(
                    total_frame=self._anchor_frame,
                    oc=self._anchor_oc,
                    cycle=self.fsm.cycle,
                    direction=self.fsm.direction,
                    selected_px=0,
                    committed=False,
                    frozen=False,
                    net_advance=0,
                    ticks_since_sync=self._ticks_since_sync,
                    note="falling_trough_hold",
                )
            self._lost_sync = True
            return self._keep_last("empty_candidates")

        cap_rise = max_forward_for(hz)
        cap_tight = tight_forward_for(hz)

        # Initial lock before any anchor exists
        if self._anchor_frame is None:
            first_sol = self._solve_tentative(candidates[0])[0]
            if not self.require_initial_confirm:
                self._commit(first_sol)
                return SolverStepResult(
                    total_frame=self._anchor_frame,
                    oc=self._anchor_oc,
                    cycle=self.fsm.cycle,
                    direction=self.fsm.direction,
                    selected_px=first_sol.fill_px,
                    committed=True,
                    frozen=False,
                    net_advance=0,
                    ticks_since_sync=self._ticks_since_sync,
                    note="initial_lock",
                )
            # Optional strict initial confirmation mode
            if self._pending_start_frame is None:
                self._pending_start_frame = first_sol.total_frame
                self._pending_latest = first_sol
                self._pending_rising = first_sol.rising
                self._traj_last_fill = first_sol.fill_px
                return self._keep_last("initial_pending")
            if first_sol.total_frame >= self._pending_latest.total_frame:  # type: ignore[union-attr]
                self._pending_latest = first_sol
                self._traj_last_fill = first_sol.fill_px
            else:
                self._pending_start_frame = first_sol.total_frame
                self._pending_latest = first_sol
            if self.net_advance >= self.confirm_advance:
                self._commit(first_sol)
                return SolverStepResult(
                    total_frame=self._anchor_frame,
                    oc=self._anchor_oc,
                    cycle=self.fsm.cycle,
                    direction=self.fsm.direction,
                    selected_px=first_sol.fill_px,
                    committed=True,
                    frozen=False,
                    net_advance=0,
                    ticks_since_sync=self._ticks_since_sync,
                    note="initial_confirmed",
                )
            return self._keep_last("initial_confirming")

        best: TentativeSolution | None = None
        for raw_fill in candidates:
            for cand in self._solve_tentative(raw_fill):
                # Gate ①: trajectory direction consistency
                if not self._gate_trajectory_consistent(cand):
                    continue

                # Gate ②: physical upper bound scaled by ticks_since_sync
                cap = cap_tight if (is_paused or not cand.rising) else cap_rise
                room = cap * max(1, self._ticks_since_sync)
                if cand.delta < 0 or cand.delta > room:
                    continue

                if self._is_better(cand, best, is_paused=is_paused):
                    best = cand

        if best is None:
            # All candidates rejected: mark lost_sync and reset tentative pending counter
            self._lost_sync = True
            if self._pending_latest is not None:
                self._clear_pending()
            # Track raw leading candidate for shrink detection only while no valid match exists
            self._traj_last_fill = max(0, min(int(candidates[0]), self.lut.full_px))
            return self._keep_last("all_candidates_rejected")

        # Update trajectory reference using winning candidate
        self._traj_last_fill = best.fill_px

        cap = cap_tight if (is_paused or not best.rising) else cap_rise

        # Paused Δ == 0 keeps lock synchronized cleanly
        if is_paused and best.delta == 0:
            self._ticks_since_sync = 0
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=best.fill_px,
                committed=False,
                frozen=False,
                net_advance=self.net_advance,
                ticks_since_sync=self._ticks_since_sync,
                note="paused_hold",
            )

        # Unpaused Δ == 0: hold readout without resetting ticks_since_sync (defeats static VFX residue)
        if not is_paused and best.delta == 0:
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=best.fill_px,
                committed=False,
                frozen=False,
                net_advance=self.net_advance,
                ticks_since_sync=self._ticks_since_sync,
                note="unpaused_zero_delta_hold",
            )

        # Smooth synchronized tracking: directly commit small continuous forward steps.
        # Require 8-frame net-advance confirmation only after genuine occlusion/desync
        # (_lost_sync) or when jumping more than a single-tick physical cap.
        needs_reanchor = self._lost_sync or best.delta > cap
        if not needs_reanchor:
            self._commit(best)
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=best.fill_px,
                committed=True,
                frozen=False,
                net_advance=0,
                ticks_since_sync=self._ticks_since_sync,
                note="synced_advance",
            )

        # Desynced / post-occlusion re-anchoring: accumulate net advance until >= CONFIRM_ADVANCE
        if self._pending_rising is not None and self._pending_rising != best.rising:
            # Trajectory flipped direction -> restart tentative accumulator
            self._clear_pending()

        if self._pending_start_frame is None or self._pending_latest is None:
            self._pending_start_frame = best.total_frame
            self._pending_latest = best
            self._pending_rising = best.rising
        elif best.total_frame >= self._pending_latest.total_frame:
            self._pending_latest = best
        else:
            # Non-monotonic drop inside pending branch -> restart
            self._pending_start_frame = best.total_frame
            self._pending_latest = best
            self._pending_rising = best.rising

        if self.net_advance >= self.confirm_advance:
            self._commit(best)
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=best.fill_px,
                committed=True,
                frozen=False,
                net_advance=0,
                ticks_since_sync=self._ticks_since_sync,
                note="reanchor_confirmed",
            )

        return SolverStepResult(
            total_frame=self._anchor_frame,
            oc=self._anchor_oc,
            cycle=self.fsm.cycle,
            direction=self.fsm.direction,
            selected_px=best.fill_px,
            committed=False,
            frozen=True,
            net_advance=self.net_advance,
            ticks_since_sync=self._ticks_since_sync,
            note="reanchor_pending",
        )
