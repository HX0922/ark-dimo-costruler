"""Core domain types shared across capture backends, recognition core, and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Sequence

RGBPixel = tuple[int, int, int]
PixelRow = Sequence[RGBPixel]

# Window-title substrings of the official Arknights PC client across regions:
# CN (明日方舟), Global/EN (Arknights) and JP (アークナイツ).
ARKNIGHTS_WINDOW_TITLES: tuple[str, ...] = ("明日方舟", "Arknights", "アークナイツ")


class PlatformKind(str, Enum):
    """Runtime platform branch."""

    EMULATOR = "emulator"
    PC = "pc"
    REPLAY = "replay"


class Direction(str, Enum):
    """Seal-bar direction state machine state."""

    RISING = "rising"
    ARMED = "armed"
    FALLING = "falling"


class ClockSource(str, Enum):
    """Active timing source decided by OrangeClock."""

    ORANGE_SEAL = "orange_seal"
    ORANGE_FROZEN = "orange_frozen"
    COSTBAR_FALLBACK = "costbar_fallback"
    IDLE = "idle"


@dataclass(frozen=True, slots=True)
class Rect:
    """Axis-aligned pixel ROI rectangle in native game-viewport coordinates."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2


@dataclass(frozen=True, slots=True)
class Resolution:
    """Native viewport resolution."""

    width: int
    height: int


@dataclass(slots=True)
class Frame:
    """Platform-agnostic captured frame.

    Supports multiple backing representations without forcing NumPy/OpenCV in headless tests:
    - ``pixels``: NumPy ndarray ``(H, W, 3|4)`` (RGB or BGR), PIL Image, or raw ``bytes``.
    - ``pixel_format``: ``"rgb"``, ``"bgr"``, ``"rgba"``, ``"bgra"``, or ``"callable"``.
    - ``row_sampler``: optional ``(rect: Rect) -> list[RGBPixel]`` shortcut used by synthetic replay.
    """

    width: int
    height: int
    timestamp_s: float
    pixels: Any = None
    pixel_format: str = "rgb"
    row_sampler: Callable[[Rect], list[RGBPixel]] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def resolution(self) -> Resolution:
        return Resolution(self.width, self.height)


@dataclass(frozen=True, slots=True)
class TargetInfo:
    """Discoverable capture target (an emulator instance, PC client window, or replay script)."""

    target_id: str
    title: str
    platform: PlatformKind
    backend_name: str
    resolution: Resolution | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OrangeRun:
    """A contiguous (gap-bridged) orange pixel run in the seal-bar ROI."""

    start: int
    right_edge: int

    @property
    def length(self) -> int:
        return max(0, self.right_edge - self.start)


@dataclass(frozen=True, slots=True)
class ClockReading:
    """Unified output emitted once per tick by OrangeClock."""

    total_frame: int | None
    source: ClockSource
    oc: int | None = None
    cycle: int = 0
    direction: Direction = Direction.RISING
    is_paused: bool = False
    in_battle: bool = False
    is_flaky: bool = False
    candidates_px: tuple[int, ...] = ()
    selected_px: int | None = None
    net_advance: int = 0
    ticks_since_sync: int = 0
    subframe_offset: int = 0
    costbar_px: int | None = None
    fusion_used: bool = False
    note: str = ""
    # A cold lock from a still bar cannot tell rising from falling (same fill, two frames).
    # While True, ``total_frame`` is the rising branch and ``alt_total_frame`` the falling one;
    # the bar's look (once readable) or running motion decides; the reading may then jump.
    direction_open: bool = False
    alt_total_frame: int | None = None
