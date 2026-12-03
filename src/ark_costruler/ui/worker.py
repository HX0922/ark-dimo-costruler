"""Background capture & recognition worker thread keeping HUD overlays responsive."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

from ark_costruler.core.calibration import CalibrationResult
from ark_costruler.core.engine import RulerEngine, RulerSnapshot
from ark_costruler.ui.viewmodel import OverlayState, OverlayViewModel

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class WorkerTelemetry:
    """Live health & performance telemetry published by ``RulerWorker``."""

    connected: bool = False
    reconnecting: bool = False
    capture_hz: float = 0.0
    calibration_cycles: int = 0
    calibration_samples: int = 0
    last_error: str = ""


class RulerWorker:
    """Runs ``RulerEngine.tick()`` on a daemon background thread with auto-reconnect.

    All mutations on ``engine`` / ``viewmodel`` (timer adjustments, lap toggle,
    calibration start/finish, reset) acquire ``self._lock`` so the GUI thread and
    optional HTTP API server never race with capture ticks.
    """

    def __init__(
        self,
        engine: RulerEngine,
        viewmodel: OverlayViewModel,
        *,
        target_hz: float = 60.0,
        reconnect_interval_s: float = 1.5,
        auto_reconnect: bool = True,
        profile_switcher: Callable[[tuple[int, int]], tuple[Any, Any] | None] | None = None,
    ) -> None:
        self.engine = engine
        self.viewmodel = viewmodel
        self.target_hz = max(1.0, float(target_hz))
        self.reconnect_interval_s = max(0.2, float(reconnect_interval_s))
        self.auto_reconnect = bool(auto_reconnect)
        self._profile_switcher = profile_switcher

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._tick_times: deque[float] = deque(maxlen=40)
        self._telemetry = WorkerTelemetry()
        self._latest_state: OverlayState = viewmodel.state
        self._view: tuple[OverlayState, WorkerTelemetry] = (self._latest_state, self._telemetry)
        self._latest_snapshot: RulerSnapshot | None = engine.last_snapshot
        self._last_calibration_result: CalibrationResult | None = None
        self._backend_started: bool = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def get_view(self) -> tuple[OverlayState, WorkerTelemetry]:
        """Lock-free fetch of the latest immutable ``(OverlayState, WorkerTelemetry)`` pair."""
        return self._view

    def _publish_view_locked(self) -> None:
        self._view = (self._latest_state, self._telemetry)

    def consume_calibration_result(self) -> CalibrationResult | None:
        """Pop the most recent auto-completed calibration result, if any."""
        with self._lock:
            res = self._last_calibration_result
            self._last_calibration_result = None
            return res

    def run_command(self, fn: Callable[[OverlayViewModel], T]) -> T:
        """Execute a ViewModel/Engine command safely under the worker lock."""
        with self._lock:
            result = fn(self.viewmodel)
            self._refresh_state_locked()
            return result

    def _refresh_state_locked(self) -> None:
        if self._latest_snapshot is not None:
            old = self._latest_snapshot
            raw_frame = old.reading.total_frame
            adjusted = (
                raw_frame + self.engine.timer_offset if raw_frame is not None else None
            )
            rel_origin = self.engine._relative_origin
            rel_frame = (
                adjusted - rel_origin
                if adjusted is not None and rel_origin is not None
                else None
            )
            updated = RulerSnapshot(
                reading=old.reading,
                adjusted_total_frame=adjusted,
                relative_frame=rel_frame,
                relative_origin=rel_origin,
                backend_name=old.backend_name,
                profile_name=old.profile_name,
                frame_resolution=old.frame_resolution,
                calibrated_lut=self.engine.clock.lut.calibrated,
                sample_index=old.sample_index,
                timestamp_s=old.timestamp_s,
            )
            self._latest_snapshot = updated
            self._latest_state = self.viewmodel.on_snapshot(updated)
        else:
            self._latest_state = self.viewmodel.state
        self._publish_view_locked()

    def _compute_hz(self) -> float:
        if len(self._tick_times) < 2:
            return 0.0
        span = self._tick_times[-1] - self._tick_times[0]
        if span <= 1e-4:
            return 0.0
        return (len(self._tick_times) - 1) / span

    def _try_connect(self) -> bool:
        try:
            self.engine.backend.start()
        except Exception as exc:
            with self._lock:
                self._backend_started = False
                self._telemetry = WorkerTelemetry(
                    connected=False,
                    reconnecting=self.auto_reconnect,
                    capture_hz=0.0,
                    last_error=str(exc),
                )
                self._publish_view_locked()
            return False

        with self._lock:
            self._backend_started = True
            self._tick_times.clear()
            self._telemetry = WorkerTelemetry(
                connected=True,
                reconnecting=False,
                capture_hz=0.0,
                last_error="",
            )
            self._publish_view_locked()
        return True

    def _safe_stop_backend(self) -> None:
        if self._backend_started:
            try:
                self.engine.backend.stop()
            except Exception:
                pass
            self._backend_started = False

    def _loop(self) -> None:
        period_s = 1.0 / self.target_hz

        while not self._stop_event.is_set():
            if not self._backend_started:
                if not self._try_connect():
                    if not self.auto_reconnect:
                        break
                    self._stop_event.wait(self.reconnect_interval_s)
                    continue

            tick_start = time.perf_counter()
            try:
                # CRITICAL: Grab the next frame OUTSIDE ``self._lock`` so slow capture calls
                # (e.g. PrintWindow/ADB) never starve the GUI thread or command callbacks.
                frame = self.engine.backend.grab_frame()
                if self._stop_event.is_set():
                    break
                if frame is not None and self._profile_switcher is not None:
                    cur_nat = self.engine.profile.native_resolution
                    frame_res = (frame.width, frame.height)
                    if frame_res != (cur_nat.width, cur_nat.height):
                        switched = self._profile_switcher(frame_res)
                        if switched is not None:
                            new_profile, new_backend = switched
                            self._safe_stop_backend()
                            with self._lock:
                                self.engine.switch_profile(new_profile, new_backend)
                                self.target_hz = max(1.0, float(new_profile.capture.target_hz))
                                period_s = 1.0 / self.target_hz
                                self._latest_snapshot = None
                                self._tick_times.clear()
                                self._latest_state = self.viewmodel.state
                                self._publish_view_locked()
                            continue
                with self._lock:
                    snap = self.engine.step_frame(frame) if frame is not None else None
                    now = time.perf_counter()
                    if snap is not None:
                        self._latest_snapshot = snap
                        self._latest_state = self.viewmodel.state
                        self._tick_times.append(now)

                        cal = self.engine._calibrator
                        cal_cycles = 0
                        cal_samples = 0
                        if cal is not None:
                            cal_samples = cal.sample_count
                            # Check wrap count every ~15 samples to avoid O(N) scan every tick
                            if cal_samples % 15 == 0:
                                cal_cycles = len(cal.split_by_wraps(cal._samples))
                                if cal_cycles >= cal.required_cycles:
                                    res = self.viewmodel.toggle_calibration(save=True)
                                    self._last_calibration_result = res
                                    self._refresh_state_locked()
                                    cal_cycles = 0
                                    cal_samples = 0
                            else:
                                cal_cycles = self._telemetry.calibration_cycles

                        self._telemetry = WorkerTelemetry(
                            connected=True,
                            reconnecting=False,
                            capture_hz=self._compute_hz(),
                            calibration_cycles=cal_cycles,
                            calibration_samples=cal_samples,
                            last_error="",
                        )
                        self._publish_view_locked()
                    else:
                        # Replay ended or transient capture miss
                        if not self.auto_reconnect:
                            break
                        self._telemetry = WorkerTelemetry(
                            connected=True,
                            reconnecting=False,
                            capture_hz=self._compute_hz(),
                            calibration_cycles=self._telemetry.calibration_cycles,
                            calibration_samples=self._telemetry.calibration_samples,
                            last_error="empty frame",
                        )
                        self._publish_view_locked()
            except Exception as exc:
                self._safe_stop_backend()
                with self._lock:
                    self._telemetry = WorkerTelemetry(
                        connected=False,
                        reconnecting=self.auto_reconnect,
                        capture_hz=0.0,
                        last_error=str(exc),
                    )
                    self._publish_view_locked()
                if not self.auto_reconnect:
                    break
                self._stop_event.wait(self.reconnect_interval_s)
                continue

            elapsed = time.perf_counter() - tick_start
            sleep_s = period_s - elapsed
            if sleep_s > 0.0005:
                self._stop_event.wait(sleep_s)

        self._safe_stop_backend()
        with self._lock:
            self._telemetry = WorkerTelemetry(
                connected=False,
                reconnecting=False,
                capture_hz=0.0,
                last_error=self._telemetry.last_error,
            )
            self._publish_view_locked()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="ark-costruler-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None
        self._safe_stop_backend()
