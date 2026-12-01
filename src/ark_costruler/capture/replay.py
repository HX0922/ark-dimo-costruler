"""Cross-platform replay backends (synthetic seal-bar simulator & image-sequence replay)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.core.lut import PERIOD_FRAMES, nominal_fill_px_for_oc
from ark_costruler.types import Frame, PlatformKind, RGBPixel, Rect, Resolution, TargetInfo

ORANGE_RGB: RGBPixel = (240, 145, 38)
DARK_BG_RGB: RGBPixel = (24, 24, 28)
WHITE_DP_RGB: RGBPixel = (235, 235, 235)
OCCLUDE_RGB: RGBPixel = (42, 46, 58)

# Occlusion modifier signature: (tick_idx, oc, base_row) -> modified_row
OcclusionHook = Callable[[int, int, list[RGBPixel]], list[RGBPixel]]


@dataclass(frozen=True, slots=True)
class SyntheticScenario:
    """Parameters governing synthetic seal-bar frame generation."""

    resolution: Resolution = Resolution(2560, 1440)
    full_px: int = 1108
    start_oc: int = 541
    total_ticks: int = 300
    frames_per_tick: int = 1
    hz: float = 60.0
    is_paused: bool = False
    in_battle: bool = True
    cost_bar_ratio: float = 0.5


class SyntheticSealReplayBackend(CaptureBackend):
    """Deterministic synthetic seal-bar generator for Linux/Windows dev, UI preview, & tests.

    Produces ``Frame`` objects whose ``row_sampler`` renders realistic orange seal-bar rows
    and white DP cost-bar rows without allocating full 2K framebuffers in memory.
    """

    name = "replay"
    platform = PlatformKind.REPLAY

    def __init__(
        self,
        scenario: SyntheticScenario | None = None,
        *,
        seal_roi: Rect | None = None,
        cost_roi: Rect | None = None,
        occlusion_hook: OcclusionHook | None = None,
        pause_hook: Callable[[int], bool] | None = None,
        battle_hook: Callable[[int], bool] | None = None,
        loop: bool = False,
    ) -> None:
        self.scenario = scenario or SyntheticScenario()
        self.seal_roi = seal_roi or Rect(726, 26, 1112, 6)
        self.cost_roi = cost_roi or Rect(2230, 1098, 310, 8)
        self.occlusion_hook = occlusion_hook
        self.pause_hook = pause_hook
        self.battle_hook = battle_hook
        self.loop = loop

        self._tick_idx: int = 0
        self._sim_frame: int = 0
        self._started: bool = False

    @classmethod
    def discover_targets(cls) -> list[TargetInfo]:
        return [
            TargetInfo(
                target_id="replay:synthetic_1440p",
                title="Synthetic Seal-Bar Simulator (2560x1440)",
                platform=PlatformKind.REPLAY,
                backend_name=cls.name,
                resolution=Resolution(2560, 1440),
            )
        ]

    def start(self) -> None:
        self._tick_idx = 0
        self._sim_frame = 0
        self._started = True

    def _build_seal_row(self, width: int, fill_px: int, tick_idx: int, oc: int) -> list[RGBPixel]:
        clamped = max(0, min(fill_px, width))
        row = [ORANGE_RGB if x < clamped else DARK_BG_RGB for x in range(width)]
        if self.occlusion_hook is not None:
            row = self.occlusion_hook(tick_idx, oc, row)
        return row

    def _build_cost_row(self, width: int, ratio: float) -> list[RGBPixel]:
        filled = max(0, min(int(round(width * ratio)), width))
        return [WHITE_DP_RGB if x < filled else DARK_BG_RGB for x in range(width)]

    def grab_frame(self) -> Frame | None:
        if not self._started:
            raise CaptureError("SyntheticSealReplayBackend is not started.")
        if not self.loop and self._tick_idx >= self.scenario.total_ticks:
            return None

        tick_idx = self._tick_idx
        is_paused = (
            self.pause_hook(tick_idx) if self.pause_hook is not None else self.scenario.is_paused
        )
        in_battle = (
            self.battle_hook(tick_idx) if self.battle_hook is not None else self.scenario.in_battle
        )

        oc = (self.scenario.start_oc + self._sim_frame) % PERIOD_FRAMES
        fill_px = nominal_fill_px_for_oc(oc, full_px=self.scenario.full_px)
        # Account for SCAN_PAD=2 so raw orange run right_edge + 2 == fill_px when fill_px >= 2
        visual_fill = max(0, fill_px - 2) if fill_px >= 2 else fill_px
        timestamp_s = tick_idx / max(1.0, self.scenario.hz)
        cost_ratio = (self.scenario.cost_bar_ratio + (self._sim_frame % 30) / 30.0) % 1.0

        seal_roi = self.seal_roi
        cost_roi = self.cost_roi

        def _sample(roi: Rect) -> list[RGBPixel]:
            if roi == seal_roi:
                return self._build_seal_row(roi.width, visual_fill, tick_idx, oc)
            if roi == cost_roi:
                return self._build_cost_row(roi.width, cost_ratio)
            return [DARK_BG_RGB] * roi.width

        frame = Frame(
            width=self.scenario.resolution.width,
            height=self.scenario.resolution.height,
            timestamp_s=timestamp_s,
            pixel_format="callable",
            row_sampler=_sample,
            metadata={
                "backend": self.name,
                "tick_idx": tick_idx,
                "ground_truth_oc": oc,
                "ground_truth_total_frame": self._sim_frame,
                "in_battle": in_battle,
                "is_paused": is_paused,
            },
        )

        self._tick_idx += 1
        if not is_paused and in_battle:
            self._sim_frame += self.scenario.frames_per_tick

        return frame

    def stop(self) -> None:
        self._started = False


class DirectoryReplayBackend(CaptureBackend):
    """Replays a sorted directory of PNG/JPG screenshots (for offline PC/emulator dumps)."""

    name = "dir_replay"
    platform = PlatformKind.REPLAY

    def __init__(self, directory: str | Path, *, hz: float = 60.0) -> None:
        self.directory = Path(directory)
        self.hz = max(1.0, hz)
        self._files: list[Path] = []
        self._idx: int = 0

    def start(self) -> None:
        if not self.directory.is_dir():
            raise CaptureError(f"Replay directory does not exist: {self.directory}")
        exts = {".png", ".jpg", ".jpeg", ".bmp"}
        self._files = sorted(
            p for p in self.directory.iterdir() if p.is_file() and p.suffix.lower() in exts
        )
        self._idx = 0

    def grab_frame(self) -> Frame | None:
        if self._idx >= len(self._files):
            return None
        from PIL import Image

        path = self._files[self._idx]
        img = Image.open(path).convert("RGB")
        ts = self._idx / self.hz
        self._idx += 1
        return Frame(
            width=img.width,
            height=img.height,
            timestamp_s=ts,
            pixels=img,
            pixel_format="rgb",
            metadata={"backend": self.name, "source_file": str(path)},
        )

    def stop(self) -> None:
        self._files = []
        self._idx = 0
