"""Stage 4: Physically constrained monotonic solver for noisy/occluded multi-candidate reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ark_costruler.core.direction import DirectionSnapshot, DirectionStateMachine
from ark_costruler.core.lut import SealBarLUT
from ark_costruler.types import Direction

CONFIRM_ADVANCE = 8

# The first paused ticks still carry the logic frames that ran between the last running capture and
# the moment the game froze (at 2X a 60 Hz capture routinely skips one logic frame, so the frozen
# frame can sit 3 frames past the last running read). Keep the running per-tick cap for this window.
PAUSE_ONSET_GRACE_S = 0.05
PAUSE_ONSET_GRACE_TICKS = 2

# While the seal bar is hidden and the white DP bar is actively bridging (``hint_tracking``), an
# unverified re-anchor far ahead of the bridged frame is more likely an orange damage number whose
# edge creeps right like a bar (+18 / +22 frames on pc_1440p device logs) than the real bar. Refuse it
# unless the same branch keeps moving consistently for REANCHOR_AHEAD_INSIST_S.
REANCHOR_AHEAD_BASE = 6
REANCHOR_AHEAD_SLOPE = 0.10
REANCHOR_AHEAD_INSIST_S = 1.5
# Synced-step wall-clock gate: game logic never exceeds ~65 fps (2x speed); one extra frame
# covers capture-timestamp jitter on top of the anchor pixel's own plateau width.
SYNC_PHYS_FPS = 65.0
SYNC_PHYS_JITTER_FRAMES = 1
# A cold initial lock reads one still bar: the same fill fits a rising and a falling frame.
# The branches are kept open until motion decides; a gap this small needs no resolving.
OPEN_DIRECTION_MIN_GAP = 2
# Rising motion that the falling branch cannot produce (it only shrinks), beyond read jitter.
OPEN_RISE_EVIDENCE_PX = 2
# Notes of commits that already prove the direction by trajectory (not a single still read).
_DIRECTION_PROVING_NOTES = frozenset({"reanchor_confirmed", "initial_confirmed", "initial_direction_falling"})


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
        self._lost_sync_elapsed_s: float = 0.0
        self._unpaused_since_sync_s: float = 0.0
        self._paused_since_sync_s: float = 0.0
        self._has_wall_clock: bool = False
        self._paused_anchor_hits: int = 0
        self._paused_run_ticks: int = 0
        self._paused_run_s: float = 0.0
        self._hint_tracking: bool = False
        self._obs_paused: bool = False
        self._paused_motion_ok: bool = False
        self._pending_age_s: float = 0.0

        # Tentative re-anchor accumulator
        self._pending_start_frame: int | None = None
        self._pending_start_fill: int | None = None
        self._pending_latest: TentativeSolution | None = None
        self._pending_rising: bool | None = None
        self._pending_distinct_px: int = 0
        self._pending_miss_ticks: int = 0
        self._pending_stall_ticks: int = 0
        self._pending_crossed_peak: bool = False
        self._rejected_recovery_branch: tuple[int, Direction] | None = None

        # Short-term fill trajectory for Gate ① (fade-in shrink detection)
        self._traj_last_fill: int | None = None

        # Open direction after a cold initial lock (see _resolve_open_direction)
        self._dir_open: bool = False
        self._open_px: int | None = None
        self._open_fall_oc: int | None = None
        self._open_unpaused_s: float = 0.0
        self._open_ticks: int = 0

    def reset(self) -> None:
        self.fsm.reset()
        self._anchor_frame = None
        self._anchor_oc = None
        self._anchor_fill_px = None
        self._ticks_since_sync = 0
        self._lost_sync = False
        self._lost_sync_elapsed_s = 0.0
        self._unpaused_since_sync_s = 0.0
        self._paused_since_sync_s = 0.0
        self._has_wall_clock = False
        self._paused_anchor_hits = 0
        self._paused_run_ticks = 0
        self._paused_run_s = 0.0
        self._clear_pending()
        self._rejected_recovery_branch = None
        self._traj_last_fill = None
        self.close_direction()

    def update_lut(self, lut: SealBarLUT) -> None:
        self.lut = lut

    @property
    def current_total_frame(self) -> int | None:
        return self._anchor_frame

    @property
    def ticks_since_sync(self) -> int:
        return self._ticks_since_sync

    @property
    def direction_open(self) -> bool:
        """True while the anchor rests on a cold lock whose rising/falling branch is unproven."""
        return self._dir_open

    def open_falling_offset(self) -> int | None:
        """Frames the falling branch of an open lock sits ahead of the committed (rising) one."""
        if not self._dir_open or self._open_px is None or self._anchor_frame is None:
            return None
        fall = self._to_total_frame(self.lut.lookup(self._open_px, Direction.FALLING), self._open_fall_cycle())
        rise = self._to_total_frame(self.lut.lookup(self._open_px, self.fsm.direction), self.fsm.cycle)
        return fall - rise

    def close_direction(self) -> None:
        """Treat the anchor's direction as proven (battle entry, or motion evidence)."""
        self._dir_open = False
        self._open_px = None
        self._open_fall_oc = None
        self._open_unpaused_s = 0.0
        self._open_ticks = 0

    def _open_direction(self, fill_px: int) -> None:
        rise_oc = self.lut.lookup(fill_px, self.fsm.direction)
        fall_oc = self.lut.lookup(fill_px, Direction.FALLING)
        self.close_direction()
        if self.fsm.direction != Direction.FALLING and fall_oc - rise_oc > OPEN_DIRECTION_MIN_GAP:
            self._dir_open = True
            self._open_px = fill_px

    def _open_fall_cycle(self) -> int:
        # The clock books a cold rising lock below entry_offset into cycle 1; the falling
        # branch of the same pixel (oc >= 1140) then belongs to the cycle before it.
        cyc = self.fsm.cycle
        if self._anchor_oc is not None and self._anchor_oc < self.lut.entry_offset and cyc > 0:
            cyc -= 1
        return cyc

    @property
    def pause_onset_grace_active(self) -> bool:
        """True on the first paused tick(s), which may still show the final running step."""
        if self._paused_run_ticks <= 0:
            return False
        return self._paused_run_ticks <= PAUSE_ONSET_GRACE_TICKS or self._paused_run_s <= PAUSE_ONSET_GRACE_S

    @property
    def net_advance(self) -> int:
        if self._pending_start_frame is None or self._pending_latest is None:
            return 0
        return max(0, self._pending_latest.total_frame - self._pending_start_frame)

    def _clear_pending(self) -> None:
        self._pending_start_frame = None
        self._pending_start_fill = None
        self._pending_latest = None
        self._pending_rising = None
        self._pending_distinct_px = 0
        self._pending_miss_ticks = 0
        self._pending_stall_ticks = 0
        self._pending_crossed_peak = False
        self._pending_age_s = 0.0

    def _to_total_frame(self, oc: int, cycle: int) -> int:
        return cycle * self.lut.period_frames + oc - self.lut.entry_offset

    def _make_solution(
        self,
        clamped: int,
        direction: Direction,
        cycle: int,
        snap: DirectionSnapshot | None = None,
    ) -> TentativeSolution:
        if snap is None:
            snap = DirectionSnapshot(direction=direction, cycle=cycle, last_fill_px=clamped)
        oc = self.lut.lookup(clamped, direction)
        if (
            self._anchor_frame is not None
            and self._anchor_fill_px is not None
            and clamped == self._anchor_fill_px
            and cycle == self.fsm.cycle
            and direction == self.fsm.direction
            and self._anchor_oc is not None
            and oc < self._anchor_oc
        ):
            # Holding the same plateau pixel after an entry-offset anchor snap (e.g. oc=539/540)
            oc = self._anchor_oc
        total = self._to_total_frame(oc, cycle)
        delta = 0 if self._anchor_frame is None else (total - self._anchor_frame)
        return TentativeSolution(
            fill_px=clamped,
            oc=oc,
            cycle=cycle,
            total_frame=total,
            delta=delta,
            direction=direction,
            fsm_snapshot=snap,
        )

    def _solve_tentative(self, fill_px: int, *, allow_cross_phase: bool = False) -> list[TentativeSolution]:
        """Generate candidate interpretations for a single right-edge pixel width."""
        clamped = max(0, min(int(fill_px), self.lut.full_px))
        snap = self.fsm.peek(clamped)
        solutions: list[TentativeSolution] = [
            self._make_solution(clamped, snap.direction, snap.cycle, snap)
        ]
        seen: set[tuple[int, Direction]] = {(snap.cycle, snap.direction)}

        def _add(direction: Direction, cycle: int) -> None:
            key = (cycle, direction)
            if key not in seen:
                seen.add(key)
                solutions.append(self._make_solution(clamped, direction, cycle))

        # Normal cycle wrap when recovering across empty while currently FALLING
        if (
            self.fsm.direction == Direction.FALLING
            and snap.direction == Direction.FALLING
            and self.fsm.last_fill_px is not None
            and self.fsm.last_fill_px <= self.fsm.near_empty_px * 3
            and clamped > 0
        ):
            _add(Direction.RISING, self.fsm.cycle + 1)

        # When desynced (_lost_sync / post-occlusion recovery), also consider cross-phase
        # hypotheses so an occlusion spanning a peak, falling ramp, or cycle wrap always
        # finds the true bar instead of deadlocking forever.
        if allow_cross_phase and clamped > 0 and self._anchor_frame is not None:
            rising_dir = Direction.ARMED if clamped >= self.fsm.armed_threshold_px else Direction.RISING
            _add(rising_dir, self.fsm.cycle)
            _add(Direction.FALLING, self.fsm.cycle)
            _add(rising_dir, self.fsm.cycle + 1)
            _add(Direction.FALLING, self.fsm.cycle + 1)
            if self._pending_latest is not None and self._pending_latest.cycle > self.fsm.cycle:
                _add(rising_dir, self._pending_latest.cycle)
                _add(Direction.FALLING, self._pending_latest.cycle)
                _add(rising_dir, self._pending_latest.cycle + 1)

        return solutions

    def _gate_trajectory_consistent(
        self,
        cand: TentativeSolution,
        *,
        cap_rise: int = 8,
        use_pending: bool = True,
        allow_cross_phase: bool = False,
    ) -> bool:
        """Gate ①: candidate direction must match observed fill trajectory."""
        if use_pending and self._pending_latest is not None:
            prev = self._pending_latest
            max_step = max(cap_rise, cap_rise * (self._pending_miss_ticks + 1))
            step_f = cand.total_frame - prev.total_frame
            if step_f < 0 or step_f > max_step:
                return False
            if cand.cycle > prev.cycle:
                # Cycle wrap from FALLING near empty into next cycle RISING
                return (
                    cand.rising
                    and prev.direction == Direction.FALLING
                    and prev.fill_px <= self.fsm.near_empty_px * 3
                )
            if cand.cycle < prev.cycle:
                return False
            if prev.rising and not cand.rising:
                # Genuine peak turn during recovery: near-peak -> upper falling ramp
                return (
                    prev.fill_px >= self.lut.full_px - 30
                    and cand.fill_px >= self.lut.full_px - 80
                    and cand.fill_px <= prev.fill_px
                )
            start_fill = self._pending_start_fill if self._pending_start_fill is not None else prev.fill_px
            if cand.rising:
                return cand.fill_px >= prev.fill_px - 2 and cand.fill_px >= start_fill - 2
            return cand.fill_px <= prev.fill_px + 2 and cand.fill_px <= start_fill + 2

        ref_fill = self._anchor_fill_px
        if ref_fill is None:
            return True

        # Cross-phase recovery hypothesis starting a fresh tentative branch after _lost_sync
        # (or prolonged static-hold background search): do not reject against the stale
        # pre-occlusion pixel from another phase/cycle; Gate ② and multi-frame confirmation validate it.
        if (self._lost_sync or allow_cross_phase) and (
            cand.cycle > self.fsm.cycle
            or (self.fsm.direction != Direction.FALLING and cand.direction == Direction.FALLING)
        ):
            return True

        if cand.rising:
            # Wrapping from FALLING -> RISING (cycle + 1) legitimately jumps from near-empty upward.
            if self.fsm.direction == Direction.FALLING and cand.cycle > self.fsm.cycle:
                return True
            # During RISING, a clear contraction (e.g. operator detail-page fade-in) fails Gate ①.
            if cand.fill_px < ref_fill - 2:
                return False
            # While synced, also reject if local short-term trajectory is strictly shrinking.
            if not self._lost_sync and self._traj_last_fill is not None and cand.fill_px < self._traj_last_fill - 3:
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

    def _is_better_recovery(
        self,
        cand: TentativeSolution,
        current_best: TentativeSolution | None,
        *,
        is_paused: bool,
        hint_frame: int | None,
        cap_rise: int,
    ) -> bool:
        if current_best is None:
            return True

        def _key(sol: TentativeSolution) -> tuple[int, int, int, int]:
            if self._pending_latest is not None:
                step = sol.total_frame - self._pending_latest.total_frame
                if 0 <= step <= max(cap_rise, 6):
                    # Strongly prefer continuing the active tentative trajectory
                    if is_paused:
                        return (0, 0 if step == 0 else 1, step, sol.delta)
                    return (0, 0 if step > 0 else 1, step, sol.delta)
            if hint_frame is not None:
                dist = abs(sol.total_frame - hint_frame)
                if is_paused:
                    pos_rank = 0 if sol.delta == 0 else 1
                    return (1, dist, pos_rank, sol.delta)
                # Unpaused recovery cannot confirm on a static Δ == 0 residue: prefer Δ > 0 first.
                pos_rank = 0 if sol.delta > 0 else 1
                return (1, pos_rank, dist, sol.delta)
            pos_rank = 0 if (is_paused and sol.delta == 0) or (not is_paused and sol.delta > 0) else 1
            return (2, pos_rank, sol.delta, 0)

        return _key(cand) < _key(current_best)

    def _commit(self, sol: TentativeSolution) -> None:
        self._anchor_frame = sol.total_frame
        self._anchor_oc = sol.oc
        self._anchor_fill_px = sol.fill_px
        self.fsm.apply(sol.fsm_snapshot)
        self._ticks_since_sync = 0
        self._lost_sync = False
        self._lost_sync_elapsed_s = 0.0
        self._unpaused_since_sync_s = 0.0
        self._paused_since_sync_s = 0.0
        self._paused_anchor_hits = 0
        self._traj_last_fill = sol.fill_px
        self._rejected_recovery_branch = None
        self._clear_pending()

    def _accumulate_pending(self, best: TentativeSolution, *, hint_frame: int | None) -> bool:
        """Advance tentative re-anchor accumulator and return True if confirmation criteria are met."""
        self._pending_miss_ticks = 0
        if self._pending_start_frame is None or self._pending_latest is None:
            self._pending_start_frame = best.total_frame
            self._pending_start_fill = best.fill_px
            self._pending_latest = best
            self._pending_rising = best.rising
            self._pending_distinct_px = 1
            self._pending_stall_ticks = 0
            self._pending_crossed_peak = False
        elif (
            best.total_frame > self._pending_latest.total_frame
            and self._obs_paused
            and not self.pause_onset_grace_active
            and not self._paused_motion_ok
        ):
            # The game is paused (past the step-onset grace) and the white DP bar stood still: the
            # seal bar cannot have advanced, so a branch that keeps moving is an effect or particle
            # drifting over it. Restart from here. (A held-pause T-step moves both bars together.)
            self._pending_age_s = 0.0
            self._pending_start_frame = best.total_frame
            self._pending_start_fill = best.fill_px
            self._pending_latest = best
            self._pending_rising = best.rising
            self._pending_distinct_px = 1
            self._pending_stall_ticks = 0
            self._pending_crossed_peak = False
        elif best.total_frame >= self._pending_latest.total_frame:
            prev_latest = self._pending_latest
            if best.total_frame == prev_latest.total_frame:
                self._pending_stall_ticks += 1
            else:
                self._pending_stall_ticks = 0
                self._rejected_recovery_branch = None
            if (
                prev_latest.rising
                and not best.rising
                and prev_latest.fill_px >= self.lut.full_px - 30
                and best.fill_px >= self.lut.full_px - 80
                and (best.total_frame - prev_latest.total_frame) <= 6
            ):
                self._pending_crossed_peak = True
                self._pending_start_fill = best.fill_px
            elif best.cycle > prev_latest.cycle or best.rising != prev_latest.rising:
                self._pending_start_fill = best.fill_px
            if best.fill_px != prev_latest.fill_px:
                self._pending_distinct_px += 1
            self._pending_latest = best
            self._pending_rising = best.rising
        else:
            # Non-monotonic drop inside pending branch -> restart
            self._pending_age_s = 0.0
            self._pending_start_frame = best.total_frame
            self._pending_start_fill = best.fill_px
            self._pending_latest = best
            self._pending_rising = best.rising
            self._pending_distinct_px = 1
            self._pending_stall_ticks = 0
            self._pending_crossed_peak = False

        # Reliable-node fast confirmation (always requires genuine non-static motion):
        # 1. Cross-peak landmark (ARMED -> FALLING) with >=2 frames of distinct motion
        # 2. Clean rapid falling ramp (~18.5px/frame) with >=3 frames of distinct motion
        # 3. White-bar cross-verified rising trajectory (within +-3f of hint_frame & >=3 distinct frames)
        # 4. General unverified re-anchor: full CONFIRM_ADVANCE (8 frames) with >=3 distinct pixels
        fast_peak_lock = self._pending_crossed_peak and self.net_advance >= 2 and self._pending_distinct_px >= 2
        fast_falling_lock = (
            best.direction == Direction.FALLING
            and self.net_advance >= 3
            and self._pending_distinct_px >= 3
        )
        fast_hint_lock = (
            hint_frame is not None
            and abs(best.total_frame - hint_frame) <= 3
            and self.net_advance >= 3
            and self._pending_distinct_px >= 3
        )
        min_distinct = min(3, max(2, self.confirm_advance))
        normal_lock = self.net_advance >= self.confirm_advance and self._pending_distinct_px >= min_distinct
        locked = normal_lock or fast_peak_lock or fast_falling_lock or fast_hint_lock
        if locked and not fast_hint_lock and self._reanchor_too_far_ahead(best, hint_frame):
            return False
        return locked

    def _reanchor_too_far_ahead(self, best: TentativeSolution, hint_frame: int | None) -> bool:
        if not self._hint_tracking or hint_frame is None or self._anchor_frame is None:
            return False
        if self._pending_age_s >= REANCHOR_AHEAD_INSIST_S:
            return False
        bridged = max(0, hint_frame - self._anchor_frame)
        tol = REANCHOR_AHEAD_BASE + REANCHOR_AHEAD_SLOPE * bridged
        return best.total_frame - hint_frame > tol

    def _tight_for(self, cand: TentativeSolution, *, is_paused: bool) -> bool:
        """Paused or falling candidates use the tight cap, except a rising read on the pause-onset tick."""
        if not cand.rising:
            return True
        return is_paused and not self.pause_onset_grace_active

    def _eff_cap_for(self, cand: TentativeSolution, *, is_paused: bool, cap_rise: int, cap_tight: int) -> int:
        cap = cap_tight if self._tight_for(cand, is_paused=is_paused) else cap_rise
        if self._anchor_fill_px == 0 and self._anchor_oc == 0 and cand.rising:
            return max(cap, 4)
        return cap

    def _physical_room(
        self,
        cand: TentativeSolution,
        *,
        is_paused: bool,
        cap_rise: int,
        cap_tight: int,
        hint_frame: int | None,
    ) -> int:
        """Gate ② physical upper bound on logical frame advance since last sync.

        When real wall-clock ``dt_s`` is available, bound advance by true game-engine physics
        (<= 65 fps unpaused to cover 2x speed, bounded paused T-step margin so long pauses
        or 30/60 Hz polling never inflate room to 300 fps and trigger spurious +1 cycle jumps).
        """
        cap = cap_tight if self._tight_for(cand, is_paused=is_paused) else cap_rise
        if self._has_wall_clock:
            unpaused_s = max(self._unpaused_since_sync_s, self._lost_sync_elapsed_s)
            paused_margin = min(self._paused_since_sync_s * 5.0, 60.0)
            phys_room = int(unpaused_s * 65.0 + paused_margin) + cap
            if (
                hint_frame is not None
                and self._anchor_frame is not None
                and hint_frame > self._anchor_frame
            ):
                hint_room = (hint_frame - self._anchor_frame) + 30
                phys_room = max(phys_room, hint_room)
            return phys_room
        return cap * max(1, self._ticks_since_sync)

    def _select_recovery_candidate(
        self,
        candidates: Sequence[int],
        *,
        is_paused: bool,
        hint_frame: int | None,
        cap_rise: int,
        cap_tight: int,
        allow_cross_phase: bool,
        only_jumps: bool = False,
        skip_branch: tuple[int, Direction] | None = None,
        use_pending: bool = True,
    ) -> TentativeSolution | None:
        best: TentativeSolution | None = None
        for raw_fill in candidates:
            for cand in self._solve_tentative(raw_fill, allow_cross_phase=allow_cross_phase):
                if skip_branch is not None and (cand.cycle, cand.direction) == skip_branch:
                    continue
                if only_jumps:
                    eff_cap = self._eff_cap_for(
                        cand, is_paused=is_paused, cap_rise=cap_rise, cap_tight=cap_tight
                    )
                    if cand.delta <= eff_cap:
                        continue
                if not self._gate_trajectory_consistent(
                    cand,
                    cap_rise=cap_rise,
                    use_pending=use_pending,
                    allow_cross_phase=allow_cross_phase,
                ):
                    continue
                room = self._physical_room(
                    cand,
                    is_paused=is_paused,
                    cap_rise=cap_rise,
                    cap_tight=cap_tight,
                    hint_frame=hint_frame,
                )
                if cand.delta < 0 or cand.delta > room:
                    continue
                if self._is_better_recovery(
                    cand,
                    best,
                    is_paused=is_paused,
                    hint_frame=hint_frame,
                    cap_rise=cap_rise,
                ):
                    best = cand
        return best

    def _resolve_open_direction(
        self,
        candidates: Sequence[int],
        *,
        is_paused: bool,
        dt_s: float,
        cap_rise: int,
        direction_hint: Direction | None = None,
    ) -> SolverStepResult | None:
        """Decide the branch of an open cold lock: by the bar's look, else by running-bar motion.

        A decided ``direction_hint`` (the look was hidden at the lock, e.g. by an effect) settles it
        at once, paused or not: RISING keeps the anchor, FALLING moves it to the falling frame of
        the locked width.

        Rising moves the bar ~0.66 px/frame up; falling moves it ~12.5 px/frame down and never up.
        So a fill >= ``OPEN_RISE_EVIDENCE_PX`` above the lock proves rising, and a drop of at least
        ``fall_drop_px`` whose falling-branch advance fits the elapsed time is falling evidence.
        Two such readings with a growing falling advance commit the falling branch; the first one
        only holds, so a single occluded read cannot move the clock. Returns None to let normal
        tracking run.
        """
        if self._open_px is None:
            return None
        if direction_hint == Direction.RISING:
            self.close_direction()
            return None
        if direction_hint == Direction.FALLING:
            sol = self._make_solution(self._open_px, Direction.FALLING, self._open_fall_cycle())
            self._commit(sol)
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=sol.fill_px,
                committed=True,
                frozen=False,
                net_advance=0,
                ticks_since_sync=self._ticks_since_sync,
                note="initial_direction_falling",
            )
        if is_paused:
            return None
        self._open_ticks += 1
        self._open_unpaused_s += max(0.0, min(dt_s, 1.0))
        lock_px = self._open_px
        if any(c >= lock_px + OPEN_RISE_EVIDENCE_PX for c in candidates):
            self.close_direction()
            return None
        if self._has_wall_clock:
            room = int(self._open_unpaused_s * SYNC_PHYS_FPS) + 1 + SYNC_PHYS_JITTER_FRAMES
        else:
            room = cap_rise * self._open_ticks
        lock_fall_oc = self.lut.lookup(lock_px, Direction.FALLING)
        best: tuple[int, int] | None = None
        for c in candidates:
            if lock_px - c < self.fsm.fall_drop_px:
                continue
            fall_oc = self.lut.lookup(c, Direction.FALLING)
            d = fall_oc - lock_fall_oc
            if 1 <= d <= room and (best is None or fall_oc < best[1]):
                best = (c, fall_oc)
        if best is None:
            return None
        px, fall_oc = best
        if self._open_fall_oc is None or fall_oc <= self._open_fall_oc:
            self._open_fall_oc = fall_oc if self._open_fall_oc is None else self._open_fall_oc
            return SolverStepResult(
                total_frame=self._anchor_frame,
                oc=self._anchor_oc,
                cycle=self.fsm.cycle,
                direction=self.fsm.direction,
                selected_px=self._anchor_fill_px,
                committed=False,
                frozen=False,
                net_advance=self.net_advance,
                ticks_since_sync=self._ticks_since_sync,
                note="initial_direction_pending",
            )
        sol = self._make_solution(px, Direction.FALLING, self._open_fall_cycle())
        self._commit(sol)
        return SolverStepResult(
            total_frame=self._anchor_frame,
            oc=self._anchor_oc,
            cycle=self.fsm.cycle,
            direction=self.fsm.direction,
            selected_px=px,
            committed=True,
            frozen=False,
            net_advance=0,
            ticks_since_sync=self._ticks_since_sync,
            note="initial_direction_falling",
        )

    def _synced_step_too_fast(self, cand: TentativeSolution, *, is_paused: bool) -> bool:
        """True when an unpaused synced advance exceeds wall-clock physics since the anchor.

        Bound = frames the anchor pixel itself spans beyond its first frame (truth may already
        sit at the plateau's end) + ``SYNC_PHYS_FPS`` x unpaused time since sync + jitter.
        Only applies with real timestamps and outside pauses (paused T-steps keep their own gates).
        """
        if is_paused or not self._has_wall_clock or self._anchor_fill_px is None:
            return False
        if self._paused_since_sync_s > 0.0:
            return False
        if self.fsm.direction == Direction.FALLING or not cand.rising:
            slack = 1
        else:
            slack = self.lut.rise_pixel_span(self._anchor_fill_px) - 1
        room = slack + int(self._unpaused_since_sync_s * SYNC_PHYS_FPS) + SYNC_PHYS_JITTER_FRAMES
        return cand.delta > room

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

    def _try_natural_trough(
        self,
        *,
        is_paused: bool,
        hz: float,
        allow_paused_trough_step: bool,
    ) -> SolverStepResult | None:
        """Advance or hold across the natural 1-3 frame empty trough at the bottom of FALLING."""
        trough_tick_limit = max(15, int(hz * 1.5))
        if (
            (not is_paused or allow_paused_trough_step)
            and self._anchor_frame is not None
            and self.fsm.direction == Direction.FALLING
            and self.fsm.last_fill_px is not None
            and 0 < self.fsm.last_fill_px <= self.fsm.near_empty_px
            and (is_paused or self._ticks_since_sync <= trough_tick_limit)
        ):
            if self._anchor_oc is not None and self._anchor_oc >= self.lut.period_frames - 1:
                # Exact cycle wrap: oc=1199 -> (cycle+1, oc=0) in RISING (+1 logical frame)
                trough_cycle = self.fsm.cycle + 1
                trough_oc = 0
                trough_dir = Direction.RISING
            else:
                trough_cycle = self.fsm.cycle
                trough_oc = self.lut.lookup(0, Direction.FALLING)
                trough_dir = Direction.FALLING
            trough_total = self._to_total_frame(trough_oc, trough_cycle)
            if trough_total >= self._anchor_frame:
                trough_snap = DirectionSnapshot(
                    direction=trough_dir,
                    cycle=trough_cycle,
                    last_fill_px=0,
                )
                trough_sol = TentativeSolution(
                    fill_px=0,
                    oc=trough_oc,
                    cycle=trough_cycle,
                    total_frame=trough_total,
                    delta=trough_total - self._anchor_frame,
                    direction=trough_dir,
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
        in_natural_trough = (
            self._anchor_frame is not None
            and self.fsm.last_fill_px == 0
            and (
                self.fsm.direction == Direction.FALLING
                or (self.fsm.direction == Direction.RISING and self._anchor_oc == 0)
            )
        )
        if in_natural_trough and (is_paused or self._ticks_since_sync <= trough_tick_limit):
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
        return None

    def observe(
        self,
        candidates: Sequence[int],
        **kwargs,
    ) -> SolverStepResult:
        """Process one tick's multi-candidate right edges and return the monotonic frame reading.

        See ``_observe`` for the keyword arguments.
        """
        res = self._observe(candidates, **kwargs)
        if self._dir_open and res.committed and res.note in _DIRECTION_PROVING_NOTES:
            self.close_direction()
        return res

    def _observe(
        self,
        candidates: Sequence[int],
        *,
        is_paused: bool,
        hz: float = 60.0,
        allow_paused_trough_step: bool = False,
        hint_frame: int | None = None,
        dt_s: float = 0.0,
        hint_tracking: bool = False,
        paused_motion_ok: bool = False,
        direction_hint: Direction | None = None,
    ) -> SolverStepResult:
        """Process one tick's multi-candidate right edges and return the monotonic frame reading.

        ``direction_hint``: RISING / FALLING read from the bar's look (``direction_cue``), or None
        when it does not decide. It picks the branch of a cold lock, which a still width cannot.

        ``hint_tracking``: ``hint_frame`` is being actively bridged by a live secondary source
        (white DP bar stepping at a learned rate), so it can veto far-ahead unverified re-anchors.
        """
        self._ticks_since_sync += 1
        self._hint_tracking = hint_tracking
        self._obs_paused = is_paused
        self._paused_motion_ok = paused_motion_ok
        if self._pending_latest is not None:
            self._pending_age_s += max(0.0, min(dt_s, 1.0))
        if is_paused:
            self._paused_run_ticks += 1
            self._paused_run_s += max(0.0, dt_s)
        else:
            self._paused_run_ticks = 0
            self._paused_run_s = 0.0
        if dt_s > 0.0:
            self._has_wall_clock = True
            step_dt = min(dt_s, 1.0)
            if is_paused:
                self._paused_since_sync_s += step_dt
            else:
                self._unpaused_since_sync_s += step_dt
                if self._lost_sync:
                    self._lost_sync_elapsed_s += step_dt

        if not candidates:
            # Natural empty trough at the bottom of FALLING (oc=1199 -> cycle+1 oc=0..2):
            # advance smoothly to fill=0 without triggering _lost_sync / 8-frame reanchor lag,
            # while still freezing immediately if paused with no white-bar advance (guards §3.1c
            # portrait full-cover) or if emptiness persists beyond the 0.2x trough window.
            trough_res = self._try_natural_trough(
                is_paused=is_paused,
                hz=hz,
                allow_paused_trough_step=allow_paused_trough_step,
            )
            if trough_res is not None:
                return trough_res
            self._lost_sync = True
            if self._pending_latest is not None:
                self._pending_miss_ticks += 1
                if self._pending_miss_ticks > 3:
                    self._clear_pending()
            return self._keep_last("empty_candidates")

        cap_rise = max_forward_for(hz)
        cap_tight = tight_forward_for(hz)

        # Initial lock before any anchor exists
        if self._anchor_frame is None:
            first_sol = self._solve_tentative(candidates[0])[0]
            if direction_hint == Direction.FALLING and first_sol.rising:
                first_sol = self._make_solution(first_sol.fill_px, Direction.FALLING, self.fsm.cycle)
            if not self.require_initial_confirm:
                self._commit(first_sol)
                if direction_hint is None:
                    self._open_direction(first_sol.fill_px)
                else:
                    self.close_direction()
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
                self.close_direction()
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

        if self._dir_open:
            resolved = self._resolve_open_direction(
                candidates, is_paused=is_paused, dt_s=dt_s, cap_rise=cap_rise, direction_hint=direction_hint
            )
            if resolved is not None:
                return resolved

        # Tier 1: Synchronized continuous tracking (not _lost_sync).
        # Evaluate candidates strictly against the committed anchor so an unconfirmed
        # static/jump candidate in _pending_latest can never block a genuine 1-frame step.
        if not self._lost_sync:
            best_synced: TentativeSolution | None = None
            overshoot = False
            for raw_fill in candidates:
                for cand in self._solve_tentative(raw_fill, allow_cross_phase=False):
                    if not self._gate_trajectory_consistent(
                        cand, cap_rise=cap_rise, use_pending=False, allow_cross_phase=False
                    ):
                        continue
                    eff_cap = self._eff_cap_for(
                        cand, is_paused=is_paused, cap_rise=cap_rise, cap_tight=cap_tight
                    )
                    if cand.delta < 0 or cand.delta > eff_cap:
                        continue
                    if cand.delta > 0 and self._synced_step_too_fast(cand, is_paused=is_paused):
                        overshoot = True
                        continue
                    if self._is_better(cand, best_synced, is_paused=is_paused):
                        best_synced = cand

            if best_synced is None and overshoot:
                # The only readings that fit synced tracking claim more frames than could have
                # elapsed since the anchor (a 1-2 px over-read at a VFX/occlusion edge). Hold the
                # anchor without dropping sync; the reading is accepted once time catches up.
                return SolverStepResult(
                    total_frame=self._anchor_frame,
                    oc=self._anchor_oc,
                    cycle=self.fsm.cycle,
                    direction=self.fsm.direction,
                    selected_px=self._anchor_fill_px,
                    committed=False,
                    frozen=False,
                    net_advance=self.net_advance,
                    ticks_since_sync=self._ticks_since_sync,
                    note="synced_overshoot_hold",
                )

            if best_synced is not None:
                self._traj_last_fill = best_synced.fill_px
                self._paused_anchor_hits = 0
                if best_synced.delta > 0:
                    self._commit(best_synced)
                    return SolverStepResult(
                        total_frame=self._anchor_frame,
                        oc=self._anchor_oc,
                        cycle=self.fsm.cycle,
                        direction=self.fsm.direction,
                        selected_px=best_synced.fill_px,
                        committed=True,
                        frozen=False,
                        net_advance=0,
                        ticks_since_sync=self._ticks_since_sync,
                        note="synced_advance",
                    )

                if is_paused:
                    self._ticks_since_sync = 0
                    self._unpaused_since_sync_s = 0.0
                    self._paused_since_sync_s = 0.0
                    self._clear_pending()
                    return SolverStepResult(
                        total_frame=self._anchor_frame,
                        oc=self._anchor_oc,
                        cycle=self.fsm.cycle,
                        direction=self.fsm.direction,
                        selected_px=best_synced.fill_px,
                        committed=False,
                        frozen=False,
                        net_advance=0,
                        ticks_since_sync=self._ticks_since_sync,
                        note="paused_hold",
                    )

                # Unpaused Δ == 0: hold without resetting ticks_since_sync (defeats static VFX residue)
                # and silently monitor any jump candidates in the background without triggering Flaky.
                bg_cross_phase = self._ticks_since_sync >= max(6, int(hz * 0.25))
                best_bg = self._select_recovery_candidate(
                    candidates,
                    is_paused=False,
                    hint_frame=hint_frame,
                    cap_rise=cap_rise,
                    cap_tight=cap_tight,
                    allow_cross_phase=bg_cross_phase,
                    only_jumps=True,
                    skip_branch=self._rejected_recovery_branch,
                )
                if best_bg is None and self._pending_latest is not None and self.net_advance == 0:
                    prev = self._pending_latest
                    start_fill = self._pending_start_fill if self._pending_start_fill is not None else prev.fill_px
                    if (not prev.rising and any(c > start_fill + 2 for c in candidates)) or (
                        prev.rising and any(c < start_fill - 2 for c in candidates)
                    ):
                        self._rejected_recovery_branch = (prev.cycle, prev.direction)
                    self._clear_pending()
                    best_bg = self._select_recovery_candidate(
                        candidates,
                        is_paused=False,
                        hint_frame=hint_frame,
                        cap_rise=cap_rise,
                        cap_tight=cap_tight,
                        allow_cross_phase=bg_cross_phase,
                        only_jumps=True,
                        skip_branch=self._rejected_recovery_branch,
                    )
                if best_bg is not None:
                    if self._accumulate_pending(best_bg, hint_frame=hint_frame):
                        self._commit(best_bg)
                        return SolverStepResult(
                            total_frame=self._anchor_frame,
                            oc=self._anchor_oc,
                            cycle=self.fsm.cycle,
                            direction=self.fsm.direction,
                            selected_px=best_bg.fill_px,
                            committed=True,
                            frozen=False,
                            net_advance=0,
                            ticks_since_sync=self._ticks_since_sync,
                            note="reanchor_confirmed",
                        )
                elif self._pending_latest is not None:
                    self._pending_miss_ticks += 1
                    if self._pending_miss_ticks > 3:
                        self._clear_pending()

                return SolverStepResult(
                    total_frame=self._anchor_frame,
                    oc=self._anchor_oc,
                    cycle=self.fsm.cycle,
                    direction=self.fsm.direction,
                    selected_px=best_synced.fill_px,
                    committed=False,
                    frozen=False,
                    net_advance=self.net_advance,
                    ticks_since_sync=self._ticks_since_sync,
                    note="unpaused_zero_delta_hold",
                )

        # Tier 2: Desynced recovery or unanchored jump (no synced candidate matched).
        best = self._select_recovery_candidate(
            candidates,
            is_paused=is_paused,
            hint_frame=hint_frame,
            cap_rise=cap_rise,
            cap_tight=cap_tight,
            allow_cross_phase=self._lost_sync,
            skip_branch=self._rejected_recovery_branch,
        )

        # If a non-advancing tentative branch stalls or hits opposite-direction drift,
        # drop it immediately and re-evaluate cross-phase hypotheses on the same tick.
        if best is None and self._pending_latest is not None and (
            self.net_advance == 0 or self._pending_distinct_px <= 1
        ):
            prev = self._pending_latest
            start_fill = self._pending_start_fill if self._pending_start_fill is not None else prev.fill_px
            if (not prev.rising and any(c > start_fill + 2 for c in candidates)) or (
                prev.rising and any(c < start_fill - 2 for c in candidates)
            ):
                self._rejected_recovery_branch = (prev.cycle, prev.direction)
            self._clear_pending()
            best = self._select_recovery_candidate(
                candidates,
                is_paused=is_paused,
                hint_frame=hint_frame,
                cap_rise=cap_rise,
                cap_tight=cap_tight,
                allow_cross_phase=True,
                skip_branch=self._rejected_recovery_branch,
            )
            if best is None and self._rejected_recovery_branch is not None:
                self._rejected_recovery_branch = None
                best = self._select_recovery_candidate(
                    candidates,
                    is_paused=is_paused,
                    hint_frame=hint_frame,
                    cap_rise=cap_rise,
                    cap_tight=cap_tight,
                    allow_cross_phase=True,
                )

        # If a static single-pixel artifact keeps stalling recovery (net_advance == 0) while
        # another candidate is present, allow switching to the competing candidate.
        if (
            best is not None
            and self._lost_sync
            and not is_paused
            and self._pending_latest is not None
            and self.net_advance == 0
            and best.total_frame == self._pending_latest.total_frame
            and self._pending_stall_ticks >= 4
        ):
            alt_cands = [c for c in candidates if abs(c - best.fill_px) > 2]
            if alt_cands:
                alt_best = self._select_recovery_candidate(
                    alt_cands,
                    is_paused=is_paused,
                    hint_frame=hint_frame,
                    cap_rise=cap_rise,
                    cap_tight=cap_tight,
                    allow_cross_phase=True,
                    skip_branch=self._rejected_recovery_branch,
                    use_pending=False,
                )
                if alt_best is not None:
                    self._clear_pending()
                    best = alt_best

        if best is None:
            # If the bar just entered the natural 1-3 frame empty trough at the bottom of FALLING
            # while unrelated far-right static orange UI/VFX artifacts (e.g. [431, 449]) remained
            # in candidates and failed Gate ①, advance smoothly through the trough without Flaky.
            if not self._lost_sync:
                trough_res = self._try_natural_trough(
                    is_paused=is_paused,
                    hz=hz,
                    allow_paused_trough_step=allow_paused_trough_step,
                )
                if trough_res is not None:
                    return trough_res

            # All candidates rejected: mark lost_sync; tolerate brief 1-3 tick blinks
            # during an active recovery before wiping tentative progress.
            self._lost_sync = True
            self._paused_anchor_hits = 0
            if self._pending_latest is not None:
                self._pending_miss_ticks += 1
                if self._pending_miss_ticks > 3:
                    self._clear_pending()
            # Track raw leading candidate for shrink detection only while synced
            self._traj_last_fill = max(0, min(int(candidates[0]), self.lut.full_px))
            return self._keep_last("all_candidates_rejected")

        # Entering recovery / jump-reanchor freezes synced tracking until confirmed so a single
        # slow capture tick (larger cap) can never bypass confirmation and commit a static source.
        self._lost_sync = True
        self._traj_last_fill = best.fill_px
        self._pending_miss_ticks = 0

        # Paused Δ == 0 during recovery: if recovering from a momentary occlusion blink
        # while paused at the exact same anchor frame, recover cleanly after 4 consistent hits.
        if is_paused and best.delta == 0:
            if hint_frame is None or abs(best.total_frame - hint_frame) <= 1:
                self._paused_anchor_hits += 1
                if self._paused_anchor_hits >= 4:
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

        self._paused_anchor_hits = 0

        if not is_paused and best.delta == 0:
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

        if self._accumulate_pending(best, hint_frame=hint_frame):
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
