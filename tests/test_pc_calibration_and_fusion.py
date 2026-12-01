"""Regression tests grounded in empirically measured live PC 1080p Arknights traces."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ark_costruler.capture.replay import SyntheticSealReplayBackend
from ark_costruler.cli import main as cli_main
from ark_costruler.config import resolve_profile
from ark_costruler.core.direction import DirectionStateMachine
from ark_costruler.core.engine import RulerEngine
from ark_costruler.core.fusion import DualSourceFuser
from ark_costruler.core.lut import PERIOD_FRAMES, SealBarLUT
from ark_costruler.core.solver import MonotonicSolver
from ark_costruler.types import Direction


class TestPc1080pEmpiricalCalibration(unittest.TestCase):
    def test_builtin_calibrated_pc_1080p_lut_autoloads(self) -> None:
        profile = resolve_profile("pc_1080p")
        self.assertEqual(profile.lut.builtin_lut_path, "configs/lut/pc_1080p.json")

        engine = RulerEngine(profile, SyntheticSealReplayBackend(), auto_load_local_lut=True)
        lut = engine.clock.lut
        self.assertTrue(lut.calibrated)
        self.assertEqual(lut.full_px, 750)
        self.assertEqual(lut.entry_offset, 541)
        # Empirically measured entry pixel on live Restart: first_raw=354 (+2 pad = 356) -> oc~541
        self.assertAlmostEqual(lut.lookup(356, Direction.RISING), 541, delta=2)
        # Empirically measured peak: raw_right=748 (+2 pad = 750) -> oc=1139
        self.assertEqual(lut.lookup(750, Direction.RISING), 1139)

    def test_empirical_pc_1080p_peak_and_12_5px_falling_sequence(self) -> None:
        """Verify live-measured 1080p peak (748) -> falling (-12.5 px/frame) tracks 1f/tick cleanly."""
        lut = SealBarLUT.load(Path(__file__).resolve().parents[1] / "configs" / "lut" / "pc_1080p.json")
        fsm = DirectionStateMachine(armed_threshold_px=630, fall_drop_px=11, near_empty_px=18)
        solver = MonotonicSolver(lut, fsm, confirm_advance=8)

        # Actual raw_right sequence recorded on live Arknights.exe PC 1080p [419..440]
        live_raw_seq = [
            744, 745, 745, 746, 747, 747, 748,
            735, 723, 710, 698, 685, 673, 660, 648, 636, 623, 611, 598, 586, 573, 561,
        ]
        frames = []
        for raw in live_raw_seq:
            res = solver.observe([raw + 2], is_paused=False, hz=30.0)
            self.assertNotIn("reanchor", res.note)
            self.assertIsNotNone(res.total_frame)
            frames.append(res.total_frame)

        # Must transition cleanly into FALLING and advance monotonically with 15 falling steps
        self.assertEqual(solver.fsm.direction, Direction.FALLING)
        for prev, cur in zip(frames, frames[1:]):
            self.assertGreaterEqual(cur, prev)  # type: ignore[arg-type]
        # 15 falling frames after peak (idx 6 -> idx 21): expected +15 frames exactly!
        self.assertEqual(frames[-1] - frames[6], 15)  # type: ignore[operator]

    def test_closure_negative_dp_dead_zone_immunity_in_dual_source_fuser(self) -> None:
        """Closure -2 negative-DP wrap drops costbar to 0 for multiple frames; fuser stays clean."""
        lut = SealBarLUT.load(Path(__file__).resolve().parents[1] / "configs" / "lut" / "pc_1080p.json")
        fuser = DualSourceFuser()
        # Pick a 2-frame plateau pixel around 577
        px = next(p for p in range(560, 600) if lut.rise_pixel_span(p) == 2)

        # Normal positive tick -> offset becomes 1
        fuser.update(
            lut=lut, seal_px=px, cycle=0, direction=Direction.RISING,
            is_paused=False, frozen=False, costbar_px=155, costbar_total_px=162,
        )
        r_ok = fuser.update(
            lut=lut, seal_px=px, cycle=0, direction=Direction.RISING,
            is_paused=False, frozen=False, costbar_px=156, costbar_total_px=162,
        )
        self.assertEqual(r_ok.subframe_offset, 1)

        # Next pixel enters negative-DP dead-zone (costbar drops 156 -> 0 -> 0 -> 0)
        next_px = next(p for p in range(px + 1, px + 10) if lut.rise_pixel_span(p) == 2)
        fuser.update(
            lut=lut, seal_px=next_px, cycle=0, direction=Direction.RISING,
            is_paused=False, frozen=False, costbar_px=0, costbar_total_px=162,
        )
        for _ in range(4):
            r_dead = fuser.update(
                lut=lut, seal_px=next_px, cycle=0, direction=Direction.RISING,
                is_paused=False, frozen=False, costbar_px=0, costbar_total_px=162,
            )
            self.assertEqual(r_dead.subframe_offset, 0)

    def test_cli_calibrate_from_trace_offline(self) -> None:
        records = []
        for step in range(int(PERIOD_FRAMES * 2.8)):
            oc = (step + 541) % PERIOD_FRAMES
            if oc <= 1139:
                raw = round(748.0 * oc / 1139.0)
            else:
                raw = max(0, int(748.0 - 12.5 * (oc - 1139)))
            records.append({"t": round(step / 30.0, 4), "raw": raw})

        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "trace.json"
            trace_path.write_text(json.dumps({"records": records}), encoding="utf-8")
            rc = cli_main(
                ["calibrate", "--profile", "pc_1080p", "--from-trace", str(trace_path), "--no-save"]
            )
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
