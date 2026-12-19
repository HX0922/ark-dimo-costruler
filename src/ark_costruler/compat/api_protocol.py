"""ArknightsCostBarRuler API v2 snapshot payload & command dispatcher compatibility."""

from __future__ import annotations

from typing import Any

from ark_costruler import __version__
from ark_costruler.compat.timeline import (
    frames_to_game_sec_frame,
    frames_to_game_timecode,
    frames_to_timecode,
    timecode_to_frames,
)
from ark_costruler.config import list_profiles
from ark_costruler.core.engine import RulerEngine, RulerSnapshot
from ark_costruler.server import SERVER_IDS, save_server, server_status
from ark_costruler.types import ClockSource

API_VERSION = 2
DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 2606

VALID_DISPLAY_MODES = ("0_to_n-1", "0_to_n", "1_to_n")


def format_cycle_display(
    raw_frame: int | None,
    total_frames: int,
    display_mode: str,
) -> tuple[int | None, int]:
    """Convert 0-based cycle frame into ArknightsCostBarRuler displayMode representation."""
    if raw_frame is None:
        return None, total_frames - 1 if display_mode == "0_to_n-1" else total_frames
    if display_mode == "0_to_n-1":
        return raw_frame, max(1, total_frames - 1)
    if display_mode == "1_to_n":
        return raw_frame + 1, total_frames
    # "0_to_n"
    return raw_frame, total_frames


def build_api_v2_snapshot(
    engine: RulerEngine,
    snapshot: RulerSnapshot | None = None,
) -> dict[str, Any]:
    """API v2 snapshot plus ``server`` / ``serverLabel`` / ``serverWarning`` (see ``ark_costruler.server``)."""
    data = _build_api_v2_snapshot_core(engine, snapshot)
    data.update(server_status(engine.backend))
    return data


