"""Windows PC client HWND discovery, Per-Monitor DPI awareness, and client-rect helpers.

Implemented with pure standard-library ``ctypes`` (Win32 ``user32.dll``) so it runs on
Windows without requiring ``pywin32``.
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Sequence

from ark_costruler.types import ARKNIGHTS_WINDOW_TITLES, Rect, Resolution


@dataclass(frozen=True, slots=True)
class PCWindowInfo:
    hwnd: int
    title: str
    pid: int
    client_rect: Rect
    class_name: str = ""

    @property
    def resolution(self) -> Resolution:
        return Resolution(self.client_rect.width, self.client_rect.height)


class PCWindowLocator:
    """Locates the official Arknights PC client window and computes DPI-aware client bounds."""

    def __init__(
        self,
        *,
        title_patterns: Sequence[str] = ARKNIGHTS_WINDOW_TITLES,
        process_names: Sequence[str] = ("Arknights.exe",),
        class_names: Sequence[str] = ("UnityWndClass",),
    ) -> None:
        self.title_patterns = tuple(title_patterns)
        self.process_names = tuple(process_names)
        self.class_names = tuple(class_names)

    @staticmethod
    def ensure_dpi_awareness() -> bool:
        """Enable Per-Monitor v2 DPI awareness on Windows so native pixels aren't virtualized."""
        if sys.platform != "win32":
            return False
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return True
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
                return True
            except Exception:
                return False

    def find_windows(self) -> list[PCWindowInfo]:
        """Enumerate visible top-level windows matching configured title/class filters."""
        if sys.platform != "win32":
            return []

        import ctypes.wintypes as wt

        self.ensure_dpi_awareness()
        user32 = ctypes.windll.user32
        wnd_enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        matches: list[PCWindowInfo] = []

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True

            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value
            if not any(pat.lower() in title.lower() for pat in self.title_patterns):
                return True

            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls_buf, 256)
            cls_name = cls_buf.value

            # Avoid matching browsers/editors whose window title merely mentions Arknights
            if self.class_names and cls_name not in self.class_names:
                return True

            crect = wt.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(crect))
            width = crect.right - crect.left
            height = crect.bottom - crect.top
            if width <= 0 or height <= 0:
                return True

            origin = wt.POINT(0, 0)
            user32.ClientToScreen(hwnd, ctypes.byref(origin))
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

            matches.append(
                PCWindowInfo(
                    hwnd=int(hwnd),
                    title=title,
                    pid=int(pid.value),
                    class_name=cls_name,
                    client_rect=Rect(x=int(origin.x), y=int(origin.y), width=width, height=height),
                )
            )
            return True

        user32.EnumWindows(wnd_enum_proc(_enum_cb), 0)
        return matches

    def find_primary(self) -> PCWindowInfo | None:
        windows = self.find_windows()
        return windows[0] if windows else None


def get_window_monitor_resolution(hwnd: int | None = None) -> Resolution | None:
    """Return the physical pixel resolution of the monitor containing ``hwnd`` (Windows DPI-aware)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes.wintypes as wt

        PCWindowLocator.ensure_dpi_awareness()
        user32 = ctypes.windll.user32

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD),
                ("rcMonitor", wt.RECT),
                ("rcWork", wt.RECT),
                ("dwFlags", wt.DWORD),
            ]

        if hwnd:
            hmon = user32.MonitorFromWindow(wt.HWND(int(hwnd)), wt.DWORD(2))  # MONITOR_DEFAULTTONEAREST
        else:
            hmon = user32.MonitorFromPoint(wt.POINT(0, 0), wt.DWORD(1))  # MONITOR_DEFAULTTOPRIMARY
        if not hmon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return None
        w = int(info.rcMonitor.right - info.rcMonitor.left)
        h = int(info.rcMonitor.bottom - info.rcMonitor.top)
        if w <= 0 or h <= 0:
            return None
        return Resolution(width=w, height=h)
    except Exception:
        return None


PC_NATIVE_RESOLUTIONS: tuple[tuple[int, int], ...] = ((2560, 1440), (1920, 1080))


def format_startup_monitor_guidance(monitor_res: Resolution | None) -> str:
    """Return startup/waiting guidance based on detected monitor resolution."""
    if monitor_res is None or monitor_res.height <= 0:
        return "等待明日方舟..."
    mw, mh = monitor_res.width, monitor_res.height
    if (mw, mh) in PC_NATIVE_RESOLUTIONS:
        return "等待明日方舟 · 请设无边框全屏"
    is_16_9 = abs((mw / mh) - (16.0 / 9.0)) < 0.02
    if not is_16_9:
        return "等待明日方舟 · 异形屏请设1920x1080窗口"
    return "等待明日方舟 · 请设1920x1080窗口"


def format_resolution_guidance(
    frame_res: tuple[int, int],
    native_res: Resolution,
    monitor_res: Resolution | None,
    *,
    unified_pc: bool = False,
) -> str:
    """Return user-facing guidance when captured game size != supported native resolution."""
    fw, fh = frame_res
    nw, nh = native_res.width, native_res.height

    if unified_pc:
        if monitor_res is None or monitor_res.height <= 0:
            return f"{fw}x{fh} 请设无边框全屏或1920x1080窗口"
        mw, mh = monitor_res.width, monitor_res.height
        if (mw, mh) in PC_NATIVE_RESOLUTIONS:
            return f"{fw}x{fh} 请设无边框全屏"
        is_16_9 = abs((mw / mh) - (16.0 / 9.0)) < 0.02
        if not is_16_9:
            return f"{fw}x{fh} 异形屏，请设1920x1080窗口"
        return f"{fw}x{fh} 请设1920x1080窗口"

    if monitor_res is None or monitor_res.height <= 0:
        return f"{fw}x{fh}≠{nw}x{nh} (请设无边框全屏或{nw}x{nh}窗口)"

    mw, mh = monitor_res.width, monitor_res.height
    is_16_9 = abs((mw / mh) - (16.0 / 9.0)) < 0.02

    if is_16_9:
        if mw == nw and mh == nh:
            return f"{fw}x{fh}≠{nw}x{nh} (请设无边框全屏)"
        if mw < nw or mh < nh:
            return f"屏幕{mw}x{mh}，请换1080p版"
        return f"{fw}x{fh}≠{nw}x{nh} (请设{nw}x{nh}窗口)"

    # Non-16:9 / ultrawide / 16:10 display ("异形屏")
    if nw == 1920 and nh == 1080:
        return f"{fw}x{fh} 异形屏，请设1920x1080窗口"
    if mw >= nw and mh >= nh + 40:
        return f"{fw}x{fh} 异形屏，请设{nw}x{nh}窗口"
    return f"{fw}x{fh} 异形屏，请用1080p版设1920x1080窗口"
