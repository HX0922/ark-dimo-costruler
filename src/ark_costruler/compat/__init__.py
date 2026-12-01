"""Compatibility layer for ZeroAd-06/ArknightsCostBarRuler (API v2 & timeline JSON)."""

from ark_costruler.compat.api_protocol import (
    API_VERSION,
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    build_api_v2_snapshot,
    dispatch_api_command,
)
from ark_costruler.compat.api_server import CompatApiServer
from ark_costruler.compat.timeline import (
    TimelineNode,
    frames_to_timecode,
    load_timeline,
    save_timeline,
    timecode_to_frames,
)

__all__ = [
    "API_VERSION",
    "CompatApiServer",
    "DEFAULT_API_HOST",
    "DEFAULT_API_PORT",
    "TimelineNode",
    "build_api_v2_snapshot",
    "dispatch_api_command",
    "frames_to_timecode",
    "load_timeline",
    "save_timeline",
    "timecode_to_frames",
]