def _build_api_v2_snapshot_core(
    engine: RulerEngine,
    snapshot: RulerSnapshot | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable snapshot compatible with ArknightsCostBarRuler API v2.

    Allows external clients such as ``timeline_tool`` (connecting to ``127.0.0.1:2606``)
    to consume live frame readings seamlessly from our seal-bar master clock.
    """
    snap = snapshot or engine.last_snapshot
    period = engine.clock.lut.period_frames
    display_mode = engine.display_mode

    if snap is None:
        return {
            "apiVersion": API_VERSION,
            "appVersion": __version__,
            "isRunning": False,
            "currentFrame": None,
            "totalFramesInCycle": period,
            "totalElapsedFrames": 0,
            "activeProfile": engine.profile.name,
            "frameId": engine.sample_index,
            "sampleIndex": engine.sample_index,
            "droppedSincePrevious": 0,
            "rawPixelWidth": None,
            "costIsNegative": False,
            "battleState": "idle",
            "captureWidth": engine.profile.native_resolution.width,
            "captureHeight": engine.profile.native_resolution.height,
            "captureFormat": "rgb",
            "captureTimestampNs": 0,
            "captureDurationUs": 0,
            "cursorBlocked": False,
            "displayMode": display_mode,
            "displayFrame": None,
            "displayTotal": period - 1 if display_mode == "0_to_n-1" else period,
            "time": "--:--:--",
            "lapFrames": None,
            "canUndoReset": engine.can_undo_reset,
            "profiles": [
                {
                    "filename": f"{name}.yaml",
                    "basename": name,
                    "totalFrames": period,
                    "resolution": None,
                    "isActive": name == engine.profile.name,
                }
                for name in list_profiles()
            ],
            "sealClock": {
                "source": ClockSource.IDLE.value,
                "gameTime": frames_to_game_sec_frame(None),
                "isFlaky": False,
                "oc": None,
                "cycle": 0,
                "direction": "rising",
                "candidatesPx": [],
                "netAdvance": 0,
                "calibratedLut": engine.clock.lut.calibrated,
            },
        }

    reading = snap.reading
    is_running = reading.in_battle and reading.total_frame is not None
    total_elapsed = snap.adjusted_total_frame
    raw_cycle_frame = reading.oc if reading.oc is not None else (
        (total_elapsed % period) if total_elapsed is not None else None
    )
    disp_frame, disp_total = format_cycle_display(raw_cycle_frame, period, display_mode)
    battle_state = "idle" if not reading.in_battle else ("paused" if reading.is_paused else "running")
    w, h = snap.frame_resolution

    return {
        "apiVersion": API_VERSION,
        "appVersion": __version__,
        "isRunning": is_running,
        "currentFrame": raw_cycle_frame,
        "totalFramesInCycle": period,
        "totalElapsedFrames": total_elapsed if total_elapsed is not None else 0,
        "activeProfile": snap.profile_name,
        "frameId": snap.sample_index,
        "sampleIndex": snap.sample_index,
        "droppedSincePrevious": 0,
        "rawPixelWidth": reading.selected_px,
        "costIsNegative": False,
        "battleState": battle_state,
        "captureWidth": w,
        "captureHeight": h,
        "captureFormat": "rgb",
        "captureTimestampNs": int(snap.timestamp_s * 1_000_000_000),
        "captureDurationUs": 0,
        "cursorBlocked": reading.source == ClockSource.ORANGE_FROZEN,
        "displayMode": display_mode,
        "displayFrame": disp_frame,
        "displayTotal": disp_total,
        "time": frames_to_timecode(total_elapsed),
        "lapFrames": snap.relative_frame,
        "canUndoReset": engine.can_undo_reset,
        "profiles": [
            {
                "filename": f"{name}.yaml",
                "basename": name,
                "totalFrames": period,
                "resolution": f"{w}x{h}" if name == snap.profile_name else None,
                "isActive": name == snap.profile_name,
            }
            for name in list_profiles()
        ],
        "sealClock": {
            "source": reading.source.value,
            "gameTime": frames_to_game_sec_frame(total_elapsed, display_mode=display_mode),
            "gameTimecode": frames_to_game_timecode(total_elapsed),
            "isFlaky": reading.is_flaky,
            "oc": reading.oc,
            "cycle": reading.cycle,
            "direction": reading.direction.value,
            "candidatesPx": list(reading.candidates_px),
            "netAdvance": reading.net_advance,
            "subframeOffset": reading.subframe_offset,
            "costbarPx": reading.costbar_px,
            "fusionUsed": reading.fusion_used,
            "calibratedLut": snap.calibrated_lut,
            "note": reading.note,
        },
    }


def dispatch_api_command(command: dict[str, Any], engine: RulerEngine) -> dict[str, Any]:
    """Handle an incoming ArknightsCostBarRuler API v2 JSON command."""
    cmd_type = str(command.get("type") or command.get("command") or "")
    req_id = command.get("requestId")

    def _ack(extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "ack", "command": cmd_type, "ok": True}
        if req_id is not None:
            out["requestId"] = req_id
        if extra:
            out.update(extra)
        return out

    def _err(message: str) -> dict[str, Any]:
        out: dict[str, Any] = {"type": "error", "command": cmd_type, "ok": False, "error": message}
        if req_id is not None:
            out["requestId"] = req_id
        return out

    if cmd_type == "getSnapshot":
        out = {"type": "snapshot", "data": build_api_v2_snapshot(engine)}
        if req_id is not None:
            out["requestId"] = req_id
        return out

    if cmd_type == "setDisplayMode":
        mode = str(command.get("displayMode", ""))
        if mode not in VALID_DISPLAY_MODES:
            return _err(f"Unsupported displayMode: {mode!r}")
        engine.set_display_mode(mode)
        return _ack({"displayMode": mode})

    if cmd_type == "adjustTimer":
        delta = int(command.get("frames", 0))
        engine.adjust_timer(delta)
        return _ack({"timerOffset": engine.timer_offset})

    if cmd_type == "setTimer":
        if "frames" in command:
            target = int(command["frames"])
        elif "time" in command:
            target = timecode_to_frames(str(command["time"]))
        else:
            return _err("setTimer requires 'frames' or 'time'")
        engine.set_timer(target)
        return _ack({"timerOffset": engine.timer_offset})

    if cmd_type == "resetTimer":
        engine.reset_timer()
        return _ack({"canUndoReset": engine.can_undo_reset})

    if cmd_type == "undoResetTimer":
        undone = engine.undo_reset_timer()
        return _ack({"undone": undone})

    if cmd_type == "toggleLapTimer":
        active = engine.toggle_lap_timer()
        return _ack({"lapActive": active})

    if cmd_type == "setServer":
        server = command.get("server")
        if server is not None and server not in SERVER_IDS:
            return _err(f"Unsupported server: {server!r}; expected one of {', '.join(SERVER_IDS)} or null")
        save_server(server)
        return _ack(server_status(engine.backend))

    if cmd_type == "startCalibration":
        engine.start_calibration()
        return _ack({"calibrating": True})

    if cmd_type == "cancelCalibration":
        engine.cancel_calibration()
        return _ack({"calibrating": False})

    return _err(f"Unsupported or unimplemented command: {cmd_type!r}")
