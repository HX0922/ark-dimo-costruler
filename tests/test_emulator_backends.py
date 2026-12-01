"""Unit tests for MuMu 12 IPC backend, MAA adapter, ROI probe, and pixel helpers."""

from __future__ import annotations

import ctypes
import json
import struct
import tempfile
import unittest
from pathlib import Path

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.discovery import (
    resolve_mumu_dll_candidates,
    resolve_mumu_manager_exe,
)
from ark_costruler.capture.emulator.maa import MaaAdbCaptureBackend
from ark_costruler.capture.emulator.mumu import MuMuCaptureBackend, parse_mumu_manager_info
from ark_costruler.capture.emulator.pixels import flip_vertical, parse_adb_raw_screencap
from ark_costruler.capture.emulator.roi_probe import probe_frame_rois
from ark_costruler.capture.registry import list_registered_backends
from ark_costruler.cli import main as cli_main
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.core.color import extract_row_rgb
from ark_costruler.types import ClockSource, Frame, PlatformKind, Rect, Resolution


class _FakeMuMuDll:
    """In-memory mock of MuMu 12 ``external_renderer_ipc.dll`` (bottom-up RGBA)."""

    def __init__(
        self,
        width: int = 64,
        height: int = 32,
        *,
        connect_handle: int = 42,
        top_down_rgba: bytes | None = None,
    ) -> None:
        self.width = width
        self.height = height
        self.connect_handle = connect_handle
        self.connected_args: list[tuple[str, int]] = []
        self.disconnected_handles: list[int] = []
        self.input_events: list[tuple[object, ...]] = []
        self.fail_next_capture = False

        if top_down_rgba is not None:
            self._set_top_down_rgba(width, height, top_down_rgba)
        else:
            # Default: row 0 (top) is red (250, 10, 20, 255), bottom row is blue (10, 20, 250, 255)
            buf = bytearray(width * height * 4)
            for x in range(width):
                buf[x * 4 : x * 4 + 4] = bytes((250, 10, 20, 255))
            last_row = (height - 1) * width * 4
            for x in range(width):
                buf[last_row + x * 4 : last_row + x * 4 + 4] = bytes((10, 20, 250, 255))
            self._set_top_down_rgba(width, height, bytes(buf))

    def _set_top_down_rgba(self, width: int, height: int, top_down: bytes) -> None:
        """Store top-down RGBA in bottom-up OpenGL order (matching real MuMu IPC)."""
        self.width = width
        self.height = height
        stride = width * 4
        bottom_up = bytearray(len(top_down))
        for y in range(height):
            src = (height - 1 - y) * stride
            dst = y * stride
            bottom_up[dst : dst + stride] = top_down[src : src + stride]
        self._bottom_up = bytes(bottom_up)

    def nemu_connect(self, install_path: str, instance_index: int) -> int:
        self.connected_args.append((install_path, instance_index))
        return self.connect_handle

    def nemu_disconnect(self, handle: int) -> None:
        self.disconnected_handles.append(handle)

    def nemu_capture_display(
        self,
        handle: int,
        display_id: int,
        buffer_size: int,
        width_ptr: object,
        height_ptr: object,
        pixels_buf: object,
    ) -> int:
        if handle != self.connect_handle:
            return -1
        # Unwrap ctypes.byref argument
        w_obj = width_ptr._obj  # type: ignore[attr-defined]
        h_obj = height_ptr._obj  # type: ignore[attr-defined]
        if pixels_buf is None or buffer_size == 0:
            w_obj.value = self.width
            h_obj.value = self.height
            return 0
        if self.fail_next_capture:
            self.fail_next_capture = False
            return -2
        need = self.width * self.height * 4
        w_obj.value = self.width
        h_obj.value = self.height
        if buffer_size < need:
            return -3
        ctypes.memmove(pixels_buf, self._bottom_up, need)
        return 0

    def nemu_input_event_touch_down(self, handle: int, display_id: int, x: int, y: int) -> int:
        self.input_events.append(("touch_down", handle, display_id, x, y))
        return 0

    def nemu_input_event_touch_up(self, handle: int, display_id: int) -> int:
        self.input_events.append(("touch_up", handle, display_id))
        return 0

    def nemu_input_event_finger_touch_down(
        self, handle: int, display_id: int, finger_id: int, x: int, y: int
    ) -> int:
        self.input_events.append(("finger_down", handle, display_id, finger_id, x, y))
        return 0

    def nemu_input_event_finger_touch_up(
        self, handle: int, display_id: int, finger_id: int
    ) -> int:
        self.input_events.append(("finger_up", handle, display_id, finger_id))
        return 0

    def nemu_input_event_key_down(self, handle: int, display_id: int, key_code: int) -> int:
        self.input_events.append(("key_down", handle, display_id, key_code))
        return 0

    def nemu_input_event_key_up(self, handle: int, display_id: int, key_code: int) -> int:
        self.input_events.append(("key_up", handle, display_id, key_code))
        return 0


