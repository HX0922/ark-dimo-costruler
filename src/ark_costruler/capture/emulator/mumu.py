"""MuMu Player 12 fast IPC capture adapter (external_renderer_ipc.dll)."""

from __future__ import annotations

import ctypes
import sys
import time
from pathlib import Path

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class MuMuCaptureBackend(EmulatorCaptureBackend):
    """High-FPS framebuffer capture via MuMu 12's ``external_renderer_ipc.dll``.

    Skeleton notes for Windows bring-up:
    - Locate ``<MuMuInstallDir>/shell/sdk/external_renderer_ipc.dll`` (or ``nx_main`` in newer builds).
    - Bind ``nemu_connect(install_path, instance_index)``,
      ``nemu_capture_display(handle, display_id, buffer_size, width_ptr, height_ptr, pixels_buf)``,
      and ``nemu_disconnect(handle)``.
    - MuMu returns raw RGBA bottom-up pixels; flip vertically or read inverted Y for zero-copy speed.
    """

    name = "mumu"

    def __init__(
        self,
        *,
        install_dir: str | Path | None = None,
        instance_index: int = 0,
        display_id: int = 0,
    ) -> None:
        super().__init__(instance_index=instance_index)
        self.install_dir = Path(install_dir) if install_dir else None
        self.display_id = display_id
        self._dll: ctypes.CDLL | None = None
        self._handle: int = 0

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "MuMu IPC DLL capture is only supported on Windows (win32)."
        return True, "Windows host detected (configure --mumu-dir to point to MuMu Player 12)."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        ok, _ = cls.is_available()
        if not ok:
            return []
        # TODO(windows): Probe MuMuManager.exe info -v all to enumerate running instances.
        return [
            TargetInfo(
                target_id="mumu:0",
                title="MuMu Player 12 (instance 0)",
                platform=PlatformKind.EMULATOR,
                backend_name=cls.name,
            )
        ]

    def _resolve_dll_path(self) -> Path:
        if self.install_dir is None:
            raise CaptureError(
                "MuMu install_dir is not configured. Pass install_dir pointing to MuMu Player 12."
            )
        candidates = [
            self.install_dir / "shell" / "sdk" / "external_renderer_ipc.dll",
            self.install_dir / "nx_main" / "sdk" / "external_renderer_ipc.dll",
        ]
        for path in candidates:
            if path.is_file():
                return path
        raise CaptureError(f"external_renderer_ipc.dll not found under {self.install_dir}")

    def start(self) -> None:
        ok, reason = self.is_available()
        if not ok:
            raise CaptureError(reason)
        dll_path = self._resolve_dll_path()
        self._dll = ctypes.CDLL(str(dll_path))
        # TODO(windows): Call nemu_connect and validate returned handle > 0.
        raise NotImplementedError(
            f"Loaded {dll_path}; wire nemu_connect / nemu_capture_display on a Windows MuMu host."
        )

    def grab_frame(self) -> Frame | None:
        if self._dll is None or self._handle <= 0:
            raise CaptureError("MuMuCaptureBackend is not connected.")
        # TODO(windows): Call nemu_capture_display into reusable RGBA buffer and wrap in Frame.
        return Frame(
            width=0,
            height=0,
            timestamp_s=time.perf_counter(),
            pixels=b"",
            pixel_format="rgba",
        )

    def stop(self) -> None:
        # TODO(windows): Call nemu_disconnect(self._handle) when connected.
        self._handle = 0
        self._dll = None
