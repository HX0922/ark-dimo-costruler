"""macOS native high-FPS capture backends (ScreenCaptureKit)."""

from ark_costruler.capture.macos.sck import (
    SckWindowInfo,
    ScreenCaptureKitBackend,
    compute_titlebar_crop,
    find_sck_dylib,
    parse_sck_windows_json,
    select_target_window,
)

__all__ = [
    "SckWindowInfo",
    "ScreenCaptureKitBackend",
    "compute_titlebar_crop",
    "find_sck_dylib",
    "parse_sck_windows_json",
    "select_target_window",
]
