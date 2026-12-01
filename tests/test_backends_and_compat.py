"""Unit tests for Emulator/PC/Replay backends, ArknightsCostBarRuler compat, UI VM, and CLI."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from PIL import Image

from ark_costruler.capture.registry import create_backend, list_registered_backends
from ark_costruler.capture.replay import (
    DirectoryReplayBackend,
    SyntheticScenario,
    SyntheticSealReplayBackend,
)
from ark_costruler.cli import main as cli_main
from ark_costruler.compat.api_protocol import build_api_v2_snapshot, dispatch_api_command
from ark_costruler.compat.api_server import CompatApiServer
from ark_costruler.compat.timeline import (
    TimelineNode,
    frames_to_timecode,
    load_timeline,
    save_timeline,
    timecode_to_frames,
)
from ark_costruler.config import list_profiles, resolve_profile
from ark_costruler.core.engine import RulerEngine
from ark_costruler.types import ClockSource, PlatformKind, Resolution
from ark_costruler.ui.viewmodel import OverlayViewModel


class TestProfilesAndBackends(unittest.TestCase):
    def test_builtin_profiles_cover_emulator_and_pc(self) -> None:
        names = list_profiles()
        for expected in ("emulator_1440p", "emulator_1080p", "pc_1440p", "pc_1080p"):
            self.assertIn(expected, names)
        emu = resolve_profile("emulator_1440p")
        pc = resolve_profile("pc_1440p")
        self.assertEqual(emu.platform, PlatformKind.EMULATOR)
        self.assertEqual(pc.platform, PlatformKind.PC)
        self.assertEqual(pc.native_resolution, Resolution(2560, 1440))
        self.assertEqual(pc.capture.ui_scaler, 0.9)

    def test_registry_registers_emulator_pc_and_replay_backends(self) -> None:
        reg = list_registered_backends()
        for key in ("mumu", "ldplayer", "adb", "wgc", "bitblt", "replay", "dir_replay"):
            self.assertIn(key, reg)
        self.assertEqual(reg["mumu"][0], PlatformKind.EMULATOR)
        self.assertEqual(reg["wgc"][0], PlatformKind.PC)
        self.assertEqual(reg["bitblt"][0], PlatformKind.PC)
        self.assertTrue(reg["replay"][1])

    def test_directory_replay_backend_reads_png_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "001.png"
            p2 = Path(tmp) / "002.png"
            Image.new("RGB", (64, 32), (240, 145, 38)).save(p1)
            Image.new("RGB", (64, 32), (20, 20, 20)).save(p2)

            backend = DirectoryReplayBackend(tmp, hz=30.0)
            with backend:
                f1 = backend.grab_frame()
                f2 = backend.grab_frame()
                f3 = backend.grab_frame()
            self.assertIsNotNone(f1)
            self.assertIsNotNone(f2)
            self.assertIsNone(f3)
            assert f1 is not None
            self.assertEqual(f1.resolution, Resolution(64, 32))


class TestArknightsCostBarRulerCompat(unittest.TestCase):
    def test_timecode_and_timeline_json_roundtrip(self) -> None:
        self.assertEqual(frames_to_timecode(450), "00:15:00")
        self.assertEqual(frames_to_timecode(1865), "01:02:05")
        self.assertEqual(timecode_to_frames("01:02:05"), 1865)
        self.assertEqual(timecode_to_frames("00:15:00"), 450)

        nodes = [
            TimelineNode(frame=900, name="Deploy Myrtle", color="#32cd32"),
            TimelineNode(frame=450, name="Node@00:15:00", color="#ff6347"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timeline.json"
            save_timeline(path, nodes)
            loaded = load_timeline(path)
            self.assertEqual([n.frame for n in loaded], [450, 900])
            self.assertEqual(loaded[0].name, "Node@00:15:00")
            self.assertEqual(loaded[1].color, "#32cd32")

    def test_api_v2_snapshot_commands_and_http_server(self) -> None:
        profile = resolve_profile("pc_1440p")
        backend = SyntheticSealReplayBackend(
            SyntheticScenario(total_ticks=30),
            seal_roi=profile.seal_bar_roi,
            cost_roi=profile.cost_bar_roi,
        )
        engine = RulerEngine(profile, backend, auto_load_local_lut=False)
        vm = OverlayViewModel(engine)

        with backend:
            for _ in range(15):
                engine.tick()

        snap_json = build_api_v2_snapshot(engine)
        self.assertEqual(snap_json["apiVersion"], 2)
        self.assertTrue(snap_json["isRunning"])
        self.assertEqual(snap_json["totalFramesInCycle"], 1200)
        self.assertEqual(snap_json["sealClock"]["source"], ClockSource.ORANGE_SEAL.value)
        self.assertEqual(vm.state.badge_text, "SEAL")

        # Test command dispatch: adjustTimer, toggleLapTimer, resetTimer, undoResetTimer
        before = snap_json["totalElapsedFrames"]
        dispatch_api_command({"type": "adjustTimer", "frames": 30}, engine)
        with backend:
            engine.tick()
        after = build_api_v2_snapshot(engine)["totalElapsedFrames"]
        self.assertGreaterEqual(after, before + 30)

        resp_lap = dispatch_api_command({"type": "toggleLapTimer", "requestId": 7}, engine)
        self.assertTrue(resp_lap["ok"])
        self.assertTrue(resp_lap["lapActive"])
        self.assertEqual(resp_lap["requestId"], 7)

        dispatch_api_command({"type": "resetTimer"}, engine)
        self.assertTrue(engine.can_undo_reset)
        dispatch_api_command({"type": "undoResetTimer"}, engine)
        self.assertFalse(engine.can_undo_reset)

        # Verify local HTTP server serves GET / and POST / cleanly on ephemeral port 0
        server = CompatApiServer(engine, port=0)
        server.start()
        try:
            url = f"http://127.0.0.1:{server.bound_port}/"
            with urlopen(url, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["apiVersion"], 2)

            req = Request(
                url,
                data=json.dumps({"type": "setDisplayMode", "displayMode": "1_to_n"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                ack = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(ack["ok"])
            self.assertEqual(engine.display_mode, "1_to_n")
        finally:
            server.stop()


class TestCliSmoke(unittest.TestCase):
    def test_cli_doctor_and_headless_replay_and_calibrate(self) -> None:
        self.assertEqual(cli_main(["doctor"]), 0)
        self.assertEqual(
            cli_main(["run", "--profile", "emulator_1440p", "--backend", "replay", "--ticks", "25"]),
            0,
        )
        self.assertEqual(
            cli_main(["calibrate", "--profile", "pc_1440p", "--backend", "replay", "--no-save"]),
            0,
        )
        self.assertIsNotNone(create_backend("replay"))


if __name__ == "__main__":
    unittest.main()
