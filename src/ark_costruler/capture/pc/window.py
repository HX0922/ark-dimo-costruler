"""Windows PC client HWND discovery, Per-Monitor DPI awareness, and client-rect helpers."""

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
    ) -> None:
        self.title_patterns = tuple(title_patterns)
        self.process_names = tuple(process_names)

    @staticmethod
    def ensure_dpi_awareness() -> bool:
        """Enable Per-Monitor v2 DPI awareness on Windows so 2560x1440 isn't virtualized."""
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
        """Enumerate visible top-level windows matching configured title patterns."""
        if sys.platform != "win32":
            return []

        self.ensure_dpi_awareness()
        try:
            import win32gui  # type: ignore[import-not-found]
            import win32process  # type: ignore[import-not-found]
        except ImportError:
            return []

        matches: list[PCWindowInfo] = []

        def _enum_cb(hwnd: int, _extra: object) -> bool:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd) or ""
            if not any(pat.lower() in title.lower() for pat in self.title_patterns):
                return True
            left, top, right, bottom = win32gui.GetClientRect(hwnd)
            width = right - left
            height = bottom - top
            if width <= 0 or height <= 0:
                return True
            screen_left, screen_top = win32gui.ClientToScreen(hwnd, (0, 0))
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            matches.append(
                PCWindowInfo(
                    hwnd=hwnd,
                    title=title,
                    pid=int(pid),
                    client_rect=Rect(x=screen_left, y=screen_top, width=width, height=height),
                )
            )
            return True

        win32gui.EnumWindows(_enum_cb, None)
        return matches

    def find_primary(self) -> PCWindowInfo | None:
        windows = self.find_windows()
        return windows[0] if windows else None
