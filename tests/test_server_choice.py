"""Game-server (区服) record shared with embedding programs, and the wrong-server warning."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ark_costruler import server as S  # noqa: E402
from ark_costruler.compat.api_protocol import build_api_v2_snapshot, dispatch_api_command  # noqa: E402


class ServerRecord(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "settings.json"
        self.env = mock.patch.dict(os.environ, {S.SETTINGS_ENV: str(self.path)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_ids_match_arkautoplay(self) -> None:
        self.assertEqual(S.SERVER_IDS, ("cn", "tc", "en", "jp", "kr"))
        self.assertEqual(S.server_label("kr"), "韩服")

    def test_env_override_and_platform_default(self) -> None:
        self.assertEqual(S.settings_path(), self.path)
        with mock.patch.dict(os.environ, {S.SETTINGS_ENV: "", "APPDATA": "C:/Users/x/AppData/Roaming"}), mock.patch.object(
            S.sys, "platform", "win32"
        ):
            self.assertEqual(S.settings_path(), Path("C:/Users/x/AppData/Roaming/ark-dimo-costruler/settings.json"))

    def test_unset_missing_or_invalid_is_none(self) -> None:
        self.assertIsNone(S.load_server())
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(S.load_server())
        self.path.write_text(json.dumps({"server": "xx"}), encoding="utf-8")
        self.assertIsNone(S.load_server())

    def test_save_round_trip_keeps_other_keys(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"other": 1}), encoding="utf-8")
        S.save_server("en")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual((data["server"], data["version"], data["other"]), ("en", 1, 1))
        self.assertIn("server_set_at", data)
        self.assertEqual(S.load_server(), "en")
        self.assertEqual(S.current_server(), "en")
        S.save_server(None)
        self.assertIsNone(S.load_server())
        S.save_server("kr")
        self.assertEqual(S.load_server(), "kr")
        with self.assertRaises(ValueError):
            S.save_server("xx")

    def test_warning_only_when_certain(self) -> None:
        self.assertIsNone(S.check_window_server("jp", "アークナイツ"))
        self.assertIn("日服", S.check_window_server("tc", "アークナイツ") or "")
        self.assertIn("未选择", S.check_window_server(None, "アークナイツ") or "")
        self.assertIn("韩服", S.check_window_server("kr", "アークナイツ") or "")
        for title in ("明日方舟", "Arknights", "명일방주", "", None):  # CN / TC / EN / KR not verified
            for chosen in ("tc", "kr"):
                self.assertIsNone(S.check_window_server(chosen, title), (chosen, title))

    def test_api_snapshot_and_set_command(self) -> None:
        engine = mock.MagicMock()
        engine.last_snapshot = None
        engine.backend = SimpleNamespace(_window=SimpleNamespace(title="アークナイツ"))
        with mock.patch("ark_costruler.compat.api_protocol._build_api_v2_snapshot_core", return_value={"apiVersion": 2}):
            snap = build_api_v2_snapshot(engine)
        self.assertEqual((snap["server"], snap["serverWarning"] is not None), (None, True))
        ack = dispatch_api_command({"type": "setServer", "server": "jp"}, engine)
        self.assertTrue(ack["ok"])
        self.assertEqual((ack["server"], ack["serverWarning"]), ("jp", None))
        self.assertEqual(S.load_server(), "jp")
        self.assertFalse(dispatch_api_command({"type": "setServer", "server": "xx"}, engine)["ok"])


if __name__ == "__main__":
    unittest.main()
