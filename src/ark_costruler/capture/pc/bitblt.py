"""Win32 PrintWindow / BitBlt fallback capture backend for windowed PC client."""

from __future__ import annotations

import importlib.util
import sys
import time
from typing import Sequence

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.pc.window import PCWindowInfo, PCWindowLocator
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class BitBltCaptureBackend(CaptureBackend):
    """Win32 ``PrintWindow(PW_RENDERFULLCONTENT)`` / ``BitBlt`` client-area capture backend.

    Serves as a zero-DXGI fallback on Windows when WGC/DXGI cannot attach or when
    capturing a windowed PC client underneath a transparent HUD overlay.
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

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "Win32 BitBlt capture requires Windows (win32)."
        if importlib.util.find_spec("win32gui") is None:
            return False, "Install pywin32 (`pip install -e .[pc]`) for BitBlt capture."
        return True, "pywin32 available."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        if sys.platform != "win32":
            return []
        locator = PCWindowLocator()
        return [
            TargetInfo(
                target_id=f"pc-bitblt:{win.hwnd}",
                title=f"{win.title} ({win.resolution.width}x{win.resolution.height})",
                platform=PlatformKind.PC,
                backend_name=cls.name,
                resolution=win.resolution,
                extra={"hwnd": win.hwnd, "pid": win.pid},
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
            raise CaptureError("Arknights PC client window not found.")

    def grab_frame(self) -> Frame | None:
        if self._window is None:
            raise CaptureError("BitBltCaptureBackend is not started.")

        import ctypes

        import win32gui  # type: ignore[import-not-found]
        import win32ui  # type: ignore[import-not-found]

        hwnd = self._window.hwnd
        left, top, right, bottom = win32gui.GetClientRect(hwnd)
        width = right - left
        height = bottom - top
        if width <= 0 or height <= 0:
            return None

        hwnd_dc = win32gui.GetWindowDC(hwnd)
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(mfc_dc, width, height)
        save_dc.SelectObject(bitmap)
        try:
            # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3
            ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 3)
            raw_bgra = bitmap.GetBitmapBits(True)
        finally:
            win32gui.DeleteObject(bitmap.GetHandle())
            save_dc.DeleteDC()
            mfc_dc.DeleteDC()
            win32gui.ReleaseDC(hwnd, hwnd_dc)

        return Frame(
            width=width,
            height=height,
            timestamp_s=time.perf_counter(),
            pixels=raw_bgra,
            pixel_format="bgra",
            metadata={"backend": self.name, "hwnd": hwnd},
        )

    def stop(self) -> None:
        self._window = None
