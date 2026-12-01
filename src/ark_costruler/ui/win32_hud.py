"""Pure-ctypes Win32 HUD helpers: click-through (WS_EX_TRANSPARENT), topmost guard, global hotkeys."""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import Callable

# Win32 window style constants
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SW_SHOWNOACTIVATE = 4

# Win32 RegisterHotKey modifier & VK constants
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

VK_LEFT = 0x25
VK_RIGHT = 0x27


def _set_window_pos(hwnd: int, flags: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        user32.SetWindowPos.restype = ctypes.c_bool
        return bool(
            user32.SetWindowPos(
                ctypes.c_void_p(int(hwnd)),
                ctypes.c_void_p(HWND_TOPMOST),
                0,
                0,
                0,
                0,
                int(flags),
            )
        )
    except Exception:
        return False


def get_tk_root_hwnd(tk_root: object) -> int:
    """Resolve the outer native Win32 HWND for a Tk ``overrideredirect(True)`` window."""
    if sys.platform != "win32":
        return 0
    try:
        frame_hex = tk_root.wm_frame()  # type: ignore[attr-defined]
        if frame_hex and frame_hex != "0x0":
            return int(frame_hex, 16)
    except Exception:
        pass
    try:
        wid = int(tk_root.winfo_id())  # type: ignore[attr-defined]
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        parent = int(user32.GetParent(ctypes.c_void_p(wid)) or 0)
        return parent if parent else wid
    except Exception:
        return 0


def set_window_click_through(hwnd: int, enabled: bool) -> bool:
    """Toggle ``WS_EX_TRANSPARENT`` on a Windows HWND so mouse clicks pass through cleanly."""
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    is_64 = sys.maxsize > 2**32
    get_long = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
    set_long = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
    get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_long.restype = ctypes.c_ssize_t
    set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    set_long.restype = ctypes.c_ssize_t

    style = int(get_long(ctypes.c_void_p(hwnd), GWL_EXSTYLE))
    if enabled:
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
    else:
        new_style = (style | WS_EX_LAYERED | WS_EX_TOOLWINDOW) & ~WS_EX_TRANSPARENT
    set_long(ctypes.c_void_p(hwnd), GWL_EXSTYLE, new_style)
    return _set_window_pos(
        hwnd,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED | SWP_SHOWWINDOW,
    )


def show_window_topmost(hwnd: int) -> bool:
    """Ensure a Win32 HUD window is shown and placed in the topmost band without stealing focus."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_bool
        user32.ShowWindow(ctypes.c_void_p(int(hwnd)), SW_SHOWNOACTIVATE)
    except Exception:
        pass
    return _set_window_pos(hwnd, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)


def reinforce_topmost(hwnd: int) -> bool:
    """Gently re-assert ``HWND_TOPMOST`` without stealing focus from MuMu 12."""
    return _set_window_pos(hwnd, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


class GlobalHotkeyManager:
    """Pure-ctypes Win32 ``RegisterHotKey`` listener running on a daemon thread.

    Allows controlling the floating HUD (toggle click-through, lap, reset, +/-1f)
    even while MuMu 12 has foreground focus or the HUD is click-through.
    """

    def __init__(self, bindings: dict[str, tuple[int, int, Callable[[], None]]]) -> None:
        """``bindings`` maps logical action name -> ``(modifiers, vk_code, callback)``."""
        self._bindings = dict(bindings)
        self._thread: threading.Thread | None = None
        self._win_tid: int = 0
        self._ready = threading.Event()
        self._registered_names: list[str] = []

    @property
    def registered_names(self) -> tuple[str, ...]:
        return tuple(self._registered_names)

    def start(self) -> None:
        if sys.platform != "win32" or not self._bindings:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="ark-costruler-hotkeys",
            daemon=True,
        )
        self._thread.start()
        self._ready.wait(timeout=1.0)

    def _run_loop(self) -> None:
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._win_tid = int(kernel32.GetCurrentThreadId())

        # Ensure thread message queue exists before RegisterHotKey / PostThreadMessageW
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        id_to_cb: dict[int, Callable[[], None]] = {}
        reg_names: list[str] = []
        for idx, (name, (mods, vk, cb)) in enumerate(self._bindings.items(), start=1):
            if user32.RegisterHotKey(None, idx, mods | MOD_NOREPEAT, vk):
                id_to_cb[idx] = cb
                reg_names.append(name)

        self._registered_names = reg_names
        self._ready.set()

        try:
            while True:
                ret = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    cb = id_to_cb.get(int(msg.wParam))
                    if cb is not None:
                        try:
                            cb()
                        except Exception:
                            pass
        finally:
            for hk_id in id_to_cb:
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
            self._win_tid = 0

    def stop(self) -> None:
        if sys.platform != "win32":
            return
        tid = self._win_tid
        if tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
