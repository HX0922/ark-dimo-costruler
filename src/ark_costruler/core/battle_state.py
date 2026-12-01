"""In-battle and pause state detection interfaces and default ROI heuristics."""

from __future__ import annotations

from dataclasses import dataclass

from ark_costruler.core.color import extract_row_rgb, row_mean_brightness
from ark_costruler.types import Frame, Rect


@dataclass(frozen=True, slots=True)
class BattleState:
    in_battle: bool
    is_paused: bool


class BattleStateDetector:
    """Determines ``in_battle`` and ``is_paused`` from a captured frame.

    Priority order:
    1. Explicit ``frame.metadata`` flags (``in_battle``, ``is_paused``) — used by synthetic
       replay and deterministic test harnesses.
    2. Lightweight ROI brightness heuristic (placeholder until per-client template/icon
       matching assets are added for both Emulator and PC HUDs).
    """

    def __init__(
        self,
        *,
        battle_indicator_roi: Rect,
        pause_indicator_roi: Rect,
        pause_luma_threshold: float = 110.0,
    ) -> None:
        self.battle_indicator_roi = battle_indicator_roi
        self.pause_indicator_roi = pause_indicator_roi
        self.pause_luma_threshold = pause_luma_threshold

    def detect(self, frame: Frame, *, has_seal_candidates: bool = False) -> BattleState:
        meta = frame.metadata
        if "in_battle" in meta and "is_paused" in meta:
            return BattleState(
                in_battle=bool(meta["in_battle"]),
                is_paused=bool(meta["is_paused"]),
            )

        in_battle = bool(meta.get("in_battle", has_seal_candidates))
        if not in_battle:
            battle_row = extract_row_rgb(frame, self.battle_indicator_roi)
            in_battle = row_mean_brightness(battle_row) > 25.0

        if "is_paused" in meta:
            is_paused = bool(meta["is_paused"])
        else:
            pause_row = extract_row_rgb(frame, self.pause_indicator_roi)
            # In bullet-time pause, the top-right pause button darkens/changes contrast
            is_paused = bool(pause_row) and row_mean_brightness(pause_row) < self.pause_luma_threshold

        return BattleState(in_battle=in_battle, is_paused=is_paused)
