"""Unit tests for the macOS ScreenCaptureKit ctypes capture backend (cross-platform via mock dylib)."""

from __future__ import annotations

import ctypes
import json
import unittest
from pathlib import Path

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.macos.sck import (
    ARK_SCK_ERR_BUFFER_TOO_SMALL,
    ARK_SCK_ERR_STREAM_STOPPED,
    ARK_SCK_NO_FRAME,
    ARK_SCK_OK,
    ScreenCaptureKitBackend,
    compute_titlebar_crop,
    parse_sck_windows_json,
    select_target_window,
)
from ark_costruler.capture.registry import create_backend, list_registered_backends
from ark_costruler.cli import build_parser
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.types import ClockSource


class _MockSckLib:
    """In-memory mock of ``libark_sck.dylib`` exercising the exact C ABI contract."""

    def __init__(self, windows: list[dict[str, object]], *, permission: int = 1) -> None:
        self.windows = windows
        self.permission = permission
        self.request_called = False
        self.stopped_handles: list[int] = []
        self.frames: list[tuple[int, int, bytes] | int] = []
        self._seq = 0
        self._next_handle = 1001

    def ark_sck_preflight_permission(self) -> int:
        return self.permission

    def ark_sck_request_permission(self) -> int:
        self.request_called = True
        return self.permission

    def ark_sck_list_windows(self, out_json, buf_cap: int, out_len_ptr) -> int:
        encoded = json.dumps(self.windows).encode("utf-8")
        needed = len(encoded) + 1
        out_len_ptr._obj.value = needed
        if buf_cap < needed:
            return ARK_SCK_ERR_BUFFER_TOO_SMALL
        ctypes.memmove(out_json, encoded, len(encoded))
        out_json[len(encoded)] = b"\x00"
        return ARK_SCK_OK

    def ark_sck_start_window(self, window_id, target_fps, out_w, out_h, out_err_ptr) -> int:
        out_err_ptr._obj.value = ARK_SCK_OK
        self.last_start = (int(window_id.value), int(target_fps.value), int(out_w.value), int(out_h.value))
        h = self._next_handle
        self._next_handle += 1
        return h

    def ark_sck_grab_frame(self, handle, out_buf, buf_cap, out_w_ptr, out_h_ptr, out_seq_ptr, out_ts_ptr) -> int:
        if not self.frames:
            return ARK_SCK_NO_FRAME
        item = self.frames[0]
        if isinstance(item, int):
            self.frames.pop(0)
            return item
        w, h, bgra = item
        out_w_ptr._obj.value = w
        out_h_ptr._obj.value = h
        needed = w * h * 4
        if int(buf_cap.value) < needed:
            return ARK_SCK_ERR_BUFFER_TOO_SMALL
        self.frames.pop(0)
        self._seq += 1
        out_seq_ptr._obj.value = self._seq
        out_ts_ptr._obj.value = 100.0 + self._seq / 60.0
        ctypes.memmove(out_buf, bgra, needed)
        return ARK_SCK_OK

    def ark_sck_stop(self, handle) -> None:
        self.stopped_handles.append(int(handle.value))


