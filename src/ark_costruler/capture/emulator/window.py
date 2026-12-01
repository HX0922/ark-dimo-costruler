"""Pure-ctypes Windows helpers to query MuMu 12 window bounds for HUD docking."""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass

from ark_costruler.capture.emulator.mumu import MuMuCaptureBackend
from ark_costruler.types import Rect


@dataclass(frozen=True, slots=True)
class EmulatorWindowBounds:
    """Screen-space bounds of a running emulator window."""

    main_hwnd: int | None
    render_hwnd: int | None
    rect: Rect


def ensure_windows_dpi_awareness() -> bool:
    """Enable Per-Monitor v2 DPI awareness on Windows for crisp HUD text & accurate rects."""
    if sys.platform != "win32":
        return False
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return True
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return True
        except Exception:
            return False


def get_hwnd_screen_rect(hwnd: int | None) -> Rect | None:
    """Return the screen-space bounding ``Rect`` of a valid visible Windows HWND."""
    if sys.platform != "win32" or not hwnd:
        return None
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return None
    wrect = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(wrect)):
        return None
    width = int(wrect.right - wrect.left)
    height = int(wrect.bottom - wrect.top)
    if width <= 0 or height <= 0:
        return None
    return Rect(x=int(wrect.left), y=int(wrect.top), width=width, height=height)


def _find_visible_hwnd_by_pid(target_pid: int) -> tuple[int, Rect] | None:
    """Fallback Win32 EnumWindows search for the largest visible window owned by ``target_pid``."""
    if sys.platform != "win32" or target_pid <= 0:
        return None
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    wnd_enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    best: tuple[int, Rect] | None = None
    best_area = 0

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal best, best_area
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) != target_pid:
            return True
        rect = get_hwnd_screen_rect(int(hwnd))
        if rect is None:
            return True
        area = rect.width * rect.height
        if area > best_area:
            best_area = area
            best = (int(hwnd), rect)
        return True

    user32.EnumWindows(wnd_enum_proc(_cb), 0)
    return best


def find_mumu_window_bounds(
    *,
    instance_index: int = 0,
    install_dir: str | None = None,
) -> EmulatorWindowBounds | None:
    """Locate the screen-space window rectangle of a running MuMu 12 instance."""
    if sys.platform != "win32":
        return None
    ensure_windows_dpi_awareness()
    targets = MuMuCaptureBackend.discover_targets(install_dir=install_dir)
    chosen = None
    for t in targets:
        if int(t.extra.get("instance_index", -1)) == int(instance_index):
            chosen = t
            break
    if chosen is None and targets:
        chosen = targets[0]
    if chosen is None:
        return None

    render_hwnd = chosen.extra.get("render_wnd")
    main_hwnd = chosen.extra.get("main_wnd")
    rect = get_hwnd_screen_rect(render_hwnd) or get_hwnd_screen_rect(main_hwnd)
    if rect is None:
        pid = chosen.extra.get("pid")
        if pid:
            found = _find_visible_hwnd_by_pid(int(pid))
            if found is not None:
                main_hwnd, rect = found
    if rect is None:
        return None
    return EmulatorWindowBounds(main_hwnd=main_hwnd, render_hwnd=render_hwnd, rect=rect)


def compute_dock_position(
    target_rect: Rect,
    overlay_width: int,
    overlay_height: int,
    *,
    corner: str = "top_right",
    margin_x: int = 16,
    margin_y: int = 16,
) -> tuple[int, int]:
    """Compute top-left ``(x, y)`` to dock an overlay cleanly inside ``target_rect``."""
    if corner == "top_left":
        return (target_rect.x + margin_x, target_rect.y + margin_y)
    if corner == "bottom_left":
        return (target_rect.x + margin_x, max(0, target_rect.bottom - overlay_height - margin_y))
    if corner == "bottom_right":
        return (
            max(0, target_rect.right - overlay_width - margin_x),
            max(0, target_rect.bottom - overlay_height - margin_y),
        )
    # Default: top_right (just below/beside MuMu top HUD without covering seal bar or pause button)
    return (max(0, target_rect.right - overlay_width - margin_x), target_rect.y + margin_y)
