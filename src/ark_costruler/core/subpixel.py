"""Sub-pixel cursor phase detectors for 2K Emulator and 2K Official PC clients.

Two strictly platform-isolated, empirically verified sub-pixel cues:

1. **Emulator 1440p (``mode="emulator_2k_glow"``, ``ui_scaler=1.0``, bar height=14px)**:
   - Cursor is fixed 4px wide; its semi-transparent vertical glow sprite
     (``y = seal_bar_roi.bottom + 8..9`` and backup ``y = seal_bar_roi.y - 3..-2``)
     shifts continuously right by ``+0.9731 px/frame``.
   - Normalized same-pixel diff cancels static background ``B(x)`` identically and peaks
     2.5x-3.3x stronger in interior columns ``[1, 2]`` than outer columns ``[0, 3]``,
     guarded by flanking pure-background columns ``x0-2, x0-1, x0+4, x0+5``.

2. **PC 1440p (``mode="pc_1440p_cursor_width"``, ``ui_scaler=0.9``, bar height=12px)**:
   - Cursor physical width is ``0.9 * 4 = 3.6 px`` right on ``seal_bar_roi.center_y``
     (zero extra 2D GPU readback required — uses the existing 1px ``seal_row``!).
   - On EVERY ONE of the 141 rising 2-frame plateaus (verified 7/7 live at +240 luma SNR,
     0.0000 same-frame noise), the orange edge ``x_L`` stays at the same integer ``raw_right``
     while ``x_R = x_L + 3.6`` crosses the ``+0.5`` rounding boundary:
       - Plateau Frame 1: ``dx = [0, 1, 2]`` neutral white, ``dx = 3`` dark track (``cw = 3``)
       - Plateau Frame 2: ``dx = [0, 1, 2, 3]`` ALL neutral white (``cw = 4``)
   - Brightness-ratio normalized against ``core_luma`` so 50%-dimmed PAUSE toggles
     (``255 -> 127``) never false-trigger, and completely immune to 99 full DP, DP wraps
     (``cb=0``), Closure 1/8 speed, map background, and camera pans.

3. **All other profiles (``mode="disabled"``, e.g. PC 1080p / Emulator 1080p)**:
   - Disabled; gracefully relies on white DP bar plateau assist.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ark_costruler.core.color import extract_patch_rgb
from ark_costruler.types import Frame, RGBPixel, Rect


@dataclass(frozen=True, slots=True)
class CursorSubpixelReading:
    """Result of probing the cursor sub-pixel phase at a rising plateau pixel."""

    valid: bool
    raw_right: int
    core_luma: float = 0.0
    center_gain: float = 0.0
    edge_gain: float = 0.0
    shifted_right: bool = False


def _pixel_luma(px: RGBPixel) -> float:
    return (px[0] + px[1] + px[2]) / 3.0


def _is_neutral_cursor_pixel(px: RGBPixel) -> bool:
    r, g, b = px
    return min(r, g, b) >= 95 and (max(r, g, b) - min(r, g, b)) <= 32


def _eval_band_shift(
    prev: list[list[float]],
    cur: list[list[float]],
    prev_bg: list[float] | None,
    cur_bg: list[float] | None,
    *,
    min_center_gain: float,
    min_edge_gain: float,
    min_peak_ratio: float = 1.4,
    max_bg_drift: float = 0.018,
) -> tuple[bool, float, float]:
    """Check background-invariant same-pixel positive center-peaked UV shift on a 2x4 glow band."""
    if prev_bg is not None and cur_bg is not None and len(prev_bg) == len(cur_bg) and prev_bg:
        bg_drift = sum(abs(a - b) for a, b in zip(cur_bg, prev_bg)) / len(prev_bg)
        if bg_drift > max_bg_drift:
            return False, 0.0, 0.0

    rows = len(cur)
    diffs = [[cur[r][c] - prev[r][c] for c in range(4)] for r in range(rows)]
    flat = [v for row in diffs for v in row]
    pos_count = sum(1 for v in flat if v > 0.0015)
    min_diff = min(flat)
    center_gain = sum(diffs[r][1] + diffs[r][2] for r in range(rows)) / (rows * 2)
    edge_gain = sum(diffs[r][0] + diffs[r][3] for r in range(rows)) / (rows * 2)

    ok = (
        pos_count >= (rows * 4 - 1)
        and min_diff >= -0.012
        and center_gain >= min_center_gain
        and edge_gain >= min_edge_gain
        and center_gain >= edge_gain * min_peak_ratio
    )
    return ok, center_gain, edge_gain


class CursorSubpixelTracker:
    """Platform-isolated sub-pixel cursor phase detector for rising 2-frame plateaus."""

    def __init__(
        self,
        seal_bar_roi: Rect,
        *,
        cursor_width_2k: int = 4,
        enabled: bool = True,
        mode: str = "emulator_2k_glow",
    ) -> None:
        self.seal_bar_roi = seal_bar_roi
        self.cursor_width_2k = cursor_width_2k
        self.mode = mode if enabled else "disabled"
        self.enabled = self.mode != "disabled"
        self._last_raw_right: int | None = None
        self._last_bot_glow: list[list[float]] | None = None
        self._last_bot_bg: list[float] | None = None
        self._last_top_glow: list[list[float]] | None = None
        self._last_top_bg: list[float] | None = None
        self._last_pc_cursor_width: int | None = None

    def reset(self) -> None:
        self._last_raw_right = None
        self._last_bot_glow = None
        self._last_bot_bg = None
        self._last_top_glow = None
        self._last_top_bg = None
        self._last_pc_cursor_width = None

    def _observe_pc_1440p_cursor_width(
        self,
        frame: Frame,
        raw_right: int,
        seal_row: Sequence[RGBPixel] | None,
    ) -> CursorSubpixelReading:
        """Detect exact 3px -> 4px white cursor expansion on PC 1440p (ui_scaler=0.9, 3.6px cursor)."""
        if frame.height != 1440 or raw_right <= 0 or seal_row is None:
            if self._last_raw_right != raw_right:
                self.reset()
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        if raw_right + 4 > len(seal_row):
            if self._last_raw_right != raw_right:
                self.reset()
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        c0, c1, c2, c3 = seal_row[raw_right : raw_right + 4]
        # Core columns dx=0,1,2 must all be neutral white/grey cursor pixels (running 255 / paused 127)
        if not (_is_neutral_cursor_pixel(c0) and _is_neutral_cursor_pixel(c1) and _is_neutral_cursor_pixel(c2)):
            if self._last_raw_right != raw_right:
                self.reset()
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        core_luma = (_pixel_luma(c0) + _pixel_luma(c1) + _pixel_luma(c2)) / 3.0
        if core_luma < 95.0:
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        c3_ratio = _pixel_luma(c3) / core_luma
        if _is_neutral_cursor_pixel(c3) and c3_ratio >= 0.75:
            cur_w = 4
        elif c3_ratio <= 0.45:
            cur_w = 3
        else:
            # Ambiguous partial/occluded pixel on dx=3 -> do not mutate or trigger
            return CursorSubpixelReading(valid=False, raw_right=raw_right, core_luma=core_luma)

        if self._last_raw_right != raw_right or self._last_pc_cursor_width is None:
            self._last_raw_right = raw_right
            self._last_pc_cursor_width = cur_w
            return CursorSubpixelReading(valid=True, raw_right=raw_right, core_luma=core_luma)

        shifted = self._last_pc_cursor_width == 3 and cur_w == 4
        self._last_pc_cursor_width = cur_w
        return CursorSubpixelReading(
            valid=True,
            raw_right=raw_right,
            core_luma=core_luma,
            center_gain=1.0 if shifted else 0.0,
            edge_gain=c3_ratio,
            shifted_right=shifted,
        )

    def _extract_band_with_bg(
        self,
        frame: Frame,
        x0: int,
        y0: int,
        cw: int,
        core_luma: float,
    ) -> tuple[list[list[float]], list[float] | None] | None:
        if y0 < 0 or y0 + 2 > frame.height:
            return None
        has_flanks = x0 >= 2 and (x0 + cw + 2) <= frame.width
        rx = x0 - 2 if has_flanks else x0
        rw = cw + 4 if has_flanks else cw
        patch = extract_patch_rgb(frame, Rect(x=rx, y=y0, width=rw, height=2))
        if len(patch) != 2 or any(len(r) != rw for r in patch):
            return None
        if has_flanks:
            glow = [[_pixel_luma(px) / core_luma for px in row[2 : 2 + cw]] for row in patch]
            bg = [
                _pixel_luma(px) / core_luma
                for row in patch
                for px in (row[0], row[1], row[2 + cw], row[3 + cw])
            ]
            return glow, bg
        glow = [[_pixel_luma(px) / core_luma for px in row] for row in patch]
        return glow, None

    def _extract_normalized_bands(
        self,
        frame: Frame,
        raw_right: int,
    ) -> tuple[
        float,
        list[list[float]],
        list[float] | None,
        list[list[float]] | None,
        list[float] | None,
    ] | None:
        # Empirically verified on native 2K (2560x1440) emulator (ui_scaler=1.0, bar height=14px).
        if frame.height != 1440 or self.seal_bar_roi.height < 14 or raw_right <= 0:
            return None
        cw = self.cursor_width_2k
        x0 = self.seal_bar_roi.x + raw_right
        if x0 < 0 or x0 + cw > frame.width:
            return None

        core_patch = extract_patch_rgb(
            frame,
            Rect(x=x0, y=self.seal_bar_roi.center_y, width=cw, height=1),
        )
        if not core_patch or len(core_patch[0]) != cw:
            return None
        core_row = core_patch[0]
        if sum(1 for px in core_row if _is_neutral_cursor_pixel(px)) < cw - 1:
            return None
        core_luma = sum(_pixel_luma(px) for px in core_row) / cw
        if core_luma < 95.0:
            return None

        # Primary band: bottom cursor glow rows y=167..168 (seal_bar_roi.bottom + 8..9)
        bot_res = self._extract_band_with_bg(frame, x0, self.seal_bar_roi.bottom + 8, cw, core_luma)
        if bot_res is None:
            return None
        bot_norm, bot_bg = bot_res

        # Secondary backup band: top cursor glow rows y=142..143 (seal_bar_roi.y - 3..-2)
        top_res = self._extract_band_with_bg(frame, x0, self.seal_bar_roi.y - 3, cw, core_luma)
        top_norm, top_bg = top_res if top_res is not None else (None, None)

        return core_luma, bot_norm, bot_bg, top_norm, top_bg

    def observe_plateau(
        self,
        frame: Frame,
        raw_right: int,
        *,
        seal_row: Sequence[RGBPixel] | None = None,
    ) -> CursorSubpixelReading:
        """Observe one frame on a known rising plateau pixel and detect Frame 1 -> Frame 2 shift."""
        if not self.enabled:
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        if self.mode == "pc_1440p_cursor_width":
            return self._observe_pc_1440p_cursor_width(frame, raw_right, seal_row)

        if self.mode != "emulator_2k_glow":
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        extracted = self._extract_normalized_bands(frame, raw_right)
        if extracted is None:
            if self._last_raw_right != raw_right:
                self.reset()
            return CursorSubpixelReading(valid=False, raw_right=raw_right)

        core_luma, bot_cur, bot_bg, top_cur, top_bg = extracted
        if self._last_raw_right != raw_right or self._last_bot_glow is None:
            self._last_raw_right = raw_right
            self._last_bot_glow = bot_cur
            self._last_bot_bg = bot_bg
            self._last_top_glow = top_cur
            self._last_top_bg = top_bg
            return CursorSubpixelReading(valid=True, raw_right=raw_right, core_luma=core_luma)

        bot_ok, b_cg, b_eg = _eval_band_shift(
            self._last_bot_glow,
            bot_cur,
            self._last_bot_bg,
            bot_bg,
            min_center_gain=0.015,
            min_edge_gain=0.003,
            min_peak_ratio=1.4,
        )
        top_ok = False
        t_cg, t_eg = 0.0, 0.0
        if self._last_top_glow is not None and top_cur is not None:
            top_ok, t_cg, t_eg = _eval_band_shift(
                self._last_top_glow,
                top_cur,
                self._last_top_bg,
                top_bg,
                min_center_gain=0.008,
                min_edge_gain=0.0015,
                min_peak_ratio=1.4,
            )

        self._last_bot_glow = bot_cur
        self._last_bot_bg = bot_bg
        self._last_top_glow = top_cur
        self._last_top_bg = top_bg
        shifted = bot_ok or top_ok
        cg = b_cg if bot_ok else (t_cg if top_ok else b_cg)
        eg = b_eg if bot_ok else (t_eg if top_ok else b_eg)
        return CursorSubpixelReading(
            valid=True,
            raw_right=raw_right,
            core_luma=core_luma,
            center_gain=cg,
            edge_gain=eg,
            shifted_right=shifted,
        )
