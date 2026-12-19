"""Regression replays of real recordings / real-device logs through OrangeClock (stdlib only).

1. ``global_pc_1080p_scanlines.json.gz``: every scanline OrangeClock sampled from a 2052-frame
   Global client 1920x1080 (UI 90%) 60 fps recording (built by ``scripts/build_scanline_fixture.py``).
   Ground truth comes from the game's fixed time base: every seal-bar pixel transition lands exactly
   on the pc_1080p LUT lower bound, on a grid of 10 video frames per logic frame at 0.2x, 2 at 1X
   and 1 at 2X.
2. ``paused_costbar_scenes.json``: reading-level rows from real-device ArkAutoplay clock logs.
"""

from __future__ import annotations

import base64
import gzip
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ark_costruler.config import resolve_profile
from ark_costruler.core import clock as clock_mod
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.engine import RulerEngine
from ark_costruler.types import Direction, Frame, Rect

DATA = Path(__file__).parent / "data"


def _make_clock(profile_name: str) -> OrangeClock:
    profile = resolve_profile(profile_name)
    lut, alt = RulerEngine._load_profile_luts(profile)
    return OrangeClock(profile, lut=lut, alt_lut=alt)


def replay_scanlines(path: Path, segment: str = "full") -> dict[int, object]:
    """Replay a scanline fixture; return ``{video_frame: ClockReading}``."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        fx = json.load(fh)
    rows = [base64.b64decode(r) for r in fx["rows"]]
    roi_ids = {tuple(r): i for i, r in enumerate(fx["rois"])}
    seg = next(s for s in fx["segments"] if s["name"] == segment)
    clock = _make_clock(fx["profile"])
    out: dict[int, object] = {}
    for offset, used in enumerate(seg["frames"]):
        vf = seg["start_vf"] + offset

        def sampler(roi: Rect, _used=used, _vf=vf) -> list[tuple[int, int, int]]:
            key = str(roi_ids.get((roi.x, roi.y, roi.width, roi.height), -1))
            if key not in _used:
                raise AssertionError(f"vf {_vf}: clock sampled unrecorded ROI {roi}")
            raw = rows[_used[key]]
            return [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]

        frame = Frame(width=fx["width"], height=fx["height"], timestamp_s=vf / fx["fps"], row_sampler=sampler)
        out[vf] = clock.tick(frame)
    return out


class GlobalClientRecording(unittest.TestCase):
    """Global client 1920x1080 recording: 1X, 2X, 0.2x and 7 pauses (entry offset 540 -> F = oc - 540)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.readings = replay_scanlines(DATA / "global_pc_1080p_scanlines.json.gz")

    def frames(self, a: int, b: int) -> list[int | None]:
        return [self.readings[v].total_frame for v in range(a, b)]

    def assert_truth(self, a: int, b: int, truth) -> None:
        bad = [(v, self.readings[v].total_frame, truth(v)) for v in range(a, b) if self.readings[v].total_frame != truth(v)]
        self.assertEqual(bad, [], f"vf {a}-{b - 1}: (vf, read, truth)")

    def test_never_goes_backwards(self) -> None:
        seq = [f for f in self.frames(0, 2052) if f is not None]
        self.assertEqual([(i, a, b) for i, (a, b) in enumerate(zip(seq, seq[1:])) if b < a], [])

    def test_pause_onset_on_a_two_frame_capture_step_is_not_stale(self) -> None:
        # vf 570: 2X pause lands right as the capture skips a logic frame (seal 540 -> 542 px, oc 820 -> 823).
        # The whole 1.4 s pause must read the true paused frame (px 542 = oc 823..824 -> F 283..284).
        paused = [v for v in range(570, 655) if self.readings[v].is_paused]
        self.assertGreater(len(paused), 80)
        self.assertEqual({self.readings[v].total_frame for v in paused} - {283, 284}, set())
        self.assertEqual(len({self.readings[v].total_frame for v in paused}), 1)
        # And leaving the pause does not jump: 2X truth resumes at vf 657 = oc 825 (F 285).
        self.assert_truth(657, 717, lambda v: 285 + (v - 657))

    def test_slow_motion_0p2x_tracks_every_logic_frame(self) -> None:
        # 0.2x: one logic frame per 10 video frames; px 701 -> 702 at vf 1299 = oc 1067 (F 527).
        truth = lambda v: 527 + (v - 1299) // 10  # noqa: E731
        # Before this fix, 2-frame pixels held their first frame for 20 video frames then jumped +2
        # (72 of 561 frames late). Once the slow cadence is established (3 seal commits after the
        # unpause at vf 1294, i.e. from vf 1329) every logic frame must show; the only tolerated
        # misses are isolated one-tick +-1 boundary jitter where the recording's frame edge lands one
        # capture tick off the ideal 10-tick grid.
        errs = {v: self.readings[v].total_frame - truth(v) for v in range(1329, 1860)}
        bad = {v: e for v, e in errs.items() if e != 0}
        self.assertTrue(all(abs(e) == 1 for e in bad.values()), bad)
        self.assertFalse(any(v + 1 in bad for v in bad), f"multi-tick error run: {bad}")
        self.assertLessEqual(len(bad), 4, bad)
        # Warm-up (only 2 commits since unpausing): the old hold-then-jump remains, by design.
        self.assert_truth(1299, 1319, truth)

    def test_1x_and_2x_stay_exact(self) -> None:
        self.assert_truth(203, 264, lambda v: 145 + (v - 203) // 2)  # 1X
        self.assert_truth(657, 717, lambda v: 285 + (v - 657))  # 2X

    def test_other_pauses_hold_the_seal_frame(self) -> None:
        for start, frame in ((150, 144), (265, 176), (481, 245), (792, 415), (955, 526), (1860, 583)):
            held = {self.readings[v].total_frame for v in range(start + 2, start + 40) if self.readings[v].is_paused}
            self.assertEqual(held, {frame}, f"pause at vf {start}")


def feed(rows, height, cycle=0, direction="rising", *, ui_scale=False):
    """Replay reading-level rows ``[t0, t1, n, paused, cb_px, cands, F, cursor]``; return [(F, note)].

    The first sample seeds an already-synced anchor (port of ArkAutoplay tests/test_clock_guard.feed).
    """
    profile = resolve_profile("pc_1440p" if height == 1440 else "pc_1080p")
    lut, alt = RulerEngine._load_profile_luts(profile)
    clock = OrangeClock(profile, lut=lut, alt_lut=alt)
    if ui_scale:
        clock._apply_ui_scale(True)
    cur: dict[str, list] = {}
    total = clock.active_cost_roi.width
    out: list[tuple[int | None, str]] = []
    clock.costbar._measure_white_px = lambda _f: (cur["r"][4], total)
    clock.battle_detector = SimpleNamespace(
        detect=lambda *_a, **_k: SimpleNamespace(in_battle=True, is_paused=bool(cur["r"][3]))
    )
    clock.cursor_subpixel = SimpleNamespace(
        reset=lambda: None,
        observe_plateau=lambda *_a, **_k: SimpleNamespace(shifted_right=bool(cur["r"][7]) if len(cur["r"]) > 7 else False),
    )
    with mock.patch.object(clock_mod, "extract_row_rgb", lambda *_a, **_k: []), mock.patch.object(
        clock_mod, "extract_candidates", lambda *_a, **_k: list(cur["r"][5])
    ):
        for r in rows:
            for k in range(r[2]):
                cur["r"] = r
                t = r[0] + (r[1] - r[0]) * (k / (r[2] - 1) if r[2] > 1 else 0.0)
                if not out:
                    d, s = Direction(direction), clock.solver
                    s.fsm.direction, s.fsm.cycle, s.fsm.last_fill_px = d, cycle, r[5][0]
                    s._commit(s._make_solution(r[5][0], d, cycle))
                    clock.latest_frame = clock._last_master_frame = s.current_total_frame
                    clock._seen_valid_fill_this_battle = clock._was_in_battle = True
                    clock._last_timestamp_s, clock.costbar._last_white_px = t, r[4]
                    out.append((clock.latest_frame, "start"))
                    continue
                x = clock.tick(Frame(width=height * 16 // 9, height=height, timestamp_s=t, row_sampler=lambda _roi: []))
                out.append((x.total_frame, x.note))
    return out


class RunningTwoXOcclusion(unittest.TestCase):
    """Global client 2X running, seal bar repeatedly hidden by orange VFX (ArkAutoplay log 2026-12-18).

    The DP bar moves ~0.68 px per logic frame here. Bridging the hidden seal with "+1 frame per
    moved pixel" undercounted ~30%, so the seal re-anchor landed +10 / +14 frames ahead at once.
    """

    def test_bridge_keeps_pace_with_the_seal_bar(self) -> None:
        sc = json.loads((DATA / "run2x_occlusion_trace_1080p.json").read_text(encoding="utf-8"))
        got = [f for f, _ in feed(sc["rows"], sc["height"], sc["start"]["cyc"], sc["start"]["dir"])]
        steps = [b - a for a, b in zip(got, got[1:])]
        self.assertEqual(got[-1], sc["rows"][-1][6])  # same end frame as the device (seal-verified)
        self.assertGreaterEqual(min(steps), 0)  # bridge never ran ahead of the seal
        self.assertLessEqual(max(steps), 3)  # 2X at ~60 Hz: at most 3 logic frames per capture


class DriftingDamageNumbers(unittest.TestCase):
    """pc_1440p device logs: orange damage numbers over the seal bar, edge creeping right like a bar."""

    def test_damage_numbers_are_not_taken_for_the_seal_bar(self) -> None:
        scenes = json.loads((DATA / "seal_occlusion_scenes.json").read_text(encoding="utf-8"))
        profile = resolve_profile("pc_1440p")
        lut, _ = RulerEngine._load_profile_luts(profile)
        for name, wrong_end in (("digits_a", 2143), ("digits_b", 3879)):
            sc = scenes[name]
            got = [f for f, _ in feed(sc["rows"], sc["height"], sc["cycle"], sc["direction"])]
            recorded = [r[6] for r in sc["rows"] for _ in range(r[2])]
            self.assertEqual(recorded[-1], wrong_end, name)  # what the old clock read on device
            self.assertLessEqual(max(b - a for a, b in zip(got, got[1:])), 2, name)
            last_px = sc["rows"][-1][5][0]  # bar visible again, single candidate
            seal = sc["cycle"] * lut.period_frames + lut.lookup(last_px, Direction.RISING) - lut.entry_offset
            self.assertLessEqual(abs(got[-1] - seal), lut.rise_pixel_span(last_px), name)


class StepPauseUnderOcclusion(unittest.TestCase):
    """Stepping frame by frame while the seal bar is hidden: each step ends in a pause."""

    def test_explosion_over_the_seal_bar_counts_every_step(self) -> None:
        scenes = json.loads((DATA / "seal_occlusion_scenes.json").read_text(encoding="utf-8"))
        for name in ("blast_1440p", "blast_1080p"):
            sc = scenes[name]
            got = [f for f, _ in feed(sc["rows"], sc["height"], sc["cycle"], sc["direction"])]
            recorded = [r[6] for r in sc["rows"] for _ in range(r[2])]
            self.assertEqual(got[-1], recorded[-1], name)  # 3717, bar visible again
            steps = [b - a for a, b in zip(got, got[1:])]
            self.assertEqual((min(steps), max(steps)), (0, 1), name)  # old clock: one +3 catch-up

    def test_cost_bar_wrapping_to_zero_as_the_step_pauses(self) -> None:
        # Audit A06 (ArkAutoplay 2026-12-13): the bar fills up and restarts on the very tick the step
        # re-pauses, with the seal bar hidden. That is one frame; a bar far from full vanishing, or a
        # bar that comes back as long as before (it flashed out), is not.
        for height in (1080, 1440):
            for scale in (False, True):
                profile = resolve_profile("pc_1440p" if height == 1440 else "pc_1080p")
                full = (profile.alt_ui_scale.cost_bar_roi if scale else profile.cost_bar_roi).width
                lut, alt = RulerEngine._load_profile_luts(profile)
                lut = alt if scale else lut
                px = min(range(1, lut.full_px), key=lambda p: abs(lut.lookup(p, Direction.RISING) - 600))

                def play(*stop: int, before: int = full - 4) -> list[int]:
                    rows = [(0.0, 0.1, 6, 0, before, [px]), (0.12, 0.2, 5, 0, before, [])]
                    rows += [(0.22 + 0.1 * i, 0.3 + 0.1 * i, 5, 1, cb, []) for i, cb in enumerate(stop)]
                    return [f for f, _ in feed(rows, height, ui_scale=scale)]

                where = (height, scale)
                start = play(full - 4)[0]
                self.assertEqual(play(full - 4)[-1], start, where)
                self.assertEqual(play(0)[-1], start + 1, where)  # a real restart from full
                self.assertEqual(play(1)[-1], start + 1, where)
                self.assertEqual(play(0, 0)[-1], start + 1, where)  # stays empty while paused
                self.assertEqual(play(0, full - 4)[-1], start, where)  # flashed out and came back
                self.assertEqual(play(0, before=int(full * 0.83))[-1], start, where)  # far from full


class PauseRateChange(unittest.TestCase):
    """Global 1080p device log 16:04:38: DP regen per frame changes across a long pause."""

    def test_reads_what_the_device_read(self) -> None:
        sc = json.loads((DATA / "pause_rate_change_trace_1080p.json").read_text(encoding="utf-8"))
        got = [f for f, _ in feed(sc["rows"], sc["height"], sc["start"]["cyc"], sc["start"]["dir"])]
        recorded = [r[6] for r in sc["rows"] for _ in range(r[2])]
        self.assertEqual(got, recorded)  # incl. 2X occlusion bridge and the held-pause step at 21.0 s


class HudBlinkWhilePaused(unittest.TestCase):
    """ArkAutoplay device report 2026-12-09 (1920x1080): deploying while paused, the screen dimmed for
    ~0.5 s; seal and DP bar both unreadable (DP bar read 0 px), then back exactly as before (5 px)."""

    @staticmethod
    def steps(widths: list[int]) -> list[int]:
        from ark_costruler.core.costbar import CostBarFallback
        from ark_costruler.types import Rect

        cb = CostBarFallback(Rect(0, 0, 162, 4))
        out = []
        for i, w in enumerate(widths):
            cb._measure_white_px = lambda _f, w=w: (w, 162)
            out.append(cb.observe_step(Frame(width=1920, height=1080, timestamp_s=i / 60.0, row_sampler=lambda _r: [])).step_frames)
        return out

    def test_bar_back_at_the_same_length_did_not_move(self) -> None:
        self.assertEqual(self.steps([5, 5, 0, 0, 0, 5, 5]), [0] * 7)
        # unchanged readings (ArkAutoplay tests/test_clock_guard.py GuardedCostBar)
        self.assertEqual(self.steps([5, 6, 8, 9]), [0, 1, 1, 1])
        self.assertEqual(self.steps([5, 0, 0, 8, 9]), [0, 0, 0, 1, 1])  # longer on return: it did move
        self.assertEqual(self.steps([150, 0, 3, 9]), [0, 1, 1, 1])  # restart from near full
        self.assertEqual(self.steps([40, 0, 0, 40, 46]), [0, 0, 0, 0, 1])
        self.assertEqual(self.steps([0, 0, 2, 4]), [0, 0, 1, 1])

    def test_clock_frame_unchanged_across_the_blink(self) -> None:
        rows = [(0.0, 1.0, 60, 1, 5, [400]), (1.0167, 1.4333, 26, 1, 0, []), (1.45, 2.45, 60, 1, 5, [400])]
        out = feed(rows, 1080)
        self.assertEqual(out[-1][0], out[59][0])
        self.assertNotIn("costbar_assist_occlusion", [n for _, n in out])


class PausedCostBarAssist(unittest.TestCase):
    """Real-device ArkAutoplay logs (pc_1080p, 2026-12-17)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.scenes = json.loads((DATA / "paused_costbar_scenes.json").read_text(encoding="utf-8"))

    def play(self, name):
        sc = self.scenes[name]
        recorded = [r[6] for r in sc["rows"] for _ in range(r[2])]
        return feed(sc["rows"], sc["height"], sc["cycle"], sc["direction"]), recorded

    def test_card_dragged_over_the_cost_bar_long_after_pausing_is_not_a_frame(self) -> None:
        for name in ("pause_drag_a", "pause_drag_b", "pause_drag_c"):
            got, recorded = self.play(name)
            frames = [f for f, _ in got]
            self.assertEqual(recorded[-1], 3217, name)  # what the old clock counted on device
            self.assertEqual(frames[-1], 3216, name)
            self.assertEqual(frames, [min(f, 3216) for f in recorded], name)  # identical elsewhere

    def test_the_frame_a_step_ends_on_is_still_counted(self) -> None:
        got, recorded = self.play("step_pause_assist")
        self.assertEqual([f for f, _ in got], recorded)
        self.assertIn("costbar_assist_plateau", [n for _, n in got])


if __name__ == "__main__":
    unittest.main()


class SealOverReadBeforeOcclusion(unittest.TestCase):
    """ArkAutoplay device log 2026-12-19 03:54:36 (pc_1080p): a 2 px seal over-read 17 ms after a step,
    then occlusion bridged by the DP bar, then a re-anchor that stepped the frame back by 3."""

    def test_no_step_back_and_on_time(self) -> None:
        sc = json.loads((DATA / "seal_overshoot_trace_1080p.json").read_text(encoding="utf-8"))
        rows = sc["rows"]
        got = [f for f, _ in feed(rows, sc["height"], sc["start"]["cyc"], sc["start"]["dir"])]
        idx = [i for i, r in enumerate(rows) for _ in range(r[2])]
        self.assertTrue(all(b >= a for a, b in zip(got, got[1:])), "frame stepped back")
        at = {r[0]: g for g, i in zip(got, idx) for r in [rows[i]]}
        self.assertEqual(at[15599.995], 1103)
        self.assertEqual(at[15600.0122], 1103)  # 294 px (oc 446) cannot be reached 17 ms after oc 443
        self.assertEqual(at[15600.0959], 1106)  # ~0.1 s later at 30 frames/s
        self.assertEqual(got[-1], rows[-1][6])  # back in step with the device afterwards
        recorded = [r[6] for r in rows for _ in range(r[2])]
        cut = idx.index(next(i for i, r in enumerate(rows) if r[0] == 15600.0122))
        self.assertEqual(got[:cut], recorded[:cut])  # unchanged before the over-read


class SyncedStepPhysicsGate(unittest.TestCase):
    """Synced tracking refuses an advance larger than wall time since the anchor allows."""

    def _solver(self):
        profile = resolve_profile("pc_1080p")
        lut, alt = RulerEngine._load_profile_luts(profile)
        s = OrangeClock(profile, lut=lut, alt_lut=alt).solver
        s.fsm.direction, s.fsm.cycle, s.fsm.last_fill_px = Direction.RISING, 0, 291
        s._commit(s._make_solution(291, Direction.RISING, 0))
        r = s.observe([292], is_paused=False, dt_s=1 / 60)  # synced step to oc 443, a 1-frame pixel
        assert (r.oc, r.note) == (443, "synced_advance"), r
        return s

    def test_over_read_is_held_then_accepted_when_time_allows(self) -> None:
        s = self._solver()
        r = s.observe([294], is_paused=False, dt_s=1 / 60)
        self.assertEqual((r.oc, r.note), (443, "synced_overshoot_hold"))
        r = s.observe([294], is_paused=False, dt_s=1 / 60)  # 33 ms: 2 frames + jitter
        self.assertEqual((r.oc, r.note), (446, "synced_advance"))

    def test_plateau_slack_and_normal_steps(self) -> None:
        s = self._solver()
        self.assertEqual(s.observe([293], is_paused=False, dt_s=1 / 60).oc, 444)
        # 293 spans oc 444-445: truth may already be 445, so 446 one tick later is fine
        self.assertEqual(s.observe([294], is_paused=False, dt_s=1 / 60).note, "synced_advance")


class PausedCardOverCostBar(unittest.TestCase):
    """ArkAutoplay device log 2026-12-19 11:46:00 (pc_1080p): long after the pause began, a dragged
    card covered the DP bar (144 -> 16 px); the drop was read as a wrap and the plateau got +1."""

    def test_frame_held_while_the_card_passes(self) -> None:
        sc = json.loads((DATA / "paused_card_over_costbar_1080p.json").read_text(encoding="utf-8"))
        rows = sc["rows"]
        out = feed(rows, sc["height"], sc["start"]["cyc"], sc["start"]["dir"])
        self.assertEqual(out[-1][0], 3216)
        self.assertNotIn("costbar_assist_plateau", [n for _, n in out[-80:]])

    def test_paused_wrap_only_from_almost_full(self) -> None:
        profile = resolve_profile("pc_1080p")
        lut, alt = RulerEngine._load_profile_luts(profile)
        clock = OrangeClock(profile, lut=lut, alt_lut=alt)
        clock._tick_paused = True
        wrap = lambda prev: SimpleNamespace(wrapped=True, prev_px=prev, total_px=162, delta_px=-140)
        self.assertTrue(clock._paused_wrap_from_short(wrap(144)))
        self.assertFalse(clock._paused_wrap_from_short(wrap(158)))
        clock._tick_paused = False
        self.assertFalse(clock._paused_wrap_from_short(wrap(144)))  # running: any big drop may wrap


def feed_cold(rows, height):
    """Replay reading-level rows from a fresh clock (real initial lock); return the ClockReadings."""
    clock = _make_clock("pc_1440p" if height == 1440 else "pc_1080p")
    cur: dict[str, list] = {}
    total = clock.active_cost_roi.width
    clock.costbar._measure_white_px = lambda _f: (cur["r"][4], total)
    clock.battle_detector = SimpleNamespace(
        detect=lambda *_a, **_k: SimpleNamespace(in_battle=True, is_paused=bool(cur["r"][3]))
    )
    clock.cursor_subpixel = SimpleNamespace(
        reset=lambda: None, observe_plateau=lambda *_a, **_k: SimpleNamespace(shifted_right=False)
    )
    out = []
    with mock.patch.object(clock_mod, "extract_row_rgb", lambda *_a, **_k: []), mock.patch.object(
        clock_mod, "extract_candidates", lambda *_a, **_k: list(cur["r"][5])
    ):
        for r in rows:
            for k in range(r[2]):
                cur["r"] = r
                t = r[0] + (r[1] - r[0]) * (k / (r[2] - 1) if r[2] > 1 else 0.0)
                out.append(clock.tick(Frame(width=height * 16 // 9, height=height, timestamp_s=t, row_sampler=lambda _roi: [])))
    return out


class ColdLockDirection(unittest.TestCase):
    """ArkAutoplay device log 2026-12-20 01:04:10 (pc_1080p): a new clock opened on a game paused at
    frame 601. One still bar of 737 px fits rising oc 1120 (frame 580) and falling oc 1141 (601); the
    lock took rising, and the falling truth arrived later as a 22-frame jump (583 -> 605)."""

    def test_paused_lock_keeps_falling_branch_open_until_motion(self) -> None:
        sc = json.loads((DATA / "paused_cold_lock_falling_1080p.json").read_text(encoding="utf-8"))
        rows = sc["rows"]
        got = feed_cold(rows, sc["height"])
        first = got[0]
        self.assertEqual((first.total_frame, first.direction_open), (580, True))
        self.assertEqual(first.alt_total_frame, sc["true_frame_at_lock"])
        n_open = next(i for i, x in enumerate(got) if not x.direction_open)
        # the unproven branch is not advanced by any assist while open
        self.assertEqual({x.total_frame for x in got[:n_open]}, {580})
        self.assertEqual((got[n_open].note, got[n_open].total_frame), ("initial_direction_falling", 603))
        after = [x.total_frame for x in got[n_open:]]
        self.assertTrue(all(0 <= b - a <= 1 for a, b in zip(after, after[1:])), after)
        self.assertEqual(after[-1], rows[-1][6])

    def _solver(self, px, *, paused=False):
        s = _make_clock("pc_1080p").solver
        r = s.observe([px], is_paused=paused, dt_s=1 / 60)
        assert r.note == "initial_lock", r
        return s

    def test_rising_motion_closes(self) -> None:
        s = self._solver(500)
        self.assertTrue(s.direction_open)
        self.assertEqual(s.open_falling_offset(), 1160 - 759)
        s.observe([501], is_paused=False, dt_s=1 / 60)
        self.assertTrue(s.direction_open)  # 1 px may be read jitter
        s.observe([502], is_paused=False, dt_s=1 / 60)
        self.assertFalse(s.direction_open)

    def test_paused_stays_open(self) -> None:
        s = self._solver(737, paused=True)
        for _ in range(30):
            self.assertEqual(s.observe([737], is_paused=True, dt_s=1 / 60).total_frame, 580)
        self.assertTrue(s.direction_open)

    def test_one_falling_read_only_holds(self) -> None:
        s = self._solver(737)
        r = s.observe([725], is_paused=False, dt_s=1 / 60)
        self.assertEqual((r.note, r.total_frame, s.direction_open), ("initial_direction_pending", 580, True))
        r = s.observe([725], is_paused=False, dt_s=1 / 60)  # same falling frame again: still one read
        self.assertEqual((r.note, r.total_frame), ("initial_direction_pending", 580))
        r = s.observe([712], is_paused=False, dt_s=1 / 60)
        self.assertEqual((r.note, r.oc, r.direction, s.direction_open), ("initial_direction_falling", 1143, Direction.FALLING, False))

    def test_falling_read_too_far_for_elapsed_time_is_ignored(self) -> None:
        s = self._solver(737)
        r = s.observe([600], is_paused=False, dt_s=1 / 60)  # falling oc 1152: 11 frames in 17 ms
        self.assertNotEqual(r.note, "initial_direction_pending")
        self.assertTrue(s.direction_open)

    def test_no_open_branch_at_the_peak(self) -> None:
        self.assertFalse(self._solver(750).direction_open)  # rising and falling meet at the peak

    def test_look_decides_the_lock(self) -> None:
        s = _make_clock("pc_1080p").solver
        r = s.observe([737], is_paused=True, dt_s=1 / 60, direction_hint=Direction.FALLING)
        self.assertEqual((r.note, r.oc, r.direction, s.direction_open), ("initial_lock", 1141, Direction.FALLING, False))
        s = _make_clock("pc_1080p").solver
        r = s.observe([737], is_paused=True, dt_s=1 / 60, direction_hint=Direction.RISING)
        self.assertEqual((r.oc, s.direction_open), (1120, False))

    def test_look_resolves_an_open_lock_while_paused(self) -> None:
        s = self._solver(737, paused=True)  # look hidden at the lock (e.g. an effect over the frame)
        r = s.observe([737], is_paused=True, dt_s=1 / 60)
        self.assertEqual((r.total_frame, s.direction_open), (580, True))
        r = s.observe([737], is_paused=True, dt_s=1 / 60, direction_hint=Direction.FALLING)
        self.assertEqual((r.note, r.total_frame, s.direction_open), ("initial_direction_falling", 601, False))


class ColdLockFromTheBarsLook(unittest.TestCase):
    """Global client recording 2026-12-20 01:03:27 (pc_1080p UI 90%): a fresh clock opened on a paused
    game. The seal frame glows red while falling, gold late in rising and not at all early in rising,
    so one still frame decides the branch; the falling case is the device log 2026-12-20 01:04:10."""

    PATH = DATA / "global_pc_1080p_cold_lock_scanlines.json.gz"

    def _run(self, segment):
        out = replay_scanlines(self.PATH, segment)
        return [out[v] for v in sorted(out)]

    def test_paused_on_falling_locks_601(self) -> None:
        got = self._run("paused_falling_601")
        self.assertEqual((got[0].total_frame, got[0].direction, got[0].direction_open), (601, Direction.FALLING, False))
        frames = [x.total_frame for x in got]
        self.assertTrue(all(0 <= b - a <= 1 for a, b in zip(frames, frames[1:])), frames)
        self.assertEqual(frames[-1], 608)  # 737 -> 650 px over 7 frames after the resume

    def test_paused_late_in_rising_locks_446(self) -> None:
        got = self._run("paused_late_rising_446")
        self.assertEqual((got[0].total_frame, got[0].direction_open), (446, False))
        self.assertNotEqual(got[0].direction, Direction.FALLING)

    def test_roi_only_backends_capture_every_cue_row(self) -> None:
        """Device run 2026-12-20 02:31 (WGC, ROI mode): the cue rows were never captured, so the
        paused lock at 601 still took 580. ROI-only backends copy just the rows they are given."""
        from ark_costruler.capture.registry import _direction_cue_rois
        from ark_costruler.core.direction_cue import read_direction_cue

        profile = resolve_profile("pc_1080p")
        data = json.loads((DATA / "device_paused_601_cue_rows.json").read_text(encoding="utf-8"))
        table = {}
        for row in data["rows"]:
            raw = base64.b64decode(row["rgb"])
            table[Rect(*row["roi"])] = [(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)]
        base = [profile.seal_bar_roi, profile.cost_bar_roi, profile.battle_indicator_roi, profile.pause_indicator_roi]

        def roi_only_frame(registered):
            return Frame(width=1920, height=1080, timestamp_s=0.0,
                         row_sampler=lambda roi: table.get(roi, ()) if roi in registered else ())

        self.assertIsNone(read_direction_cue(roi_only_frame(set(base)), profile.seal_bar_roi, profile.direction_cue))
        registered = set(base + _direction_cue_rois(profile))
        self.assertEqual(
            read_direction_cue(roi_only_frame(registered), profile.seal_bar_roi, profile.direction_cue),
            Direction.FALLING,
        )

    def test_paused_early_in_rising_has_no_glow_and_locks_rising(self) -> None:
        got = self._run("paused_early_rising")
        self.assertEqual((got[0].total_frame, got[0].direction, got[0].direction_open), (739, Direction.RISING, False))


class CostBarHiddenLead(unittest.TestCase):
    """PC HUD: each DP fills 187 panel units but cost_bar_roi sees only the bright 181 (Global 1080p
    UI 90% recording 2026-12-18: the bar reads 0 for ~4 frames after a wrap at 1.4 px/frame)."""

    def test_subframe_counts_the_hidden_lead(self) -> None:
        from ark_costruler.core.costbar import CostBarFallback

        cb = CostBarFallback(Rect(0, 0, 162, 5), frames_per_dp=120, lead_px=6.3)
        self.assertEqual(cb._subframe(0, 162), 0)
        self.assertEqual(cb._subframe(1, 162), 5)  # (1 + 6.3) / 168.3 x 120
        self.assertEqual(cb._subframe(81, 162), 62)
        self.assertEqual(cb._subframe(162, 162), 120)
        self.assertEqual(CostBarFallback(Rect(0, 0, 162, 5), frames_per_dp=120)._subframe(81, 162), 60)

    def test_profiles_and_ui_scale_switch(self) -> None:
        profile = resolve_profile("pc_1080p")
        lut, alt = RulerEngine._load_profile_luts(profile)
        clock = OrangeClock(profile, lut=lut, alt_lut=alt)
        self.assertAlmostEqual(clock.costbar.lead_px, 6.3)
        clock._apply_ui_scale(True)
        self.assertAlmostEqual(clock.costbar.lead_px, 7.0)
        clock._apply_ui_scale(False)
        self.assertAlmostEqual(clock.costbar.lead_px, 6.3)
        self.assertEqual(resolve_profile("emulator_1080p").cost_bar_lead_px, 0.0)


class TraceRecordsOpenBranch(unittest.TestCase):
    """The engine trace (saved as-is by ArkAutoplay as *_clock.json) carries the open-branch fields,
    and a change in them alone starts a new record."""

    def test_dir_open_and_alt_frame_are_recorded(self) -> None:
        from ark_costruler.types import ClockReading, ClockSource

        profile = resolve_profile("pc_1080p")
        readings = iter(
            [
                ClockReading(580, ClockSource.ORANGE_SEAL, note="paused_hold", direction_open=True, alt_total_frame=601),
                ClockReading(580, ClockSource.ORANGE_SEAL, note="paused_hold", direction_open=True, alt_total_frame=601),
                ClockReading(580, ClockSource.ORANGE_SEAL, note="paused_hold"),
            ]
        )
        clock = SimpleNamespace(tick=lambda _f: next(readings), lut=SimpleNamespace(calibrated=True))
        backend = SimpleNamespace(name="stub")
        engine = RulerEngine(profile, backend, clock=clock, auto_load_local_lut=False)
        for i in range(3):
            engine.step_frame(Frame(width=1920, height=1080, timestamp_s=float(i), row_sampler=lambda _r: []))
        trace = engine.get_trace()
        self.assertEqual([(r["F"], r["dir_open"], r["alt_F"], r["cnt"]) for r in trace], [(580, True, 601, 2), (580, False, None, 1)])
        self.assertEqual(len(engine.get_trace(changes_only=True)), 2)