class TestMuMuDiscoveryAndParsing(unittest.TestCase):
    def test_resolve_mumu_v4_and_v5_dll_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # v4 / YXArkNights-12.0 layout
            v4_root = Path(tmp) / "YXArkNights-12.0"
            v4_dll = v4_root / "shell" / "sdk" / "external_renderer_ipc.dll"
            v4_dll.parent.mkdir(parents=True)
            v4_dll.write_bytes(b"stub")
            mgr = v4_root / "shell" / "MuMuManager.exe"
            mgr.write_bytes(b"stub")

            cands_v4 = resolve_mumu_dll_candidates(v4_root)
            self.assertEqual(len(cands_v4), 1)
            self.assertEqual(cands_v4[0][0].resolve(), v4_dll.resolve())
            self.assertEqual(cands_v4[0][1].resolve(), v4_root.resolve())
            # Passing inner shell/ directory still resolves back to root connect_dir
            cands_inner = resolve_mumu_dll_candidates(v4_root / "shell")
            self.assertEqual(cands_inner[0][1].resolve(), v4_root.resolve())
            self.assertEqual(resolve_mumu_manager_exe(v4_root), mgr)

            # v5 nx_device layout
            v5_root = Path(tmp) / "MuMu12v5"
            v5_dll = v5_root / "nx_device" / "12.0" / "shell" / "sdk" / "external_renderer_ipc.dll"
            v5_dll.parent.mkdir(parents=True)
            v5_dll.write_bytes(b"stub")

            cands_v5 = resolve_mumu_dll_candidates(v5_root)
            self.assertEqual(cands_v5[0][0].resolve(), v5_dll.resolve())
            self.assertEqual(cands_v5[0][1].resolve(), (v5_root / "nx_device" / "12.0").resolve())

    def test_parse_mumu_manager_single_and_multi_instance_json(self) -> None:
        single_json = json.dumps(
            {
                "index": "0",
                "name": "明日方舟-MuMu模拟器12",
                "is_android_started": False,
                "is_process_started": True,
                "main_wnd": "019411EE",
                "render_wnd": "01130DDC",
                "adb_port": 16384,
                "adb_host_ip": "127.0.0.1",
                "pid": 49396,
                "player_state": "start_finished",
            }
        )
        targets = parse_mumu_manager_info(single_json, install_dir=Path("C:/MuMu"))
        self.assertEqual(len(targets), 1)
        t = targets[0]
        self.assertEqual(t.target_id, "mumu:0")
        self.assertEqual(t.platform, PlatformKind.EMULATOR)
        self.assertTrue(t.extra["is_running"])
        self.assertEqual(t.extra["adb_serial"], "127.0.0.1:16384")
        self.assertEqual(t.extra["render_wnd"], 0x01130DDC)

        multi_json = json.dumps(
            {
                "0": {"index": 0, "name": "Stopped", "is_process_started": False},
                "1": {"index": 1, "name": "Active", "is_process_started": True, "adb_port": 16416},
            }
        )
        multi = parse_mumu_manager_info(multi_json)
        self.assertEqual([m.target_id for m in multi], ["mumu:1", "mumu:0"])


