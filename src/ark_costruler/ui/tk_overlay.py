"""Zero-dependency Windows DPI-aware frameless always-on-top tkinter HUD overlay.

Provides a production-ready floating cost ruler out of the box on Python 3.12 (no PySide6
required), driven by ``RulerWorker`` on a background thread so dragging, menus, and 60Hz+
MuMu 12 capture stay silky-smooth.
"""

from __future__ import annotations

import json
import sys
import threading
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

try:
    import tkinter as tk
    from tkinter import filedialog
except ImportError:  # pragma: no cover - headless Linux without python3-tk
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]

from ark_costruler.capture.emulator.window import (
    clamp_overlay_position,
    compute_dock_position,
    ensure_windows_dpi_awareness,
    find_mumu_window_bounds,
    get_monitor_work_areas,
    rect_intersects_any,
)
from ark_costruler.capture.pc.window import (
    PC_NATIVE_RESOLUTIONS,
    PCWindowLocator,
    format_resolution_guidance,
    format_startup_monitor_guidance,
    get_window_monitor_resolution,
)
from ark_costruler.compat.api_protocol import VALID_DISPLAY_MODES
from ark_costruler.compat.timeline import TimelineNode, load_timeline
from ark_costruler.core.engine import RulerEngine
from ark_costruler.server import SERVERS, current_server, save_server, server_label, server_status
from ark_costruler.types import PlatformKind, Rect
from ark_costruler.ui.viewmodel import (
    PALETTE_AMBER,
    PALETTE_CYAN,
    PALETTE_DANGER,
    PALETTE_MUTED,
    PALETTE_TEXT,
    SCALE_PRESETS,
    OverlayState,
    OverlayViewModel,
)
from ark_costruler.ui.win32_hud import (
    MOD_ALT,
    MOD_CONTROL,
    VK_LEFT,
    VK_RIGHT,
    GlobalHotkeyManager,
    get_tk_root_hwnd,
    reinforce_topmost,
    set_window_click_through,
    show_window_topmost,
)
from ark_costruler.ui.worker import RulerWorker, WorkerTelemetry

BG_PANEL = "#0b1016"
BG_PANEL_FLAKY = "#2a0c10"
BG_TOOLBAR = "#101720"
BG_TOOLBAR_FLAKY = "#331015"
BG_BUTTON_HOVER = "#1d2d3e"
BORDER_COLOR = "#254a62"
BORDER_OCCLUDED = "#8a6216"
BORDER_FLAKY = "#ff3b30"
BORDER_OFFLINE = "#7f2b26"
TEXT_SUB = "#94a3b8"
TEXT_CYCLE = "#cbd5e1"
OPACITY_PRESETS: tuple[float, ...] = (0.75, 0.90, 0.96, 1.0)


def _resolve_default_ui_state_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data" / "ui_state.json"
    return Path("data") / "ui_state.json"


DEFAULT_UI_STATE_PATH = _resolve_default_ui_state_path()


def is_tkinter_available() -> bool:
    try:
        import tkinter  # noqa: F401

        return True
    except Exception:
        return False


