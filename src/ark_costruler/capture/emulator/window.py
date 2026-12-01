"""Pure-ctypes Windows helpers to query MuMu 12 window bounds for HUD docking."""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from typing import Sequence

from ark_costruler.capture.emulator.mumu import MuMuCaptureBackend
from ark_costruler.types import Rect

GA_ROOT = 2
DWMWA_CLOAKED = 14
MONITORINFOF_PRIMARY = 0x00000001
OFFSCREEN_SENTINEL = -10000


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


def get_monitor_work_areas() -> list[Rect]:
    """Return the visible work-area ``Rect`` of each active display monitor on Windows.

    The primary monitor (``MONITORINFOF_PRIMARY``) is placed first in the returned list.
    """
    if sys.platform != "win32":
        return []
    import ctypes.wintypes as wt

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("rcMonitor", wt.RECT),
            ("rcWork", wt.RECT),
            ("dwFlags", wt.DWORD),
        ]

    user32 = ctypes.windll.user32
    primary: list[Rect] = []
    others: list[Rect] = []

    mon_enum_proc = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        wt.HMONITOR,
        wt.HDC,
        ctypes.POINTER(wt.RECT),
        wt.LPARAM,
    )

    def _cb(hmon: int, _hdc: int, _lprect: object, _lparam: int) -> bool:
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if user32.GetMonitorInfoW(wt.HMONITOR(hmon), ctypes.byref(info)):
            r = info.rcWork
            w = int(r.right - r.left)
            h = int(r.bottom - r.top)
            if w > 0 and h > 0:
                rect = Rect(x=int(r.left), y=int(r.top), width=w, height=h)
                if info.dwFlags & MONITORINFOF_PRIMARY:
                    primary.append(rect)
                else:
                    others.append(rect)
        return True

    try:
        user32.EnumDisplayMonitors(None, None, mon_enum_proc(_cb), 0)
    except Exception:
        pass

    areas = primary + others
    if areas:
        return areas

    try:
        sw = int(user32.GetSystemMetrics(0))
        sh = int(user32.GetSystemMetrics(1))
        if sw > 0 and sh > 0:
            return [Rect(x=0, y=0, width=sw, height=sh)]
    except Exception:
        pass
    return []


def rect_intersects_any(
    rect: Rect,
    bounds_list: Sequence[Rect],
    *,
    min_overlap: int = 32,
) -> bool:
    """Return True if ``rect`` overlaps any monitor rect by at least ``min_overlap`` px."""
    if not bounds_list:
        return True
    req_w = min(min_overlap, max(1, rect.width))
    req_h = min(min_overlap, max(1, rect.height))
    for area in bounds_list:
        ox = min(rect.right, area.right) - max(rect.x, area.x)
        oy = min(rect.bottom, area.bottom) - max(rect.y, area.y)
        if ox >= req_w and oy >= req_h:
            return True
    return False


def clamp_overlay_position(
    x: int,
    y: int,
    overlay_width: int,
    overlay_height: int,
    work_areas: Sequence[Rect],
    *,
    fallback_margin: int = 48,
) -> tuple[int, int]:
    """Clamp top-left ``(x, y)`` so the overlay stays completely inside a visible monitor.

    If ``(x, y)`` is a minimized sentinel (e.g. ``-32000``) or has no overlap with any
    monitor work area, places the overlay cleanly near the primary monitor's top-left.
    """
    ow = max(1, int(overlay_width))
    oh = max(1, int(overlay_height))
    if not work_areas:
        if x <= OFFSCREEN_SENTINEL or y <= OFFSCREEN_SENTINEL:
            return (fallback_margin, fallback_margin)
        return (max(0, int(x)), max(0, int(y)))

    primary = work_areas[0]
    if x <= OFFSCREEN_SENTINEL or y <= OFFSCREEN_SENTINEL:
        target = primary
        cx = target.x + fallback_margin
        cy = target.y + fallback_margin
        max_x = max(target.x, target.right - ow)
        max_y = max(target.y, target.bottom - oh)
        return (min(max(cx, target.x), max_x), min(max(cy, target.y), max_y))

    # Pick monitor containing overlay center; otherwise pick monitor with largest overlap
    mid_x = int(x) + ow // 2
    mid_y = int(y) + oh // 2
    chosen: Rect | None = None
    for area in work_areas:
        if area.x <= mid_x < area.right and area.y <= mid_y < area.bottom:
            chosen = area
            break

    if chosen is None:
        candidate = Rect(x=int(x), y=int(y), width=ow, height=oh)
        best_area = 0
        for area in work_areas:
            ox = min(candidate.right, area.right) - max(candidate.x, area.x)
            oy = min(candidate.bottom, area.bottom) - max(candidate.y, area.y)
            if ox > 0 and oy > 0 and (ox * oy) > best_area:
                best_area = ox * oy
                chosen = area

    if chosen is None:
        # Completely off-screen -> recover to primary monitor top-left
        target = primary
        cx = target.x + fallback_margin
        cy = target.y + fallback_margin
        max_x = max(target.x, target.right - ow)
        max_y = max(target.y, target.bottom - oh)
        return (min(max(cx, target.x), max_x), min(max(cy, target.y), max_y))

    max_x = max(chosen.x, chosen.right - ow)
    max_y = max(chosen.y, chosen.bottom - oh)
    clamped_x = min(max(int(x), chosen.x), max_x)
    clamped_y = min(max(int(y), chosen.y), max_y)
    return (clamped_x, clamped_y)