class TestMacOSScreenCaptureKit(unittest.TestCase):
    def test_window_parsing_selection_and_titlebar_crop(self) -> None:
        raw = json.dumps(
            [
                {
                    "window_id": 10,
                    "pid": 999,
                    "app_name": "Python",
                    "bundle_id": "org.python.python",
                    "title": "Arknights DiMo Cost Ruler",
                    "x": 0,
                    "y": 0,
                    "width": 340,
                    "height": 220,
                    "pixel_width": 680,
                    "pixel_height": 440,
                    "scale": 2.0,
                    "on_screen": True,
                },
                {
                    "window_id": 20,
                    "pid": 2000,
                    "app_name": "MuMuPlayer Pro",
                    "bundle_id": "com.netease.mumu.nemux",
                    "title": "明日方舟 - MuMuPlayer Pro",
                    "x": 50,
                    "y": 40,
                    "width": 1280,
                    "height": 748,
                    "pixel_width": 2560,
                    "pixel_height": 1496,
                    "scale": 2.0,
                    "on_screen": True,
                },
                {
                    "window_id": 30,
                    "pid": 3000,
                    "app_name": "Finder",
                    "bundle_id": "com.apple.finder",
                    "title": "Desktop",
                    "x": 0,
                    "y": 0,
                    "width": 1280,
                    "height": 720,
                    "pixel_width": 2560,
                    "pixel_height": 1440,
                    "scale": 2.0,
                    "on_screen": True,
                },
            ]
        )
        windows = parse_sck_windows_json(raw)
        self.assertEqual(len(windows), 3)

        chosen = select_target_window(windows, exclude_pid=999)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertEqual(chosen.window_id, 20)

        explicit = select_target_window(windows, window_id=30, exclude_pid=999)
        self.assertIsNotNone(explicit)
        assert explicit is not None
        self.assertEqual(explicit.window_id, 30)

        # Auto titlebar crop strips Retina 56px titlebar cleanly to exact 2560x1440 / 1920x1080
        self.assertEqual(compute_titlebar_crop(2560, 1496), 56)
        self.assertEqual(compute_titlebar_crop(2560, 1440), 0)
        self.assertEqual(compute_titlebar_crop(1920, 1136), 56)
        self.assertEqual(compute_titlebar_crop(1920, 1080), 0)
        self.assertEqual(compute_titlebar_crop(1280, 748), 0)
        self.assertEqual(compute_titlebar_crop(2560, 1496, auto_crop_titlebar=False), 0)
        self.assertEqual(compute_titlebar_crop(2560, 1496, crop_top_px=40), 40)

    def test_sck_backend_permission_denied_requests_access_and_raises(self) -> None:
        mock_lib = _MockSckLib([], permission=0)
        backend = ScreenCaptureKitBackend(dll_loader=lambda _p: mock_lib)
        with self.assertRaises(CaptureError):
            backend.start()
        self.assertTrue(mock_lib.request_called)

    def test_sck_backend_resize_titlebar_crop_orange_clock_and_stream_stop(self) -> None:
        mock_lib = _MockSckLib(
            [
                {
                    "window_id": 77,
                    "pid": 4321,
                    "app_name": "MuMuPlayer Pro",
                    "bundle_id": "com.netease.mumu.nemux",
                    "title": "明日方舟",
                    "x": 0,
                    "y": 0,
                    "width": 640,
                    "height": 360,
                    "pixel_width": 640,
                    "pixel_height": 360,
                    "scale": 1.0,
                    "on_screen": True,
                }
            ]
        )

        # Build a 2560x1496 BGRA frame (56px dark macOS titlebar + 2560x1440 MuMu 2K battle frame)
        w, h_total, title_h = 2560, 1496, 56
        buf = bytearray(w * h_total * 4)

        def _paint_row(game_y: int, x0: int, x1: int, rgb: tuple[int, int, int]) -> None:
            r, g, b = rgb
            row_y = title_h + game_y
            base = row_y * w * 4
            px_bytes = bytes((b, g, r, 255))
            buf[base + x0 * 4 : base + x1 * 4] = px_bytes * (x1 - x0)

        profile = resolve_profile("emulator_1440p")
        # Paint battle indicator orange pixels (y=70, x=960..1010)
        _paint_row(profile.battle_indicator_roi.center_y, 960, 1010, (252, 83, 17))
        # Paint exact MuMu 2K entry seal bar (oc=540 -> raw=523, fill=525) at seal_bar_roi center_y
        _paint_row(
            profile.seal_bar_roi.center_y,
            profile.seal_bar_roi.x,
            profile.seal_bar_roi.x + 523,
            (252, 83, 17),
        )
        # Paint cost bar white pixels
        _paint_row(
            profile.cost_bar_roi.center_y,
            profile.cost_bar_roi.x,
            profile.cost_bar_roi.x + 100,
            (255, 255, 255),
        )

        # Queue: 1) warm-up NO_FRAME, 2) oversized 2560x1496 (forces buffer realloc!), 3) STREAM_STOPPED
        mock_lib.frames = [
            ARK_SCK_NO_FRAME,
            (w, h_total, bytes(buf)),
            ARK_SCK_ERR_STREAM_STOPPED,
        ]

        backend = ScreenCaptureKitBackend(target_fps=90, dll_loader=lambda _p: mock_lib)
        backend.start()
        self.assertEqual(mock_lib.last_start, (77, 90, 0, 0))

        # 1. Warm-up returns None cleanly
        self.assertIsNone(backend.grab_frame())

        # 2. Buffer reallocates from 640x360 -> 2560x1496, auto-crops 56px titlebar -> exact 2560x1440!
        frame = backend.grab_frame()
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual((frame.width, frame.height), (2560, 1440))
        self.assertEqual(frame.metadata["crop_top_px"], 56)

        clock = OrangeClock(profile)
        reading = clock.tick(frame)
        self.assertEqual(reading.source, ClockSource.ORANGE_SEAL)
        self.assertEqual(reading.oc, 540)
        self.assertEqual(reading.total_frame, 0)

        # 3. Stream stopped raises CaptureError so RulerWorker triggers auto-reconnect
        with self.assertRaises(CaptureError):
            backend.grab_frame()
        self.assertEqual(mock_lib.stopped_handles, [1001])

    def test_sck_registered_in_registry_and_cli_parser(self) -> None:
        reg = list_registered_backends()
        self.assertIn("sck", reg)

        profile = resolve_profile("emulator_1440p")
        backend = create_backend("sck", profile=profile, window_id=42, crop_top_px=56)
        self.assertIsInstance(backend, ScreenCaptureKitBackend)
        assert isinstance(backend, ScreenCaptureKitBackend)
        self.assertEqual(backend.window_id, 42)
        self.assertEqual(backend.crop_top_px, 56)
        self.assertEqual(backend.target_fps, 90)

        parser = build_parser()
        ns_run = parser.parse_args(["run", "--backend", "sck", "--window-id", "42", "--crop-top", "56"])
        self.assertEqual(ns_run.backend, "sck")
        self.assertEqual(ns_run.window_id, 42)
        self.assertEqual(ns_run.crop_top, 56)

        ns_pc = parser.parse_args(["pc-hud", "--backend", "sck", "--window-id", "88", "--crop-top", "0"])
        self.assertEqual(ns_pc.backend, "sck")
        self.assertEqual(ns_pc.window_id, 88)
        self.assertEqual(ns_pc.crop_top, 0)

        # Verify native ObjC source exists for macOS CI compilation
        self.assertTrue((Path(__file__).resolve().parents[1] / "native" / "macos" / "ark_sck.m").is_file())


if __name__ == "__main__":
    unittest.main()
