"""Unit tests for 2-cycle wall-clock bucket-median self-calibration (§3.4)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ark_costruler.core.calibration import SelfCalibrator
from ark_costruler.core.lut import PERIOD_FRAMES, SealBarLUT, nominal_fill_px_for_oc
from ark_costruler.types import Direction, Resolution


class TestSelfCalibration(unittest.TestCase):
    def test_two_cycle_wall_clock_calibration_builds_and_persists_lut(self) -> None:
        cal = SelfCalibrator(cross_check_tol_px=3.0)
        # Simulate ~2.6 cycles at 0.2x slow-motion (e.g. 6 logic frames/sec -> 200s per 1200f cycle),
        # sampled every 0.03s -> ~6666 samples/cycle; use 1 sample per logic frame here for fast unit test
        dt = 1.0 / 6.0
        full_px = 1109  # Machine-specific +1px difference vs nominal 1108
        for step in range(int(PERIOD_FRAMES * 2.8)):
            oc = (step + 700) % PERIOD_FRAMES
            px = nominal_fill_px_for_oc(oc, full_px=full_px)
            # Add tiny +/-1px occasional glitch to verify median robustness
            if step % 29 == 0 and 5 < px < full_px - 5:
                px += 1
            cal.add_sample(px, step * dt)

        self.assertTrue(cal.has_enough_cycles())
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "local_lut.json"
            result = cal.finalize(
                resolution=Resolution(2560, 1440),
                profile_name="pc_1440p",
                save_path=out_path,
            )
            self.assertTrue(result.ok, result.message)
            self.assertIsNotNone(result.lut)
            assert result.lut is not None
            self.assertTrue(result.lut.calibrated)
            self.assertEqual(result.lut.full_px, full_px)
            self.assertLessEqual(result.cross_check_error_px, 1.5)
            # Check lookup accuracy around mid-rise
            mid_px = nominal_fill_px_for_oc(600, full_px=full_px)
            self.assertAlmostEqual(result.lut.lookup(mid_px, Direction.RISING), 600, delta=3)
            # Verify persisted JSON reloads cleanly
            reloaded = SealBarLUT.load(out_path)
            self.assertEqual(reloaded.full_px, full_px)
            self.assertTrue(reloaded.calibrated)

    def test_polluted_second_cycle_fails_cross_check(self) -> None:
        cal = SelfCalibrator(cross_check_tol_px=3.0)
        dt = 1.0 / 6.0
        for step in range(int(PERIOD_FRAMES * 2.8)):
            oc = (step + 700) % PERIOD_FRAMES
            px = nominal_fill_px_for_oc(oc, full_px=1108)
            # Corrupt the second complete cycle heavily (e.g. prolonged occlusion)
            if PERIOD_FRAMES * 1.5 <= step <= PERIOD_FRAMES * 2.1:
                px = max(0, px - 120)
            cal.add_sample(px, step * dt)

        result = cal.finalize(
            resolution=Resolution(2560, 1440),
            profile_name="emulator_1440p",
            save_path=None,
        )
        self.assertFalse(result.ok)
        self.assertIsNone(result.lut)
        self.assertGreater(result.cross_check_error_px, 3.0)


if __name__ == "__main__":
    unittest.main()
