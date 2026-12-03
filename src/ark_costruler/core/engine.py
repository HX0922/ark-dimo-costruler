"""High-level runtime engine connecting CaptureBackend -> OrangeClock -> UI/API/CLI."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ark_costruler.capture.base import CaptureBackend
from ark_costruler.config import ProfileConfig
from ark_costruler.core.calibration import CalibrationResult, SelfCalibrator
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.color import extract_row_rgb
from ark_costruler.core.frontend import extract_candidates
from ark_costruler.core.lut import SealBarLUT
from ark_costruler.types import ClockReading, Frame


@dataclass(frozen=True, slots=True)
class RulerSnapshot:
    """Snapshot emitted to UI / API / CLI subscribers on each processed tick."""

    reading: ClockReading
    adjusted_total_frame: int | None
    relative_frame: int | None
    relative_origin: int | None
    backend_name: str
    profile_name: str
    frame_resolution: tuple[int, int]
    calibrated_lut: bool
    sample_index: int = 0
    timestamp_s: float = 0.0


class RulerEngine:
    """Coordinates capture backend, OrangeClock, timer offsets/lap, and self-calibration."""

    @staticmethod
    def _load_profile_luts(profile: ProfileConfig) -> tuple[SealBarLUT | None, SealBarLUT | None]:
        import sys

        search_roots: list[Path] = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_roots.append(Path(meipass))
        if getattr(sys, "frozen", False):
            search_roots.append(Path(sys.executable).resolve().parent)
        search_roots.append(Path(__file__).resolve().parents[3])

        def _load_first_lut(paths: tuple[str | None, ...]) -> SealBarLUT | None:
            for raw_path in paths:
                if not raw_path:
                    continue
                candidate = Path(raw_path)
                if candidate.is_file():
                    return SealBarLUT.load(candidate)
                for root in search_roots:
                    alt = root / raw_path
                    if alt.is_file():
                        return SealBarLUT.load(alt)
            return None

        loaded_lut = _load_first_lut((profile.lut.local_lut_path, profile.lut.builtin_lut_path))
        loaded_alt_lut: SealBarLUT | None = None
        if profile.alt_ui_scale is not None:
            loaded_alt_lut = _load_first_lut(
                (profile.alt_ui_scale.local_lut_path, profile.alt_ui_scale.builtin_lut_path)
            )
        return loaded_lut, loaded_alt_lut

    def __init__(
        self,
        profile: ProfileConfig,
        backend: CaptureBackend,
        *,
        clock: OrangeClock | None = None,
        auto_load_local_lut: bool = True,
        display_mode: str = "0_to_n-1",
    ) -> None:
        self.profile = profile
        self.backend = backend
        self._auto_load_local_lut = bool(auto_load_local_lut)

        loaded_lut: SealBarLUT | None = None
        loaded_alt_lut: SealBarLUT | None = None
        if self._auto_load_local_lut:
            loaded_lut, loaded_alt_lut = self._load_profile_luts(profile)

        self.clock = clock or OrangeClock(profile, lut=loaded_lut, alt_lut=loaded_alt_lut)
        self._display_mode: str = display_mode
        self._timer_offset: int = 0
        self._undo_timer_offset: int | None = None
        self._relative_origin: int | None = None
        self._sample_index: int = 0

        self._listeners: list[Callable[[RulerSnapshot], None]] = []
        self._calibrator: SelfCalibrator | None = None
        self._last_snapshot: RulerSnapshot | None = None
        self._recent_trace: deque[dict[str, Any]] = deque(maxlen=4000)

    def switch_profile(
        self,
        new_profile: ProfileConfig,
        new_backend: CaptureBackend,
    ) -> None:
        """Hot-switch active profile, backend, and OrangeClock in place (preserving listeners/API)."""
        loaded_lut: SealBarLUT | None = None
        loaded_alt_lut: SealBarLUT | None = None
        if self._auto_load_local_lut:
            loaded_lut, loaded_alt_lut = self._load_profile_luts(new_profile)
        self.profile = new_profile
        self.backend = new_backend
        self.clock = OrangeClock(new_profile, lut=loaded_lut, alt_lut=loaded_alt_lut)
        self._timer_offset = 0
        self._undo_timer_offset = None
        self._relative_origin = None
        self._calibrator = None
        self._last_snapshot = None
        self._recent_trace.clear()

    def get_trace(self, *, changes_only: bool = False, limit: int = 2000) -> list[dict[str, Any]]:
        """Return recent tick telemetry records for offline/live calibration diagnostics."""
        items = list(self._recent_trace)
        if changes_only:
            filtered: list[dict[str, Any]] = []
            prev_sig: tuple[Any, ...] | None = None
            for rec in items:
                sig = (
                    rec["raw"],
                    tuple(rec["cands"]),
                    rec["cb"],
                    rec["oc"],
                    rec["cyc"],
                    rec["F"],
                    rec["dir"],
                    rec["paused"],
                    rec["flaky"],
                    rec["note"],
                )
                if sig != prev_sig:
                    filtered.append(rec)
                    prev_sig = sig
            items = filtered
        if limit > 0 and len(items) > limit:
            items = items[-limit:]
        return items

    def clear_trace(self) -> None:
        self._recent_trace.clear()

    @property
    def last_snapshot(self) -> RulerSnapshot | None:
        return self._last_snapshot

    @property
    def sample_index(self) -> int:
        return self._sample_index

    @property
    def display_mode(self) -> str:
        return self._display_mode

    @property
    def timer_offset(self) -> int:
        return self._timer_offset

    @property
    def can_undo_reset(self) -> bool:
        return self._undo_timer_offset is not None

    @property
    def lap_active(self) -> bool:
        return self._relative_origin is not None

    def set_display_mode(self, mode: str) -> None:
        self._display_mode = mode

    def subscribe(self, callback: Callable[[RulerSnapshot], None]) -> None:
        self._listeners.append(callback)

    def _current_adjusted_frame(self) -> int | None:
        if self.clock.latest_frame is None:
            return None
        return self.clock.latest_frame + self._timer_offset

    def adjust_timer(self, delta_frames: int) -> int:
        """Shift displayed global timer by ``delta_frames`` (compatible with ArknightsCostBarRuler)."""
        self._timer_offset += int(delta_frames)
        return self._timer_offset

    def set_timer(self, target_frames: int) -> int:
        """Set displayed global timer to ``target_frames`` relative to current raw clock."""
        raw = self.clock.latest_frame or 0
        self._timer_offset = int(target_frames) - raw
        return self._timer_offset

    def reset_timer(self) -> None:
        """Zero the displayed global timer while saving previous offset for undo."""
        self._undo_timer_offset = self._timer_offset
        raw = self.clock.latest_frame or 0
        self._timer_offset = -raw
        self._relative_origin = None

    def undo_reset_timer(self) -> bool:
        """Restore the pre-reset timer offset if available."""
        if self._undo_timer_offset is None:
            return False
        self._timer_offset = self._undo_timer_offset
        self._undo_timer_offset = None
        return True

    def mark_relative_zero(self) -> int | None:
        """Anchor the lap / relative frame counter to the current adjusted frame."""
        self._relative_origin = self._current_adjusted_frame()
        return self._relative_origin

    def clear_relative_zero(self) -> None:
        self._relative_origin = None

    def toggle_lap_timer(self) -> bool:
        """Toggle ArknightsCostBarRuler-style lap stopwatch (returns True if now active)."""
        if self._relative_origin is None:
            self._relative_origin = self._current_adjusted_frame() or 0
            return True
        self._relative_origin = None
        return False

    def reset_battle(self) -> None:
        self.clock.reset_battle()
        self._timer_offset = 0
        self._undo_timer_offset = None
        self._relative_origin = None

    def start_calibration(self) -> None:
        self._calibrator = SelfCalibrator(
            period_frames=self.profile.lut.period_frames,
            entry_offset=self.profile.lut.entry_offset,
        )

    def cancel_calibration(self) -> None:
        self._calibrator = None

    def step_frame(self, frame: Frame) -> RulerSnapshot:
        """Process a single captured frame through OrangeClock (and active calibrator if any)."""
        self._sample_index += 1
        reading = self.clock.tick(frame)

        if self._calibrator is not None:
            row = extract_row_rgb(frame, self.clock.active_seal_roi)
            cands = extract_candidates(
                row,
                fill_gap_tol=self.profile.solver.fill_gap_tol,
                scan_pad=self.profile.solver.scan_pad,
                max_candidates=1,
            )
            fill_px = cands[0] if cands else 0
            self._calibrator.add_sample(fill_px=fill_px, wall_time_s=frame.timestamp_s)

        adjusted = (
            reading.total_frame + self._timer_offset
            if reading.total_frame is not None
            else None
        )
        rel_frame: int | None = None
        if adjusted is not None and self._relative_origin is not None:
            rel_frame = adjusted - self._relative_origin

        snapshot = RulerSnapshot(
            reading=reading,
            adjusted_total_frame=adjusted,
            relative_frame=rel_frame,
            relative_origin=self._relative_origin,
            backend_name=self.backend.name,
            profile_name=self.profile.name,
            frame_resolution=(frame.width, frame.height),
            calibrated_lut=self.clock.lut.calibrated,
            sample_index=self._sample_index,
            timestamp_s=frame.timestamp_s,
        )
        self._last_snapshot = snapshot
        rec: dict[str, Any] = {
            "idx": self._sample_index,
            "t": round(frame.timestamp_s, 4),
            "t1": round(frame.timestamp_s, 4),
            "cnt": 1,
            "w": frame.width,
            "h": frame.height,
            "raw": reading.selected_px,
            "cands": list(reading.candidates_px),
            "cb": reading.costbar_px,
            "oc": reading.oc,
            "cyc": reading.cycle,
            "F": adjusted,
            "dir": reading.direction.value,
            "paused": reading.is_paused,
            "flaky": reading.is_flaky,
            "sub": reading.subframe_offset,
            "note": reading.note,
        }
        if self._recent_trace:
            prev = self._recent_trace[-1]
            if (
                prev["raw"] == rec["raw"]
                and prev["cands"] == rec["cands"]
                and prev["cb"] == rec["cb"]
                and prev["oc"] == rec["oc"]
                and prev["cyc"] == rec["cyc"]
                and prev["F"] == rec["F"]
                and prev["dir"] == rec["dir"]
                and prev["paused"] == rec["paused"]
                and prev["flaky"] == rec["flaky"]
                and prev["note"] == rec["note"]
            ):
                prev["t1"] = rec["t"]
                prev["cnt"] += 1
            else:
                self._recent_trace.append(rec)
        else:
            self._recent_trace.append(rec)
        for cb in self._listeners:
            cb(snapshot)
        return snapshot

    def tick(self) -> RulerSnapshot | None:
        """Grab one frame from the active backend and process it."""
        frame = self.backend.grab_frame()
        if frame is None:
            return None
        return self.step_frame(frame)

    def finish_calibration(self, *, save: bool = True) -> CalibrationResult:
        if self._calibrator is None:
            return CalibrationResult(
                ok=False,
                lut=None,
                cycles_detected=0,
                cross_check_error_px=float("inf"),
                message="Calibration was not started.",
            )
        save_path: Path | None = None
        if save:
            import sys

            raw_local = self.profile.lut.local_lut_path
            if (
                self.clock._active_ui_scale_is_alt
                and self.profile.alt_ui_scale is not None
                and self.profile.alt_ui_scale.local_lut_path
            ):
                raw_local = self.profile.alt_ui_scale.local_lut_path
            save_path = Path(raw_local)
            if not save_path.is_absolute() and getattr(sys, "frozen", False):
                save_path = Path(sys.executable).resolve().parent / save_path
        result = self._calibrator.finalize(
            resolution=self.profile.native_resolution,
            profile_name=self.profile.name,
            save_path=save_path,
        )
        if result.ok and result.lut is not None:
            self.clock.install_lut(result.lut)
        self._calibrator = None
        return result
