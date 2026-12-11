"""Unit tests for the resident ADB ROI scanline streaming backend (``adb_roi``)."""

from __future__ import annotations

import socket
import struct
import threading
import time
import unittest
from pathlib import Path

from ark_costruler.capture.base import CaptureError
from ark_costruler.capture.emulator.adb_roi import (
    HEADER_STRUCT,
    PACKET_MAGIC,
    PROTOCOL_VERSION,
    AdbRoiCaptureBackend,
    _slice_raw_rgba_rois,
    decode_roi_packet,
)
from ark_costruler.capture.registry import create_backend, list_registered_backends
from ark_costruler.cli import build_parser
from ark_costruler.config import resolve_profile
from ark_costruler.core.clock import OrangeClock
from ark_costruler.types import ClockSource, Rect


def _build_packet(
    *,
    width: int,
    height: int,
    seq: int,
    android_ns: int,
    roi_rows: list[list[tuple[int, int, int]]],
) -> bytes:
    payload = bytearray()
    for row in roi_rows:
        for r, g, b in row:
            payload.extend((r, g, b))
    header = HEADER_STRUCT.pack(
        PACKET_MAGIC,
        PROTOCOL_VERSION,
        len(roi_rows),
        width,
        height,
        seq,
        android_ns,
        len(payload),
    )
    return header + bytes(payload)


class TestAdbRoiStreaming(unittest.TestCase):
    def test_packet_decode_and_validation(self) -> None:
        rois = (Rect(10, 20, 4, 2), Rect(0, 50, 2, 2))
        pkt = _build_packet(
            width=2560,
            height=1440,
            seq=7,
            android_ns=123456789,
            roi_rows=[
                [(252, 83, 17), (252, 83, 17), (255, 255, 255), (10, 10, 12)],
                [(255, 255, 255), (0, 0, 0)],
            ],
        )
        w, h, seq, a_ns, rows = decode_roi_packet(pkt[: HEADER_STRUCT.size], pkt[HEADER_STRUCT.size :], rois)
        self.assertEqual((w, h, seq, a_ns), (2560, 1440, 7, 123456789))
        self.assertEqual(rows[rois[0]][0], (252, 83, 17))
        self.assertEqual(rows[rois[1]][0], (255, 255, 255))

        # Bad magic must raise ValueError
        bad_hdr = b"XXXX" + pkt[4 : HEADER_STRUCT.size]
        with self.assertRaises(ValueError):
            decode_roi_packet(bad_hdr, pkt[HEADER_STRUCT.size :], rois)

    def test_live_loopback_tcp_stream_feeds_orange_clock_and_detects_disconnect(self) -> None:
        profile = resolve_profile("emulator_1440p")
        rois = (
            profile.seal_bar_roi,
            profile.cost_bar_roi,
            profile.battle_indicator_roi,
            profile.pause_indicator_roi,
        )
        # Verify compact ~6.2 KB payload budget for 2K emulator
        expected_payload = sum(r.width * 3 for r in rois)
        self.assertEqual(expected_payload, 6279)

        orange = (252, 83, 17)
        dark = (10, 10, 12)
        white = (255, 255, 255)
        # Entry oc=540 -> raw=523 (fill=525) on emulator_1440p
        seal_row = [orange] * 523 + [dark] * (profile.seal_bar_roi.width - 523)
        cost_row = [white] * 100 + [dark] * (profile.cost_bar_roi.width - 100)
        battle_row = [orange] * 40 + [dark] * (profile.battle_indicator_roi.width - 40)
        pause_row = [dark] * profile.pause_indicator_roi.width

        pkt1 = _build_packet(
            width=2560,
            height=1440,
            seq=1,
            android_ns=1_000_000_000,
            roi_rows=[seal_row, cost_row, battle_row, pause_row],
        )

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _server() -> None:
            conn, _ = srv.accept()
            try:
                conn.sendall(pkt1)
                time.sleep(0.15)
            finally:
                conn.close()
                srv.close()

        t_srv = threading.Thread(target=_server, daemon=True)
        t_srv.start()

        client = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        backend = AdbRoiCaptureBackend(rois=rois)
        backend._sock = client
        backend._mode = "adb_roi"
        backend._started = True
        backend._stop_event.clear()
        backend._rx_thread = threading.Thread(target=backend._rx_loop, args=(client,), daemon=True)
        backend._rx_thread.start()

        try:
            frame = None
            deadline = time.perf_counter() + 2.0
            while time.perf_counter() < deadline:
                frame = backend.grab_frame()
                if frame is not None:
                    break
                time.sleep(0.01)

            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual((frame.width, frame.height), (2560, 1440))
            self.assertEqual(frame.metadata["payload_bytes"], 6279)

            clock = OrangeClock(profile)
            reading = clock.tick(frame)
            self.assertEqual(reading.source, ClockSource.ORANGE_SEAL)
            self.assertEqual(reading.oc, 540)
            self.assertEqual(reading.total_frame, 0)

            # Wait for server to close socket -> grab_frame must raise CaptureError for auto-reconnect
            t_srv.join(timeout=2.0)
            time.sleep(0.05)
            with self.assertRaises(CaptureError):
                backend.grab_frame()
        finally:
            backend.stop()

    def test_raw_screencap_roi_slicer(self) -> None:
        w, h = 16, 10
        header = struct.pack("<IIII", w, h, 1, 0)  # 16-byte Android 11+ header
        pixels = bytearray(w * h * 4)
        # Paint row y=4, x=2..5 bright orange
        for x in range(2, 6):
            off = (4 * w + x) * 4
            pixels[off : off + 4] = bytes((252, 83, 17, 255))
        roi = Rect(2, 3, 4, 3)  # center_y = 4
        out_w, out_h, rows = _slice_raw_rgba_rois(header + bytes(pixels), (roi,))
        self.assertEqual((out_w, out_h), (w, h))
        self.assertEqual(rows[roi], [(252, 83, 17)] * 4)

    def test_registry_and_cli_integration(self) -> None:
        reg = list_registered_backends()
        self.assertIn("adb_roi", reg)

        profile = resolve_profile("emulator_1440p")
        backend = create_backend("adb_roi", profile=profile, serial="127.0.0.1:16384")
        self.assertIsInstance(backend, AdbRoiCaptureBackend)
        assert isinstance(backend, AdbRoiCaptureBackend)
        self.assertEqual(backend.serial, "127.0.0.1:16384")
        self.assertEqual(len(backend.rois), 4)
        self.assertEqual(backend.target_fps, 90)

        parser = build_parser()
        ns = parser.parse_args(["run", "--profile", "emulator_1440p", "--backend", "adb_roi", "--serial", "127.0.0.1:16384"])
        self.assertEqual(ns.backend, "adb_roi")
        self.assertEqual(ns.serial, "127.0.0.1:16384")

        self.assertTrue((Path(__file__).resolve().parents[1] / "native" / "android" / "ArkRoiServer.java").is_file())


if __name__ == "__main__":
    unittest.main()
