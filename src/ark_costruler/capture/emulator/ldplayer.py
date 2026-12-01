"""LDPlayer fast capture backend skeleton."""

from __future__ import annotations

import sys
from pathlib import Path

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class LDPlayerCaptureBackend(EmulatorCaptureBackend):
    """LDPlayer fast framebuffer capture adapter skeleton.

    Skeleton notes for Windows bring-up:
    - Enumerate instances via ``ldconsole.exe list2``.
    - Attach to LDPlayer's OpenGL/IPC capture DLL (``ldopengl64.dll``) or fallback to
      render-child HWND capture / ADB.
    """

    name = "ldplayer"

    def __init__(
        self,
        *,
        install_dir: str | Path | None = None,
        instance_index: int = 0,
    ) -> None:
        super().__init__(instance_index=instance_index)
        self.install_dir = Path(install_dir) if install_dir else None
        self._running = False

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if sys.platform != "win32":
            return False, "LDPlayer fast capture is only supported on Windows (win32)."
        return True, "Windows host detected (configure install_dir for LDPlayer)."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        ok, _ = cls.is_available()
        if not ok:
            return []
        return [
            TargetInfo(
                target_id="ldplayer:0",
                title="LDPlayer (instance 0)",
                platform=PlatformKind.EMULATOR,
                backend_name=cls.name,
            )
        ]

    def start(self) -> None:
        ok, reason = self.is_available()
        if not ok:
            raise CaptureError(reason)
        raise NotImplementedError(
            "LDPlayerCaptureBackend is a Windows skeleton; wire ldopengl64.dll or render HWND capture."
        )

    def grab_frame(self) -> Frame | None:
        if not self._running:
            raise CaptureError("LDPlayerCaptureBackend is not started.")
        return None

    def stop(self) -> None:
        self._running = False
