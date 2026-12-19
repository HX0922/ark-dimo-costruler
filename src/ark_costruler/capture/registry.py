"""Unified capture backend registry bridging Emulator, PC, and Replay branches."""

from __future__ import annotations

from typing import Any

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.emulator import (
    AdbCaptureBackend,
    AdbRoiCaptureBackend,
    LDPlayerCaptureBackend,
    MaaAdbCaptureBackend,
    MuMuCaptureBackend,
)
from ark_costruler.capture.macos import ScreenCaptureKitBackend
from ark_costruler.capture.pc import BitBltCaptureBackend, DxgiCaptureBackend, WgcCaptureBackend
from ark_costruler.capture.replay import DirectoryReplayBackend, SyntheticSealReplayBackend
from ark_costruler.config import ProfileConfig
from ark_costruler.core.direction_cue import cue_rois
from ark_costruler.types import PlatformKind, TargetInfo

BACKEND_CLASSES: dict[str, type[CaptureBackend]] = {
    "mumu": MuMuCaptureBackend,
    "maa": MaaAdbCaptureBackend,
    "ldplayer": LDPlayerCaptureBackend,
    "adb": AdbCaptureBackend,
    "adb_roi": AdbRoiCaptureBackend,
    "sck": ScreenCaptureKitBackend,
    "dxgi": DxgiCaptureBackend,
    "wgc": WgcCaptureBackend,
    "bitblt": BitBltCaptureBackend,
    "replay": SyntheticSealReplayBackend,
    "dir_replay": DirectoryReplayBackend,
}


def _direction_cue_rois(profile: ProfileConfig) -> list:
    """Scanlines the clock reads to tell rising from falling, for every layout of the profile."""
    rois = list(cue_rois(profile.seal_bar_roi, profile.direction_cue))
    alt = profile.alt_ui_scale
    if alt is not None:
        rois.extend(cue_rois(alt.seal_bar_roi, alt.direction_cue))
    return rois


def list_registered_backends() -> dict[str, tuple[PlatformKind, bool, str]]:
    """Return availability status for every registered Emulator, PC, and Replay backend."""
    status: dict[str, tuple[PlatformKind, bool, str]] = {}
    for name, cls in BACKEND_CLASSES.items():
        ok, detail = cls.is_available()
        status[name] = (cls.platform, ok, detail)
    return status


def discover_all_targets(platform: PlatformKind | None = None) -> list[TargetInfo]:
    """Discover targets across all registered backends (optionally filtered by platform)."""
    targets: list[TargetInfo] = []
    for cls in BACKEND_CLASSES.values():
        if platform is not None and cls.platform != platform:
            continue
        targets.extend(cls.discover_targets())
    return targets


def create_backend(
    backend_name: str,
    *,
    profile: ProfileConfig | None = None,
    **kwargs: Any,
) -> CaptureBackend:
    """Instantiate a registered capture backend by name."""
    key = backend_name.lower()
    if key == "auto":
        if profile is None:
            raise CaptureError("backend='auto' requires a ProfileConfig to select preferred backends.")
        for candidate in profile.capture.preferred_backends:
            cls = BACKEND_CLASSES.get(candidate)
            if cls is not None and cls.is_available()[0]:
                return create_backend(candidate, profile=profile, **kwargs)
        raise CaptureError(
            f"No available backend from profile '{profile.name}' preferences: "
            f"{profile.capture.preferred_backends}. Use --backend replay for offline testing."
        )

    cls = BACKEND_CLASSES.get(key)
    if cls is None:
        known = ", ".join(sorted(BACKEND_CLASSES.keys()))
        raise CaptureError(f"Unknown backend '{backend_name}'. Registered backends: {known}")

    if key == "replay" and profile is not None:
        kwargs.setdefault("seal_roi", profile.seal_bar_roi)
        kwargs.setdefault("cost_roi", profile.cost_bar_roi)
    elif key in ("wgc", "dxgi") and profile is not None:
        kwargs.setdefault("title_patterns", profile.capture.window_title_patterns)
        kwargs.setdefault("process_names", profile.capture.process_names)
        if not kwargs.get("full_frame", False):
            roi_list = [
                profile.seal_bar_roi,
                profile.cost_bar_roi,
                profile.battle_indicator_roi,
                profile.pause_indicator_roi,
            ]
            if profile.alt_ui_scale is not None:
                roi_list.append(profile.alt_ui_scale.seal_bar_roi)
                roi_list.append(profile.alt_ui_scale.cost_bar_roi)
            roi_list.extend(_direction_cue_rois(profile))
            kwargs.setdefault("rois", tuple(roi_list))
    elif key == "bitblt" and profile is not None:
        kwargs.setdefault("title_patterns", profile.capture.window_title_patterns)
        kwargs.setdefault("process_names", profile.capture.process_names)
    elif key == "adb_roi" and profile is not None:
        roi_list = [
            profile.seal_bar_roi,
            profile.cost_bar_roi,
            profile.battle_indicator_roi,
            profile.pause_indicator_roi,
        ]
        roi_list.extend(_direction_cue_rois(profile))
        kwargs.setdefault("rois", tuple(roi_list))
        kwargs.setdefault("target_fps", max(1, min(120, int(round(profile.capture.target_hz)))))
    elif key == "sck" and profile is not None:
        kwargs.setdefault("target_fps", max(1, min(120, int(round(profile.capture.target_hz)))))
        if profile.capture.window_title_patterns:
            merged_titles = tuple(
                dict.fromkeys((*profile.capture.window_title_patterns, "MuMu", "PlayCover"))
            )
            kwargs.setdefault("title_patterns", merged_titles)

    return cls(**kwargs)
