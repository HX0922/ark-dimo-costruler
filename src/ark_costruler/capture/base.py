"""Abstract base contract for all Emulator, PC, and Replay capture backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from types import TracebackType

from ark_costruler.types import Frame, PlatformKind, TargetInfo


class CaptureError(RuntimeError):
    """Raised when a capture backend cannot initialize, attach, or grab frames."""


class CaptureBackend(ABC):
    """Unified capture interface hiding platform differences from ``core`` and ``ui``."""

    name: str = "base"
    platform: PlatformKind = PlatformKind.REPLAY

    def __enter__(self) -> CaptureBackend:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()

    @classmethod
    def is_available(cls) -> tuple[bool, str]:
        """Report whether this backend can run in the current OS/environment."""
        return True, "available"

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        """Enumerate attachable windows/instances for this backend."""
        return []

    @abstractmethod
    def start(self) -> None:
        """Open connection / acquire window or IPC handle."""

    @abstractmethod
    def grab_frame(self) -> Frame | None:
        """Capture one game-viewport frame in native resolution (or return None when ended)."""

    @abstractmethod
    def stop(self) -> None:
        """Release all OS/IPC resources cleanly."""
