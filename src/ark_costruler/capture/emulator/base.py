"""Base class for Android Emulator capture backends."""

from __future__ import annotations

from ark_costruler.capture.base import CaptureBackend
from ark_costruler.types import PlatformKind


class EmulatorCaptureBackend(CaptureBackend):
    """Shared metadata for Android emulator capture adapters."""

    platform: PlatformKind = PlatformKind.EMULATOR

    def __init__(self, *, instance_index: int = 0, serial: str | None = None) -> None:
        self.instance_index = instance_index
        self.serial = serial
