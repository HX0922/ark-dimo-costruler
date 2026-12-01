"""Windows PC client HWND discovery, Per-Monitor DPI awareness, and client-rect helpers.

Implemented with pure standard-library ``ctypes`` (Win32 ``user32.dll``) so it runs on
Windows without requiring ``pywin32``.
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Sequence

from ark_costruler.types import Rect, Resolution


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
        title_patterns: Sequence[str] = ("明日方舟", "Arknights"),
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