class TestMuMuBackendWithMockDll(unittest.TestCase):
    def test_capture_vertical_flip_dynamic_resize_and_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "MuMu"
            dll_file = root / "shell" / "sdk" / "external_renderer_ipc.dll"
            dll_file.parent.mkdir(parents=True)
            dll_file.write_bytes(b"stub")

            fake_dll = _FakeMuMuDll(width=32, height=16)
            backend = MuMuCaptureBackend(
                install_dir=root,
                instance_index=0,
                copy_frame=True,
                dll_loader=lambda _p: fake_dll,
            )

            with backend:
                self.assertEqual(fake_dll.connected_args, [(str(root), 0)])
                frame = backend.grab_frame()
                self.assertIsNotNone(frame)
                assert frame is not None
                self.assertEqual(frame.resolution, Resolution(32, 16))
                self.assertEqual(frame.pixel_format, "rgba")

                # Verify vertical flip: top row is red (250, 10, 20), bottom row is blue (10, 20, 250)
                top_row = extract_row_rgb(frame, Rect(0, 0, 4, 1))
                bot_row = extract_row_rgb(frame, Rect(0, 15, 4, 1))
                self.assertEqual(top_row[0], (250, 10, 20))
                self.assertEqual(bot_row[0], (10, 20, 250))

                # Dynamic resolution change triggers automatic probe & buffer realloc
                new_top = bytes((0, 255, 0, 255)) * (48 * 24)
                fake_dll._set_top_down_rgba(48, 24, new_top)
                resized = backend.grab_frame()
                self.assertIsNotNone(resized)
                assert resized is not None
                self.assertEqual(resized.resolution, Resolution(48, 24))
                self.assertEqual(extract_row_rgb(resized, Rect(0, 0, 2, 1))[0], (0, 255, 0))

                # MAA-aligned MuMu IPC input methods
                backend.click(100, 200, hold_s=0.0)
                backend.touch_down(300, 400, finger_id=2)
                backend.touch_up(finger_id=2)
                backend.swipe(10, 20, 30, 40, duration_s=0.0, steps=2)
                backend.key_down(4)
                backend.key_up(4)

            self.assertEqual(fake_dll.disconnected_handles, [42])
            self.assertIn(("touch_down", 42, 0, 100, 200), fake_dll.input_events)
            self.assertIn(("touch_up", 42, 0), fake_dll.input_events)
            self.assertIn(("finger_down", 42, 0, 2, 300, 400), fake_dll.input_events)
            self.assertIn(("finger_up", 42, 0, 2), fake_dll.input_events)
            self.assertIn(("key_down", 42, 0, 4), fake_dll.input_events)
            self.assertIn(("key_up", 42, 0, 4), fake_dll.input_events)

    def test_mumu_2k_bottom_up_frame_feeds_orange_clock_and_roi_probe(self) -> None:
        profile = resolve_profile("emulator_1440p")
        w, h = 2560, 1440
        # Build a top-down 2K RGBA frame matching live MuMu 12 empirical paused layout
        raw = bytearray(w * h * 4)
        orange_paused = bytes((126, 41, 8, 255))
        white_dp = bytes((255, 255, 255, 255))
        enemy_orange = bytes((255, 120, 0, 255))

        # Orange seal bar: y=145..158, x=728..1286 (559px)
        seal_span = orange_paused * 559
        for y in range(145, 159):
            off = (y * w + 728) * 4
            raw[off : off + len(seal_span)] = seal_span

        # White DP cost bar: y=1081..1089, x=2319..2384 (66px)
        dp_span = white_dp * 66
        for y in range(1081, 1090):
            off = (y * w + 2319) * 4
            raw[off : off + len(dp_span)] = dp_span

        # Enemy orange icon: y=50..80, x=980..1040 (60px)
        enemy_span = enemy_orange * 60
        for y in range(50, 81):
            off = (y * w + 980) * 4
            raw[off : off + len(enemy_span)] = enemy_span

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "MuMu"
            dll_file = root / "shell" / "sdk" / "external_renderer_ipc.dll"
            dll_file.parent.mkdir(parents=True)
            dll_file.write_bytes(b"stub")

            fake_dll = _FakeMuMuDll(width=w, height=h, top_down_rgba=bytes(raw))
            backend = MuMuCaptureBackend(install_dir=root, dll_loader=lambda _p: fake_dll)

            with backend:
                frame = backend.grab_frame()
                assert frame is not None
                clock = OrangeClock(profile)
                reading = clock.tick(frame)
                self.assertEqual(reading.source, ClockSource.ORANGE_SEAL)
                self.assertTrue(reading.in_battle)
                self.assertTrue(reading.is_paused)
                self.assertEqual(reading.candidates_px, (561,))

                report = probe_frame_rois(frame, profile, auto_scan=True)
                self.assertTrue(report.resolution_matches_profile)
                self.assertEqual(report.seal_median_rgb, (126, 41, 8))
                self.assertEqual(report.cost_white_px, 66)
                self.assertEqual(report.detected_seal_band, Rect(728, 145, 559, 14))
                self.assertEqual(report.detected_cost_band, Rect(2319, 1081, 241, 9))

    def test_connect_failure_raises_capture_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "MuMu"
            dll_file = root / "shell" / "sdk" / "external_renderer_ipc.dll"
            dll_file.parent.mkdir(parents=True)
            dll_file.write_bytes(b"stub")

            fake_dll = _FakeMuMuDll(connect_handle=0)
            backend = MuMuCaptureBackend(install_dir=root, dll_loader=lambda _p: fake_dll)
            with self.assertRaises(CaptureError):
                backend.start()


