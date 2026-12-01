"""Unit tests for RulerWorker, auto-reconnect, MuMu docking math, and Tkinter floating HUD."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from ark_costruler.capture.base import CaptureBackend, CaptureError
from ark_costruler.capture.emulator.window import compute_dock_position
from ark_costruler.capture.replay import SyntheticScenario, SyntheticSealReplayBackend
from ark_costruler.compat.timeline import frames_to_game_sec_frame, game_sec_frame_to_frames
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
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
        # Inverse roundtrip
        for sec, fr in ((0, 0), (9, 29), (10, 0), (10, 30), (11, 0), (12, 0), (17, 8)):
            f = game_sec_frame_to_frames(sec, fr)
            self.assertEqual(frames_to_game_sec_frame(f), f"{sec:02d}秒{fr:02d}帧")

    def test_dock_position_and_prefs_roundtrip(self) -> None:
        win = Rect(x=100, y=50, width=1280, height=720)
        self.assertEqual(compute_dock_position(win, 300, 120, corner="top_left"), (116, 66))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="top_right"), (1064, 66))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="bottom_left"), (116, 634))
        self.assertEqual(compute_dock_position(win, 300, 120, corner="bottom_right"), (1064, 634))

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


if __name__ == "__main__":
    unittest.main()
