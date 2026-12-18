"""Window-title defaults must recognise every regional Arknights PC client (CN / Global / JP)."""

from __future__ import annotations

import unittest

from ark_costruler.capture.macos.sck import SckWindowInfo, select_target_window
from ark_costruler.capture.pc.window import PCWindowLocator
from ark_costruler.config import CaptureConfig, resolve_profile
from ark_costruler.types import ARKNIGHTS_WINDOW_TITLES

JP_TITLE = "アークナイツ"


class WindowTitleDefaultsTest(unittest.TestCase):
    def test_shared_constant_covers_all_regions(self) -> None:
        self.assertEqual(ARKNIGHTS_WINDOW_TITLES, ("明日方舟", "Arknights", JP_TITLE))

    def test_pc_locator_default_includes_jp_title(self) -> None:
        self.assertIn(JP_TITLE, PCWindowLocator().title_patterns)

    def test_pc_backend_defaults_include_jp_title(self) -> None:
        import inspect

        from ark_costruler.capture.pc.bitblt import BitBltCaptureBackend
        from ark_costruler.capture.pc.dxgi import DxgiCaptureBackend
        from ark_costruler.capture.pc.wgc import WgcCaptureBackend

        for cls in (BitBltCaptureBackend, DxgiCaptureBackend, WgcCaptureBackend):
            default = inspect.signature(cls.__init__).parameters["title_patterns"].default
            with self.subTest(backend=cls.__name__):
                self.assertIn(JP_TITLE, default)

    def test_capture_config_default_includes_jp_title(self) -> None:
        self.assertIn(JP_TITLE, CaptureConfig().window_title_patterns)

    def test_pc_profiles_include_jp_title(self) -> None:
        for name in ("pc_1080p", "pc_1440p"):
            with self.subTest(profile=name):
                patterns = resolve_profile(name).capture.window_title_patterns
                self.assertIn(JP_TITLE, patterns)
                self.assertIn("明日方舟", patterns)

    def test_jp_title_matches_case_insensitive_locator_rule(self) -> None:
        # Mirrors PCWindowLocator.find_windows' substring rule without Win32 enumeration.
        title = "アークナイツ"
        self.assertTrue(any(p.lower() in title.lower() for p in PCWindowLocator().title_patterns))

    def test_sck_prefers_jp_client_window_over_generic_emulator(self) -> None:
        def win(window_id: int, app: str, bundle: str, title: str) -> SckWindowInfo:
            return SckWindowInfo(
                window_id=window_id, pid=window_id, app_name=app, bundle_id=bundle, title=title,
                x=0, y=0, width=1280, height=720, pixel_width=2560, pixel_height=1440,
                scale=2.0, on_screen=True,
            )

        windows = [
            win(1, "Notes", "com.apple.Notes", "メモ"),
            win(2, "PlayCover", "io.playcover.PlayCover", JP_TITLE),
        ]
        chosen = select_target_window(windows)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.window_id, 2)


if __name__ == "__main__":
    unittest.main()
