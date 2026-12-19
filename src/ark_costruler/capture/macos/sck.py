"""macOS native ScreenCaptureKit per-window capture backend via ``libark_sck.dylib``."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.types import Frame, PlatformKind, Resolution, TargetInfo

ARK_SCK_OK = 0
ARK_SCK_NO_FRAME = 1
ARK_SCK_ERR_GENERIC = -1
ARK_SCK_ERR_BUFFER_TOO_SMALL = -2
ARK_SCK_ERR_PERMISSION = -3
ARK_SCK_ERR_WINDOW_NOT_FOUND = -4
ARK_SCK_ERR_STREAM_STOPPED = -5
ARK_SCK_ERR_TIMEOUT = -6

DEFAULT_TITLE_PATTERNS: tuple[str, ...] = (
    "明日方舟",
    "Arknights",
    "アークナイツ",
    "MuMu",
    "PlayCover",
)
DEFAULT_APP_PATTERNS: tuple[str, ...] = (
    "mumu",
    "nemux",
    "playcover",
    "arknights",
    "明日方舟",
    "アークナイツ",
    "bluestacks",
)


@dataclass(frozen=True, slots=True)
class SckWindowInfo:
    """Metadata for a macOS ``SCWindow`` reported by ``ark_sck_list_windows``."""

    window_id: int
    pid: int
    app_name: str
    bundle_id: str
    title: str
    x: int
    y: int
    width: int
    height: int
    pixel_width: int
    pixel_height: int
    scale: float
    on_screen: bool

    @property
    def pixel_resolution(self) -> Resolution:
        return Resolution(max(1, self.pixel_width), max(1, self.pixel_height))


def find_sck_dylib(explicit_path: str | Path | None = None) -> Path | None:
    """Locate compiled ``libark_sck.dylib`` across env vars, frozen ``.app``, and repo paths."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))

    env_path = os.environ.get("ARK_SCK_DYLIB")
    if env_path:
        candidates.append(Path(env_path))

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.extend(
            [
                mp / "native" / "macos" / "libark_sck.dylib",
                mp / "libark_sck.dylib",
            ]
        )

    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend(
            [
                exe_dir / "native" / "macos" / "libark_sck.dylib",
                exe_dir.parent / "Frameworks" / "native" / "macos" / "libark_sck.dylib",
                exe_dir.parent / "Frameworks" / "libark_sck.dylib",
                exe_dir.parent / "Resources" / "native" / "macos" / "libark_sck.dylib",
            ]
        )

    here = Path(__file__).resolve()
    repo_root = here.parents[4] if len(here.parents) > 4 else here.parent
    candidates.extend(
        [
            here.parent / "libark_sck.dylib",
            repo_root / "build" / "macos" / "libark_sck.dylib",
            repo_root / "native" / "macos" / "libark_sck.dylib",
        ]
    )

    for path in candidates:
        if path.is_file():
            return path
    return None


def _bind_sck_signatures(lib: Any) -> None:
    if not isinstance(lib, ctypes.CDLL):
        return

    lib.ark_sck_preflight_permission.argtypes = []
    lib.ark_sck_preflight_permission.restype = ctypes.c_int

    lib.ark_sck_request_permission.argtypes = []
    lib.ark_sck_request_permission.restype = ctypes.c_int

    lib.ark_sck_list_windows.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.ark_sck_list_windows.restype = ctypes.c_int

    lib.ark_sck_start_window.argtypes = [
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.ark_sck_start_window.restype = ctypes.c_void_p

    lib.ark_sck_grab_frame.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_double),
    ]
    lib.ark_sck_grab_frame.restype = ctypes.c_int

    lib.ark_sck_stop.argtypes = [ctypes.c_void_p]
    lib.ark_sck_stop.restype = None


