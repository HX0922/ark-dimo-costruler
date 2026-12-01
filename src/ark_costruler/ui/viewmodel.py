"""Pure-Python HUD ViewModel aligned with ArknightsCostBarRuler's tactical overlay UX."""

from __future__ import annotations

from dataclasses import dataclass

from ark_costruler.compat.api_protocol import VALID_DISPLAY_MODES, format_cycle_display
from ark_costruler.compat.timeline import frames_to_game_sec_frame
from ark_costruler.core.calibration import CalibrationResult
from ark_costruler.core.engine import RulerEngine, RulerSnapshot
from ark_costruler.types import ClockSource, Direction

# Visual palette aligned with ZeroAd-06/ArknightsCostBarRuler DESIGN.md
PALETTE_BG = "#0a0e12e0"
PALETTE_CYAN = "#36c5f0"
PALETTE_AMBER = "#ffb020"
PALETTE_DANGER = "#ff6b5e"
PALETTE_TEXT = "#eef6fb"
PALETTE_MUTED = "#94a3b8"

SOURCE_BADGE_MAP: dict[ClockSource, tuple[str, str]] = {
    ClockSource.ORANGE_SEAL: ("SEAL", PALETTE_CYAN),
    ClockSource.ORANGE_FROZEN: ("OCCLUDED", PALETTE_AMBER),
    ClockSource.COSTBAR_FALLBACK: ("DP-FALLBACK", PALETTE_AMBER),
    ClockSource.IDLE: ("IDLE", PALETTE_MUTED),
}

DIRECTION_ARROW_MAP: dict[Direction, str] = {
    Direction.RISING: "↑",
    Direction.ARMED: "◉",
    Direction.FALLING: "↓",
}

SCALE_PRESETS: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5)


@dataclass(frozen=True, slots=True)
class OverlayState:
    timecode_text: str = "--秒--帧"
    frame_text: str = "----"
    cycle_frame_text: str = "----"
    cycle_total_text: str = "/1199"
    relative_text: str = ""
    cycle_meta_text: str = "C0 ↑"
    badge_text: str = "IDLE"
    badge_color: str = PALETTE_MUTED
    hairline_color: str = PALETTE_CYAN
    status_line: str = "Waiting for capture..."
    cursor_blocked: bool = False
    is_paused: bool = False
    is_flaky: bool = False
    is_calibrating: bool = False
    lap_active: bool = False
    can_undo_reset: bool = False
    calibrated_lut: bool = False
    display_mode: str = "0_to_n-1"
    scale: float = 1.0


class OverlayViewModel:
    """Presentation model translating ``RulerSnapshot`` updates into HUD view state."""

    def __init__(self, engine: RulerEngine, *, scale: float = 1.0) -> None:
        self.engine = engine
        self._scale = scale
        self._calibrating = False
        self.state = OverlayState(
            status_line=f"{engine.profile.name} · {engine.backend.name}",
            calibrated_lut=engine.clock.lut.calibrated,
            display_mode=engine.display_mode,
            scale=self._scale,
        )
        self.engine.subscribe(self.on_snapshot)

    def on_snapshot(self, snapshot: RulerSnapshot) -> OverlayState:
        reading = snapshot.reading
        badge_text, badge_color = SOURCE_BADGE_MAP[reading.source]
        arrow = DIRECTION_ARROW_MAP[reading.direction]
        period = self.engine.clock.lut.period_frames

        total_frame = snapshot.adjusted_total_frame
        timecode_text = frames_to_game_sec_frame(total_frame, display_mode=self.engine.display_mode)
        frame_text = f"F {total_frame:d}" if total_frame is not None else "F ----"

        disp_oc, disp_total = format_cycle_display(reading.oc, period, self.engine.display_mode)
        cycle_frame_text = f"{disp_oc:d}" if disp_oc is not None else "----"
        cycle_total_text = f"/{disp_total:d}"
        cycle_meta_text = f"C{reading.cycle} {arrow}"

        if snapshot.relative_frame is not None:
            sign = "+" if snapshot.relative_frame >= 0 else ""
            relative_text = f"{sign}{snapshot.relative_frame}f"
        else:
            relative_text = ""

        cursor_blocked = reading.source == ClockSource.ORANGE_FROZEN
        if reading.is_flaky:
            badge_text = "FLAKY"
            badge_color = PALETTE_DANGER
            hairline_color = PALETTE_DANGER
        else:
            hairline_color = PALETTE_AMBER if cursor_blocked else badge_color

        pause_flag = " [PAUSE]" if reading.is_paused else ""
        flaky_flag = " [FLAKY]" if reading.is_flaky else ""
        cal_flag = " [CAL]" if self._calibrating else ""
        lut_flag = "LUT:local" if snapshot.calibrated_lut else "LUT:nominal"
        w, h = snapshot.frame_resolution
        status_line = (
            f"{snapshot.profile_name} ({snapshot.backend_name}) · {w}x{h} · {lut_flag}"
            f"{pause_flag}{flaky_flag}{cal_flag}"
        )

        self.state = OverlayState(
            timecode_text=timecode_text,
            frame_text=frame_text,
            cycle_frame_text=cycle_frame_text,
            cycle_total_text=cycle_total_text,
            relative_text=relative_text,
            cycle_meta_text=cycle_meta_text,
            badge_text=badge_text,
            badge_color=badge_color,
            hairline_color=hairline_color,
            status_line=status_line,
            cursor_blocked=cursor_blocked,
            is_paused=reading.is_paused,
            is_flaky=reading.is_flaky,
            is_calibrating=self._calibrating,
            lap_active=self.engine.lap_active,
            can_undo_reset=self.engine.can_undo_reset,
            calibrated_lut=snapshot.calibrated_lut,
            display_mode=self.engine.display_mode,
            scale=self._scale,
        )
        return self.state

    def adjust_timer(self, delta_frames: int) -> int:
        return self.engine.adjust_timer(delta_frames)

    def reset_timer(self) -> None:
        self.engine.reset_timer()

    def undo_reset_timer(self) -> bool:
        return self.engine.undo_reset_timer()

    def toggle_lap_timer(self) -> bool:
        return self.engine.toggle_lap_timer()

    def mark_relative_zero(self) -> int | None:
        return self.engine.mark_relative_zero()

    def clear_relative_zero(self) -> None:
        self.engine.clear_relative_zero()

    def reset_battle(self) -> None:
        self.engine.reset_battle()

    def set_display_mode(self, mode: str) -> None:
        if mode in VALID_DISPLAY_MODES:
            self.engine.set_display_mode(mode)

    def set_scale(self, scale: float) -> None:
        self._scale = max(0.5, min(2.0, float(scale)))

    def toggle_calibration(self, *, save: bool = True) -> CalibrationResult | None:
        if not self._calibrating:
            self._calibrating = True
            self.engine.start_calibration()
            return None
        self._calibrating = False
        return self.engine.finish_calibration(save=save)
