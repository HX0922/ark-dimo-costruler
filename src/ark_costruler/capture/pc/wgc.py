"""High-FPS PC client capture via Windows Graphics Capture (WGC) / DXGI Desktop Duplication."""

from __future__ import annotations

import importlib.util
import sys
import time
from typing import Any, Sequence

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.pc.window import PCWindowInfo, PCWindowLocator
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class WgcCaptureBackend(CaptureBackend):
    """Official PC Client high-FPS capture backend (DXGI / WGC).

    Designed for 2K (2560x1440) or 1080p windowed / borderless-fullscreen Arknights PC client:
    - Uses ``PCWindowLocator`` with Per-Monitor DPI v2 to obtain exact client-area bounds.
    - Uses ``dxcam`` (DXGI Desktop Duplication) when available, cropping directly to the
      Arknights client rect so ROI coordinates stay pixel-locked without titlebar offset.
    - Future upgrade hook: swap or pair with WinRT ``Windows.Graphics.Capture`` per-HWND
      session so background/occluded windows stay capturable cleanly.
    """

    name = "wgc"
    platform = PlatformKind.PC

    def __init__(
        self,
        *,
        hwnd: int | None = None,
        title_patterns: Sequence[str] = ("明日方舟", "Arknights"),
        process_names: Sequence[str] = ("Arknights.exe",),
        crop_client_area: bool = True,
    ) -> None:
        self.hwnd = hwnd
        self.crop_client_area = crop_client_area
        self.locator = PCWindowLocator(
            title_patterns=title_patterns,
            process_names=process_names,
        )
        self._window: PCWindowInfo | None = None
        self._camera: Any = None

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "WGC/DXGI PC capture requires Windows (win32)."
        has_dxcam = importlib.util.find_spec("dxcam") is not None
        if not has_dxcam:
            return False, "Install PC extras (`pip install -e .[pc]`) for dxcam/pywin32 support."
        return True, "Windows DXGI/dxcam available."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        if sys.platform != "win32":
            return []
        locator = PCWindowLocator()
        return [
            TargetInfo(
                target_id=f"pc-hwnd:{win.hwnd}",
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

        import dxcam  # type: ignore[import-not-found]

        self._camera = dxcam.create(output_color="RGB")

    def grab_frame(self) -> Frame | None:
        if self._camera is None or self._window is None:
            raise CaptureError("WgcCaptureBackend is not started.")

        rect = self._window.client_rect
        region = (rect.x, rect.y, rect.right, rect.bottom) if self.crop_client_area else None
        pixels = self._camera.grab(region=region)
        if pixels is None:
            return None

        height, width = int(pixels.shape[0]), int(pixels.shape[1])
        return Frame(
            width=width,
            height=height,
            timestamp_s=time.perf_counter(),
            pixels=pixels,
            pixel_format="rgb",
            metadata={"backend": self.name, "hwnd": self._window.hwnd},
        )

    def stop(self) -> None:
        if self._camera is not None:
            try:
                self._camera.release()
            except Exception:
                pass
        self._camera = None
        self._window = None
