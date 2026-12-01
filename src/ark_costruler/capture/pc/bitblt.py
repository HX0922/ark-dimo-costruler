"""Zero-dependency Win32 PrintWindow / BitBlt capture backend for official PC client."""

from __future__ import annotations

import ctypes
import sys
import time
from typing import Any, Sequence

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.pc.window import PCWindowInfo, PCWindowLocator
from ark_costruler.types import Frame, PlatformKind, TargetInfo

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0


class BitBltCaptureBackend(CaptureBackend):
    """Pure-``ctypes`` Win32 ``PrintWindow(PW_CLIENTONLY | PW_RENDERFULLCONTENT)`` backend.

    Works out of the box on Windows without ``pywin32`` or ``dxcam``, capturing the Arknights
    PC client area directly even underneath transparent HUD overlays.
    """

    name = "bitblt"
    platform = PlatformKind.PC

    def __init__(
        self,
        *,
        hwnd: int | None = None,
        title_patterns: Sequence[str] = ("明日方舟", "Arknights"),
        process_names: Sequence[str] = ("Arknights.exe",),
    ) -> None:
        self.hwnd = hwnd
        self.locator = PCWindowLocator(
            title_patterns=title_patterns,
            process_names=process_names,
        )
        self._window: PCWindowInfo | None = None
        self._np: Any = None
        try:
            import numpy as np

            self._np = np
        except ImportError:
            self._np = None

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "Win32 PrintWindow/BitBlt capture requires Windows (win32)."
        return True, "Windows native ctypes PrintWindow available (zero external dependencies)."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        if sys.platform != "win32":
            return []
        locator = PCWindowLocator()
        return [
            TargetInfo(
                target_id=f"pc-bitblt:{win.hwnd}",
                title=f"{win.title} [{win.class_name}] ({win.resolution.width}x{win.resolution.height})",
                platform=PlatformKind.PC,
                backend_name=cls.name,
                resolution=win.resolution,
                extra={"hwnd": win.hwnd, "pid": win.pid, "class_name": win.class_name},
            )
            for win in locator.find_windows()
        ]

    def start(self) -> None:
        ok, reason = self.is_available()
        if not ok:
            raise CaptureError(reason)

        self.locator.ensure_dpi_awareness()
        if self.hwnd is not None:
            matches = [w for w in self.locator.find_windows() if w.hwnd == self.hwnd]
            self._window = matches[0] if matches else None
        else:
            self._window = self.locator.find_primary()

        if self._window is None:
            raise CaptureError("Arknights PC client window (UnityWndClass) not found.")

    def grab_frame(self) -> Frame | None:
        if self._window is None:
            raise CaptureError("BitBltCaptureBackend is not started.")

        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hwnd = self._window.hwnd

        crect = wt.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(crect)):
            return None
        width = crect.right - crect.left
        height = crect.bottom - crect.top
        if width <= 0 or height <= 0:
            return None

        class _BitmapInfoHeader(ctypes.Structure):
            _fields_ = [
                ("biSize", wt.DWORD),
                ("biWidth", wt.LONG),
                ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD),
                ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD),
            ]

        hdc_win = user32.GetDC(hwnd)
        if not hdc_win:
            return None
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, width, height)
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = user32.PrintWindow(hwnd, hdc_mem, PW_CLIENTONLY | PW_RENDERFULLCONTENT)
            if not ok:
                return None

            bmi = _BitmapInfoHeader()
            bmi.biSize = ctypes.sizeof(_BitmapInfoHeader)
            bmi.biWidth = width
            bmi.biHeight = -height  # Top-down DIB
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = BI_RGB

            buf = ctypes.create_string_buffer(width * height * 4)
            gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
            raw_bgra = buf.raw
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(hwnd, hdc_win)

        pixels: Any = raw_bgra
        if self._np is not None:
            pixels = self._np.frombuffer(raw_bgra, dtype=self._np.uint8).reshape((height, width, 4))

        return Frame(
            width=width,
            height=height,
            timestamp_s=time.perf_counter(),
            pixels=pixels,
            pixel_format="bgra",
            metadata={"backend": self.name, "hwnd": hwnd},
        )

    def stop(self) -> None:
        self._window = None