@dataclass
class OverlayPrefs:
    """Persisted user preferences for the floating HUD."""

    x: int | None = None
    y: int | None = None
    scale: float = 1.0
    alpha: float = 0.92
    display_mode: str = "0_to_n-1"
    show_toolbar: bool = True
    locked: bool = False
    click_through: bool = False
    follow_mumu: bool = False
    follow_offset_x: int = 16
    follow_offset_y: int = 16
    timeline_path: str = ""

    @classmethod
    def load(cls, path: Path) -> OverlayPrefs:
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        return cls(
            x=int(raw["x"]) if raw.get("x") is not None else None,
            y=int(raw["y"]) if raw.get("y") is not None else None,
            scale=max(0.75, min(1.5, float(raw.get("scale", 1.0)))),
            alpha=max(0.5, min(1.0, float(raw.get("alpha", 0.92)))),
            display_mode=str(raw.get("display_mode", "0_to_n-1")),
            show_toolbar=bool(raw.get("show_toolbar", True)),
            locked=bool(raw.get("locked", False)),
            click_through=bool(raw.get("click_through", False)),
            follow_mumu=bool(raw.get("follow_mumu", False)),
            follow_offset_x=int(raw.get("follow_offset_x", 16)),
            follow_offset_y=int(raw.get("follow_offset_y", 16)),
            timeline_path=str(raw.get("timeline_path", "")),
        )

    def save(self, path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        except OSError:
            pass


class TkCostRulerOverlay:
    """Frameless, always-on-top, DPI-aware tactical HUD built on standard-library ``tkinter``."""

    def __init__(
        self,
        engine: RulerEngine,
        *,
        refresh_hz: float = 60.0,
        api_port: int = 0,
        state_path: Path | None = DEFAULT_UI_STATE_PATH,
        auto_reconnect: bool = True,
        follow_mumu: bool = False,
        root: tk.Tk | None = None,
        profile_switcher: Callable[[tuple[int, int]], tuple[Any, Any] | None] | None = None,
        unified_pc: bool = False,
    ) -> None:
        ensure_windows_dpi_awareness()
        self.engine = engine
        self.refresh_hz = max(10.0, float(refresh_hz))
        self.api_port = int(api_port)
        self.state_path = state_path
        self._unified_pc: bool = bool(unified_pc)
        self.prefs = OverlayPrefs.load(state_path) if state_path is not None else OverlayPrefs()
        if follow_mumu:
            self.prefs.follow_mumu = True
        if self.prefs.display_mode in VALID_DISPLAY_MODES:
            self.engine.set_display_mode(self.prefs.display_mode)

        self.vm = OverlayViewModel(engine, scale=self.prefs.scale)
        self.worker = RulerWorker(
            engine,
            self.vm,
            target_hz=self.refresh_hz,
            auto_reconnect=auto_reconnect,
            profile_switcher=profile_switcher,
        )

        self.root = root or tk.Tk()
        self.root.title("Arknights DiMo Cost Ruler")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.prefs.alpha)
        self.root.configure(bg=BORDER_COLOR)

        self._drag_origin: tuple[int, int] | None = None
        self._toast_text: str = ""
        self._toast_until_ticks: int = 0
        self._follow_counter: int = 0
        self._topmost_counter: int = 0
        self._server_check_counter: int = 0
        self._server_warning: str | None = None
        self._closed: bool = False
        self._last_mumu_pos: tuple[int, int] | None = None
        self._toolbar_hovered: bool = False
        self._menu: tk.Menu | None = None
        self._timeline_nodes: list[TimelineNode] = []
        self._hotkeys: GlobalHotkeyManager | None = None
        self._tray_icon: Any = None
        self._hwnd: int = 0
        self._enable_hotkeys: bool = True
        self._enable_tray: bool = True
        self._cfg_cache: dict[tuple[int, str], Any] = {}
        self._cached_monitor_res: Any = None
        self._monitor_res_ticks: int = 0
        self._seal_missing_ticks: int = 0

        self._mono_family = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"
        self._ui_family = "Microsoft YaHei UI" if sys.platform == "win32" else "Sans"

        self._build_widgets()
        self._apply_scale(self.prefs.scale)
        self._apply_initial_position()
        self._bind_events()
        if self.prefs.timeline_path:
            self._load_timeline_file(Path(self.prefs.timeline_path), silent=True)

    def _build_widgets(self) -> None:
        # 1px tactical border frame
        self.outer = tk.Frame(self.root, bg=BORDER_COLOR, padx=1, pady=1)
        self.outer.pack(fill="both", expand=True)

        self.panel = tk.Frame(self.outer, bg=BG_PANEL)
        self.panel.pack(fill="both", expand=True)

        # Top status hairline (expands to 5px amber when occluded)
        self.hairline = tk.Frame(self.panel, bg=PALETTE_CYAN, height=2)
        self.hairline.pack(fill="x", side="top")

        # Main hero body
        self.body = tk.Frame(self.panel, bg=BG_PANEL, padx=10, pady=5)
        self.body.pack(fill="both", expand=True)

        self.hero_row = tk.Frame(self.body, bg=BG_PANEL)
        self.hero_row.pack(fill="x")

        # Left column: xx秒xx帧 + F <frame>
        self.hero_left = tk.Frame(self.hero_row, bg=BG_PANEL)
        self.hero_left.pack(side="left", anchor="w")

        self.timecode_row = tk.Frame(self.hero_left, bg=BG_PANEL)
        self.timecode_row.pack(anchor="w")

        self.sec_label = tk.Label(
            self.timecode_row,
            text="--",
            fg=PALETTE_TEXT,
            bg=BG_PANEL,
            anchor="w",
        )
        self.sec_label.pack(side="left")

        self.sec_unit_label = tk.Label(
            self.timecode_row,
            text="秒",
            fg=TEXT_SUB,
            bg=BG_PANEL,
            anchor="sw",
        )
        self.sec_unit_label.pack(side="left", padx=(1, 3), pady=(4, 0))

        self.fr_label = tk.Label(
            self.timecode_row,
            text="--",
            fg=PALETTE_CYAN,
            bg=BG_PANEL,
            anchor="w",
        )
        self.fr_label.pack(side="left")

        self.fr_unit_label = tk.Label(
            self.timecode_row,
            text="帧",
            fg=TEXT_SUB,
            bg=BG_PANEL,
            anchor="sw",
        )
        self.fr_unit_label.pack(side="left", padx=(1, 0), pady=(4, 0))

        self.frame_subrow = tk.Frame(self.hero_left, bg=BG_PANEL)
        self.frame_subrow.pack(anchor="w")

        self.frame_label = tk.Label(
            self.frame_subrow,
            text="F ----",
            fg=TEXT_SUB,
            bg=BG_PANEL,
            anchor="w",
        )
        self.frame_label.pack(side="left")

        self.pause_label = tk.Label(
            self.frame_subrow,
            text="",
            fg=PALETTE_AMBER,
            bg=BG_PANEL,
            anchor="w",
            padx=6,
        )
        self.pause_label.pack(side="left")

        self.flaky_label = tk.Label(
            self.frame_subrow,
            text="",
            fg="#ff4d4f",
            bg=BG_PANEL,
            anchor="w",
            padx=4,
        )
        self.flaky_label.pack(side="left")

        # Right column: cycle oc/1199 + +lap
        self.hero_right = tk.Frame(self.hero_row, bg=BG_PANEL)
        self.hero_right.pack(side="right", anchor="e", padx=(14, 0))

        self.cycle_row = tk.Frame(self.hero_right, bg=BG_PANEL)
        self.cycle_row.pack(anchor="e")

        self.cycle_frame_label = tk.Label(
            self.cycle_row,
            text="----",
            fg=PALETTE_TEXT,
            bg=BG_PANEL,
        )
        self.cycle_frame_label.pack(side="left")

        self.cycle_total_label = tk.Label(
            self.cycle_row,
            text="/1199",
            fg=TEXT_SUB,
            bg=BG_PANEL,
        )
        self.cycle_total_label.pack(side="left")

        self.relative_label = tk.Label(
            self.hero_right,
            text="",
            fg=PALETTE_AMBER,
            bg=BG_PANEL,
            anchor="e",
        )
        self.relative_label.pack(anchor="e")

        # Status strip: badge + cycle arrow + live Hz / LUT / API info
        self.meta_row = tk.Frame(self.body, bg=BG_PANEL, pady=2)
        self.meta_row.pack(fill="x", pady=(3, 0))

        self.badge_label = tk.Label(
            self.meta_row,
            text="IDLE",
            fg="#0a0e12",
            bg=PALETTE_MUTED,
            padx=5,
            pady=0,
        )
        self.badge_label.pack(side="left")

        self.cycle_meta_label = tk.Label(
            self.meta_row,
            text="C0 ↑",
            fg=TEXT_CYCLE,
            bg=BG_PANEL,
            padx=6,
        )
        self.cycle_meta_label.pack(side="left")

        self.status_label = tk.Label(
            self.meta_row,
            text="Connecting...",
            fg=TEXT_SUB,
            bg=BG_PANEL,
            anchor="e",
        )
        self.status_label.pack(side="right", fill="x", expand=True)

        # Optional timeline next-node preview bar (visible when a timeline JSON is loaded)
        self.timeline_row = tk.Frame(self.body, bg="#0f1722", padx=6, pady=2)
        self.timeline_label = tk.Label(
            self.timeline_row,
            text="",
            fg=PALETTE_CYAN,
            bg="#0f1722",
            anchor="w",
        )
        self.timeline_label.pack(side="left", fill="x", expand=True)
        self.timeline_delta_label = tk.Label(
            self.timeline_row,
            text="",
            fg=PALETTE_AMBER,
            bg="#0f1722",
            anchor="e",
        )
        self.timeline_delta_label.pack(side="right")

        # Compact bottom toolbar
        self.toolbar_sep = tk.Frame(self.panel, bg="#192836", height=1)
        self.toolbar = tk.Frame(self.panel, bg=BG_TOOLBAR, padx=4, pady=2)
        if self.prefs.show_toolbar:
            self.toolbar_sep.pack(fill="x")
            self.toolbar.pack(fill="x")

        self._toolbar_buttons: list[tk.Button] = []
        self.btn_m1s = self._make_tb_btn("-1s", lambda: self._cmd_adjust(-30))
        self.btn_m1f = self._make_tb_btn("-1f", lambda: self._cmd_adjust(-1))
        self.btn_p1f = self._make_tb_btn("+1f", lambda: self._cmd_adjust(1))
        self.btn_p1s = self._make_tb_btn("+1s", lambda: self._cmd_adjust(30))
        self.btn_lap = self._make_tb_btn("Lap", self._cmd_toggle_lap)
        self.btn_reset = self._make_tb_btn("Rst", self._cmd_reset)
        self.btn_undo = self._make_tb_btn("Undo", self._cmd_undo)
        self.btn_cal = self._make_tb_btn("Cal", self._cmd_calibrate)
        self.btn_pin = self._make_tb_btn("Pin", lambda: self._snap_to_mumu("top_right"))
        self.btn_close = self._make_tb_btn("×", self.close, fg="#f87171")

        self._drag_widgets: list[tk.Widget] = [
            self.outer,
            self.panel,
            self.hairline,
            self.body,
            self.hero_row,
            self.hero_left,
            self.frame_subrow,
            self.hero_right,
            self.cycle_row,
            self.meta_row,
            self.timecode_row,
            self.sec_label,
            self.sec_unit_label,
            self.fr_label,
            self.fr_unit_label,
            self.frame_label,
            self.pause_label,
            self.flaky_label,
            self.cycle_frame_label,
            self.cycle_total_label,
            self.relative_label,
            self.badge_label,
            self.cycle_meta_label,
            self.status_label,
        ]

        self._panel_bg_widgets: list[tk.Widget] = [
            self.panel,
            self.body,
            self.hero_row,
            self.hero_left,
            self.timecode_row,
            self.sec_label,
            self.sec_unit_label,
            self.fr_label,
            self.fr_unit_label,
            self.frame_subrow,
            self.frame_label,
            self.pause_label,
            self.flaky_label,
            self.hero_right,
            self.cycle_row,
            self.cycle_frame_label,
            self.cycle_total_label,
            self.relative_label,
            self.meta_row,
            self.cycle_meta_label,
            self.status_label,
        ]
        self._flaky_visual_active: bool = False

    def _apply_flaky_theme(self, active: bool) -> None:
        if active == self._flaky_visual_active:
            return
        self._flaky_visual_active = active
        bg = BG_PANEL_FLAKY if active else BG_PANEL
        tb_bg = BG_TOOLBAR_FLAKY if active else BG_TOOLBAR
        pad = 2 if active else 1
        self.outer.configure(padx=pad, pady=pad)
        for w in self._panel_bg_widgets:
            w.configure(bg=bg)
        self.toolbar.configure(bg=tb_bg)
        for btn in self._toolbar_buttons:
            btn.configure(bg=tb_bg)
        self.fr_label.configure(fg="#ff6b5e" if active else PALETTE_CYAN)

    def _make_tb_btn(self, text: str, command: Any, *, fg: str = PALETTE_TEXT) -> tk.Button:
        btn = tk.Button(
            self.toolbar,
            text=text,
            command=command,
            fg=fg,
            bg=BG_TOOLBAR,
            activeforeground=PALETTE_CYAN,
            activebackground=BG_BUTTON_HOVER,
            disabledforeground="#475569",
            bd=0,
            highlightthickness=0,
            padx=4,
            pady=1,
            cursor="hand2",
            relief="flat",
        )
        btn.pack(side="left", padx=1)
        btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=BG_BUTTON_HOVER))
        btn.bind(
            "<Leave>",
            lambda _e, b=btn: b.configure(
                bg=BG_TOOLBAR_FLAKY if self._flaky_visual_active else BG_TOOLBAR
            ),
        )
        self._toolbar_buttons.append(btn)
        return btn

    def _apply_scale(self, scale: float) -> None:
        s = max(0.75, min(1.5, float(scale)))
        self.prefs.scale = s
        self.worker.run_command(lambda vm: vm.set_scale(s))

        hero_num_font = (self._mono_family, max(12, int(round(21 * s))), "bold")
        hero_unit_font = (self._ui_family, max(9, int(round(12 * s))), "bold")
        self.sec_label.configure(font=hero_num_font)
        self.fr_label.configure(font=hero_num_font)
        self.sec_unit_label.configure(font=hero_unit_font)
        self.fr_unit_label.configure(font=hero_unit_font)
        self.frame_label.configure(font=(self._mono_family, max(8, int(round(9 * s)))))
        self.pause_label.configure(font=(self._ui_family, max(8, int(round(8 * s))), "bold"))
        self.flaky_label.configure(font=(self._ui_family, max(8, int(round(8 * s))), "bold"))
        self.cycle_frame_label.configure(font=(self._mono_family, max(10, int(round(12 * s))), "bold"))
        self.cycle_total_label.configure(font=(self._mono_family, max(8, int(round(10 * s)))))
        self.relative_label.configure(font=(self._mono_family, max(8, int(round(10 * s))), "bold"))
        self.badge_label.configure(font=(self._ui_family, max(7, int(round(8 * s))), "bold"))
        self.cycle_meta_label.configure(font=(self._mono_family, max(8, int(round(9 * s))), "bold"))
        self.status_label.configure(font=(self._ui_family, max(7, int(round(8 * s)))))
        self.timeline_label.configure(font=(self._ui_family, max(7, int(round(8 * s))), "bold"))
        self.timeline_delta_label.configure(font=(self._mono_family, max(7, int(round(8 * s))), "bold"))
        btn_font = (self._ui_family, max(7, int(round(8 * s))), "bold")
        for btn in self._toolbar_buttons:
            btn.configure(font=btn_font)

        self.root.update_idletasks()

    def _log_event(self, message: str) -> None:
        if self.state_path is None:
            return
        try:
            log_name = "pc_ruler.log" if self.engine.profile.platform == PlatformKind.PC else "mumu_ruler.log"
            log_path = self.state_path.parent / log_name
            log_path.parent.mkdir(parents=True, exist_ok=True)
            if log_path.exists() and log_path.stat().st_size > 262_144:
                log_path.write_text("", encoding="utf-8")
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {message}\n")
        except OSError:
            pass

    def _get_work_areas(self) -> list[Rect]:
        areas = get_monitor_work_areas()
        if areas:
            return areas
        sw = max(640, int(self.root.winfo_screenwidth()))
        sh = max(480, int(self.root.winfo_screenheight()))
        return [Rect(x=0, y=0, width=sw, height=sh)]

    def _overlay_dimensions(self) -> tuple[int, int]:
        self.root.update_idletasks()
        ow = max(260, int(self.root.winfo_reqwidth()))
        oh = max(90, int(self.root.winfo_reqheight()))
        return ow, oh

    def _set_window_position(self, x: int, y: int) -> tuple[int, int]:
        ow, oh = self._overlay_dimensions()
        areas = self._get_work_areas()
        cx, cy = clamp_overlay_position(x, y, ow, oh, areas)
        self.root.geometry(f"+{cx}+{cy}")
        self.prefs.x, self.prefs.y = cx, cy
        return cx, cy

    def _reset_position_visible(self, *, show_toast: bool = True) -> None:
        areas = self._get_work_areas()
        primary = areas[0]
        cx, cy = self._set_window_position(primary.x + 48, primary.y + 48)
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.update()
        except Exception:
            pass
        if not self._hwnd:
            self._hwnd = get_tk_root_hwnd(self.root)
        if self._hwnd:
            show_window_topmost(self._hwnd)
        self._log_event(f"reset_position_visible -> ({cx}, {cy}) hwnd={hex(self._hwnd)}")
        if show_toast:
            self._show_toast("HUD position reset")

    def _apply_initial_position(self) -> None:
        ow, oh = self._overlay_dimensions()
        areas = self._get_work_areas()
        if self.prefs.x is not None and self.prefs.y is not None:
            saved = Rect(x=self.prefs.x, y=self.prefs.y, width=ow, height=oh)
            if rect_intersects_any(saved, areas, min_overlap=32):
                cx, cy = self._set_window_position(self.prefs.x, self.prefs.y)
                self._log_event(f"init_pos saved=({self.prefs.x},{self.prefs.y}) -> clamped=({cx},{cy}) areas={areas}")
                return
            self._log_event(f"init_pos saved=({self.prefs.x},{self.prefs.y}) off-screen; ignoring saved pos")

        if self._snap_to_mumu("top_right", show_toast=False):
            return

        primary = areas[0]
        cx, cy = self._set_window_position(primary.x + 48, primary.y + 48)
        self._log_event(f"init_pos fallback -> ({cx},{cy}) areas={areas}")

    @property
    def _target_label(self) -> str:
        return "PC" if self.engine.profile.platform == PlatformKind.PC else "MuMu"

    def _find_target_window_rect(self) -> tuple[Rect, str] | None:
        if self.engine.profile.platform == PlatformKind.PC:
            locator = PCWindowLocator(
                title_patterns=self.engine.profile.capture.window_title_patterns,
                process_names=self.engine.profile.capture.process_names,
            )
            target_hwnd = getattr(self.engine.backend, "hwnd", None)
            windows = locator.find_windows()
            win = None
            if target_hwnd is not None:
                win = next((w for w in windows if w.hwnd == target_hwnd), None)
            if win is None and windows:
                win = windows[0]
            if win is None:
                return None
            return win.client_rect, f"pc={win.client_rect} (hwnd={win.hwnd}, pid={win.pid})"

        inst_idx = getattr(self.engine.backend, "instance_index", 0)
        install_dir = getattr(self.engine.backend, "install_dir", None)
        bounds = find_mumu_window_bounds(
            instance_index=int(inst_idx),
            install_dir=str(install_dir) if install_dir else None,
        )
        if bounds is None:
            return None
        return bounds.rect, f"mumu={bounds.rect} (main={bounds.main_hwnd}, render={bounds.render_hwnd})"

    def _snap_to_mumu(self, corner: str = "top_right", *, show_toast: bool = True) -> bool:
        ow, oh = self._overlay_dimensions()
        areas = self._get_work_areas()
        found = self._find_target_window_rect()
        label = self._target_label
        if found is None:
            self._log_event(f"snap_to_target({corner}): {label} visible window not found; areas={areas}")
            if show_toast:
                self._show_toast(f"{label} window not found")
            return False
        rect, desc = found
        x, y = compute_dock_position(
            rect,
            ow,
            oh,
            corner=corner,
            margin_x=18,
            margin_y=18,
            work_areas=areas,
        )
        cx, cy = self._set_window_position(x, y)
        self.prefs.follow_offset_x = cx - rect.x
        self.prefs.follow_offset_y = cy - rect.y
        self._last_mumu_pos = (rect.x, rect.y)
        self._log_event(
            f"snap_to_target({corner}): {desc} -> hud=({cx},{cy}) ow={ow} oh={oh} areas={areas}"
        )
        if show_toast:
            self._show_toast(f"Docked to {label} ({corner})")
        return True

    def _bind_events(self) -> None:
        for widget in self._drag_widgets:
            widget.bind("<ButtonPress-1>", self._on_drag_start)
            widget.bind("<B1-Motion>", self._on_drag_motion)
            widget.bind("<ButtonRelease-1>", self._on_drag_end)
            widget.bind("<Button-3>", self._on_context_menu)

        self.root.bind("<Button-3>", self._on_context_menu)
        self.root.bind("<Enter>", self._on_hover_enter)
        self.root.bind("<Leave>", self._on_hover_leave)
        self.root.bind("<Escape>", lambda _e: self.close())
        self.root.bind("<space>", lambda _e: self._cmd_toggle_lap())
        self.root.bind("l", lambda _e: self._cmd_toggle_lap())
        self.root.bind("r", lambda _e: self._cmd_reset())
        self.root.bind("z", lambda _e: self._cmd_undo())
        self.root.bind("<Left>", lambda _e: self._cmd_adjust(-1))
        self.root.bind("<Right>", lambda _e: self._cmd_adjust(1))
        self.root.bind("<Shift-Left>", lambda _e: self._cmd_adjust(-30))
        self.root.bind("<Shift-Right>", lambda _e: self._cmd_adjust(30))
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _on_drag_start(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self.prefs.locked:
            return
        self._drag_origin = (
            event.x_root - self.root.winfo_x(),
            event.y_root - self.root.winfo_y(),
        )

    def _on_drag_motion(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        if self.prefs.locked or self._drag_origin is None:
            return
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{nx}+{ny}")
        self.prefs.x, self.prefs.y = nx, ny

    def _on_drag_end(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        if self._drag_origin is not None and self.prefs.follow_mumu and self._last_mumu_pos is not None:
            self.prefs.follow_offset_x = self.root.winfo_x() - self._last_mumu_pos[0]
            self.prefs.follow_offset_y = self.root.winfo_y() - self._last_mumu_pos[1]
        self._drag_origin = None

    def _on_hover_enter(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        self._toolbar_hovered = True
        if not self.prefs.show_toolbar and not self.toolbar.winfo_ismapped():
            self.toolbar_sep.pack(fill="x")
            self.toolbar.pack(fill="x")

    def _on_hover_leave(self, _event: tk.Event) -> None:  # type: ignore[type-arg]
        # Avoid flickering when moving between child widgets inside root
        x, y = self.root.winfo_pointerxy()
        rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        rw, rh = self.root.winfo_width(), self.root.winfo_height()
        if rx <= x <= rx + rw and ry <= y <= ry + rh:
            return
        self._toolbar_hovered = False
        if not self.prefs.show_toolbar and self.toolbar.winfo_ismapped():
            self.toolbar.pack_forget()
            self.toolbar_sep.pack_forget()

    def _show_toast(self, message: str, duration_ticks: int = 120) -> None:
        self._toast_text = message
        self._toast_until_ticks = duration_ticks

    def _cmd_adjust(self, delta: int) -> None:
        self.worker.run_command(lambda vm: vm.adjust_timer(delta))

    def _cmd_reset(self) -> None:
        self.worker.run_command(lambda vm: vm.reset_timer())

    def _cmd_undo(self) -> None:
        self.worker.run_command(lambda vm: vm.undo_reset_timer())

    def _cmd_toggle_lap(self) -> None:
        self.worker.run_command(lambda vm: vm.toggle_lap_timer())

    def _cmd_reset_battle(self) -> None:
        self.worker.run_command(lambda vm: vm.reset_battle())
        self._show_toast("Battle clock reset")

    def _cmd_calibrate(self) -> None:
        res = self.worker.run_command(lambda vm: vm.toggle_calibration(save=True))
        if res is None:
            self._show_toast("Calibrating: hold 0.2x for 2 cycles...")
        else:
            self._show_toast(res.message, duration_ticks=240)

    def _set_display_mode(self, mode: str) -> None:
        self.prefs.display_mode = mode
        self.worker.run_command(lambda vm: vm.set_display_mode(mode))

    def _set_alpha(self, alpha: float) -> None:
        self.prefs.alpha = max(0.5, min(1.0, float(alpha)))
        self.root.attributes("-alpha", self.prefs.alpha)

    def _toggle_show_toolbar(self) -> None:
        self.prefs.show_toolbar = not self.prefs.show_toolbar
        if self.prefs.show_toolbar:
            if not self.toolbar.winfo_ismapped():
                self.toolbar_sep.pack(fill="x")
                self.toolbar.pack(fill="x")
        elif not self._toolbar_hovered:
            self.toolbar.pack_forget()
            self.toolbar_sep.pack_forget()

    def _toggle_locked(self) -> None:
        self.prefs.locked = not self.prefs.locked
        self._show_toast("Position locked" if self.prefs.locked else "Position unlocked")

    def _set_click_through(self, enabled: bool, *, announce: bool = True) -> None:
        self.prefs.click_through = bool(enabled)
        if not self._hwnd:
            self._hwnd = get_tk_root_hwnd(self.root)
        ok = set_window_click_through(self._hwnd, self.prefs.click_through)
        if announce:
            if ok:
                msg = "Click-Through ON (Ctrl+Alt+T to restore)" if self.prefs.click_through else "Click-Through OFF"
                self._show_toast(msg, duration_ticks=150)
            else:
                self._show_toast("Click-through requires Windows")

    def _toggle_click_through(self) -> None:
        self._set_click_through(not self.prefs.click_through, announce=True)

    def _load_timeline_file(self, path: Path, *, silent: bool = False) -> None:
        try:
            nodes = load_timeline(path)
        except Exception as exc:
            if not silent:
                self._show_toast(f"Timeline error: {exc}", duration_ticks=180)
            return
        self._timeline_nodes = nodes
        self.prefs.timeline_path = str(path)
        if nodes:
            if not self.timeline_row.winfo_ismapped():
                self.timeline_row.pack(fill="x", pady=(3, 0))
            if not silent:
                self._show_toast(f"Loaded {len(nodes)} timeline nodes")
        else:
            self.timeline_row.pack_forget()

    def _cmd_load_timeline_dialog(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select ArknightsCostBarRuler Timeline JSON",
            filetypes=[("JSON Timeline", "*.json"), ("All Files", "*.*")],
        )
        if chosen:
            self._load_timeline_file(Path(chosen), silent=False)

    def _cmd_clear_timeline(self) -> None:
        self._timeline_nodes.clear()
        self.prefs.timeline_path = ""
        if self.timeline_row.winfo_ismapped():
            self.timeline_row.pack_forget()
        self._show_toast("Timeline cleared")

    def _start_hotkeys(self) -> None:
        if not self._enable_hotkeys or sys.platform != "win32":
            return
        mods = MOD_CONTROL | MOD_ALT
        dispatch = lambda fn: self.root.after(0, fn)
        self._hotkeys = GlobalHotkeyManager(
            {
                "show_reset": (mods, ord("H"), lambda: dispatch(self._reset_position_visible)),
                "click_through": (mods, ord("T"), lambda: dispatch(self._toggle_click_through)),
                "lap": (mods, ord("L"), lambda: dispatch(self._cmd_toggle_lap)),
                "reset": (mods, ord("R"), lambda: dispatch(self._cmd_reset)),
                "undo": (mods, ord("Z"), lambda: dispatch(self._cmd_undo)),
                "prev_frame": (mods, VK_LEFT, lambda: dispatch(lambda: self._cmd_adjust(-1))),
                "next_frame": (mods, VK_RIGHT, lambda: dispatch(lambda: self._cmd_adjust(1))),
            }
        )
        self._hotkeys.start()

    def _start_tray_icon(self) -> None:
        if not self._enable_tray or sys.platform != "win32":
            return
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError as exc:
            self._log_event(f"tray_icon disabled: {exc}")
            return

        # Render crisp 32x32 tactical cyan/orange ruler icon in memory
        img = Image.new("RGBA", (32, 32), (10, 14, 18, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([2, 2, 29, 29], outline=(54, 197, 240, 255), width=2)
        draw.rectangle([6, 8, 24, 13], fill=(252, 83, 17, 255))
        draw.rectangle([6, 18, 26, 22], fill=(238, 246, 251, 255))

        def _post(fn: Any) -> Any:
            return lambda _icon, _item: self.root.after(0, fn)

        menu = pystray.Menu(
            pystray.MenuItem(
                "Show / Reset HUD Position (Ctrl+Alt+H)",
                _post(self._reset_position_visible),
                default=True,
            ),
            pystray.MenuItem(
                "Toggle Click-Through (Ctrl+Alt+T)",
                _post(self._toggle_click_through),
                checked=lambda _item: self.prefs.click_through,
            ),
            pystray.MenuItem(
                f"Snap to {self._target_label} Top-Right",
                _post(lambda: self._snap_to_mumu("top_right")),
            ),
            pystray.MenuItem("Toggle Lap (Ctrl+Alt+L)", _post(self._cmd_toggle_lap)),
            pystray.MenuItem("Reset Battle Clock", _post(self._cmd_reset_battle)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", _post(self.close)),
        )
        icon = pystray.Icon("ark-costruler", img, "Arknights DiMo Cost Ruler", menu)
        self._tray_icon = icon

        def _run_tray() -> None:
            try:
                icon.run()
            except Exception as exc:
                self._log_event(f"tray_icon runtime error: {exc}")

        threading.Thread(target=_run_tray, name="ark-costruler-tray", daemon=True).start()

    def _toggle_follow_mumu(self) -> None:
        self.prefs.follow_mumu = not self.prefs.follow_mumu
        if self.prefs.follow_mumu:
            self._snap_to_mumu("top_right", show_toast=False)
            self._show_toast(f"Following {self._target_label} window")
        else:
            self._show_toast("Window follow off")

    def _on_context_menu(self, event: tk.Event) -> None:  # type: ignore[type-arg]
        menu = tk.Menu(self.root, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")

        mode_menu = tk.Menu(menu, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")
        cur_mode = self.engine.display_mode
        for mode in VALID_DISPLAY_MODES:
            mark = "● " if cur_mode == mode else "   "
            mode_menu.add_command(label=f"{mark}{mode}", command=lambda m=mode: self._set_display_mode(m))
        menu.add_cascade(label="Display Mode", menu=mode_menu)

        scale_menu = tk.Menu(menu, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")
        for s in SCALE_PRESETS:
            mark = "● " if abs(self.prefs.scale - s) < 0.01 else "   "
            scale_menu.add_command(label=f"{mark}{int(s * 100)}%", command=lambda v=s: self._apply_scale(v))
        menu.add_cascade(label="HUD Scale", menu=scale_menu)

        alpha_menu = tk.Menu(menu, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")
        for a in OPACITY_PRESETS:
            mark = "● " if abs(self.prefs.alpha - a) < 0.03 else "   "
            alpha_menu.add_command(label=f"{mark}{int(a * 100)}%", command=lambda v=a: self._set_alpha(v))
        menu.add_cascade(label="Opacity", menu=alpha_menu)

        dock_menu = tk.Menu(menu, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")
        dock_menu.add_command(label="Reset Position (Top-Left)", command=self._reset_position_visible)
        dock_menu.add_separator()
        dock_menu.add_command(label="Snap Top-Right", command=lambda: self._snap_to_mumu("top_right"))
        dock_menu.add_command(label="Snap Top-Left", command=lambda: self._snap_to_mumu("top_left"))
        dock_menu.add_command(label="Snap Bottom-Left", command=lambda: self._snap_to_mumu("bottom_left"))
        dock_menu.add_separator()
        label = self._target_label
        follow_mark = "✓ " if self.prefs.follow_mumu else "   "
        dock_menu.add_command(label=f"{follow_mark}Follow {label} Window", command=self._toggle_follow_mumu)
        menu.add_cascade(label=f"Dock to {label}", menu=dock_menu)

        menu.add_separator()
        ct_mark = "✓ " if self.prefs.click_through else "   "
        menu.add_command(label=f"{ct_mark}Click-Through (Ctrl+Alt+T)", command=self._toggle_click_through)
        tb_mark = "✓ " if self.prefs.show_toolbar else "   "
        menu.add_command(label=f"{tb_mark}Always Show Toolbar", command=self._toggle_show_toolbar)
        lock_mark = "✓ " if self.prefs.locked else "   "
        menu.add_command(label=f"{lock_mark}Lock Position", command=self._toggle_locked)
        menu.add_separator()
        server_menu = tk.Menu(menu, tearoff=0, bg="#111822", fg=PALETTE_TEXT, activebackground="#1e3a52")
        chosen = current_server()
        for sid, label in SERVERS:
            mark = "✓ " if sid == chosen else "   "
            server_menu.add_command(label=f"{mark}{sid.upper()} {label}", command=lambda v=sid: self._set_server(v))
        menu.add_cascade(label=f"Server ({server_label(chosen)})", menu=server_menu)

        menu.add_command(label="Load Timeline JSON...", command=self._cmd_load_timeline_dialog)
        if self._timeline_nodes:
            menu.add_command(label="Clear Timeline", command=self._cmd_clear_timeline)
        menu.add_command(label="Reset Battle Clock", command=self._cmd_reset_battle)
        menu.add_separator()
        menu.add_command(label="Exit", command=self.close)

        self._menu = menu
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _update_follow_mumu(self) -> None:
        if not self.prefs.follow_mumu or self._drag_origin is not None:
            return
        self._follow_counter += 1
        if self._follow_counter % 15 != 0:
            return
        found = self._find_target_window_rect()
        if found is None:
            return
        rect, _ = found
        cur = (rect.x, rect.y)
        if self._last_mumu_pos is None:
            self._last_mumu_pos = cur
            return
        if cur != self._last_mumu_pos:
            nx = rect.x + self.prefs.follow_offset_x
            ny = rect.y + self.prefs.follow_offset_y
            self._set_window_position(nx, ny)
            self._last_mumu_pos = cur

    def _cfg(self, widget: Any, **kwargs: Any) -> None:
        """Apply Tkinter ``configure`` options only when their values actually changed."""
        wid = id(widget)
        changed: dict[str, Any] = {}
        for k, v in kwargs.items():
            ck = (wid, k)
            if self._cfg_cache.get(ck) != v:
                self._cfg_cache[ck] = v
                changed[k] = v
        if changed:
            widget.configure(**changed)

    def render(self, st: OverlayState, tel: WorkerTelemetry) -> None:
        """Apply the latest ``OverlayState`` and ``WorkerTelemetry`` to widgets (diff-cached)."""
        tc = st.timecode_text
        if "秒" in tc and "帧" in tc:
            sec_part, rest = tc.split("秒", 1)
            fr_part = rest.replace("帧", "")
            self._cfg(self.sec_label, text=sec_part)
            self._cfg(self.fr_label, text=fr_part)
        else:
            self._cfg(self.sec_label, text=tc)
            self._cfg(self.fr_label, text="")
        self._cfg(self.frame_label, text=st.frame_text)
        self._cfg(self.pause_label, text="PAUSE" if st.is_paused else "")
        self._cfg(self.flaky_label, text="Flaky" if st.is_flaky else "")
        self._cfg(self.cycle_frame_label, text=st.cycle_frame_text)
        self._cfg(self.cycle_total_label, text=st.cycle_total_text)
        self._cfg(self.relative_label, text=st.relative_text)
        self._cfg(self.cycle_meta_label, text=st.cycle_meta_text)

        flaky_alert = tel.connected and st.is_flaky
        self._apply_flaky_theme(flaky_alert)

        if not tel.connected:
            badge_text = "RECONN" if tel.reconnecting else "OFFLINE"
            badge_bg = PALETTE_DANGER
            hairline_h = 4
            hairline_bg = PALETTE_DANGER
            border_bg = BORDER_OFFLINE
        elif st.is_flaky:
            badge_text = "Flaky"
            badge_bg = BORDER_FLAKY
            hairline_h = 6
            hairline_bg = BORDER_FLAKY
            border_bg = BORDER_FLAKY
        else:
            badge_text = st.badge_text
            badge_bg = st.badge_color
            hairline_h = 5 if st.cursor_blocked else 2
            hairline_bg = st.hairline_color
            border_bg = BORDER_OCCLUDED if st.cursor_blocked else BORDER_COLOR

        self._cfg(
            self.badge_label,
            text=badge_text,
            bg=badge_bg,
            fg="#ffffff" if flaky_alert else "#0a0e12",
        )
        self._cfg(self.hairline, height=hairline_h, bg=hairline_bg)
        self._cfg(self.outer, bg=border_bg)
        self._cfg(self.root, bg=border_bg)

        status_fg = TEXT_SUB
        if self._toast_until_ticks > 0:
            self._toast_until_ticks -= 1
            status_text = self._toast_text
        elif not tel.connected:
            if self.engine.profile.platform == PlatformKind.PC:
                if self._cached_monitor_res is None or self._monitor_res_ticks % 120 == 0:
                    self._cached_monitor_res = get_window_monitor_resolution(None)
                self._monitor_res_ticks += 1
                status_text = format_startup_monitor_guidance(self._cached_monitor_res)
                status_fg = PALETTE_AMBER
            else:
                default_wait = "Waiting for MuMu 12..."
                status_text = (tel.last_error or default_wait)[:38]
        elif st.is_calibrating:
            status_text = f"CAL {tel.calibration_cycles}/2 ({tel.calibration_samples} pts)"
        else:
            snap_now = self.engine.last_snapshot
            is_pc = self.engine.profile.platform == PlatformKind.PC
            native_tuple = (
                self.engine.profile.native_resolution.width,
                self.engine.profile.native_resolution.height,
            )
            non_native_now = False
            if snap_now is not None:
                if snap_now.reading.note == "non_native_resolution":
                    non_native_now = True
                elif is_pc and snap_now.frame_resolution != native_tuple:
                    if not (self._unified_pc and snap_now.frame_resolution in PC_NATIVE_RESOLUTIONS):
                        non_native_now = True

            if snap_now is not None and non_native_now:
                self._seal_missing_ticks = 0
                if is_pc:
                    if self._cached_monitor_res is None or self._monitor_res_ticks % 120 == 0:
                        win_obj = getattr(self.engine.backend, "_window", None)
                        target_hwnd = getattr(win_obj, "hwnd", None) or getattr(self.engine.backend, "hwnd", None)
                        self._cached_monitor_res = get_window_monitor_resolution(target_hwnd)
                    self._monitor_res_ticks += 1
                    status_text = format_resolution_guidance(
                        snap_now.frame_resolution,
                        self.engine.profile.native_resolution,
                        self._cached_monitor_res,
                        unified_pc=self._unified_pc,
                    )
                    status_fg = PALETTE_AMBER
                else:
                    fw, fh = snap_now.frame_resolution
                    nw, nh = native_tuple
                    status_text = f"{fw}x{fh}≠{nw}x{nh} (需原生分辨率)"
                    status_fg = PALETTE_AMBER
            elif (
                snap_now is not None
                and snap_now.reading.note == "seal_not_seen_yet"
                and is_pc
                and self.engine.profile.alt_ui_scale is not None
            ):
                self._seal_missing_ticks += 1
                if self._seal_missing_ticks >= 45:
                    status_text = "未见印章条 · 请调UI缩放至90%或100%"
                    status_fg = PALETTE_AMBER
                else:
                    res_tag = f" · {self.engine.profile.native_resolution.height}p" if self._unified_pc else ""
                    ui_tag = f" · UI{int(round(self.engine.clock.active_ui_scaler * 100))}"
                    hz_tag = f"{tel.capture_hz:.0f}Hz" if tel.capture_hz > 0.5 else "--Hz"
                    api_tag = f" · :{self.api_port}" if self.api_port > 0 else ""
                    ct_tag = " [PASS]" if self.prefs.click_through else ""
                    bname = getattr(self.engine.backend, "active_mode_label", self.engine.backend.name)
                    status_text = f"{bname} {hz_tag}{res_tag}{ui_tag}{api_tag}{ct_tag}"
            else:
                self._seal_missing_ticks = 0
                lut_tag = "LUT:cal" if st.calibrated_lut else "LUT:nom"
                res_tag = f" · {self.engine.profile.native_resolution.height}p" if self._unified_pc else ""
                ui_tag = (
                    f" · UI{int(round(self.engine.clock.active_ui_scaler * 100))}"
                    if self.engine.profile.alt_ui_scale is not None
                    else ""
                )
                hz_tag = f"{tel.capture_hz:.0f}Hz" if tel.capture_hz > 0.5 else "--Hz"
                api_tag = f" · :{self.api_port}" if self.api_port > 0 else ""
                ct_tag = " [PASS]" if self.prefs.click_through else ""
                bname = getattr(self.engine.backend, "active_mode_label", self.engine.backend.name)
                if self._unified_pc:
                    status_text = f"{bname} {hz_tag}{res_tag}{ui_tag}{api_tag}{ct_tag}"
                else:
                    status_text = f"{bname} {hz_tag} · {lut_tag}{ui_tag}{api_tag}{ct_tag}"
        if self._server_warning:
            status_text, status_fg = f"⚠ {self._server_warning}", PALETTE_AMBER
        self._cfg(self.status_label, text=status_text, fg=status_fg)

        if self._timeline_nodes:
            snap = self.engine.last_snapshot
            cur_f = snap.adjusted_total_frame if snap is not None else None
            if cur_f is None:
                nxt = self._timeline_nodes[0]
                self._cfg(self.timeline_label, text=f"▸ {nxt.name}", fg=nxt.color or PALETTE_CYAN)
                self._cfg(self.timeline_delta_label, text=f"@{nxt.frame}f", fg=TEXT_SUB)
            else:
                upcoming = [n for n in self._timeline_nodes if n.frame >= cur_f]
                if upcoming:
                    nxt = upcoming[0]
                    rem = nxt.frame - cur_f
                    self._cfg(self.timeline_label, text=f"▸ {nxt.name}", fg=nxt.color or PALETTE_CYAN)
                    delta_color = PALETTE_DANGER if rem <= 30 else (PALETTE_AMBER if rem <= 90 else TEXT_CYCLE)
                    self._cfg(self.timeline_delta_label, text=f"-{rem}f ({rem/30.0:.1f}s)", fg=delta_color)
                else:
                    self._cfg(self.timeline_label, text="▸ Timeline complete", fg=TEXT_SUB)
                    self._cfg(self.timeline_delta_label, text="DONE", fg=PALETTE_CYAN)

        self._cfg(self.btn_undo, state="normal" if st.can_undo_reset else "disabled")
        self._cfg(self.btn_lap, fg=PALETTE_AMBER if st.lap_active else PALETTE_TEXT)
        self._cfg(
            self.btn_cal,
            text="Done" if st.is_calibrating else "Cal",
            fg=PALETTE_CYAN if st.is_calibrating else PALETTE_TEXT,
        )

    def _poll_ui(self) -> None:
        if self._closed:
            return
        cal_res = self.worker.consume_calibration_result()
        if cal_res is not None:
            self._show_toast(cal_res.message, duration_ticks=240)
        if self._server_check_counter % 60 == 0:
            try:
                self._server_warning = server_status(self.engine.backend)["serverWarning"]
            except Exception:
                self._server_warning = None
        self._server_check_counter += 1
        st, tel = self.worker.get_view()
        self.render(st, tel)
        self._update_follow_mumu()
        self._topmost_counter += 1
        if self._topmost_counter % 60 == 0 and self._hwnd and self._drag_origin is None:
            reinforce_topmost(self._hwnd)
        interval_ms = max(12, int(round(1000.0 / min(60.0, self.refresh_hz))))
        self.root.after(interval_ms, self._poll_ui)

    def _set_server(self, server: str) -> None:
        try:
            save_server(server)
        except OSError as exc:
            self._show_toast(f"区服未能保存：{exc}", duration_ticks=240)
            return
        self._server_check_counter = 0
        self._show_toast(f"区服：{server_label(server)}", duration_ticks=120)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys = None
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        try:
            wx = int(self.root.winfo_x())
            wy = int(self.root.winfo_y())
            ow, oh = self._overlay_dimensions()
            areas = self._get_work_areas()
            if rect_intersects_any(Rect(x=wx, y=wy, width=ow, height=oh), areas, min_overlap=32):
                self.prefs.x = wx
                self.prefs.y = wy
        except Exception:
            pass
        if self.state_path is not None:
            self.prefs.save(self.state_path)
        self.worker.stop()
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self, *, auto_close_ms: int | None = None) -> int:
        """Start background worker, global hotkeys, tray icon, and tkinter main loop."""
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.update()
        self._hwnd = get_tk_root_hwnd(self.root)
        if self._hwnd:
            show_window_topmost(self._hwnd)
        if self.prefs.click_through and self._hwnd:
            self._set_click_through(True, announce=False)
        self._log_event(
            f"run started: pos=({self.root.winfo_x()},{self.root.winfo_y()}) "
            f"size=({self.root.winfo_width()}x{self.root.winfo_height()}) "
            f"ismapped={self.root.winfo_ismapped()} hwnd={hex(self._hwnd)} "
            f"api_port={self.api_port} profile={self.engine.profile.name}"
        )
        self._start_hotkeys()
        if auto_close_ms is None:
            self._start_tray_icon()
        self.worker.start()
        self._poll_ui()
        if auto_close_ms is not None and auto_close_ms > 0:
            self.root.after(int(auto_close_ms), self.close)
        try:
            self.root.mainloop()
        finally:
            self.close()
        return 0


def launch_tk_overlay(
    engine: RulerEngine,
    *,
    refresh_hz: float = 60.0,
    api_port: int = 0,
    state_path: Path | None = DEFAULT_UI_STATE_PATH,
    auto_reconnect: bool = True,
    follow_mumu: bool = False,
    auto_close_ms: int | None = None,
    profile_switcher: Callable[[tuple[int, int]], tuple[Any, Any] | None] | None = None,
    unified_pc: bool = False,
) -> int:
    """Launch the zero-dependency tkinter floating overlay driving ``engine``."""
    overlay = TkCostRulerOverlay(
        engine,
        refresh_hz=refresh_hz,
        api_port=api_port,
        state_path=state_path,
        auto_reconnect=auto_reconnect,
        follow_mumu=follow_mumu,
        profile_switcher=profile_switcher,
        unified_pc=unified_pc,
    )
    return overlay.run(auto_close_ms=auto_close_ms)
