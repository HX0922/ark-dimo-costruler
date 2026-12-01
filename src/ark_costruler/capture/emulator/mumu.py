"""MuMu Player 12 fast IPC capture adapter (``external_renderer_ipc.dll``)."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.capture.emulator.discovery import (
    find_mumu_install_dirs,
    resolve_mumu_dll_candidates,
    resolve_mumu_manager_exe,
)
from ark_costruler.capture.emulator.pixels import flip_vertical
from ark_costruler.types import Frame, PlatformKind, Resolution, TargetInfo


def _parse_hex_hwnd(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text, 16)
        return parsed if parsed > 0 else None
    except ValueError:
        try:
            parsed = int(text, 10)
            return parsed if parsed > 0 else None
        except ValueError:
            return None


def parse_mumu_manager_info(
    raw_output: str,
    *,
    install_dir: Path | None = None,
) -> list[TargetInfo]:
    """Parse JSON emitted by ``MuMuManager.exe info -v all`` into ``TargetInfo`` entries.

    Handles both single-instance JSON objects (``{"index": "0", ...}``) and
    multi-instance JSON maps (``{"0": {...}, "1": {...}}``).
    """
    text = raw_output.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []

    if not isinstance(payload, dict):
        return []

    # Single-instance output contains "index" or "name" at top level
    items: list[dict[str, Any]] = []
    if "index" in payload or "is_process_started" in payload or "player_state" in payload:
        items.append(payload)
    else:
        for key, value in payload.items():
            if isinstance(value, dict):
                entry = dict(value)
                entry.setdefault("index", key)
                items.append(entry)

    targets: list[TargetInfo] = []
    for item in items:
        try:
            index = int(item.get("index", 0))
        except (TypeError, ValueError):
            continue

        name = str(item.get("name") or f"MuMu Player 12 (instance {index})")
        player_state = str(item.get("player_state") or "")
        is_running = bool(
            item.get("is_process_started")
            or item.get("is_android_started")
            or player_state == "start_finished"
        )
        adb_host = str(item.get("adb_host_ip") or "127.0.0.1")
        adb_port = item.get("adb_port")
        adb_serial = f"{adb_host}:{int(adb_port)}" if adb_port else None

        resolution: Resolution | None = None
        width = item.get("width")
        height = item.get("height")
        if width and height:
            try:
                w_int, h_int = int(width), int(height)
                if w_int > 0 and h_int > 0:
                    resolution = Resolution(w_int, h_int)
            except (TypeError, ValueError):
                resolution = None

        status_tag = "running" if is_running else "stopped"
        title = f"{name} [{status_tag}]"
        extra: dict[str, Any] = {
            "instance_index": index,
            "is_running": is_running,
            "player_state": player_state,
            "pid": item.get("pid"),
            "headless_pid": item.get("headless_pid"),
            "main_wnd": _parse_hex_hwnd(item.get("main_wnd")),
            "render_wnd": _parse_hex_hwnd(item.get("render_wnd")),
            "adb_serial": adb_serial,
        }
        if install_dir is not None:
            extra["install_dir"] = str(install_dir)

        targets.append(
            TargetInfo(
                target_id=f"mumu:{index}",
                title=title,
                platform=PlatformKind.EMULATOR,
                backend_name=MuMuCaptureBackend.name,
                resolution=resolution,
                extra=extra,
            )
        )

    targets.sort(key=lambda t: (not bool(t.extra.get("is_running")), int(t.extra.get("instance_index", 0))))
    return targets


def _bind_mumu_dll_signatures(dll: Any) -> None:
    """Attach exact C ABI argtypes/restype to a loaded ``external_renderer_ipc.dll``.

    Matches the MuMu 12 IPC SDK header used by MAA / MaaFramework (``MumuExtras``).
    """
    if not isinstance(dll, ctypes.CDLL):
        return

    dll.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
    dll.nemu_connect.restype = ctypes.c_int

    dll.nemu_disconnect.argtypes = [ctypes.c_int]
    dll.nemu_disconnect.restype = None

    dll.nemu_capture_display.argtypes = [
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_void_p,
    ]
    dll.nemu_capture_display.restype = ctypes.c_int

    if hasattr(dll, "nemu_get_display_id"):
        dll.nemu_get_display_id.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        dll.nemu_get_display_id.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_touch_down"):
        dll.nemu_input_event_touch_down.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        dll.nemu_input_event_touch_down.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_touch_up"):
        dll.nemu_input_event_touch_up.argtypes = [ctypes.c_int, ctypes.c_int]
        dll.nemu_input_event_touch_up.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_finger_touch_down"):
        dll.nemu_input_event_finger_touch_down.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        dll.nemu_input_event_finger_touch_down.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_finger_touch_up"):
        dll.nemu_input_event_finger_touch_up.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        dll.nemu_input_event_finger_touch_up.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_key_down"):
        dll.nemu_input_event_key_down.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.nemu_input_event_key_down.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_event_key_up"):
        dll.nemu_input_event_key_up.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.nemu_input_event_key_up.restype = ctypes.c_int

    if hasattr(dll, "nemu_input_text"):
        dll.nemu_input_text.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
        dll.nemu_input_text.restype = ctypes.c_int


class MuMuCaptureBackend(EmulatorCaptureBackend):
    """High-FPS framebuffer capture via MuMu 12's ``external_renderer_ipc.dll``.

    Supports:
    - MuMu Player 12 v4.x and Arknights custom edition (``YXArkNights-12.0``, ``shell/sdk``)
    - MuMu Player 12 v5.x (``nx_device/12.0/shell/sdk`` and ``nx_main/sdk``)
    - Automatic discovery of running MuMu processes, registry entries, and standard paths
    - Reusable RGBA capture buffer with dynamic resolution change reallocation
    - Bottom-up OpenGL RGBA vertical flip into top-down ``Frame(pixel_format="rgba")``
    """

    name = "mumu"

    def __init__(
        self,
        *,
        install_dir: str | Path | None = None,
        instance_index: int = 0,
        display_id: int = 0,
        package_name: str | None = None,
        app_index: int = 0,
        copy_frame: bool = False,
        dll_loader: Callable[[Path], Any] | None = None,
    ) -> None:
        super().__init__(instance_index=instance_index)
        self.install_dir = Path(install_dir) if install_dir else None
        self.display_id = int(display_id)
        self.package_name = package_name
        self.app_index = int(app_index)
        self.copy_frame = bool(copy_frame)
        self._dll_loader = dll_loader

        self._dll: Any = None
        self._handle: int = 0
        self._active_display_id: int = self.display_id
        self._resolved_install_dir: Path | None = None
        self._resolved_dll_path: Path | None = None
        self._dll_dir_cookies: list[Any] = []

        self._buf: Any = None
        self._buf_width: int = 0
        self._buf_height: int = 0
        self._buf_size: int = 0

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "MuMu IPC DLL capture is only supported on Windows (win32)."
        for install_dir in find_mumu_install_dirs():
            candidates = resolve_mumu_dll_candidates(install_dir)
            if candidates:
                dll_path, _ = candidates[0]
                return True, f"MuMu 12 IPC DLL detected ({dll_path})."
        return True, "Windows host detected (pass --mumu-dir or set MUMU_INSTALL_DIR if not auto-found)."

    @classmethod
    def discover_targets(cls, *, install_dir: str | Path | None = None) -> list[TargetInfo]:
        if sys.platform != "win32":
            return []

        all_targets: list[TargetInfo] = []
        seen_ids: set[tuple[str, str]] = set()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        for candidate_dir in find_mumu_install_dirs(install_dir):
            mgr = resolve_mumu_manager_exe(candidate_dir)
            if mgr is None:
                continue
            try:
                proc = subprocess.run(
                    [str(mgr), "info", "-v", "all"],
                    capture_output=True,
                    timeout=4,
                    creationflags=creationflags,
                )
            except (OSError, subprocess.SubprocessError):
                continue

            raw_bytes = proc.stdout or b""
            if not raw_bytes:
                continue
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text = raw_bytes.decode("gbk", errors="replace")

            for target in parse_mumu_manager_info(text, install_dir=candidate_dir):
                dedupe_key = (str(candidate_dir).lower(), target.target_id)
                if dedupe_key not in seen_ids:
                    seen_ids.add(dedupe_key)
                    all_targets.append(target)

        return all_targets

    def _resolve_candidates(self) -> list[tuple[Path, Path]]:
        if self.install_dir is not None:
            candidates = resolve_mumu_dll_candidates(self.install_dir)
            if candidates:
                return candidates
            raise CaptureError(f"external_renderer_ipc.dll not found under {self.install_dir}")

        candidates: list[tuple[Path, Path]] = []
        for detected_dir in find_mumu_install_dirs():
            candidates.extend(resolve_mumu_dll_candidates(detected_dir))
        if not candidates:
            raise CaptureError(
                "MuMu Player 12 installation not found automatically. "
                "Pass --mumu-dir pointing to MuMu Player 12 (or set MUMU_INSTALL_DIR)."
            )
        return candidates

    def _load_dll(self, dll_path: Path) -> Any:
        if self._dll_loader is not None:
            return self._dll_loader(dll_path)

        add_dll_dir = getattr(os, "add_dll_directory", None)
        if add_dll_dir is not None:
            for directory in (dll_path.parent, dll_path.parent.parent):
                if directory.is_dir():
                    try:
                        self._dll_dir_cookies.append(add_dll_dir(str(directory)))
                    except OSError:
                        pass

        dll = ctypes.CDLL(str(dll_path))
        _bind_mumu_dll_signatures(dll)
        return dll

    def _allocate_buffer(self, width: int, height: int) -> None:
        buf_size = width * height * 4
        self._buf = (ctypes.c_ubyte * buf_size)()
        self._buf_width = width
        self._buf_height = height
        self._buf_size = buf_size

    def _probe_dimensions(self) -> tuple[int, int]:
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")

        w = ctypes.c_int(0)
        h = ctypes.c_int(0)
        ret = self._dll.nemu_capture_display(
            self._handle,
            self._active_display_id,
            0,
            ctypes.byref(w),
            ctypes.byref(h),
            None,
        )
        if ret != 0 or w.value <= 0 or h.value <= 0:
            raise CaptureError(
                f"nemu_capture_display dimension probe failed "
                f"(ret={ret}, width={w.value}, height={h.value}, "
                f"instance={self.instance_index}, display_id={self._active_display_id})."
            )
        return int(w.value), int(h.value)

    def start(self) -> None:
        if self._dll_loader is None and sys.platform != "win32":
            raise CaptureError("MuMu IPC DLL capture is only supported on Windows (win32).")

        if self._handle > 0:
            self.stop()

        candidates = self._resolve_candidates()
        errors: list[str] = []

        for dll_path, connect_dir in candidates:
            try:
                dll = self._load_dll(dll_path)
            except OSError as exc:
                errors.append(f"{dll_path}: load failed ({exc})")
                continue

            handle = int(dll.nemu_connect(str(connect_dir), int(self.instance_index)))
            if handle <= 0:
                errors.append(
                    f"{dll_path} (connect_dir={connect_dir}, index={self.instance_index}): "
                    f"nemu_connect returned {handle}"
                )
                continue

            self._dll = dll
            self._handle = handle
            self._resolved_dll_path = dll_path
            self._resolved_install_dir = connect_dir
            self._active_display_id = self.display_id

            if self.package_name and hasattr(dll, "nemu_get_display_id"):
                pkg_bytes = self.package_name.encode("utf-8")
                resolved_id = int(dll.nemu_get_display_id(handle, pkg_bytes, self.app_index))
                if resolved_id >= 0:
                    self._active_display_id = resolved_id

            try:
                width, height = self._probe_dimensions()
            except CaptureError:
                self.stop()
                raise

            self._allocate_buffer(width, height)
            return

        detail = "; ".join(errors) if errors else "no valid candidates"
        raise CaptureError(
            f"Failed to connect to MuMu 12 instance {self.instance_index}. "
            f"Ensure the emulator instance is running. Details: {detail}"
        )

    def grab_frame(self) -> Frame | None:
        if self._dll is None or self._handle <= 0 or self._buf is None:
            raise CaptureError("MuMuCaptureBackend is not connected.")

        w = ctypes.c_int(self._buf_width)
        h = ctypes.c_int(self._buf_height)
        ret = int(
            self._dll.nemu_capture_display(
                self._handle,
                self._active_display_id,
                self._buf_size,
                ctypes.byref(w),
                ctypes.byref(h),
                self._buf,
            )
        )

        # Handle dynamic resolution changes (e.g. orientation flip or settings change)
        if ret != 0 or w.value != self._buf_width or h.value != self._buf_height:
            try:
                new_w, new_h = self._probe_dimensions()
            except CaptureError:
                return None
            if new_w != self._buf_width or new_h != self._buf_height:
                self._allocate_buffer(new_w, new_h)
            w = ctypes.c_int(self._buf_width)
            h = ctypes.c_int(self._buf_height)
            ret = int(
                self._dll.nemu_capture_display(
                    self._handle,
                    self._active_display_id,
                    self._buf_size,
                    ctypes.byref(w),
                    ctypes.byref(h),
                    self._buf,
                )
            )
            if ret != 0:
                return None

        width = int(w.value)
        height = int(h.value)
        if width <= 0 or height <= 0:
            return None

        # MuMu IPC returns bottom-up RGBA pixels; flip vertically into top-down layout.
        pixels = flip_vertical(self._buf, width, height, 4, copy=self.copy_frame)
        return Frame(
            width=width,
            height=height,
            timestamp_s=time.perf_counter(),
            pixels=pixels,
            pixel_format="rgba",
            metadata={
                "backend": self.name,
                "instance_index": self.instance_index,
                "display_id": self._active_display_id,
                "install_dir": str(self._resolved_install_dir) if self._resolved_install_dir else None,
            },
        )

    def touch_down(self, x: int, y: int, *, finger_id: int | None = None) -> None:
        """Inject low-latency touch-down via MuMu IPC (same interface as MAA MumuExtras)."""
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")
        if finger_id is not None and hasattr(self._dll, "nemu_input_event_finger_touch_down"):
            ret = int(
                self._dll.nemu_input_event_finger_touch_down(
                    self._handle, self._active_display_id, int(finger_id), int(x), int(y)
                )
            )
        else:
            ret = int(
                self._dll.nemu_input_event_touch_down(
                    self._handle, self._active_display_id, int(x), int(y)
                )
            )
        if ret != 0:
            raise CaptureError(f"MuMu touch_down({x}, {y}) failed with code {ret}.")

    def touch_up(self, *, finger_id: int | None = None) -> None:
        """Inject low-latency touch-up via MuMu IPC."""
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")
        if finger_id is not None and hasattr(self._dll, "nemu_input_event_finger_touch_up"):
            ret = int(
                self._dll.nemu_input_event_finger_touch_up(
                    self._handle, self._active_display_id, int(finger_id)
                )
            )
        else:
            ret = int(self._dll.nemu_input_event_touch_up(self._handle, self._active_display_id))
        if ret != 0:
            raise CaptureError(f"MuMu touch_up() failed with code {ret}.")

    def click(self, x: int, y: int, *, hold_s: float = 0.02, finger_id: int | None = None) -> None:
        """Tap native viewport coordinate ``(x, y)`` via MuMu IPC."""
        self.touch_down(x, y, finger_id=finger_id)
        if hold_s > 0:
            time.sleep(hold_s)
        self.touch_up(finger_id=finger_id)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_s: float = 0.15,
        steps: int = 10,
        finger_id: int | None = None,
    ) -> None:
        """Perform a smooth drag/swipe gesture via continuous MuMu IPC touch_down calls."""
        n_steps = max(1, int(steps))
        step_dt = max(0.0, float(duration_s)) / n_steps
        for i in range(n_steps + 1):
            t = i / n_steps
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            self.touch_down(cx, cy, finger_id=finger_id)
            if i < n_steps and step_dt > 0:
                time.sleep(step_dt)
        self.touch_up(finger_id=finger_id)

    def key_down(self, key_code: int) -> None:
        """Send Android KeyEvent key-down via MuMu IPC."""
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")
        ret = int(
            self._dll.nemu_input_event_key_down(
                self._handle, self._active_display_id, int(key_code)
            )
        )
        if ret != 0:
            raise CaptureError(f"MuMu key_down({key_code}) failed with code {ret}.")

    def key_up(self, key_code: int) -> None:
        """Send Android KeyEvent key-up via MuMu IPC."""
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")
        ret = int(
            self._dll.nemu_input_event_key_up(
                self._handle, self._active_display_id, int(key_code)
            )
        )
        if ret != 0:
            raise CaptureError(f"MuMu key_up({key_code}) failed with code {ret}.")

    def stop(self) -> None:
        if self._dll is not None and self._handle > 0:
            try:
                self._dll.nemu_disconnect(self._handle)
            except Exception:
                pass
        self._handle = 0
        self._dll = None
        self._buf = None
        self._buf_width = 0
        self._buf_height = 0
        self._buf_size = 0
        for cookie in self._dll_dir_cookies:
            try:
                cookie.close()
            except Exception:
                pass
        self._dll_dir_cookies.clear()