def parse_sck_windows_json(raw_json: str) -> list[SckWindowInfo]:
    """Parse UTF-8 JSON emitted by ``ark_sck_list_windows``."""
    text = raw_json.strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []

    out: list[SckWindowInfo] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            wid = int(item["window_id"])
            if wid <= 0:
                continue
            w = int(item.get("width", 0))
            h = int(item.get("height", 0))
            pw = int(item.get("pixel_width", w))
            ph = int(item.get("pixel_height", h))
            out.append(
                SckWindowInfo(
                    window_id=wid,
                    pid=int(item.get("pid", 0)),
                    app_name=str(item.get("app_name") or ""),
                    bundle_id=str(item.get("bundle_id") or ""),
                    title=str(item.get("title") or ""),
                    x=int(item.get("x", 0)),
                    y=int(item.get("y", 0)),
                    width=w,
                    height=h,
                    pixel_width=pw,
                    pixel_height=ph,
                    scale=float(item.get("scale", 1.0)),
                    on_screen=bool(item.get("on_screen", True)),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


def select_target_window(
    windows: Sequence[SckWindowInfo],
    *,
    window_id: int | None = None,
    title_patterns: Sequence[str] = DEFAULT_TITLE_PATTERNS,
    app_patterns: Sequence[str] = DEFAULT_APP_PATTERNS,
    exclude_pid: int | None = None,
) -> SckWindowInfo | None:
    """Choose the best matching Arknights / MuMuPlayer Pro / PlayCover macOS window."""
    if window_id is not None:
        for win in windows:
            if win.window_id == int(window_id):
                return win
        return None

    title_keys = tuple(p.lower() for p in title_patterns if p)
    app_keys = tuple(p.lower() for p in app_patterns if p)

    scored: list[tuple[int, int, SckWindowInfo]] = []
    for win in windows:
        if exclude_pid is not None and win.pid == exclude_pid:
            continue
        if win.width < 320 or win.height < 200:
            continue

        title_l = win.title.lower()
        app_l = win.app_name.lower()
        bundle_l = win.bundle_id.lower()

        score = 0
        if any(k in title_l for k in ("明日方舟", "arknights", "アークナイツ")):
            score += 120
        elif any(k in title_l for k in title_keys):
            score += 70

        if any(k in app_l or k in bundle_l for k in ("arknights", "明日方舟", "アークナイツ", "playcover")):
            score += 90
        elif any(k in app_l or k in bundle_l for k in app_keys):
            score += 65

        if score <= 0:
            continue

        if win.on_screen:
            score += 15
        if (win.pixel_width, win.pixel_height) in ((2560, 1440), (1920, 1080)):
            score += 20
        elif win.pixel_width in (2560, 1920):
            score += 10

        area = win.pixel_width * win.pixel_height
        scored.append((score, area, win))

    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2]


def compute_titlebar_crop(
    width: int,
    height: int,
    *,
    crop_top_px: int | None = None,
    auto_crop_titlebar: bool = True,
) -> int:
    """Compute top-row pixel crop to strip a macOS window titlebar when windowed.

    A 1280x720 content window on a 2x Retina display (2560x1440 pixels) with a 28pt
    macOS titlebar captures as 2560x1496 pixels. Cropping the top 56 rows restores
    exact pixel-locked 2560x1440 client coordinates for OrangeClock without resampling.
    """
    if crop_top_px is not None:
        return max(0, min(int(crop_top_px), max(0, height - 1)))
    if not auto_crop_titlebar:
        return 0
    if width == 2560 and 1440 < height <= 1560:
        return height - 1440
    if width == 1920 and 1080 < height <= 1200:
        return height - 1080
    return 0


class ScreenCaptureKitBackend(CaptureBackend):
    """High-FPS macOS ScreenCaptureKit per-window capture backend (macOS 12.3+).

    Uses a lightweight native Objective-C helper (``libark_sck.dylib``) loaded via pure
    ``ctypes`` to capture lossless 32-bit BGRA frames from individual windows
    (MuMuPlayer Pro, PlayCover, Arknights, etc.) at 60-120 FPS even underneath floating HUDs.
    """

    name = "sck"
    platform = PlatformKind.EMULATOR
    active_mode_label = "sck"

    def __init__(
        self,
        *,
        window_id: int | None = None,
        title_patterns: Sequence[str] = DEFAULT_TITLE_PATTERNS,
        app_patterns: Sequence[str] = DEFAULT_APP_PATTERNS,
        target_fps: int = 60,
        out_width: int = 0,
        out_height: int = 0,
        crop_top_px: int | None = None,
        auto_crop_titlebar: bool = True,
        copy_frame: bool = False,
        dylib_path: str | Path | None = None,
        dll_loader: Callable[[Path], Any] | None = None,
    ) -> None:
        self.window_id = window_id
        self.title_patterns = tuple(title_patterns)
        self.app_patterns = tuple(app_patterns)
        self.target_fps = max(1, min(120, int(target_fps)))
        self.out_width = max(0, int(out_width))
        self.out_height = max(0, int(out_height))
        self.crop_top_px = crop_top_px
        self.auto_crop_titlebar = bool(auto_crop_titlebar)
        self.copy_frame = bool(copy_frame)
        self.dylib_path = Path(dylib_path) if dylib_path else None
        self._dll_loader = dll_loader

        self._lib: Any = None
        self._handle: int = 0
        self._window: SckWindowInfo | None = None
        self._buf: Any = None
        self._buf_cap: int = 0
        self._last_seq: int = 0
        self._np: Any = None
        try:
            import numpy as np

            self._np = np
        except ImportError:
            self._np = None

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "darwin":
            return False, "macOS ScreenCaptureKit capture requires macOS 12.3+ (darwin)."
        dylib = find_sck_dylib()
        if dylib is None:
            return (
                False,
                "libark_sck.dylib not built yet (run `python scripts/build_macos_sck.py`).",
            )
        return True, f"macOS ScreenCaptureKit helper available ({dylib})."

    @classmethod
    def _load_library(
        cls,
        *,
        dylib_path: Path | None = None,
        dll_loader: Callable[[Path], Any] | None = None,
    ) -> Any:
        if dll_loader is not None:
            return dll_loader(dylib_path or Path("libark_sck.dylib"))
        resolved = find_sck_dylib(dylib_path)
        if resolved is None:
            raise CaptureError(
                "libark_sck.dylib not found. Build it on macOS with `python scripts/build_macos_sck.py`."
            )
        lib = ctypes.CDLL(str(resolved))
        _bind_sck_signatures(lib)
        return lib

    @classmethod
    def list_windows(
        cls,
        *,
        dylib_path: Path | None = None,
        dll_loader: Callable[[Path], Any] | None = None,
        request_permission: bool = False,
    ) -> list[SckWindowInfo]:
        lib = cls._load_library(dylib_path=dylib_path, dll_loader=dll_loader)
        if int(lib.ark_sck_preflight_permission()) == 0:
            if request_permission:
                lib.ark_sck_request_permission()
            raise CaptureError(
                "macOS 录屏权限未开启：请前往「系统设置 → 隐私与安全性 → 录屏与系统录音」勾选本应用后重启。"
            )

        cap = 65536
        for _ in range(3):
            buf = ctypes.create_string_buffer(cap)
            out_len = ctypes.c_int(0)
            rc = int(lib.ark_sck_list_windows(buf, cap, ctypes.byref(out_len)))
            if rc == ARK_SCK_OK:
                raw = buf.value.decode("utf-8", errors="replace")
                return parse_sck_windows_json(raw)
            if rc == ARK_SCK_ERR_BUFFER_TOO_SMALL and out_len.value > cap:
                cap = int(out_len.value) + 1024
                continue
            if rc == ARK_SCK_ERR_PERMISSION:
                raise CaptureError(
                    "macOS 录屏权限被拒绝：请在系统设置中授予录屏权限后重启应用。"
                )
            raise CaptureError(f"ark_sck_list_windows failed with code {rc}.")
        raise CaptureError("ark_sck_list_windows exceeded buffer retry limit.")

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        if sys.platform != "darwin":
            return []
        if find_sck_dylib() is None:
            return []
        try:
            windows = cls.list_windows(request_permission=False)
        except CaptureError:
            return []

        own_pid = os.getpid()
        targets: list[TargetInfo] = []
        for win in windows:
            if win.pid == own_pid or win.width < 320 or win.height < 200:
                continue
            label = win.title or win.app_name or f"Window {win.window_id}"
            targets.append(
                TargetInfo(
                    target_id=f"sck:{win.window_id}",
                    title=f"{win.app_name}: {label} ({win.pixel_width}x{win.pixel_height})",
                    platform=cls.platform,
                    backend_name=cls.name,
                    resolution=win.pixel_resolution,
                    extra={
                        "window_id": win.window_id,
                        "pid": win.pid,
                        "app_name": win.app_name,
                        "bundle_id": win.bundle_id,
                        "scale": win.scale,
                    },
                )
            )
        return targets

    def _ensure_buffer(self, byte_size: int) -> None:
        if self._buf is None or self._buf_cap < byte_size:
            self._buf = (ctypes.c_ubyte * byte_size)()
            self._buf_cap = byte_size

    def start(self) -> None:
        if self._dll_loader is None and sys.platform != "darwin":
            raise CaptureError("ScreenCaptureKitBackend requires macOS 12.3+ (darwin).")

        if self._handle:
            self.stop()

        lib = self._load_library(dylib_path=self.dylib_path, dll_loader=self._dll_loader)
        self._lib = lib

        windows = self.list_windows(
            dylib_path=self.dylib_path,
            dll_loader=self._dll_loader,
            request_permission=True,
        )
        chosen = select_target_window(
            windows,
            window_id=self.window_id,
            title_patterns=self.title_patterns,
            app_patterns=self.app_patterns,
            exclude_pid=os.getpid(),
        )
        if chosen is None:
            raise CaptureError(
                "未找到可捕获的明日方舟 / MuMuPlayer Pro / PlayCover 窗口，请确认游戏窗口已打开。"
            )

        err = ctypes.c_int(0)
        handle = lib.ark_sck_start_window(
            ctypes.c_uint32(chosen.window_id),
            ctypes.c_int(self.target_fps),
            ctypes.c_int(self.out_width),
            ctypes.c_int(self.out_height),
            ctypes.byref(err),
        )
        handle_int = int(handle or 0)
        if handle_int == 0:
            code = int(err.value)
            if code == ARK_SCK_ERR_PERMISSION:
                raise CaptureError("macOS 录屏权限未开启，无法启动 ScreenCaptureKit 流。")
            if code == ARK_SCK_ERR_WINDOW_NOT_FOUND:
                raise CaptureError(f"目标窗口 window_id={chosen.window_id} 已关闭或不可见。")
            raise CaptureError(
                f"ScreenCaptureKit 启动失败 (window_id={chosen.window_id}, err={code})."
            )

        self._handle = handle_int
        self._window = chosen
        self._last_seq = 0
        init_w = self.out_width or max(1, chosen.pixel_width)
        init_h = self.out_height or max(1, chosen.pixel_height)
        self._ensure_buffer(init_w * init_h * 4)

    def grab_frame(self) -> Frame | None:
        if self._lib is None or not self._handle:
            raise CaptureError("ScreenCaptureKitBackend is not started.")

        out_w = ctypes.c_int(0)
        out_h = ctypes.c_int(0)
        out_seq = ctypes.c_uint64(0)
        out_ts = ctypes.c_double(0.0)

        for _ in range(2):
            rc = int(
                self._lib.ark_sck_grab_frame(
                    ctypes.c_void_p(self._handle),
                    self._buf,
                    ctypes.c_int(self._buf_cap),
                    ctypes.byref(out_w),
                    ctypes.byref(out_h),
                    ctypes.byref(out_seq),
                    ctypes.byref(out_ts),
                )
            )
            if rc == ARK_SCK_OK:
                break
            if rc == ARK_SCK_NO_FRAME:
                return None
            if rc == ARK_SCK_ERR_BUFFER_TOO_SMALL and out_w.value > 0 and out_h.value > 0:
                self._ensure_buffer(int(out_w.value) * int(out_h.value) * 4)
                continue
            if rc == ARK_SCK_ERR_STREAM_STOPPED:
                self.stop()
                raise CaptureError("ScreenCaptureKit capture stream stopped (window closed).")
            raise CaptureError(f"ark_sck_grab_frame failed with code {rc}.")
        else:
            return None

        width = int(out_w.value)
        height = int(out_h.value)
        if width <= 0 or height <= 0:
            return None

        self._last_seq = int(out_seq.value)
        crop_top = compute_titlebar_crop(
            width,
            height,
            crop_top_px=self.crop_top_px,
            auto_crop_titlebar=self.auto_crop_titlebar,
        )
        eff_height = height - crop_top
        total_bytes = width * height * 4
        start_offset = crop_top * width * 4

        if self._np is not None:
            arr = self._np.ctypeslib.as_array(self._buf)[:total_bytes].reshape((height, width, 4))
            if crop_top > 0:
                arr = arr[crop_top:, :, :]
            pixels: Any = arr.copy() if self.copy_frame else arr
        else:
            raw_view = memoryview(self._buf).cast("B")[start_offset:total_bytes]
            pixels = bytes(raw_view) if self.copy_frame else raw_view

        ts_s = float(out_ts.value) if out_ts.value > 0.0 else time.perf_counter()
        return Frame(
            width=width,
            height=eff_height,
            timestamp_s=ts_s,
            pixels=pixels,
            pixel_format="bgra",
            metadata={
                "backend": self.name,
                "capture_mode": "sck",
                "window_id": self._window.window_id if self._window else self.window_id,
                "frame_seq": self._last_seq,
                "crop_top_px": crop_top,
            },
        )

    def stop(self) -> None:
        if self._lib is not None and self._handle:
            try:
                self._lib.ark_sck_stop(ctypes.c_void_p(self._handle))
            except Exception:
                pass
        self._handle = 0
        self._window = None
        self._buf = None
        self._buf_cap = 0

    def __del__(self) -> None:
        try:
            self.stop()
        except Exception:
            pass
