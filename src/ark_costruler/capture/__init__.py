"""Pluggable capture backends for Android Emulator, Official PC Client, and Replay."""

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.registry import (
    create_backend,
    discover_all_targets,
    list_registered_backends,
)
from ark_costruler.capture.replay import DirectoryReplayBackend, SyntheticSealReplayBackend

__all__ = [
    "CaptureBackend",
    "CaptureError",
    "DirectoryReplayBackend",
    "SyntheticSealReplayBackend",
    "create_backend",
    "discover_all_targets",
    "list_registered_backends",
]
