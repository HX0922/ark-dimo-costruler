"""Unit tests for the 5-stage seal-bar recognition pipeline and occlusion boundaries."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ark_costruler.capture.replay import (
    DARK_BG_RGB,
    OCCLUDE_RGB,
    ORANGE_RGB,
    SyntheticScenario,
    SyntheticSealReplayBackend,
)
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.direction import DirectionStateMachine
from ark_costruler.core.frontend import extract_candidates
from ark_costruler.core.lut import (
    PERIOD_FRAMES,
    SealBarLUT,
    build_nominal_lut,
    is_native_resolution,
    nominal_fill_px_for_oc,
)
from ark_costruler.core.solver import MonotonicSolver
from ark_costruler.types import ClockSource, Direction, Resolution


class TestStage1Frontend(unittest.TestCase):
    def test_gap_bridging_and_scan_pad(self) -> None:
        # 100px orange with a 10px white cursor gap (< FILL_GAP_TOL=12) bridged into one run
        row = [ORANGE_RGB] * 50 + [(255, 255, 255)] * 10 + [ORANGE_RGB] * 40 + [DARK_BG_RGB] * 50
        cands = extract_candidates(row, fill_gap_tol=12, scan_pad=2)
        self.assertEqual(cands, [102])

    def test_multi_candidate_mid_bar_split_preserves_right_front_edge(self) -> None:
        # Occlusion > 12px splits bar into left (len=300) and right (len=140, right_edge=500)
        row = (
            [ORANGE_RGB] * 300
            + [OCCLUDE_RGB] * 60
            + [ORANGE_RGB] * 140
            + [DARK_BG_RGB] * 200
        )
        cands = extract_candidates(row, fill_gap_tol=12, scan_pad=2)
        self.assertEqual(cands, [302, 502])

    def test_left_edge_portrait_occlusion_keeps_right_edge_anchor(self) -> None:
        # Operator portrait occludes leftmost 200px; true right edge remains 450px
        row = [OCCLUDE_RGB] * 200 + [ORANGE_RGB] * 250 + [DARK_BG_RGB] * 100
        cands = extract_candidates(row, fill_gap_tol=12, scan_pad=2)
        self.assertEqual(cands, [452])


class TestStage2LUT(unittest.TestCase):
    def test_native_resolution_guard(self) -> None:
        self.assertTrue(is_native_resolution(Resolution(2560, 1440)))
        self.assertTrue(is_native_resolution(Resolution(1920, 1080)))
        self.assertFalse(is_native_resolution(Resolution(1600, 900)))
        self.assertFalse(is_native_resolution(Resolution(3840, 2160)))

    def test_lut_clamps_to_full_px_and_persists(self) -> None:
        lut = build_nominal_lut(full_px=1108)
        # Rising is monotonic non-decreasing and conservative
        for px in range(1, lut.full_px + 1):
            self.assertGreaterEqual(lut.rise_oc[px], lut.rise_oc[px - 1])
        # Over-wide fill (e.g. ROI width 1112 + SCAN_PAD) clamps to lut.full_px
        self.assertEqual(lut.lookup(1115, Direction.RISING), lut.rise_oc[1108])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lut.json"
            lut.save(path)
            loaded = SealBarLUT.load(path)
            self.assertEqual(loaded.full_px, lut.full_px)
            self.assertEqual(loaded.rise_oc, lut.rise_oc)
            self.assertEqual(loaded.fall_oc, lut.fall_oc)


class TestStage3DirectionFSM(unittest.TestCase):
    def test_full_cycle_transitions(self) -> None:
        fsm = DirectionStateMachine(armed_threshold_px=930, fall_drop_px=16, near_empty_px=26)
        self.assertEqual(fsm.direction, Direction.RISING)
        fsm.update(500)
        self.assertEqual(fsm.direction, Direction.RISING)
        fsm.update(950)
        self.assertEqual(fsm.direction, Direction.ARMED)
        fsm.update(1108)
        self.assertEqual(fsm.direction, Direction.ARMED)
        fsm.update(1080)  # drop 28 >= 16
        self.assertEqual(fsm.direction, Direction.FALLING)
        fsm.update(12)
        self.assertEqual(fsm.direction, Direction.FALLING)
        fsm.update(20)  # prev 12 <= 26 and rising -> wrap!
        self.assertEqual(fsm.direction, Direction.RISING)
        self.assertEqual(fsm.cycle, 1)


class TestStage4And5OcclusionEdgeCases(unittest.TestCase):
    def setUp(self) -> None:
        self.lut = build_nominal_lut(full_px=1108)

    def _make_solver(self) -> MonotonicSolver:
        fsm = DirectionStateMachine(armed_threshold_px=930, fall_drop_px=16, near_empty_px=26)
        return MonotonicSolver(self.lut, fsm, confirm_advance=8)

    def test_full_cycle_monotonic_tracking(self) -> None:
        profile = resolve_profile("pc_1440p")
        scenario = SyntheticScenario(
            resolution=profile.native_resolution,
            full_px=profile.lut.native_full_px,
            start_oc=profile.lut.entry_offset,
            total_ticks=1400,
            frames_per_tick=1,
            hz=60.0,
        )
        backend = SyntheticSealReplayBackend(
            scenario,
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
        )
        clock = OrangeClock(profile)
        readings = []
        with backend:
            while (frame := backend.grab_frame()) is not None:
                readings.append(clock.tick(frame))

        self.assertEqual(len(readings), 1400)
        # Verify strict monotonicity across the entire 1400-frame span (including peak & wrap)
        prev_frame = readings[0].total_frame
        assert prev_frame is not None
        for r in readings[1:]:
            self.assertIsNotNone(r.total_frame)
            assert r.total_frame is not None
            self.assertGreaterEqual(r.total_frame, prev_frame)
            prev_frame = r.total_frame
        self.assertEqual(readings[-1].cycle, 1)
        self.assertAlmostEqual(readings[-1].total_frame, 1399, delta=3)

    def test_edge_case_b_detail_page_fade_in_shrink_blocked(self) -> None:
        """§3.1(b): Fade-in compressing bar (71 -> 50 -> 9 -> 3 px) must NOT jump +1107."""
        solver = self._make_solver()
        # Establish anchor around px=71 in RISING
        r0 = solver.observe([71], is_paused=True, hz=60.0)
        anchor = r0.total_frame
        assert anchor is not None

        for shrunk_px in (50, 9, 3, 2, 1):
            res = solver.observe([shrunk_px], is_paused=True, hz=60.0)
            self.assertEqual(res.total_frame, anchor)
            self.assertEqual(res.cycle, 0)

    def test_edge_case_c_falling_end_full_cover_blocked_by_cap_tight(self) -> None:
        """§3.1(c): Portrait full-bar cover at end of falling (fill=0 -> oc=1199) blocked by cap_tight."""
        solver = self._make_solver()
        # Step smoothly through ARMED -> peak -> end of FALLING (oc=1130..1195)
        for oc in range(1130, 1196):
            px = nominal_fill_px_for_oc(oc, full_px=1108)
            solver.observe([px], is_paused=False, hz=60.0)

        self.assertEqual(solver.fsm.direction, Direction.FALLING)
        before = solver.current_total_frame
        assert before is not None
        # Sudden portrait full cover reads fill=0 (oc=1199 -> +4 jump > cap_tight=2 while paused)
        res = solver.observe([0], is_paused=True, hz=60.0)
        self.assertEqual(res.total_frame, before)
        self.assertTrue(res.frozen)

    def test_edge_case_d_myrtle_skill_icon_mid_split_multi_candidate(self) -> None:
        """§3.1(d): Mid-bar split hands both left-fragment and right-front-edge to solver."""
        solver = self._make_solver()
        # Lock at oc=500 (~486px)
        start_px = nominal_fill_px_for_oc(500, full_px=1108)
        solver.observe([start_px], is_paused=False, hz=60.0)
        prev = solver.current_total_frame
        assert prev is not None

        # Next 5 frames: Myrtle icon splits bar, so longest run is left fragment (~300px),
        # while true front edge is candidate[1]
        for oc in range(501, 506):
            true_px = nominal_fill_px_for_oc(oc, full_px=1108)
            res = solver.observe([300, true_px], is_paused=False, hz=60.0)
            self.assertFalse(res.frozen)
            self.assertIsNotNone(res.total_frame)
            assert res.total_frame is not None
            self.assertGreaterEqual(res.total_frame, prev)
            prev = res.total_frame

        self.assertGreater(prev, 500 - 541)

    def test_edge_case_e_static_vfx_residue_cannot_pin_unpaused_clock(self) -> None:
        """§3.1(e): Static false source at Δ=0 loses to any positive Δ when unpaused."""
        solver = self._make_solver()
        px0 = nominal_fill_px_for_oc(400, full_px=1108)
        r0 = solver.observe([px0], is_paused=False, hz=60.0)
        assert r0.total_frame is not None

        # Candidate[0] is static VFX pinned at px0 (Δ=0); candidate[1] is real moving bar
        px1 = nominal_fill_px_for_oc(402, full_px=1108)
        r1 = solver.observe([px0, px1], is_paused=False, hz=60.0)
        self.assertGreater(r1.total_frame, r0.total_frame)  # type: ignore[operator]

    def test_non_native_resolution_falls_back_to_costbar_and_occlusion_freezes(self) -> None:
        # 1. Non-native resolution -> COSTBAR_FALLBACK
        profile = resolve_profile("pc_1440p")
        bad_scenario = SyntheticScenario(
            resolution=Resolution(1600, 900),
            full_px=1108,
            total_ticks=5,
        )
        backend_bad = SyntheticSealReplayBackend(
            bad_scenario,
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
        )
        clock = OrangeClock(profile)
        with backend_bad:
            f = backend_bad.grab_frame()
            assert f is not None
            r = clock.tick(f)
            self.assertEqual(r.source, ClockSource.COSTBAR_FALLBACK)
            self.assertEqual(r.note, "non_native_resolution")

        # 2. Native resolution + transient total occlusion -> ORANGE_FROZEN (never costbar flicker)
        def _blank_on_tick_3(tick_idx: int, _oc: int, row: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
            if tick_idx == 3:
                return [DARK_BG_RGB] * len(row)
            return row

        good_scenario = SyntheticScenario(
            resolution=Resolution(2560, 1440),
            full_px=1108,
            total_ticks=6,
        )
        backend_good = SyntheticSealReplayBackend(
            good_scenario,
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
            occlusion_hook=_blank_on_tick_3,
        )
        clock2 = OrangeClock(profile)
        results = []
        with backend_good:
            while (frame := backend_good.grab_frame()) is not None:
                results.append(clock2.tick(frame))

        self.assertEqual(results[2].source, ClockSource.ORANGE_SEAL)
        self.assertEqual(results[3].source, ClockSource.ORANGE_FROZEN)
        # While seal bar is transiently occluded on tick 3, the moving white DP bar acts as
        # secondary criterion (+1 frame) without flickering to COSTBAR_FALLBACK.
        self.assertEqual(results[3].note, "costbar_assist_occlusion")
        self.assertEqual(results[3].total_frame, results[2].total_frame + 1)  # type: ignore[operator]

    def test_quantization_plateau_smooth_advance_and_post_occlusion_reanchor(self) -> None:
        """1080p/30Hz integer-pixel plateaus advance smoothly; post-occlusion requires CONFIRM_ADVANCE=8."""
        lut_750 = build_nominal_lut(full_px=750)
        fsm = DirectionStateMachine(armed_threshold_px=630, fall_drop_px=11, near_empty_px=18)
        solver = MonotonicSolver(lut_750, fsm, confirm_advance=8)

        # Anchor at 440px, hold 2 ticks on same integer pixel (normal 1080p plateau), then +1px
        r0 = solver.observe([440], is_paused=False, hz=30.0)
        r1 = solver.observe([440], is_paused=False, hz=30.0)
        r2 = solver.observe([440], is_paused=False, hz=30.0)
        r3 = solver.observe([441], is_paused=False, hz=30.0)
        self.assertEqual(r1.note, "unpaused_zero_delta_hold")
        self.assertEqual(r2.note, "unpaused_zero_delta_hold")
        self.assertEqual(r3.note, "synced_advance")
        self.assertGreater(r3.total_frame, r0.total_frame)  # type: ignore[operator]

        # Now simulate genuine full occlusion -> recovery must wait for CONFIRM_ADVANCE=8 net advance
        solver.observe([], is_paused=False, hz=30.0)
        before_reanchor = solver.current_total_frame
        assert before_reanchor is not None
        # Static fake blob after occlusion (443px repeated 5 times) has net_advance=0 -> stays frozen
        for _ in range(5):
            r_fake = solver.observe([443], is_paused=False, hz=30.0)
            self.assertEqual(r_fake.total_frame, before_reanchor)
            self.assertTrue(r_fake.frozen)

        # Real bar moving +1px per tick eventually accumulates >= 8 frames and commits
        committed = False
        for px in range(444, 456):
            res = solver.observe([px], is_paused=False, hz=30.0)
            if res.note == "reanchor_confirmed":
                committed = True
                break
        self.assertTrue(committed)

    def test_dimmed_seal_bar_auto_detects_pause_without_metadata(self) -> None:
        """Real PC client dims seal orange from (252,83,17) to (126,41,8) during PAUSE."""
        from ark_costruler.types import Frame

        profile = resolve_profile("pc_1080p")
        clock = OrangeClock(profile)

        def _make_frame(orange_rgb: tuple[int, int, int], ts: float) -> Frame:
            def _sampler(roi):
                if roi == profile.seal_bar_roi:
                    return [orange_rgb] * 440 + [DARK_BG_RGB] * (roi.width - 440)
                return [DARK_BG_RGB] * roi.width

            return Frame(
                width=1920,
                height=1080,
                timestamp_s=ts,
                pixel_format="callable",
                row_sampler=_sampler,
                metadata={},  # No metadata override: rely purely on pixel detection
            )

        r_paused = clock.tick(_make_frame((126, 41, 8), 0.0))
        r_running = clock.tick(_make_frame((252, 83, 17), 0.033))
        self.assertTrue(r_paused.in_battle)
        self.assertTrue(r_paused.is_paused)
        self.assertTrue(r_running.in_battle)
        self.assertFalse(r_running.is_paused)

    def test_dual_source_fuser_resolves_plateau_subframe_strictly_bounded(self) -> None:
        """Secondary DP bar resolves +1 sub-frame inside red-bar pixel plateau without drift."""
        from ark_costruler.core.fusion import DualSourceFuser

        lut = build_nominal_lut(full_px=750)
        # Find a rising pixel with span == 2 (maps to 2 consecutive logic frames)
        plateau_px = next(px for px in range(100, 700) if lut.rise_pixel_span(px) == 2)
        lo, hi = lut.rise_pixel_bounds(plateau_px)
        self.assertEqual(hi - lo, 1)

        fuser = DualSourceFuser()
        # Tick 0: enters plateau_px -> offset 0
        f0 = fuser.update(
            lut=lut,
            seal_px=plateau_px,
            cycle=0,
            direction=Direction.RISING,
            is_paused=False,
            frozen=False,
            costbar_px=57,
            costbar_total_px=162,
        )
        self.assertEqual(f0.subframe_offset, 0)

        # Tick 1: red bar stays on plateau_px, DP bar +1px -> offset becomes 1 (hi)
        f1 = fuser.update(
            lut=lut,
            seal_px=plateau_px,
            cycle=0,
            direction=Direction.RISING,
            is_paused=False,
            frozen=False,
            costbar_px=58,
            costbar_total_px=162,
        )
        self.assertEqual(f1.subframe_offset, 1)
        self.assertTrue(f1.fusion_used)

        # Tick 2: even if DP bar advances again on same red pixel, offset MUST stay clamped at 1
        f2 = fuser.update(
            lut=lut,
            seal_px=plateau_px,
            cycle=0,
            direction=Direction.RISING,
            is_paused=False,
            frozen=False,
            costbar_px=59,
            costbar_total_px=162,
        )
        self.assertEqual(f2.subframe_offset, 1)

        # Tick 3: red bar advances to plateau_px + 1 -> offset snaps back to 0 cleanly
        f3 = fuser.update(
            lut=lut,
            seal_px=plateau_px + 1,
            cycle=0,
            direction=Direction.RISING,
            is_paused=False,
            frozen=False,
            costbar_px=60,
            costbar_total_px=162,
        )
        self.assertEqual(f3.subframe_offset, 0)
        self.assertGreater(lut.rise_oc[plateau_px + 1], lo + 1 - 1)


class TestGameTimecode10thSecond(unittest.TestCase):
    def test_tenth_second_has_31_frames(self) -> None:
        from ark_costruler.compat.timeline import frames_to_game_timecode, game_timecode_to_frames

        self.assertEqual(frames_to_game_timecode(299), "00:09:29")
        self.assertEqual(frames_to_game_timecode(300), "00:10:00")
        self.assertEqual(frames_to_game_timecode(330), "00:10:30")
        self.assertEqual(frames_to_game_timecode(331), "00:11:00")
        self.assertEqual(frames_to_game_timecode(361), "00:12:00")
        for f in (0, 29, 30, 299, 300, 329, 330, 331, 361, 1200):
            self.assertEqual(game_timecode_to_frames(frames_to_game_timecode(f)), f)


if __name__ == "__main__":
    unittest.main()
