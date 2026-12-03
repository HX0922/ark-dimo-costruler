"""Regression tests grounded in empirically measured live PC 1080p Arknights traces."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.pc.bitblt import BitBltCaptureBackend
from ark_costruler.capture.pc.window import (
    PCWindowInfo,
    format_resolution_guidance,
    format_startup_monitor_guidance,
)
from ark_costruler.capture.replay import SyntheticScenario, SyntheticSealReplayBackend
from ark_costruler.cli import _auto_select_pc_profile, build_parser, main as cli_main
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.direction import DirectionStateMachine
from ark_costruler.core.engine import RulerEngine
from ark_costruler.core.fusion import DualSourceFuser
from ark_costruler.core.lut import PERIOD_FRAMES, SealBarLUT, nominal_fill_px_for_oc
from ark_costruler.core.solver import MonotonicSolver
from ark_costruler.types import Direction, Frame, Rect, Resolution


class TestPc1080pEmpiricalCalibration(unittest.TestCase):
    def test_builtin_calibrated_pc_1080p_lut_autoloads(self) -> None:
        profile = resolve_profile("pc_1080p")
        self.assertEqual(profile.lut.builtin_lut_path, "configs/lut/pc_1080p.json")
        self.assertAlmostEqual(profile.lut.nominal_bar_width or 0.0, 748.8, places=4)
        self.assertAlmostEqual(profile.lut.nominal_bar_offset, 0.95, places=4)
        self.assertEqual(profile.lut.rise_frames, 1140)
        self.assertEqual(profile.lut.peak_frames, 0)

        engine = RulerEngine(profile, SyntheticSealReplayBackend(), auto_load_local_lut=True)
        lut = engine.clock.lut
        self.assertTrue(lut.calibrated)
        self.assertEqual(lut.full_px, 750)
        self.assertEqual(lut.entry_offset, 540)
        # Empirically measured entry pixel on live Restart: first_raw=354 (+2 pad = 356) -> oc=540
        self.assertEqual(lut.lookup(356, Direction.RISING), 540)
        self.assertEqual(lut.rising_plateau_span(356), 2)
        # Empirically measured peak: raw_right=748 (+2 pad = 750) -> oc=1140
        self.assertEqual(lut.lookup(750, Direction.RISING), 1140)
        # Natural 3-frame empty trough (oc=0,1,2 -> raw=0; oc=3 -> raw=1 -> fill=3)
        self.assertEqual(lut.lookup(3, Direction.RISING), 3)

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

    def test_pc_1080p_60hz_oversampling_closure_1_8_speed_and_occlusions(self) -> None:
        """Full 1,280-frame PC 1080p cycle at 60 Hz capture under Closure <0 (1/8 speed) & occlusions."""
        profile = resolve_profile("pc_1080p")
        lut = SealBarLUT.load(Path(__file__).resolve().parents[1] / "configs" / "lut" / "pc_1080p.json")
        clock = OrangeClock(profile, lut=lut, sampling_hz=60.0)

        orange = (252, 83, 17)
        dark = (10, 10, 12)
        white = (255, 255, 255)
        portrait = (168, 86, 64)
        skill_icon = (245, 215, 70)  # Bright yellow-white icon (rejected by is_orange)

        prev_total: int | None = None
        plateau_hits = 0
        trough_hits = 0
        reanchors = 0
        last_reading = None

        # Simulate 1,280 logic frames sampled at 60 Hz (2 capture ticks per logic frame)
        for logic_f in range(1280):
            oc = (540 + logic_f) % 1200
            fill = nominal_fill_px_for_oc(
                oc,
                full_px=750,
                rise_frames=1140,
                peak_frames=0,
                bar_width=748.8,
                bar_offset=0.95,
                scan_pad=2,
            )
            raw_fill = max(0, fill - 2) if fill >= 2 else 0

            # Closure < 0 worst-case 1/8 speed: 162px / 240 frames = 0.675 px/frame,
            # plus a 75-frame (2.5s) negative-DP dead-zone where white bar sits at 0.
            if 200 <= logic_f < 275:
                cb_fill = 0
            else:
                cb_fill = int(math.floor((logic_f * 0.675) % 162))

            for sub_tick in range(2):
                t_s = (logic_f * 2 + sub_tick) / 60.0

                def _sampler(
                    roi: Rect,
                    rf: int = raw_fill,
                    cf: int = cb_fill,
                    lf: int = logic_f,
                ):
                    if roi == profile.seal_bar_roi:
                        row = [orange] * rf + [dark] * (roi.width - rf)
                        # Left-edge Closure E2 portrait occlusion during operator selection (0..18px)
                        if 80 <= lf < 140 and rf > 30:
                            for idx in range(18):
                                row[idx] = portrait
                        # Mid-bar top-lane skill-ready icon cut (22px gap > fill_gap_tol=12)
                        if 320 <= lf < 360 and rf > 260:
                            for idx in range(180, 202):
                                row[idx] = skill_icon
                        return row
                    if roi == profile.cost_bar_roi:
                        return [white] * cf + [dark] * (roi.width - cf)
                    if roi == profile.battle_indicator_roi:
                        return [orange] * 50 + [dark] * (roi.width - 50)
                    return [dark] * roi.width

                frame = Frame(
                    width=1920,
                    height=1080,
                    timestamp_s=t_s,
                    pixel_format="callable",
                    row_sampler=_sampler,
                )
                r = clock.tick(frame)
                if prev_total is not None and r.total_frame is not None:
                    self.assertGreaterEqual(r.total_frame, prev_total)
                if r.total_frame is not None:
                    prev_total = r.total_frame
                if r.note == "costbar_assist_plateau":
                    plateau_hits += 1
                elif r.note in ("falling_trough_zero", "costbar_assist_trough"):
                    trough_hits += 1
                elif "reanchor" in r.note:
                    reanchors += 1
                last_reading = r

                # Verify exact frame 0 on battle entry
                if logic_f == 0 and sub_tick == 0:
                    self.assertEqual(r.total_frame, 0)
                    self.assertEqual(r.oc, 540)

        assert last_reading is not None and last_reading.total_frame is not None
        self.assertEqual(last_reading.cycle, 1)
        self.assertEqual(reanchors, 0)
        self.assertGreater(plateau_hits, 200)
        self.assertGreaterEqual(trough_hits, 1)
        self.assertAlmostEqual(last_reading.total_frame, 1279, delta=1)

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

    def test_bitblt_backend_raises_capture_error_on_invalid_hwnd(self) -> None:
        """Closed/restarted Arknights HWND raises CaptureError so RulerWorker auto-reconnects."""
        backend = BitBltCaptureBackend()
        backend._window = PCWindowInfo(
            hwnd=999999,
            title="明日方舟",
            pid=1234,
            client_rect=Rect(0, 0, 1920, 1080),
            class_name="UnityWndClass",
        )

        class _FakeUser32:
            def IsWindow(self, _hwnd: int) -> int:
                return 0

        backend._user32 = _FakeUser32()
        backend._gdi32 = object()
        with self.assertRaises(CaptureError):
            backend.grab_frame()

    def test_dib_surface_raii_stays_alive_while_frame_holds_reference(self) -> None:
        """Zero-copy _DibSurface keeps GDI bitmap alive after backend.stop() until Frame is freed."""
        from ark_costruler.capture.pc.bitblt import _DibSurface

        deleted: list[tuple[str, int]] = []

        class _FakeGdi32:
            def SelectObject(self, hdc: int, obj: int) -> int:
                deleted.append(("SelectObject", obj))
                return 1

            def DeleteObject(self, hbmp: int) -> int:
                deleted.append(("DeleteObject", hbmp))
                return 1

            def DeleteDC(self, hdc: int) -> int:
                deleted.append(("DeleteDC", hdc))
                return 1

        surface = _DibSurface(
            gdi32=_FakeGdi32(),
            hdc_mem=101,
            hbmp=202,
            old_obj=303,
            raw_buf=bytearray(16),
            arr_view=None,
            width=2,
            height=2,
        )
        frame = Frame(
            width=2,
            height=2,
            timestamp_s=0.0,
            pixels=memoryview(surface.raw_buf),
            pixel_format="bgra",
            metadata={"_surface_owner": surface},
        )
        del surface
        # Frame still holds _surface_owner -> GDI resources must NOT be deleted yet
        self.assertEqual(deleted, [])
        del frame
        # Dropping Frame triggers deterministic RAII cleanup
        self.assertEqual(deleted, [("SelectObject", 303), ("DeleteObject", 202), ("DeleteDC", 101)])

    def test_cli_calibrate_from_trace_offline(self) -> None:
        records = []
        for step in range(int(PERIOD_FRAMES * 2.8)):
            oc = (step + 540) % PERIOD_FRAMES
            if oc <= 1140:
                raw = max(0, round(748.8 * oc / 1140.0 - 0.95))
            else:
                raw = max(0, round(748.8 * (1200 - oc) / 60.0 - 0.95))
            records.append({"t": round(step / 30.0, 4), "raw": raw})

        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "trace.json"
            trace_path.write_text(json.dumps({"records": records}), encoding="utf-8")
            rc = cli_main(
                ["calibrate", "--profile", "pc_1080p", "--from-trace", str(trace_path), "--no-save"]
            )
            self.assertEqual(rc, 0)

    def test_pc_1440p_profile_unity_4_3_model_and_cli_pc_hud_parser(self) -> None:
        profile = resolve_profile("pc_1440p")
        self.assertEqual(profile.native_resolution, Resolution(2560, 1440))
        self.assertEqual(profile.lut.native_full_px, 1000)
        self.assertAlmostEqual(profile.lut.nominal_bar_width or 0.0, 998.4, places=4)
        self.assertAlmostEqual(profile.lut.nominal_bar_offset, 0.60, places=4)
        self.assertEqual(profile.lut.builtin_lut_path, "configs/lut/pc_1440p.json")
        self.assertEqual(profile.lut.rise_frames, 1140)
        self.assertEqual(profile.lut.entry_offset, 540)
        self.assertEqual(profile.seal_bar_roi, Rect(782, 131, 1000, 12))
        self.assertEqual(profile.cost_bar_roi, Rect(2343, 1117, 217, 8))

        # Built-in empirically calibrated pc_1440p LUT must autoload and match live peak, falling, trough & plateaus
        engine = RulerEngine(profile, SyntheticSealReplayBackend(), auto_load_local_lut=True)
        lut = engine.clock.lut
        self.assertTrue(lut.calibrated)
        self.assertEqual(lut.full_px, 1000)
        self.assertEqual(lut.lookup(474, Direction.RISING), 540)
        self.assertEqual(lut.lookup(1000, Direction.RISING), 1140)
        self.assertEqual(lut.lookup(983, Direction.FALLING), 1141)
        self.assertEqual(lut.lookup(967, Direction.FALLING), 1142)
        self.assertEqual(lut.lookup(18, Direction.FALLING), 1199)
        self.assertEqual(lut.lookup(4, Direction.RISING), 3)
        for live_plateau_px in (8, 15, 22, 417, 424, 480, 551, 931, 988, 995):
            self.assertEqual(lut.rising_plateau_span(live_plateau_px), 2)

        # Drive OrangeClock across 1,250 frames on synthetic 2560x1440 PC frames (crossing peak & wrap)
        clock = OrangeClock(profile, lut=lut)
        orange = (252, 83, 17)
        dark = (10, 10, 12)
        white = (255, 255, 255)
        prev_total = None
        last_reading = None
        for step in range(1250):
            oc = (540 + step) % 1200
            fill = nominal_fill_px_for_oc(
                oc,
                full_px=1000,
                rise_frames=1140,
                peak_frames=0,
                bar_width=998.4,
                bar_offset=0.60,
                scan_pad=2,
            )
            raw_fill = max(0, fill - 2) if fill >= 2 else 0
            cb_fill = (step * 2) % 216

            def _sampler(roi: Rect, rf: int = raw_fill, cf: int = cb_fill):
                if roi == profile.seal_bar_roi:
                    return [orange] * rf + [dark] * (roi.width - rf)
                if roi == profile.cost_bar_roi:
                    return [white] * cf + [dark] * (roi.width - cf)
                if roi == profile.battle_indicator_roi:
                    return [orange] * 50 + [dark] * (roi.width - 50)
                return [dark] * roi.width

            frame = Frame(
                width=2560,
                height=1440,
                timestamp_s=step / 30.0,
                pixel_format="callable",
                row_sampler=_sampler,
            )
            r = clock.tick(frame)
            if prev_total is not None and r.total_frame is not None:
                self.assertGreaterEqual(r.total_frame, prev_total)
            if r.total_frame is not None:
                prev_total = r.total_frame
            last_reading = r

        assert last_reading is not None and last_reading.total_frame is not None
        self.assertEqual(last_reading.cycle, 1)
        self.assertAlmostEqual(last_reading.total_frame, 1249, delta=2)

        # Verify pc-hud parser defaults to auto profile + auto backend + port 2606
        parser = build_parser()
        ns = parser.parse_args(["pc-hud"])
        self.assertEqual(ns.profile, "auto")
        self.assertEqual(ns.backend, "auto")
        self.assertEqual(ns.api_port, 2606)

        # Verify auto profile selection detects 2560x1440 vs 1920x1080 PC window
        fake_2k = [PCWindowInfo(hwnd=1, title="明日方舟", pid=100, client_rect=Rect(0, 0, 2560, 1440), class_name="UnityWndClass")]
        fake_1080 = [PCWindowInfo(hwnd=2, title="明日方舟", pid=101, client_rect=Rect(0, 0, 1920, 1080), class_name="UnityWndClass")]
        with patch("ark_costruler.cli.PCWindowLocator.find_windows", return_value=fake_2k):
            self.assertEqual(_auto_select_pc_profile(requested_profile="auto"), "pc_1440p")
        with patch("ark_costruler.cli.PCWindowLocator.find_windows", return_value=fake_1080):
            self.assertEqual(_auto_select_pc_profile(requested_profile="auto"), "pc_1080p")

        # Smoke-test probe-roi with pc_1080p and pc_1440p replay
        self.assertEqual(cli_main(["probe-roi", "--profile", "pc_1080p", "--backend", "replay"]), 0)
        self.assertEqual(cli_main(["probe-roi", "--profile", "pc_1440p", "--backend", "replay"]), 0)

    def test_profile_locked_launchers_for_3_standalone_builds(self) -> None:
        import importlib.util

        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        for fname, mod_name in (
            ("launch_pc_ruler.py", "_test_launch_pc"),
            ("launch_mumu_ruler.py", "_test_launch_mumu"),
        ):
            spec = importlib.util.spec_from_file_location(mod_name, scripts_dir / fname)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if fname == "launch_pc_ruler.py":
                self.assertEqual(mod._build_argv(["doctor"], default_profile="pc_1080p"), ["doctor"])
                argv_1080 = mod._build_argv([], default_profile="pc_1080p")
                self.assertIn("pc_1080p", argv_1080)
                argv_1440 = mod._build_argv([], default_profile="pc_1440p")
                self.assertIn("pc_1440p", argv_1440)
                argv_override = mod._build_argv(["--profile", "pc_1440p"], default_profile="pc_1080p")
                self.assertNotIn("pc_1080p", argv_override)
            else:
                self.assertEqual(mod._build_argv(["doctor"], default_profile="emulator_1440p"), ["doctor"])
                argv_emu = mod._build_argv([], default_profile="emulator_1440p")
                self.assertIn("emulator_1440p", argv_emu)

    def test_format_resolution_guidance_normal_and_ultrawide_monitors(self) -> None:
        res_1080 = Resolution(1920, 1080)
        res_1440 = Resolution(2560, 1440)

        # Normal 16:9 screens matching profile resolution -> borderless fullscreen guidance
        self.assertIn(
            "无边框全屏",
            format_resolution_guidance((1600, 900), res_1080, Resolution(1920, 1080)),
        )
        self.assertIn(
            "无边框全屏",
            format_resolution_guidance((1920, 1080), res_1440, Resolution(2560, 1440)),
        )
        # 16:9 screen smaller than 2K profile -> suggest 1080p build
        self.assertIn(
            "换1080p版",
            format_resolution_guidance((1920, 1080), res_1440, Resolution(1920, 1080)),
        )
        # 16:9 screen larger than 1080p profile (e.g. 4K or 2K) -> suggest 1920x1080 windowed
        msg_4k = format_resolution_guidance((3840, 2160), res_1080, Resolution(3840, 2160))
        self.assertIn("1920x1080窗口", msg_4k)
        self.assertNotIn("异形屏", msg_4k)

        # Non-16:9 / ultrawide / 16:10 displays ("异形屏")
        msg_uw_1080 = format_resolution_guidance((2560, 1080), res_1080, Resolution(2560, 1080))
        self.assertIn("异形屏", msg_uw_1080)
        self.assertIn("1920x1080窗口", msg_uw_1080)

        msg_16_10_1440 = format_resolution_guidance((2560, 1600), res_1440, Resolution(2560, 1600))
        self.assertIn("异形屏", msg_16_10_1440)
        self.assertIn("2560x1440窗口", msg_16_10_1440)

        # Ultrawide 3440x1440 cannot fit a windowed 2560x1440 (titlebar overflows height)
        msg_uw_1440 = format_resolution_guidance((3440, 1440), res_1440, Resolution(3440, 1440))
        self.assertIn("异形屏", msg_uw_1440)
        self.assertIn("1080p版", msg_uw_1440)

        # Unknown monitor fallback
        msg_none = format_resolution_guidance((1600, 900), res_1080, None)
        self.assertIn("无边框全屏", msg_none)
        self.assertIn("1920x1080窗口", msg_none)

    def test_pc_1080p_ui100_calibrated_lut_and_auto_switch(self) -> None:
        """Verify calibrated pc_1080p 100% LUT autoloads and OrangeClock auto-switches 90% <-> 100%."""
        profile = resolve_profile("pc_1080p")
        assert profile.alt_ui_scale is not None
        alt = profile.alt_ui_scale
        self.assertAlmostEqual(alt.ui_scaler, 1.0, places=4)
        self.assertEqual(alt.seal_bar_roi, Rect(546, 109, 832, 10))
        self.assertEqual(alt.cost_bar_roi, Rect(1740, 811, 180, 6))
        self.assertEqual(alt.native_full_px, 832)

        engine = RulerEngine(profile, SyntheticSealReplayBackend(), auto_load_local_lut=True)
        clock = engine.clock
        assert clock._alt_lut is not None
        self.assertTrue(clock._alt_lut.calibrated)
        self.assertEqual(clock._alt_lut.lookup(395, Direction.RISING), 540)
        self.assertEqual(clock._alt_lut.lookup(832, Direction.RISING), 1139)
        self.assertEqual(clock._alt_lut.lookup(819, Direction.FALLING), 1141)
        self.assertEqual(clock._alt_lut.lookup(14, Direction.FALLING), 1199)

        # Simulate battle frames where only the 100% UI scale ROI has the orange seal bar & white DP bar
        orange = (252, 83, 17)
        dark = (10, 10, 12)
        white = (255, 255, 255)

        def _make_ui100_frame(t_s: float, raw_right: int, cb_white: int) -> Frame:
            def _sampler(roi: Rect):
                if roi == alt.seal_bar_roi:
                    return [orange] * raw_right + [dark] * (roi.width - raw_right)
                if roi == alt.cost_bar_roi:
                    return [white] * cb_white + [dark] * (roi.width - cb_white)
                if roi == profile.battle_indicator_roi:
                    return [orange] * 40 + [dark] * (roi.width - 40)
                return [dark] * roi.width

            return Frame(
                width=1920,
                height=1080,
                timestamp_s=t_s,
                pixel_format="callable",
                row_sampler=_sampler,
            )

        # Tick 1 hits alt_switch_hits=1; Tick 2 locks onto UI100 and switches both seal & costbar ROIs
        r1 = clock.tick(_make_ui100_frame(0.0, 393, 25))
        self.assertAlmostEqual(clock.active_ui_scaler, 0.9, places=4)
        self.assertEqual(r1.note, "seal_not_seen_yet")

        r2 = clock.tick(_make_ui100_frame(1.0 / 60.0, 393, 30))
        self.assertAlmostEqual(clock.active_ui_scaler, 1.0, places=4)
        self.assertEqual(clock.active_seal_roi, alt.seal_bar_roi)
        self.assertEqual(clock.costbar.cost_bar_roi, alt.cost_bar_roi)
        self.assertEqual(r2.total_frame, 0)
        self.assertEqual(r2.oc, 540)
        self.assertEqual(r2.costbar_px, 30)

        # Verify subsequent DP bar movement is genuinely read from the 100% cost_bar_roi
        r3 = clock.tick(_make_ui100_frame(2.0 / 60.0, 394, 42))
        self.assertEqual(r3.costbar_px, 42)

        # Verify pc_1440p disables 90%-specific cursor_subpixel when switching to 100% and re-enables at 90%
        p1440 = resolve_profile("pc_1440p")
        c1440 = OrangeClock(p1440)
        self.assertTrue(c1440.cursor_subpixel.enabled)
        c1440._apply_ui_scale(True)
        self.assertFalse(c1440.cursor_subpixel.enabled)
        self.assertEqual(c1440.costbar.cost_bar_roi, p1440.alt_ui_scale.cost_bar_roi)  # type: ignore[union-attr]
        c1440._apply_ui_scale(False)
        self.assertTrue(c1440.cursor_subpixel.enabled)
        self.assertEqual(c1440.costbar.cost_bar_roi, p1440.cost_bar_roi)

    def test_pc_1440p_ui100_calibrated_lut_and_trough_out_of_battle_debounce(self) -> None:
        """Verify calibrated pc_1440p 100% LUT autoloads and trough 1-tick battle flash never resets."""
        profile = resolve_profile("pc_1440p")
        assert profile.alt_ui_scale is not None
        alt = profile.alt_ui_scale
        self.assertEqual(alt.native_full_px, 1109)
        self.assertAlmostEqual(alt.nominal_bar_offset, 2.0, places=4)

        engine = RulerEngine(profile, SyntheticSealReplayBackend(), auto_load_local_lut=True)
        clock = engine.clock
        assert clock._alt_lut is not None
        self.assertTrue(clock._alt_lut.calibrated)
        self.assertEqual(clock._alt_lut.full_px, 1109)
        self.assertEqual(clock._alt_lut.lookup(526, Direction.RISING), 541)
        self.assertEqual(clock._alt_lut.lookup(1108, Direction.RISING), 1139)
        self.assertEqual(clock._alt_lut.lookup(1109, Direction.RISING), 1140)
        self.assertEqual(clock._alt_lut.lookup(1091, Direction.FALLING), 1141)
        self.assertEqual(clock._alt_lut.lookup(18, Direction.FALLING), 1199)

        orange = (252, 83, 17)
        dark = (10, 10, 12)
        white = (255, 255, 255)

        def _make_frame(t_s: float, raw_right: int, cb_white: int, *, battle_hud: bool = True) -> Frame:
            def _sampler(roi: Rect):
                if roi == alt.seal_bar_roi:
                    return [orange] * raw_right + [dark] * (roi.width - raw_right)
                if roi == alt.cost_bar_roi:
                    return [white] * cb_white + [dark] * (roi.width - cb_white)
                if roi == profile.battle_indicator_roi:
                    return ([orange] * 48 + [dark] * (roi.width - 48)) if battle_hud else [dark] * roi.width
                return [dark] * roi.width

            return Frame(
                width=2560,
                height=1440,
                timestamp_s=t_s,
                pixel_format="callable",
                row_sampler=_sampler,
            )

        # Auto-switch to UI100 on 2 ticks near peak, then walk into falling -> trough -> Cycle 1
        t = 0.0
        dt = 1.0 / 60.0
        clock.tick(_make_frame(t, 1106, 235))
        t += dt
        r_lock = clock.tick(_make_frame(t, 1107, 239))
        self.assertAlmostEqual(clock.active_ui_scaler, 1.0, places=4)
        self.assertEqual(r_lock.oc, 1140)

        # Walk falling ramp down to oc=1199 (raw_right=16)
        for oc in range(1141, 1200):
            t += dt
            rr = max(0, round((832.0 * 4.0 / 3.0) * (1200 - oc) / 60.0 - 2.0))
            clock.tick(_make_frame(t, rr, (oc - 1140) * 2))

        # Empty trough: oc=0 (battle_hud=True), then 2-tick transient flash (battle_hud=False)
        t += dt
        r_zero = clock.tick(_make_frame(t, 0, 120, battle_hud=True))
        self.assertEqual(r_zero.cycle, 1)
        self.assertEqual(r_zero.oc, 0)

        for _ in range(2):
            t += dt
            r_flash = clock.tick(_make_frame(t, 0, 122, battle_hud=False))
            # Must NOT reset battle during transient <300ms flash!
            self.assertTrue(r_flash.in_battle)
            self.assertIsNotNone(r_flash.total_frame)

        # Next tick: raw_right=1 (raw=3 -> oc=3) must seamlessly continue Cycle 1 (NOT re-lock!)
        t += dt
        r_c1 = clock.tick(_make_frame(t, 1, 124, battle_hud=True))
        self.assertEqual(r_c1.cycle, 1)
        self.assertEqual(r_c1.oc, 3)
        self.assertNotIn("initial_lock", r_c1.note)

        # Genuine exit out of battle (> 0.30s dark) must reset cleanly to IDLE
        r_exit = r_c1
        for _ in range(20):
            t += dt
            r_exit = clock.tick(_make_frame(t, 0, 0, battle_hud=False))
        self.assertFalse(r_exit.in_battle)
        self.assertEqual(r_exit.note, "out_of_battle")

    def test_unified_pc_guidance_auto_profile_and_runtime_hot_switch(self) -> None:
        """Verify unified PC startup guidance, auto-profile monitor fallback, and worker hot-switch."""
        from ark_costruler.ui.viewmodel import OverlayViewModel
        from ark_costruler.ui.worker import RulerWorker

        res_1080 = Resolution(1920, 1080)
        res_1440 = Resolution(2560, 1440)

        # Startup guidance: 2560x1440 & 1920x1080 -> borderless fullscreen; ultrawide/4K/other -> 1920x1080 window
        self.assertIn("无边框全屏", format_startup_monitor_guidance(Resolution(2560, 1440)))
        self.assertIn("无边框全屏", format_startup_monitor_guidance(Resolution(1920, 1080)))
        uw_wait = format_startup_monitor_guidance(Resolution(3440, 1440))
        self.assertIn("异形屏", uw_wait)
        self.assertIn("1920x1080窗口", uw_wait)
        k4_wait = format_startup_monitor_guidance(Resolution(3840, 2160))
        self.assertNotIn("异形屏", k4_wait)
        self.assertIn("1920x1080窗口", k4_wait)

        # Unified PC non-native guidance
        self.assertEqual(
            format_resolution_guidance((1600, 900), res_1080, Resolution(1920, 1080), unified_pc=True),
            "1600x900 请设无边框全屏",
        )
        self.assertEqual(
            format_resolution_guidance((1600, 900), res_1440, Resolution(2560, 1440), unified_pc=True),
            "1600x900 请设无边框全屏",
        )
        self.assertEqual(
            format_resolution_guidance((3440, 1440), res_1080, Resolution(3440, 1440), unified_pc=True),
            "3440x1440 异形屏，请设1920x1080窗口",
        )
        self.assertEqual(
            format_resolution_guidance((3840, 2160), res_1080, Resolution(3840, 2160), unified_pc=True),
            "3840x2160 请设1920x1080窗口",
        )

        # Monitor fallback when Arknights window isn't open yet
        with patch("ark_costruler.cli.PCWindowLocator.find_windows", return_value=[]):
            with patch("ark_costruler.cli.get_window_monitor_resolution", return_value=Resolution(2560, 1440)):
                self.assertEqual(_auto_select_pc_profile(requested_profile="auto"), "pc_1440p")
            with patch("ark_costruler.cli.get_window_monitor_resolution", return_value=Resolution(3440, 1440)):
                self.assertEqual(_auto_select_pc_profile(requested_profile="auto"), "pc_1080p")

        # Runtime hot-switch: start on pc_1080p, receive a 2560x1440 frame -> switches to pc_1440p cleanly
        p1080 = resolve_profile("pc_1080p")
        p1440 = resolve_profile("pc_1440p")
        sc_1440 = SyntheticScenario(resolution=Resolution(2560, 1440), total_ticks=10)
        b_1440 = SyntheticSealReplayBackend(scenario=sc_1440)
        b_after = SyntheticSealReplayBackend(scenario=sc_1440)
        engine = RulerEngine(p1080, b_1440, auto_load_local_lut=True)
        vm = OverlayViewModel(engine)
        switched_calls: list[tuple[int, int]] = []

        def _switcher(frame_res: tuple[int, int]):
            switched_calls.append(frame_res)
            if frame_res == (2560, 1440) and engine.profile.name != "pc_1440p":
                return p1440, b_after
            return None

        import time

        worker = RulerWorker(engine, vm, target_hz=60.0, auto_reconnect=False, profile_switcher=_switcher)
        worker.start()
        deadline = time.perf_counter() + 1.5
        while engine.profile.name != "pc_1440p" and time.perf_counter() < deadline:
            time.sleep(0.01)
        worker.stop()
        self.assertIn((2560, 1440), switched_calls)
        self.assertEqual(engine.profile.name, "pc_1440p")
        self.assertTrue(engine.clock.lut.calibrated)
        self.assertEqual(engine.clock.lut.full_px, 1000)


if __name__ == "__main__":
    unittest.main()
