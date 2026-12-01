"""Stage 5: Top-level OrangeClock single-source-of-truth decision layer."""

from __future__ import annotations

from ark_costruler.config import ProfileConfig
from ark_costruler.core.battle_state import BattleStateDetector
from ark_costruler.core.color import extract_row_rgb
from ark_costruler.core.costbar import CostBarFallback
from ark_costruler.core.direction import DirectionStateMachine
from ark_costruler.core.frontend import extract_candidates
from ark_costruler.core.fusion import DualSourceFuser
from ark_costruler.core.lut import SealBarLUT, build_nominal_lut, is_native_resolution
from ark_costruler.core.solver import MonotonicSolver
from ark_costruler.types import ClockReading, ClockSource, Direction, Frame


class OrangeClock:
    """Single-chokepoint master clock orchestrating Stages 1 through 5 (Technical Report §2.5).

    Rules:
    - ``master = resolution_is_native() and in_battle() and seen_valid_fill_this_battle()``
    - If not ``master``: fall back to DP cost bar (never upscale non-native resolutions).
    - If ``master`` and current frame is completely occluded (empty candidates): freeze
      (``ORANGE_FROZEN``) and keep ``latest_frame`` rather than flickering to DP cost bar.
    """

    def __init__(
        self,
        profile: ProfileConfig,
        *,
        lut: SealBarLUT | None = None,
        costbar: CostBarFallback | None = None,
        battle_detector: BattleStateDetector | None = None,
        sampling_hz: float | None = None,
    ) -> None:
        self.profile = profile
        self.lut = lut or build_nominal_lut(
            full_px=profile.lut.native_full_px,
            period_frames=profile.lut.period_frames,
            entry_offset=profile.lut.entry_offset,
            native_width=profile.native_resolution.width,
            native_height=profile.native_resolution.height,
            profile=profile.name,
        )
        self.fsm = DirectionStateMachine(
            armed_threshold_px=profile.solver.armed_threshold_px,
            fall_drop_px=profile.solver.fall_drop_px,
            near_empty_px=profile.solver.near_empty_px,
        )
        self.solver = MonotonicSolver(
            self.lut,
            self.fsm,
            confirm_advance=profile.solver.confirm_advance,
        )
        self.costbar = costbar or CostBarFallback(profile.cost_bar_roi)
        self.fuser = DualSourceFuser()
        self.battle_detector = battle_detector or BattleStateDetector(
            battle_indicator_roi=profile.battle_indicator_roi,
            pause_indicator_roi=profile.pause_indicator_roi,
        )
        self._configured_hz = sampling_hz or profile.capture.target_hz

        self.latest_frame: int | None = None
        self._seen_valid_fill_this_battle: bool = False
        self._was_in_battle: bool = False
        self._last_timestamp_s: float | None = None

    def reset_battle(self) -> None:
        """Reset per-battle timing state while keeping the active LUT."""
        self.solver.reset()
        self.costbar.reset()
        self.fuser.reset()
        self.latest_frame = None
        self._seen_valid_fill_this_battle = False
        self._was_in_battle = False
        self._last_timestamp_s = None

    def install_lut(self, lut: SealBarLUT) -> None:
        """Hot-swap LUT (e.g. immediately after on-device self-calibration)."""
        self.lut = lut
        self.solver.update_lut(lut)

    def _estimate_hz(self, timestamp_s: float) -> float:
        if self._last_timestamp_s is None:
            self._last_timestamp_s = timestamp_s
            return self._configured_hz
        dt = timestamp_s - self._last_timestamp_s
        self._last_timestamp_s = timestamp_s
        if dt <= 1e-4 or dt > 1.0:
            return self._configured_hz
        return 1.0 / dt

    def tick(self, frame: Frame) -> ClockReading:
        """Advance the clock by one captured frame and return the authoritative reading."""
        hz = self._estimate_hz(frame.timestamp_s)
        native_ok = (
            is_native_resolution(frame.resolution)
            and frame.resolution == self.profile.native_resolution
        )

        candidates: list[int] = []
        seal_row = []
        if native_ok:
            seal_row = extract_row_rgb(frame, self.profile.seal_bar_roi)
            candidates = extract_candidates(
                seal_row,
                fill_gap_tol=self.profile.solver.fill_gap_tol,
                scan_pad=self.profile.solver.scan_pad,
                max_candidates=self.profile.solver.max_candidates,
            )

        state = self.battle_detector.detect(
            frame,
            has_seal_candidates=bool(candidates),
            seal_row=seal_row,
        )

        # Automatically reset state when leaving battle
        if not state.in_battle:
            if self._was_in_battle:
                self.reset_battle()
            return ClockReading(
                total_frame=None,
                source=ClockSource.IDLE,
                in_battle=False,
                is_paused=state.is_paused,
                note="out_of_battle",
            )

        self._was_in_battle = True

        if native_ok and candidates:
            self._seen_valid_fill_this_battle = True

        master = native_ok and state.in_battle and self._seen_valid_fill_this_battle
        if not master:
            cb = self.costbar.read(frame)
            self.latest_frame = cb.estimated_subframe
            reason = "non_native_resolution" if not native_ok else "seal_not_seen_yet"
            return ClockReading(
                total_frame=self.latest_frame,
                source=ClockSource.COSTBAR_FALLBACK,
                in_battle=True,
                is_paused=state.is_paused,
                note=reason,
            )

        if not candidates:
            # Transient full occlusion: hold latest_frame, never flicker back to costbar.
            step = self.solver.observe((), is_paused=state.is_paused, hz=hz)
            return ClockReading(
                total_frame=self.latest_frame,
                source=ClockSource.ORANGE_FROZEN,
                oc=step.oc,
                cycle=step.cycle,
                direction=step.direction,
                is_paused=state.is_paused,
                in_battle=True,
                candidates_px=(),
                selected_px=None,
                net_advance=step.net_advance,
                ticks_since_sync=step.ticks_since_sync,
                note="transient_full_occlusion",
            )

        step = self.solver.observe(candidates, is_paused=state.is_paused, hz=hz)
        cb = self.costbar.read(frame)
        costbar_px = cb.white_px if cb.total_px > 0 else None

        fusion = self.fuser.update(
            lut=self.lut,
            seal_px=step.selected_px,
            cycle=step.cycle,
            direction=step.direction,
            is_paused=state.is_paused,
            frozen=step.frozen,
            costbar_px=costbar_px,
            costbar_total_px=cb.total_px,
        )

        fused_total = (
            step.total_frame + fusion.subframe_offset
            if step.total_frame is not None
            else None
        )
        fused_oc = (
            (step.oc + fusion.subframe_offset) % self.lut.period_frames
            if step.oc is not None
            else None
        )
        if fused_total is not None:
            # Preserve strict monotonicity even across edge transitions
            if self.latest_frame is None or fused_total >= self.latest_frame:
                self.latest_frame = fused_total

        source = ClockSource.ORANGE_FROZEN if step.frozen else ClockSource.ORANGE_SEAL
        note = "dual_source_subframe" if fusion.fusion_used and step.note == "unpaused_zero_delta_hold" else step.note
        return ClockReading(
            total_frame=self.latest_frame,
            source=source,
            oc=fused_oc,
            cycle=step.cycle,
            direction=step.direction,
            is_paused=state.is_paused,
            in_battle=True,
            candidates_px=tuple(candidates),
            selected_px=step.selected_px,
            net_advance=step.net_advance,
            ticks_since_sync=step.ticks_since_sync,
            subframe_offset=fusion.subframe_offset,
            costbar_px=costbar_px,
            fusion_used=fusion.fusion_used,
            note=note,
        )
