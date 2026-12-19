"""PySide6 frameless always-on-top HUD overlay aligned with ArknightsCostBarRuler UX."""

from __future__ import annotations

import sys
from typing import Any, Callable

from ark_costruler.compat.api_protocol import VALID_DISPLAY_MODES
from ark_costruler.core.engine import RulerEngine
from ark_costruler.server import SERVERS, current_server, save_server, server_label, server_status
from ark_costruler.ui.viewmodel import (
    PALETTE_AMBER,
    PALETTE_CYAN,
    SCALE_PRESETS,
    OverlayState,
    OverlayViewModel,
)


def is_pyside6_available() -> bool:
    try:
        import PySide6  # noqa: F401
        return True
    except ImportError:
        return False


def launch_overlay(
    engine: RulerEngine,
    *,
    refresh_hz: float = 60.0,
    toolkit: str = "auto",
    api_port: int = 0,
    follow_mumu: bool = False,
    auto_reconnect: bool = True,
    profile_switcher: Callable[[tuple[int, int]], tuple[Any, Any] | None] | None = None,
    unified_pc: bool = False,
) -> int:
    """Launch the always-on-top floating HUD overlay driving ``engine``.

    Supports both PySide6 (``toolkit="qt"``) and zero-dependency standard-library
    Tkinter (``toolkit="tk"``). With ``toolkit="auto"``, uses PySide6 when installed
    and falls back seamlessly to the Windows DPI-aware Tkinter overlay.
    """
    choice = toolkit.lower()
    if choice == "tk" or (choice == "auto" and not is_pyside6_available()):
        from ark_costruler.ui.tk_overlay import is_tkinter_available, launch_tk_overlay

        if is_tkinter_available():
            return launch_tk_overlay(
                engine,
                refresh_hz=refresh_hz,
                api_port=api_port,
                follow_mumu=follow_mumu,
                auto_reconnect=auto_reconnect,
                profile_switcher=profile_switcher,
                unified_pc=unified_pc,
            )
        if choice == "tk":
            raise RuntimeError("Tkinter is not available in this Python installation.")

    try:
        from PySide6.QtCore import QPoint, Qt, QTimer
        from PySide6.QtGui import QAction, QFont
        from PySide6.QtWidgets import (
            QApplication,
            QFrame,
            QHBoxLayout,
            QLabel,
            QMenu,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )
    except ImportError as exc:
        raise RuntimeError(
            "Neither PySide6 nor Tkinter is available. Install UI dependencies via `pip install -e \".[ui]\"`."
        ) from exc

    app = QApplication.instance() or QApplication(sys.argv)
    vm = OverlayViewModel(engine)

    class CostRulerOverlay(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self._drag_pos: QPoint | None = None
            self.setWindowTitle("Arknights DiMo Cost Ruler")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

            root = QVBoxLayout(self)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(2)

            # Main tactical HUD panel (ArknightsCostBarRuler palette)
            self.panel = QWidget(self)
            self.panel.setObjectName("hudPanel")
            self.panel.setStyleSheet(
                """
                QWidget#hudPanel {
                    background-color: rgba(10, 14, 18, 224);
                    border: 1px solid rgba(70, 196, 255, 110);
                    border-radius: 6px;
                }
                QLabel { color: #eef6fb; }
                """
            )
            panel_layout = QVBoxLayout(self.panel)
            panel_layout.setContentsMargins(0, 0, 0, 6)
            panel_layout.setSpacing(4)

            # Top 2px status hairline (expands/ambers when occluded)
            self.hairline = QFrame(self.panel)
            self.hairline.setFixedHeight(2)
            self.hairline.setStyleSheet(f"background-color: {PALETTE_CYAN}; border: none;")
            panel_layout.addWidget(self.hairline)

            body = QVBoxLayout()
            body.setContentsMargins(10, 4, 10, 0)
            body.setSpacing(2)

            # Hero row: MM:SS:FF on left, cycle oc/total + +lap on right
            hero_row = QHBoxLayout()
            hero_left = QVBoxLayout()
            hero_left.setSpacing(0)
            self.timecode_label = QLabel("--秒--帧")
            self.timecode_label.setFont(QFont("Monospace", 22, QFont.Weight.Bold))
            self.frame_label = QLabel("F ----")
            self.frame_label.setStyleSheet("color: #94a3b8; font-size: 10px;")
            hero_left.addWidget(self.timecode_label)
            hero_left.addWidget(self.frame_label)

            hero_right = QVBoxLayout()
            hero_right.setSpacing(0)
            cycle_line = QHBoxLayout()
            cycle_line.setSpacing(0)
            self.cycle_frame_label = QLabel("----")
            self.cycle_frame_label.setFont(QFont("Monospace", 12, QFont.Weight.Bold))
            self.cycle_total_label = QLabel("/1199")
            self.cycle_total_label.setStyleSheet("color: #94a3b8; font-size: 11px;")
            cycle_line.addStretch(1)
            cycle_line.addWidget(self.cycle_frame_label)
            cycle_line.addWidget(self.cycle_total_label)
            self.relative_label = QLabel("")
            self.relative_label.setAlignment(Qt.AlignmentFlag.AlignRight)
            self.relative_label.setStyleSheet(
                f"color: {PALETTE_AMBER}; font-weight: bold; font-size: 11px;"
            )
            hero_right.addLayout(cycle_line)
            hero_right.addWidget(self.relative_label)

            hero_row.addLayout(hero_left)
            hero_row.addSpacing(12)
            hero_row.addLayout(hero_right)
            body.addLayout(hero_row)

            # Status strip: badge + cycle direction + profile/resolution
            meta_row = QHBoxLayout()
            self.badge_label = QLabel("IDLE")
            self.badge_label.setStyleSheet(
                "font-weight: bold; font-size: 9px; padding: 1px 5px; "
                "border-radius: 3px; background-color: #334155; color: #eef6fb;"
            )
            self.cycle_meta_label = QLabel("C0 ↑")
            self.cycle_meta_label.setStyleSheet("color: #cbd5e1; font-size: 10px;")
            self.status_label = QLabel(vm.state.status_line)
            self.status_label.setStyleSheet("color: #94a3b8; font-size: 9px;")
            meta_row.addWidget(self.badge_label)
            meta_row.addWidget(self.cycle_meta_label)
            meta_row.addStretch(1)
            meta_row.addWidget(self.status_label)
            body.addLayout(meta_row)

            panel_layout.addLayout(body)
            root.addWidget(self.panel)

            # Compact hover toolbar aligned with ArknightsCostBarRuler bottom 24px bar
            self.toolbar = QWidget(self)
            self.toolbar.setStyleSheet(
                """
                QWidget {
                    background-color: rgba(11, 16, 22, 220);
                    border: 1px solid rgba(70, 196, 255, 80);
                    border-radius: 5px;
                }
                QPushButton {
                    background-color: transparent;
                    color: #eef6fb;
                    border: none;
                    padding: 2px 6px;
                    font-size: 10px;
                }
                QPushButton:hover {
                    background-color: rgba(54, 197, 240, 50);
                    border-radius: 3px;
                }
                """
            )
            tb = QHBoxLayout(self.toolbar)
            tb.setContentsMargins(4, 2, 4, 2)
            tb.setSpacing(2)

            btn_prev = QPushButton("-1s")
            btn_prev.clicked.connect(lambda: vm.adjust_timer(-30))
            self.btn_undo = QPushButton("Undo")
            self.btn_undo.clicked.connect(vm.undo_reset_timer)
            btn_reset = QPushButton("Reset")
            btn_reset.clicked.connect(vm.reset_timer)
            self.btn_lap = QPushButton("Lap")
            self.btn_lap.clicked.connect(vm.toggle_lap_timer)
            btn_next = QPushButton("+1s")
            btn_next.clicked.connect(lambda: vm.adjust_timer(30))
            self.btn_cal = QPushButton("Cal")
            self.btn_cal.clicked.connect(self._on_calibrate)
            for b in (btn_prev, self.btn_undo, btn_reset, self.btn_lap, btn_next, self.btn_cal):
                tb.addWidget(b)
            root.addWidget(self.toolbar)

            self._apply_scale(vm.state.scale)

            self._server_ticks = 0
            self._server_warning: str | None = None
            self._timer = QTimer(self)
            interval_ms = max(8, int(round(1000.0 / max(1.0, refresh_hz))))
            self._timer.setInterval(interval_ms)
            self._timer.timeout.connect(self._on_tick)
            self._timer.start()

        def _apply_scale(self, scale: float) -> None:
            vm.set_scale(scale)
            self.resize(int(round(280 * scale)), int(round(112 * scale)))

        def _render_state(self, st: OverlayState) -> None:
            self.timecode_label.setText(st.timecode_text)
            self.frame_label.setText(st.frame_text)
            self.cycle_frame_label.setText(st.cycle_frame_text)
            self.cycle_total_label.setText(st.cycle_total_text)
            self.relative_label.setText(st.relative_text)
            self.cycle_meta_label.setText(st.cycle_meta_text)
            if st.is_flaky:
                self.panel.setStyleSheet(
                    """
                    QWidget#hudPanel {
                        background-color: rgba(42, 12, 16, 236);
                        border: 2px solid rgba(255, 59, 48, 255);
                        border-radius: 6px;
                    }
                    QLabel { color: #eef6fb; }
                    """
                )
            else:
                self.panel.setStyleSheet(
                    """
                    QWidget#hudPanel {
                        background-color: rgba(10, 14, 18, 224);
                        border: 1px solid rgba(70, 196, 255, 110);
                        border-radius: 6px;
                    }
                    QLabel { color: #eef6fb; }
                    """
                )
            self.badge_label.setText("Flaky" if st.is_flaky else st.badge_text)
            self.badge_label.setStyleSheet(
                f"font-weight: bold; font-size: 9px; padding: 1px 5px; "
                f"border-radius: 3px; background-color: {'#ff3b30' if st.is_flaky else st.badge_color}; "
                f"color: {'#ffffff' if st.is_flaky else '#0a0e12'};"
            )
            self.hairline.setFixedHeight(6 if (st.cursor_blocked or st.is_flaky) else 2)
            self.hairline.setStyleSheet(f"background-color: {'#ff3b30' if st.is_flaky else st.hairline_color}; border: none;")
            warning = self._server_warning
            self.status_label.setText(f"⚠ {warning}" if warning else st.status_line)
            self.status_label.setStyleSheet(
                f"color: {PALETTE_AMBER if warning else '#94a3b8'}; font-size: 9px;"
            )
            self.btn_undo.setEnabled(st.can_undo_reset)
            self.btn_lap.setStyleSheet(
                f"color: {PALETTE_AMBER}; font-weight: bold;" if st.lap_active else ""
            )
            self.btn_cal.setText("Done" if st.is_calibrating else "Cal")

        def _on_tick(self) -> None:
            if self._server_ticks % 60 == 0:
                try:
                    self._server_warning = server_status(engine.backend)["serverWarning"]
                except Exception:
                    self._server_warning = None
            self._server_ticks += 1
            snap = engine.tick()
            if snap is not None:
                self._render_state(vm.state)

        def _set_server(self, server: str) -> None:
            try:
                save_server(server)
            except OSError as exc:
                self.status_label.setText(f"区服未能保存：{exc}")
                return
            self._server_ticks = 0

        def _on_calibrate(self) -> None:
            result = vm.toggle_calibration(save=True)
            if result is not None:
                self.status_label.setText(result.message)

        def contextMenuEvent(self, event: Any) -> None:
            menu = QMenu(self)
            mode_menu = menu.addMenu("Display Mode")
            for mode in VALID_DISPLAY_MODES:
                act = QAction(mode, self, checkable=True, checked=(vm.state.display_mode == mode))
                act.triggered.connect(lambda _checked=False, m=mode: vm.set_display_mode(m))
                mode_menu.addAction(act)

            scale_menu = menu.addMenu("HUD Scale")
            for s in SCALE_PRESETS:
                label = f"{int(s * 100)}%"
                act = QAction(label, self, checkable=True, checked=(abs(vm.state.scale - s) < 0.01))
                act.triggered.connect(lambda _checked=False, val=s: self._apply_scale(val))
                scale_menu.addAction(act)

            chosen = current_server()
            server_menu = menu.addMenu(f"Server ({server_label(chosen)})")
            for sid, label in SERVERS:
                act = QAction(f"{sid.upper()} {label}", self, checkable=True, checked=(sid == chosen))
                act.triggered.connect(lambda _checked=False, v=sid: self._set_server(v))
                server_menu.addAction(act)

            menu.addSeparator()
            act_reset_battle = QAction("Reset Battle Clock", self)
            act_reset_battle.triggered.connect(vm.reset_battle)
            menu.addAction(act_reset_battle)

            act_quit = QAction("Exit", self)
            act_quit.triggered.connect(self.close)
            menu.addAction(act_quit)
            menu.exec(event.globalPos())

        def mousePressEvent(self, event: Any) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

        def mouseMoveEvent(self, event: Any) -> None:
            if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
                self.move(event.globalPosition().toPoint() - self._drag_pos)
                event.accept()

        def mouseReleaseEvent(self, event: Any) -> None:
            self._drag_pos = None
            event.accept()

    with engine.backend:
        overlay = CostRulerOverlay()
        overlay.show()
        return int(app.exec())