def _is_hwnd_cloaked(hwnd: int) -> bool:
    """Return True if a top-level HWND is DWM-cloaked (e.g. on another virtual desktop)."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        cloaked = ctypes.c_int(0)
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def get_hwnd_screen_rect(
    hwnd: int | None,
    *,
    min_width: int = 120,
    min_height: int = 80,
    work_areas: Sequence[Rect] | None = None,
) -> Rect | None:
    """Return the screen-space bounding ``Rect`` of a valid, visible, non-minimized HWND."""
    if sys.platform != "win32" or not hwnd:
        return None
    import ctypes.wintypes as wt

    user32 = ctypes.windll.user32
    h = ctypes.c_void_p(int(hwnd))
    if not user32.IsWindow(h) or not user32.IsWindowVisible(h) or user32.IsIconic(h):
        return None

    # Child windows (such as MuMu's render_wnd) report IsIconic == False even when their
    # top-level owner window is minimized or cloaked; always verify the root ancestor too.
    try:
        user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user32.GetAncestor.restype = ctypes.c_void_p
        root_hwnd = int(user32.GetAncestor(h, GA_ROOT) or 0)
    except Exception:
        root_hwnd = 0
    if root_hwnd and root_hwnd != int(hwnd):
        rh = ctypes.c_void_p(root_hwnd)
        if not user32.IsWindowVisible(rh) or user32.IsIconic(rh) or _is_hwnd_cloaked(root_hwnd):
            return None
    elif _is_hwnd_cloaked(int(hwnd)):
        return None

    wrect = wt.RECT()
    if not user32.GetWindowRect(h, ctypes.byref(wrect)):
        return None
    left, top = int(wrect.left), int(wrect.top)
    width = int(wrect.right - wrect.left)
    height = int(wrect.bottom - wrect.top)
    if width < min_width or height < min_height:
        return None
    if left <= OFFSCREEN_SENTINEL or top <= OFFSCREEN_SENTINEL:
        return None

    rect = Rect(x=left, y=top, width=width, height=height)
    areas = get_monitor_work_areas() if work_areas is None else work_areas
    if areas and not rect_intersects_any(rect, areas):
        return None
    return rect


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
    work_areas = get_monitor_work_areas()
    main_rect = get_hwnd_screen_rect(main_hwnd, work_areas=work_areas)
    render_rect = get_hwnd_screen_rect(render_hwnd, work_areas=work_areas)
    # Prefer render_wnd only when its bounds are plausible relative to main_wnd (or main_wnd is absent).
    rect = render_rect or main_rect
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
    work_areas: Sequence[Rect] | None = None,
) -> tuple[int, int]:
    """Compute top-left ``(x, y)`` to dock an overlay cleanly inside ``target_rect``."""
    if corner == "top_left":
        x, y = target_rect.x + margin_x, target_rect.y + margin_y
    elif corner == "bottom_left":
        x, y = target_rect.x + margin_x, target_rect.bottom - overlay_height - margin_y
    elif corner == "bottom_right":
        x, y = (
            target_rect.right - overlay_width - margin_x,
            target_rect.bottom - overlay_height - margin_y,
        )
    else:
        # Default: top_right (just below/beside MuMu top HUD without covering seal bar or pause button)
        x, y = target_rect.right - overlay_width - margin_x, target_rect.y + margin_y

    if work_areas is not None:
        return clamp_overlay_position(x, y, overlay_width, overlay_height, work_areas)
    return (max(0, x), max(0, y))
