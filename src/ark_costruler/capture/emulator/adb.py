"""Generic ADB screencap fallback backend (works on Linux/Windows/macOS)."""

from __future__ import annotations

import io
import shutil
import subprocess
import time

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.base import EmulatorCaptureBackend
from ark_costruler.types import Frame, PlatformKind, TargetInfo


class AdbCaptureBackend(EmulatorCaptureBackend):
    """Generic ``adb exec-out screencap -p`` capture backend.

    Note: ADB screencap typically takes 300ms-1200ms per frame, making it suitable for
    paused-frame inspection, ROI alignment checks, and fallback debugging rather than
    live 60Hz tracking (use MuMu / LDPlayer IPC for high-FPS emulator capture).
    """

    name = "adb"

    def __init__(self, *, serial: str | None = None, adb_path: str = "adb") -> None:
        super().__init__(serial=serial)
        self.adb_path = adb_path
        self._started = False

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        if shutil.which("adb") is None:
            return False, "`adb` binary not found in PATH."
        return True, "adb found in PATH."

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        if shutil.which("adb") is None:
            return []
        try:
            out = subprocess.check_output(["adb", "devices"], text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return []

        targets: list[TargetInfo] = []
        for line in out.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1] == "device":
                serial = parts[0]
                targets.append(
                    TargetInfo(
                        target_id=f"adb:{serial}",
                        title=f"ADB Device ({serial})",
                        platform=PlatformKind.EMULATOR,
                        backend_name=cls.name,
                        extra={"serial": serial},
                    )
                )
        return targets

    def start(self) -> None:
        if shutil.which(self.adb_path) is None:
            raise CaptureError(f"ADB binary not found: {self.adb_path}")
        self._started = True

    def grab_frame(self) -> Frame | None:
        if not self._started:
            raise CaptureError("AdbCaptureBackend is not started.")
        cmd = [self.adb_path]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(["exec-out", "screencap", "-p"])

        try:
            raw_png = subprocess.check_output(cmd, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CaptureError(f"ADB screencap failed: {exc}") from exc

        from PIL import Image

        img = Image.open(io.BytesIO(raw_png)).convert("RGB")
        return Frame(
            width=img.width,
            height=img.height,
            timestamp_s=time.perf_counter(),
            pixels=img,
            pixel_format="rgb",
            metadata={"backend": self.name, "serial": self.serial},
        )

    def stop(self) -> None:
        self._started = False
