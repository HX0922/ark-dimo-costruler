"""Unit tests for RulerWorker, auto-reconnect, MuMu docking math, and Tkinter floating HUD."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.emulator.window import (
    clamp_overlay_position,
    compute_dock_position,
    rect_intersects_any,
)
from ark_costruler.capture.replay import SyntheticScenario, SyntheticSealReplayBackend
from ark_costruler.compat.timeline import frames_to_game_sec_frame, game_sec_frame_to_frames
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.color import is_orange
from ark_costruler.core.engine import RulerEngine
from ark_costruler.core.lut import nominal_fill_px_for_oc
from ark_costruler.types import ClockSource, Frame, PlatformKind, Rect
from ark_costruler.ui.tk_overlay import OverlayPrefs, TkCostRulerOverlay, is_tkinter_available
from ark_costruler.ui.viewmodel import OverlayViewModel
from ark_costruler.ui.worker import RulerWorker


class _FlakyBackend(CaptureBackend):
    """Fails the first N ``start()`` attempts then delegates to a replay backend."""

    name = "flaky"
    platform = PlatformKind.EMULATOR

    def __init__(self, inner: CaptureBackend, fail_starts: int = 1) -> None:
        self.inner = inner
        self.fail_starts = fail_starts
        self.start_attempts = 0
        self.stop_calls = 0

    def start(self) -> None:
        self.start_attempts += 1
        if self.start_attempts <= self.fail_starts:
            raise CaptureError("emulator booting")
        self.inner.start()

    def grab_frame(self) -> Frame | None:
        return self.inner.grab_frame()

    def stop(self) -> None:
        self.stop_calls += 1
        self.inner.stop()


class TestRulerWorkerAndDocking(unittest.TestCase):
    def test_worker_auto_reconnects_and_runs_threadsafe_commands(self) -> None:
        profile = resolve_profile("emulator_1440p")
        replay = SyntheticSealReplayBackend(
            SyntheticScenario(
                resolution=profile.native_resolution,
                full_px=profile.lut.native_full_px,
                start_oc=profile.lut.entry_offset,
                total_ticks=200,
                hz=60.0,
            ),
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
            loop=True,
        )
        flaky = _FlakyBackend(replay, fail_starts=1)
        engine = RulerEngine(profile, flaky, auto_load_local_lut=False)
        vm = OverlayViewModel(engine)
        worker = RulerWorker(
            engine,
            vm,
            target_hz=120.0,
            reconnect_interval_s=0.05,
            auto_reconnect=True,
        )

        worker.start()
        try:
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                st, tel = worker.get_view()
                if tel.connected and st.badge_text == "SEAL":
                    break
                time.sleep(0.02)

            st, tel = worker.get_view()
            self.assertGreaterEqual(flaky.start_attempts, 2)
            self.assertTrue(tel.connected)
            self.assertEqual(st.badge_text, "SEAL")

            # Thread-safe commands immediately reflect in view state
            worker.run_command(lambda v: v.toggle_lap_timer())
            worker.run_command(lambda v: v.adjust_timer(30))
            st2, _ = worker.get_view()
            self.assertTrue(st2.lap_active)
            self.assertTrue(st2.relative_text.startswith("+"))

            worker.run_command(lambda v: v.reset_timer())
            st3, _ = worker.get_view()
            self.assertTrue(st3.can_undo_reset)
            worker.run_command(lambda v: v.undo_reset_timer())
            st4, _ = worker.get_view()
            self.assertFalse(st4.can_undo_reset)
        finally:
            worker.stop()
        self.assertFalse(worker.is_running)
        self.assertGreaterEqual(flaky.stop_calls, 1)

    def test_secondary_costbar_bridges_trough_and_occlusion_then_master_overwrites(self) -> None:
        profile = resolve_profile("emulator_1440p")
        clock = OrangeClock(profile)
        ts = 0.0

        def _make(raw_red: int, white_dp: int, *, paused: bool = False) -> Frame:
            nonlocal ts
            ts += 1.0 / 30.0

            def _sampler(roi: Rect) -> list[tuple[int, int, int]]:
                if roi == profile.seal_bar_roi:
                    return [(252, 83, 17)] * raw_red + [(5, 6, 7)] * max(0, roi.width - raw_red)
                if roi == profile.cost_bar_roi:
                    return [(255, 255, 255)] * white_dp + [(65, 65, 65)] * max(0, roi.width - white_dp)
                return [(5, 6, 7)] * roi.width

            return Frame(
                width=2560,
                height=1440,
                timestamp_s=ts,
                pixel_format="callable",
                row_sampler=_sampler,
                metadata={"in_battle": True, "is_paused": paused},
            )

        # 1. Establish lock near end of Cycle 0 falling (oc=1135..1198) so costbar learns ~2px/frame
        cw = 20
        for oc in list(range(1135, 1142)) + list(range(1142, 1199)):
            px = max(0, nominal_fill_px_for_oc(oc, full_px=profile.lut.native_full_px) - 2)
            r = clock.tick(_make(px, cw))
            cw = (cw + 2) % 240
        f_before_trough = r.total_frame
        assert f_before_trough is not None

        # 2. Empty trough vacuum (3 frames of raw_red=0 while white DP bar advances +2px/frame)
        r_t0 = clock.tick(_make(0, cw))
        cw += 2
        r_t1 = clock.tick(_make(0, cw))
        cw += 2
        r_t2 = clock.tick(_make(0, cw))
        cw += 2
        self.assertEqual(r_t0.note, "falling_trough_zero")
        self.assertEqual(r_t1.note, "costbar_assist_trough")
        self.assertEqual(r_t2.note, "costbar_assist_trough")
        self.assertFalse(r_t1.is_flaky)
        self.assertFalse(r_t2.is_flaky)
        self.assertEqual(r_t1.total_frame, r_t0.total_frame + 1)  # type: ignore[operator]
        self.assertEqual(r_t2.total_frame, r_t1.total_frame + 1)  # type: ignore[operator]

        # 3. Master red bar returns in Cycle 1 -> verifies & overwrites to master authority
        r_wrap = clock.tick(_make(1, cw))
        cw += 2
        self.assertEqual(r_wrap.source, ClockSource.ORANGE_SEAL)
        self.assertEqual(r_wrap.cycle, 1)
        self.assertEqual(r_wrap.note, "synced_advance")
        self.assertFalse(r_wrap.is_flaky)

        # 4. Mid-rise full occlusion -> white DP bar bridges while frozen & raises Flaky alert
        f_pre_occ = r_wrap.total_frame
        assert f_pre_occ is not None
        r_occ = clock.tick(_make(0, cw))
        cw += 2
        self.assertEqual(r_occ.source, ClockSource.ORANGE_FROZEN)
        self.assertEqual(r_occ.note, "costbar_assist_occlusion")
        self.assertTrue(r_occ.is_flaky)
        self.assertEqual(r_occ.total_frame, f_pre_occ + 1)

        # Paused frame must NEVER advance even if white bar jitters, and stays Flaky until strong overwrite
        r_paused = clock.tick(_make(0, cw + 2, paused=True))
        self.assertEqual(r_paused.total_frame, r_occ.total_frame)
        self.assertTrue(r_paused.is_flaky)

        # 5. Red bar reappears -> remains Flaky during reanchor_pending, clears on reanchor_confirmed
        cleared = False
        for oc in range(6, 25):
            raw_px = max(1, nominal_fill_px_for_oc(oc, full_px=profile.lut.native_full_px) - 2)
            r_rec = clock.tick(_make(raw_px, cw))
            cw = (cw + 2) % 240
            if r_rec.note == "reanchor_confirmed":
                self.assertFalse(r_rec.is_flaky)
                self.assertEqual(r_rec.source, ClockSource.ORANGE_SEAL)
                cleared = True
                break
            else:
                self.assertTrue(r_rec.is_flaky)
        self.assertTrue(cleared)

    def test_game_sec_frame_10th_second_31_frames_rule(self) -> None:
        # Default 0_to_n-1: unified 00..29 (10th second 00..30)
        self.assertEqual(frames_to_game_sec_frame(None), "--秒--帧")
        self.assertEqual(frames_to_game_sec_frame(0), "00秒00帧")
        self.assertEqual(frames_to_game_sec_frame(29), "00秒29帧")
        self.assertEqual(frames_to_game_sec_frame(30), "01秒00帧")
        self.assertEqual(frames_to_game_sec_frame(299), "09秒29帧")
        # 10th second has 31 frames: 300..330 -> 10秒00帧 .. 10秒30帧
        self.assertEqual(frames_to_game_sec_frame(300), "10秒00帧")
        self.assertEqual(frames_to_game_sec_frame(329), "10秒29帧")
        self.assertEqual(frames_to_game_sec_frame(330), "10秒30帧")
        # 11th second resumes 30 frames/sec at frame 331
        self.assertEqual(frames_to_game_sec_frame(331), "11秒00帧")
        self.assertEqual(frames_to_game_sec_frame(361), "12秒00帧")
        self.assertEqual(frames_to_game_sec_frame(519), "17秒08帧")
        for sec, fr in ((0, 0), (9, 29), (10, 0), (10, 30), (11, 0), (12, 0), (17, 8)):
            f = game_sec_frame_to_frames(sec, fr, display_mode="0_to_n-1")
            self.assertEqual(frames_to_game_sec_frame(f, display_mode="0_to_n-1"), f"{sec:02d}秒{fr:02d}帧")

        # 1_to_n: unified 01..30 (10th second 01..31)
        self.assertEqual(frames_to_game_sec_frame(0, display_mode="1_to_n"), "00秒01帧")
        self.assertEqual(frames_to_game_sec_frame(29, display_mode="1_to_n"), "00秒30帧")
        self.assertEqual(frames_to_game_sec_frame(30, display_mode="1_to_n"), "01秒01帧")
        self.assertEqual(frames_to_game_sec_frame(299, display_mode="1_to_n"), "09秒30帧")
        self.assertEqual(frames_to_game_sec_frame(300, display_mode="1_to_n"), "10秒01帧")
        self.assertEqual(frames_to_game_sec_frame(330, display_mode="1_to_n"), "10秒31帧")
        self.assertEqual(frames_to_game_sec_frame(331, display_mode="1_to_n"), "11秒01帧")
        for sec, fr in ((0, 1), (0, 30), (1, 1), (10, 1), (10, 31), (11, 1)):
            f = game_sec_frame_to_frames(sec, fr, display_mode="1_to_n")
            self.assertEqual(frames_to_game_sec_frame(f, display_mode="1_to_n"), f"{sec:02d}秒{fr:02d}帧")

    def test_paused_t_step_exact_2k_plateaus_trough_and_brightness_invariance(self) -> None:
        # 1. Brightness-invariant anti-aliased edge pixel classification across 1x vs 50%-dimmed PAUSE
        for pct in range(0, 101, 5):
            a = pct / 100.0
            run_px = (
                int(round(252 * a + 255 * (1 - a))),
                int(round(83 * a + 255 * (1 - a))),
                int(round(17 * a + 255 * (1 - a))),
            )
            pause_px = (
                int(round(126 * a + 127.5 * (1 - a))),
                int(round(41 * a + 127.5 * (1 - a))),
                int(round(8 * a + 127.5 * (1 - a))),
            )
            self.assertEqual(is_orange(run_px), is_orange(pause_px), f"mismatch at alpha={a}")

        # 2. Fresh battle start locks at exact frame=0 (raw=523) and advances +1 on every single
        # paused 33ms T-step across plateau #1 (f=36..37, raw=559) and across the 3-frame empty trough.
        profile = resolve_profile("emulator_1440p")
        clock = OrangeClock(profile)
        bar_w = profile.lut.nominal_bar_width or 1109.333333
        bar_off = profile.lut.nominal_bar_offset
        ts = 0.0

        def _make_paused(raw_red: int, white_dp: int) -> Frame:
            nonlocal ts
            ts += 1.0 / 60.0

            def _sampler(roi: Rect) -> list[tuple[int, int, int]]:
                if roi == profile.seal_bar_roi:
                    return [(126, 41, 8)] * raw_red + [(4, 5, 6)] * max(0, roi.width - raw_red)
                if roi == profile.cost_bar_roi:
                    return [(255, 255, 255)] * white_dp + [(67, 67, 67)] * max(0, roi.width - white_dp)
                return [(4, 5, 6)] * roi.width

            return Frame(
                width=2560,
                height=1440,
                timestamp_s=ts,
                pixel_format="callable",
                row_sampler=_sampler,
                metadata={"in_battle": True, "is_paused": True},
            )

        # Fresh start f=0..40 (includes plateau raw=559 at f=36 & f=37), every step observed while paused
        cw = 0
        for f_idx in range(42):
            oc = 540 + f_idx
            raw = max(0, int(round(bar_w * (oc / 1140.0) - bar_off)))
            if f_idx >= 5:
                cw = (cw + 2) % 240
            # Hold 2 ticks per step to simulate pause between T presses
            r = clock.tick(_make_paused(raw, cw))
            r2 = clock.tick(_make_paused(raw, cw))
            self.assertEqual(r.total_frame, f_idx, f"step f={f_idx} oc={oc} raw={raw} note={r.note}")
            self.assertEqual(r2.total_frame, f_idx, f"hold f={f_idx} oc={oc} raw={raw} note={r2.note}")

        # Continue through peak (oc=1140), 60f falling, 3f empty trough (oc=0,1,2), and cycle 1 start (oc=3..10)
        for f_idx in range(42, 675):
            oc = (540 + f_idx) % 1200
            p = (oc / 1140.0) if oc <= 1140 else ((1200 - oc) / 60.0)
            raw = max(0, int(round(bar_w * p - bar_off)))
            cw = (cw + 2) % 240
            r = clock.tick(_make_paused(raw, cw))
            self.assertEqual(r.total_frame, f_idx, f"wrap f={f_idx} oc={oc} raw={raw} note={r.note}")
            self.assertFalse(r.is_flaky)

    def test_flaky_auto_recovers_across_peak_falling_cycle_wrap_blinks_and_t_steps(self) -> None:
        profile = resolve_profile("emulator_1440p")
        bar_w = profile.lut.nominal_bar_width or 1109.333333
        bar_off = profile.lut.nominal_bar_offset

        def _raw_for_oc(oc: int) -> int:
            oc_m = oc % 1200
            p = (oc_m / 1140.0) if oc_m <= 1140 else ((1200 - oc_m) / 60.0)
            return max(0, int(round(bar_w * p - bar_off)))

        def _make_frame(raw_red: int, white_dp: int, ts: float, *, paused: bool = False) -> Frame:
            def _sampler(roi: Rect) -> list[tuple[int, int, int]]:
                if roi == profile.seal_bar_roi:
                    rgb = (126, 41, 8) if paused else (252, 83, 17)
                    return [rgb] * raw_red + [(5, 6, 7)] * max(0, roi.width - raw_red)
                if roi == profile.cost_bar_roi:
                    return [(255, 255, 255)] * white_dp + [(65, 65, 65)] * max(0, roi.width - white_dp)
                return [(5, 6, 7)] * roi.width

            return Frame(
                width=2560,
                height=1440,
                timestamp_s=ts,
                pixel_format="callable",
                row_sampler=_sampler,
                metadata={"in_battle": True, "is_paused": paused},
            )

        # Case 1: Occlusion in RISING -> crosses peak -> recovers cleanly in FALLING (<=3 frames)
        clock = OrangeClock(profile)
        ts = 0.0
        cw = 20
        for f in range(580):  # oc=540..1119
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            clock.tick(_make_frame(_raw_for_oc(540 + f), cw, ts))
        # Full occlusion across peak (f=580..615 -> oc=1120..1155), with white bar slightly drifting
        for f in range(580, 615):
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            r = clock.tick(_make_frame(0, cw, ts))
        self.assertTrue(r.is_flaky)
        # Red bar returns in FALLING (oc=1155..1165): must recover cleanly within <=4 frames!
        recovered_at = None
        for f in range(615, 625):
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            r = clock.tick(_make_frame(_raw_for_oc(540 + f), cw, ts))
            if not r.is_flaky:
                recovered_at = f
                self.assertEqual(r.total_frame, f)
                self.assertEqual(r.direction.value, "falling")
                break
        self.assertIsNotNone(recovered_at)
        self.assertLessEqual(recovered_at - 615, 4)  # type: ignore[operator]

        # Case 2: Long occlusion from RISING (oc=850) across peak+falling+trough -> recovers in Cycle 1 RISING!
        clock2 = OrangeClock(profile)
        ts = 0.0
        cw = 20
        for f in range(310):  # oc=540..849
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            clock2.tick(_make_frame(_raw_for_oc(540 + f), cw, ts))
        # Full occlusion for 450 frames (f=310..760 -> oc=850..C1:100), including a fake orange spike
        for f in range(310, 760):
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            spike = 1090 if f == 758 else 0
            r = clock2.tick(_make_frame(spike, cw, ts))
        self.assertTrue(r.is_flaky)
        # Reappears in Cycle 1 RISING (oc=100..120), with a 1-frame blink at f=762
        recovered2 = False
        for f in range(760, 780):
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            raw = 0 if f == 762 else _raw_for_oc(540 + f)
            r = clock2.tick(_make_frame(raw, cw, ts))
            if not r.is_flaky:
                recovered2 = True
                self.assertEqual(r.cycle, 1)
                self.assertEqual(r.total_frame, f)
                break
        self.assertTrue(recovered2)
        # Verify subsequent frames advance +1 strictly with zero drops!
        for f in range(r.total_frame + 1, r.total_frame + 15):  # type: ignore[operator]
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            r_next = clock2.tick(_make_frame(_raw_for_oc(540 + f), cw, ts))
            self.assertFalse(r_next.is_flaky)
            self.assertEqual(r_next.total_frame, f)

        # Case 3: Occlusion in mid-FALLING (oc=1160) -> recovers in Cycle 1 RISING under paused T-stepping!
        clock3 = OrangeClock(profile)
        ts = 0.0
        cw = 20
        for f in range(620):  # oc=540..1159 (mid-FALLING!)
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            clock3.tick(_make_frame(_raw_for_oc(540 + f), cw, ts))
        for f in range(620, 700):  # occluded across trough into Cycle 1 oc=40
            ts += 1.0 / 30.0
            cw = (cw + 2) % 240
            r = clock3.tick(_make_frame(0, cw, ts))
        self.assertTrue(r.is_flaky)
        # Now user steps with key T (paused=True on each capture!)
        recovered3 = False
        for f in range(700, 720):
            ts += 0.2
            cw = (cw + 2) % 240
            r = clock3.tick(_make_frame(_raw_for_oc(540 + f), cw, ts, paused=True))
            if not r.is_flaky:
                recovered3 = True
                self.assertEqual(r.cycle, 1)
                self.assertEqual(r.total_frame, f)
                break
        self.assertTrue(recovered3)

    def test_cursor_subpixel_glow_resolves_2k_plateaus_without_costbar_and_ignores_pause_dim(self) -> None:
        from ark_costruler.core.clock import OrangeClock
        from ark_costruler.core.subpixel import CursorSubpixelTracker
        from ark_costruler.types import Frame

        profile = resolve_profile("emulator_1440p")
        sroi = profile.seal_bar_roi
        tracker = CursorSubpixelTracker(sroi)

        # Strict platform isolation: emulator uses 2D glow, PC 1440p uses 1D 3->4px width, PC 1080p disabled
        pc_profile = resolve_profile("pc_1440p")
        pc_clock = OrangeClock(pc_profile)
        self.assertEqual(pc_clock.cursor_subpixel.mode, "pc_1440p_cursor_width")
        pc1080_clock = OrangeClock(resolve_profile("pc_1080p"))
        self.assertEqual(pc1080_clock.cursor_subpixel.mode, "disabled")

        def _make_2k_frame(
            raw_right: int,
            *,
            core_val: int,
            bot_rows: list[list[int]],
            top_rows: list[list[int]] | None = None,
            flank_val: int = 16,
            orange_rgb: tuple[int, int, int] = (252, 83, 17),
            ts: float = 0.0,
        ) -> Frame:
            w, h = 2560, 1440
            buf = bytearray(w * h * 3)
            # Fill orange bar on seal_bar_roi.center_y
            y_c = sroi.center_y
            for x in range(sroi.x, sroi.x + raw_right):
                off = (y_c * w + x) * 3
                buf[off : off + 3] = bytes(orange_rgb)
            # 4px neutral grey cursor core at x0 = sroi.x + raw_right
            x0 = sroi.x + raw_right
            for c in range(4):
                off = (y_c * w + x0 + c) * 3
                buf[off : off + 3] = bytes((core_val, core_val, core_val))
            # Bottom glow rows y = sroi.bottom + 8..9 + flanking background columns
            for r_idx, row_vals in enumerate(bot_rows):
                yy = sroi.bottom + 8 + r_idx
                for fx in (x0 - 2, x0 - 1, x0 + 4, x0 + 5):
                    off = (yy * w + fx) * 3
                    buf[off : off + 3] = bytes((flank_val, flank_val, flank_val))
                for c, val in enumerate(row_vals):
                    off = (yy * w + x0 + c) * 3
                    buf[off : off + 3] = bytes((val, val, val))
            if top_rows is not None:
                for r_idx, row_vals in enumerate(top_rows):
                    yy = sroi.y - 3 + r_idx
                    for fx in (x0 - 2, x0 - 1, x0 + 4, x0 + 5):
                        off = (yy * w + fx) * 3
                        buf[off : off + 3] = bytes((flank_val, flank_val, flank_val))
                    for c, val in enumerate(row_vals):
                        off = (yy * w + x0 + c) * 3
                        buf[off : off + 3] = bytes((val, val, val))
            return Frame(
                width=w,
                height=h,
                timestamp_s=ts,
                pixels=bytes(buf),
                pixel_format="rgb",
                metadata={"in_battle": True, "is_paused": core_val < 180},
            )

        # 1. Exact live-measured Plateau #6 (raw=197) values from MuMu 12:
        f1_run = _make_2k_frame(197, core_val=255, bot_rows=[[213, 203, 194, 191], [136, 124, 113, 109]], flank_val=16, ts=0.0)
        f1_same = _make_2k_frame(197, core_val=255, bot_rows=[[213, 203, 194, 191], [136, 124, 113, 109]], flank_val=16, ts=0.011)
        # 50%-dimmed PAUSE toggle on the SAME frame (must NOT false-trigger!)
        f1_paused = _make_2k_frame(197, core_val=127, bot_rows=[[106, 101, 97, 95], [68, 62, 56, 54]], flank_val=8, orange_rgb=(126, 41, 8), ts=0.022)
        # Plateau Frame 2 (paused T-step right-shift!)
        f2_paused = _make_2k_frame(197, core_val=127, bot_rows=[[108, 106, 101, 97], [70, 68, 62, 56]], flank_val=8, orange_rgb=(126, 41, 8), ts=0.044)

        self.assertFalse(tracker.observe_plateau(f1_run, 197).shifted_right)
        self.assertFalse(tracker.observe_plateau(f1_same, 197).shifted_right)
        self.assertFalse(tracker.observe_plateau(f1_paused, 197).shifted_right)
        r_shift = tracker.observe_plateau(f2_paused, 197)
        self.assertTrue(r_shift.shifted_right)
        # Staying on Frame 2 must NOT double-trigger
        self.assertFalse(tracker.observe_plateau(f2_paused, 197).shifted_right)

        # 1b. Camera pan (flanking background jumps 8 -> 40) must NEVER false-trigger even if glow brightens!
        tracker.reset()
        self.assertFalse(tracker.observe_plateau(f1_paused, 197).shifted_right)
        f_pan = _make_2k_frame(197, core_val=127, bot_rows=[[108, 106, 101, 97], [70, 68, 62, 56]], flank_val=40, orange_rgb=(126, 41, 8), ts=0.055)
        self.assertFalse(tracker.observe_plateau(f_pan, 197).shifted_right)

        # 2. Sharp vertical background edge (like live Plateau #5 raw=161 over 52->2 pillar):
        tracker.reset()
        bg = [52, 52, 3, 2]
        a1 = [[0.835, 0.796, 0.762, 0.750], [0.535, 0.487, 0.444, 0.427]]
        a2 = [[0.847, 0.835, 0.796, 0.762], [0.550, 0.535, 0.487, 0.443]]
        b1 = [[int(round(a1[r][c] * 255 + (1 - a1[r][c]) * bg[c])) for c in range(4)] for r in range(2)]
        b2 = [[int(round(a2[r][c] * 255 + (1 - a2[r][c]) * bg[c])) for c in range(4)] for r in range(2)]
        self.assertFalse(tracker.observe_plateau(_make_2k_frame(161, core_val=255, bot_rows=b1), 161).shifted_right)
        self.assertTrue(tracker.observe_plateau(_make_2k_frame(161, core_val=255, bot_rows=b2), 161).shifted_right)

        # 3. End-to-end OrangeClock resolves Plateau #16 (raw=559, f=36..37) with ZERO white DP bar!
        clock = OrangeClock(profile)
        self.assertTrue(clock.cursor_subpixel.enabled)
        r_pre = clock.tick(_make_2k_frame(558, core_val=255, bot_rows=[[213, 203, 194, 191], [136, 124, 113, 109]], flank_val=16, ts=0.0))
        r_p1 = clock.tick(_make_2k_frame(559, core_val=255, bot_rows=[[213, 203, 194, 191], [136, 124, 113, 109]], flank_val=16, ts=0.033))
        r_p1_hold = clock.tick(_make_2k_frame(559, core_val=127, bot_rows=[[106, 101, 97, 95], [68, 62, 56, 54]], flank_val=8, orange_rgb=(126, 41, 8), ts=0.050))
        r_p2 = clock.tick(_make_2k_frame(559, core_val=127, bot_rows=[[108, 106, 101, 97], [70, 68, 62, 56]], flank_val=8, orange_rgb=(126, 41, 8), ts=0.067))
        r_next = clock.tick(_make_2k_frame(560, core_val=127, bot_rows=[[108, 106, 101, 97], [70, 68, 62, 56]], flank_val=8, orange_rgb=(126, 41, 8), ts=0.100))
        self.assertEqual(r_pre.total_frame, 35)
        self.assertEqual(r_p1.total_frame, 36)
        self.assertEqual(r_p1_hold.total_frame, 36)
        self.assertEqual(r_p2.total_frame, 37)
        self.assertEqual(r_p2.note, "cursor_subpixel_plateau")
        self.assertEqual(r_p2.subframe_offset, 1)
        self.assertEqual(r_next.total_frame, 38)

    def test_pc_1440p_cursor_width_3to4_resolves_plateaus_without_costbar_and_ignores_pause_dim(self) -> None:
        """Empirically verified PC 1440p (0.9x, 3.6px cursor): cw flips 3->4 on all 141 plateaus."""
        from ark_costruler.core.clock import OrangeClock
        from ark_costruler.core.lut import SealBarLUT
        from ark_costruler.types import Frame

        profile = resolve_profile("pc_1440p")
        lut = SealBarLUT.load(Path(__file__).resolve().parents[1] / "configs" / "lut" / "pc_1440p.json")
        clock = OrangeClock(profile, lut=lut, sampling_hz=60.0)
        self.assertEqual(clock.cursor_subpixel.mode, "pc_1440p_cursor_width")

        def _make_pc_frame(raw_right: int, cursor_w: int, *, paused: bool = False, ts: float = 0.0) -> Frame:
            orange = (126, 41, 8) if paused else (252, 83, 17)
            cursor = (127, 127, 127) if paused else (255, 255, 255)
            dark = (4, 4, 5) if paused else (8, 8, 10)

            def _sampler(roi: Rect):
                if roi == profile.seal_bar_roi:
                    row = [orange] * raw_right + [cursor] * cursor_w + [dark] * max(0, roi.width - raw_right - cursor_w)
                    return row[: roi.width]
                # Completely empty white DP bar (simulating 99 full DP / cb=0 dead-zone!)
                return [dark] * roi.width

            return Frame(
                width=2560,
                height=1440,
                timestamp_s=ts,
                pixel_format="callable",
                row_sampler=_sampler,
                metadata={"in_battle": True, "is_paused": paused},
            )

        # Plateau at fill=480 (raw_right=478, oc=546..547 -> F=6..7) with ZERO white DP bar:
        r0 = clock.tick(_make_pc_frame(477, cursor_w=3, paused=False, ts=0.0))
        r_p1 = clock.tick(_make_pc_frame(478, cursor_w=3, paused=False, ts=0.033))
        # Repeat same Frame 1 & toggle PAUSE (255 -> 127): must NOT false-trigger!
        r_p1_rep = clock.tick(_make_pc_frame(478, cursor_w=3, paused=False, ts=0.050))
        r_p1_pause = clock.tick(_make_pc_frame(478, cursor_w=3, paused=True, ts=0.066))
        # Plateau Frame 2 (paused T-step!): cursor expands 3 -> 4px!
        r_p2 = clock.tick(_make_pc_frame(478, cursor_w=4, paused=True, ts=0.099))
        # Staying on Frame 2 (cw=4 -> 4) must NOT double-trigger!
        r_p2_hold = clock.tick(_make_pc_frame(478, cursor_w=4, paused=True, ts=0.115))
        # Next pixel fill=481 (raw_right=479, oc=548 -> F=8)
        r_next = clock.tick(_make_pc_frame(479, cursor_w=4, paused=True, ts=0.148))

        self.assertEqual(r0.total_frame, 5)
        self.assertEqual(r_p1.total_frame, 6)
        self.assertEqual(r_p1_rep.total_frame, 6)
        self.assertEqual(r_p1_pause.total_frame, 6)
        self.assertEqual(r_p2.total_frame, 7)
        self.assertEqual(r_p2.note, "cursor_subpixel_plateau")
        self.assertEqual(r_p2.subframe_offset, 1)
        self.assertEqual(r_p2_hold.total_frame, 7)
        self.assertEqual(r_next.total_frame, 8)

    def test_dock_position_and_prefs_roundtrip(self) -> None:
        win = Rect(x=100, y=50, width=1280, height=720)
        self.assertEqual(compute_dock_position(win, 300, 120, corner="top_left"), (116, 66))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="top_right"), (1064, 66))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="bottom_left"), (116, 634))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="bottom_right"), (1064, 634))

        # Minimized Win32 sentinel (-32000, -32000) or oversized render_wnd must clamp onto visible monitor
        primary = Rect(x=0, y=0, width=1920, height=1040)
        minimized = Rect(x=-32000, y=-32000, width=160, height=28)
        self.assertEqual(
            compute_dock_position(minimized, 300, 120, corner="top_right", work_areas=[primary]),
            (48, 48),
        )
        oversized = Rect(x=0, y=0, width=2560, height=1440)
        ox, oy = compute_dock_position(oversized, 300, 120, corner="top_right", work_areas=[primary])
        self.assertGreaterEqual(ox, 0)
        self.assertLessEqual(ox + 300, primary.right)
        self.assertGreaterEqual(oy, 0)
        self.assertLessEqual(oy + 120, primary.bottom)

        # Multi-monitor negative-x left display stays on that display
        left_mon = Rect(x=-1920, y=0, width=1920, height=1040)
        self.assertEqual(
            clamp_overlay_position(-1800, 40, 300, 120, [primary, left_mon]),
            (-1800, 40),
        )
        self.assertFalse(rect_intersects_any(Rect(x=-32000, y=-32000, width=300, height=120), [primary]))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ui_state.json"
            prefs = OverlayPrefs(
                x=200,
                y=80,
                scale=1.25,
                alpha=0.88,
                display_mode="1_to_n",
                show_toolbar=False,
                locked=True,
                follow_mumu=True,
            )
            prefs.save(path)
            loaded = OverlayPrefs.load(path)
            self.assertEqual(loaded, prefs)

    @unittest.skipUnless(is_tkinter_available(), "Tkinter not installed")
    def test_tk_overlay_recovers_offscreen_saved_position(self) -> None:
        profile = resolve_profile("emulator_1440p")
        replay = SyntheticSealReplayBackend(
            SyntheticScenario(
                resolution=profile.native_resolution,
                full_px=profile.lut.native_full_px,
                start_oc=profile.lut.entry_offset,
                total_ticks=60,
                hz=60.0,
            ),
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
            loop=True,
        )
        engine = RulerEngine(profile, replay, auto_load_local_lut=False)
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "ui_state.json"
            OverlayPrefs(x=-32000, y=-32000).save(state_file)
            ov = TkCostRulerOverlay(
                engine,
                refresh_hz=60.0,
                api_port=0,
                state_path=state_file,
                auto_reconnect=False,
            )
            rc = ov.run(auto_close_ms=250)
            self.assertEqual(rc, 0)
            reloaded = OverlayPrefs.load(state_file)
            self.assertIsNotNone(reloaded.x)
            self.assertIsNotNone(reloaded.y)
            self.assertGreaterEqual(reloaded.x, 0)  # type: ignore[arg-type]
            self.assertGreaterEqual(reloaded.y, 0)  # type: ignore[arg-type]
            log_file = Path(tmp) / "mumu_ruler.log"
            self.assertTrue(log_file.is_file())

    @unittest.skipUnless(is_tkinter_available(), "Tkinter not installed")
    def test_tk_overlay_smoke_renders_and_closes_cleanly(self) -> None:
        profile = resolve_profile("emulator_1440p")
        replay = SyntheticSealReplayBackend(
            SyntheticScenario(
                resolution=profile.native_resolution,
                full_px=profile.lut.native_full_px,
                start_oc=profile.lut.entry_offset,
                total_ticks=120,
                hz=60.0,
            ),
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
            loop=True,
        )
        engine = RulerEngine(profile, replay, auto_load_local_lut=False)
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "ui_state.json"
            ov = TkCostRulerOverlay(
                engine,
                refresh_hz=60.0,
                api_port=2606,
                state_path=state_file,
                auto_reconnect=False,
            )
            rc = ov.run(auto_close_ms=350)
            self.assertEqual(rc, 0)
            self.assertTrue(state_file.is_file())

    @unittest.skipUnless(is_tkinter_available(), "Tkinter not installed")
    def test_pc_1440p_tk_overlay_target_label_follow_and_log(self) -> None:
        profile = resolve_profile("pc_1440p")
        self.assertEqual(profile.capture.preferred_backends, ("wgc", "bitblt"))
        self.assertEqual(resolve_profile("pc_1080p").capture.preferred_backends, ("wgc", "bitblt"))
        replay = SyntheticSealReplayBackend(
            SyntheticScenario(
                resolution=profile.native_resolution,
                full_px=profile.lut.native_full_px,
                start_oc=profile.lut.entry_offset,
                total_ticks=60,
                hz=60.0,
            ),
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
            loop=True,
        )
        engine = RulerEngine(profile, replay, auto_load_local_lut=False)
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "ui_state.json"
            ov = TkCostRulerOverlay(
                engine,
                refresh_hz=60.0,
                api_port=0,
                state_path=state_file,
                auto_reconnect=False,
            )
            self.assertEqual(ov._target_label, "PC")
            self.assertEqual(ov.root.title(), "Arknights DiMo Cost Ruler")
            # Regression test: toggling follow window must not raise AttributeError on _target_window_label
            ov._toggle_follow_mumu()
            ov._toggle_follow_mumu()
            rc = ov.run(auto_close_ms=250)
            self.assertEqual(rc, 0)
            self.assertTrue((Path(tmp) / "pc_ruler.log").is_file())

    def test_worker_get_view_never_blocks_during_slow_grab_frame(self) -> None:
        """Regression test: slow grab_frame() must run outside self._lock so HUD never freezes."""
        profile = resolve_profile("pc_1440p")
        entered = threading.Event()
        release = threading.Event()

        class _SlowGrabBackend(CaptureBackend):
            name = "slow_mock"
            platform = PlatformKind.PC

            def start(self) -> None:
                return None

            def grab_frame(self):
                entered.set()
                release.wait(timeout=1.5)
                return None

            def stop(self) -> None:
                release.set()

        engine = RulerEngine(profile, _SlowGrabBackend(), auto_load_local_lut=False)
        vm = OverlayViewModel(engine)
        worker = RulerWorker(engine, vm, target_hz=60.0, auto_reconnect=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(timeout=1.0))
            t0 = time.perf_counter()
            st, tel = worker.get_view()
            worker.run_command(lambda v: v.adjust_timer(1))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertIsNotNone(st)
            self.assertTrue(tel.connected)
            # Both get_view() and run_command() must complete instantaneously while grab_frame() is blocked!
            self.assertLess(elapsed_ms, 50.0)
        finally:
            release.set()
            worker.stop()

    def test_dxgi_backend_decode_bgra_roi_sampler_and_bitblt_fallback(self) -> None:
        from unittest.mock import patch
        from ark_costruler.capture.pc.dxgi import DxgiCaptureBackend, _decode_bgra_row
        from ark_costruler.capture.pc.window import PCWindowInfo
        from ark_costruler.core.color import extract_row_rgb

        # BGRA -> RGB conversion matches both pure-Python and NumPy paths
        raw = bytes([17, 83, 252, 255, 10, 20, 30, 255])
        self.assertEqual(_decode_bgra_row(raw, 2, np_mod=None), [(252, 83, 17), (30, 20, 10)])
        try:
            import numpy as np

            self.assertEqual(_decode_bgra_row(raw, 2, np_mod=np), [(252, 83, 17), (30, 20, 10)])
        except ImportError:
            pass

        # ROI frame builder serves exact Rect scanlines cleanly via extract_row_rgb
        profile = resolve_profile("pc_1440p")
        dxgi = DxgiCaptureBackend(rois=(profile.seal_bar_roi, profile.cost_bar_roi))
        frame = dxgi._build_roi_frame(
            2560,
            1440,
            {profile.seal_bar_roi: [(252, 83, 17)] * 5, profile.cost_bar_roi: [(255, 255, 255)] * 3},
        )
        self.assertEqual(extract_row_rgb(frame, profile.seal_bar_roi), [(252, 83, 17)] * 5)
        self.assertEqual(extract_row_rgb(frame, profile.cost_bar_roi), [(255, 255, 255)] * 3)

        # Fallback to BitBltCaptureBackend when DXGI DuplicateOutput fails
        fake_win = PCWindowInfo(
            hwnd=12345,
            title="明日方舟",
            pid=999,
            client_rect=Rect(0, 0, 2560, 1440),
            class_name="UnityWndClass",
        )
        with (
            patch.object(DxgiCaptureBackend, "is_available", return_value=(True, "ok")),
            patch.object(dxgi.locator, "find_primary", return_value=fake_win),
            patch.object(dxgi, "_init_dxgi_for_window", side_effect=CaptureError("E_ACCESSDENIED")),
            patch("ark_costruler.capture.pc.dxgi.BitBltCaptureBackend.start", return_value=None),
            patch("ark_costruler.capture.pc.dxgi.BitBltCaptureBackend.stop", return_value=None),
        ):
            dxgi.start()
            self.assertEqual(dxgi.active_mode_label, "bitblt")
            dxgi.stop()

        # Per-HWND WGC ROI frame builder and per-HWND BitBlt fallback
        from ark_costruler.capture.pc.wgc import WgcCaptureBackend

        wgc = WgcCaptureBackend(rois=(profile.seal_bar_roi, profile.cost_bar_roi))
        wgc_frame = wgc._build_roi_frame(
            2560,
            1440,
            {profile.seal_bar_roi: [(252, 83, 17)] * 4, profile.cost_bar_roi: [(255, 255, 255)] * 2},
        )
        self.assertEqual(wgc_frame.metadata["capture_mode"], "wgc_hwnd_roi")
        self.assertEqual(extract_row_rgb(wgc_frame, profile.seal_bar_roi), [(252, 83, 17)] * 4)
        with (
            patch.object(WgcCaptureBackend, "is_available", return_value=(True, "ok")),
            patch.object(wgc.locator, "find_primary", return_value=fake_win),
            patch.object(wgc, "_init_wgc_for_hwnd", side_effect=CaptureError("WGC unavailable")),
            patch("ark_costruler.capture.pc.wgc.BitBltCaptureBackend.start", return_value=None),
            patch("ark_costruler.capture.pc.wgc.BitBltCaptureBackend.stop", return_value=None),
        ):
            wgc.start()
            self.assertEqual(wgc.active_mode_label, "bitblt")
            wgc.stop()


if __name__ == "__main__":
    unittest.main()
