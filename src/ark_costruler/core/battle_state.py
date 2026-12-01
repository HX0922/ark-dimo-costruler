"""In-battle and pause state detection interfaces and empirically verified heuristics."""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from ark_costruler.core.color import extract_row_rgb, is_orange, row_mean_brightness
from ark_costruler.types import Frame, PixelRow, Rect


@dataclass(frozen=True, slots=True)
class BattleState:
    in_battle: bool
    is_paused: bool


class BattleStateDetector:
    """Determines ``in_battle`` and ``is_paused`` from a captured frame.

    Priority order:
    1. Explicit ``frame.metadata`` flags (``in_battle``, ``is_paused``) — used by synthetic
       replay and deterministic test harnesses.
    2. Empirically verified red/orange seal-bar dimming detector:
       - Unpaused running PC/emulator orange seal bar has R ≈ 240..255 (e.g. ``(252, 83, 17)``).
       - Paused / bullet-time dimmed screen halves brightness to R ≈ 126 (e.g. ``(126, 41, 8)``).
       - Immune to PC mouse cursor sitting over the top-right pause button!
    3. Fallback to top-right pause icon brightness when no orange seal pixels are visible.
    """

    def __init__(
        self,
        *,
        battle_indicator_roi: Rect,
        pause_indicator_roi: Rect,
        seal_dim_red_threshold: float = 185.0,
        pause_luma_threshold: float = 110.0,
    ) -> None:
        self.battle_indicator_roi = battle_indicator_roi
        self.pause_indicator_roi = pause_indicator_roi
        self.seal_dim_red_threshold = seal_dim_red_threshold
        self.pause_luma_threshold = pause_luma_threshold

    def detect(
        self,
        frame: Frame,
        *,
        has_seal_candidates: bool = False,
        seal_row: PixelRow | None = None,
    ) -> BattleState:
        meta = frame.metadata
        if "in_battle" in meta and "is_paused" in meta:
            return BattleState(
                in_battle=bool(meta["in_battle"]),
                is_paused=bool(meta["is_paused"]),
            )

        in_battle = bool(meta.get("in_battle", has_seal_candidates))
        if not in_battle:
            battle_row = extract_row_rgb(frame, self.battle_indicator_roi)
            # Top-center enemy target icon has ~50 vivid orange pixels in battle vs 0 on menus.
            in_battle = sum(1 for p in battle_row if is_orange(p)) >= 12

        if "is_paused" in meta:
            is_paused = bool(meta["is_paused"])
        else:
            orange_reds = [p[0] for p in (seal_row or ()) if is_orange(p)]
            if orange_reds:
                # Dimmed seal bar (e.g. R=126 in PAUSE vs R=252 running) reliably signals pause/slow-mo
                is_paused = float(median(orange_reds)) < self.seal_dim_red_threshold
            else:
                pause_row = extract_row_rgb(frame, self.pause_indicator_roi)
                is_paused = bool(pause_row) and row_mean_brightness(pause_row) < self.pause_luma_threshold

        return BattleState(in_battle=in_battle, is_paused=is_paused)