class TestPixelHelpersAndMaaRegistration(unittest.TestCase):
    def test_pure_python_flip_vertical_and_raw_screencap_headers(self) -> None:
        # 2x2 RGBA bottom-up: row 0 = bottom (1,2,3,4), row 1 = top (9,8,7,6)
        buf = bytes([1, 2, 3, 4, 1, 2, 3, 4, 9, 8, 7, 6, 9, 8, 7, 6])
        flipped = flip_vertical(buf, 2, 2, 4, use_numpy=False)
        self.assertIsInstance(flipped, bytes)
        self.assertEqual(flipped[:4], bytes([9, 8, 7, 6]))
        self.assertEqual(flipped[8:12], bytes([1, 2, 3, 4]))

        # Android v2 (16-byte) and v1 (12-byte) raw screencap parsing
        pixels = bytes([255, 0, 0, 255] * 4)
        v2 = struct.pack("<IIII", 2, 2, 1, 0) + pixels
        self.assertEqual(parse_adb_raw_screencap(v2), (2, 2, "rgba", pixels))
        v1 = struct.pack("<III", 2, 2, 1) + pixels
        self.assertEqual(parse_adb_raw_screencap(v1), (2, 2, "rgba", pixels))
        with self.assertRaises(ValueError):
            parse_adb_raw_screencap(b"not-a-valid-header")

    def test_maa_registered_and_cli_probe_roi_smoke(self) -> None:
        reg = list_registered_backends()
        self.assertIn("maa", reg)
        self.assertEqual(reg["maa"][0], PlatformKind.EMULATOR)
        # Ensure probe-roi CLI works cleanly with replay backend
        rc = cli_main(
            ["probe-roi", "--profile", "emulator_1440p", "--backend", "replay", "--no-auto-scan"]
        )
        self.assertEqual(rc, 0)
        # Ensure MaaAdbCaptureBackend fails gracefully if maafw is missing
        if not MaaAdbCaptureBackend.is_available()[0]:
            with self.assertRaises(CaptureError):
                MaaAdbCaptureBackend().start()


if __name__ == "__main__":
    unittest.main()
