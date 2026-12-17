import argparse
import os
from pathlib import Path
import signal
import sys

from PyQt6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QParallelAnimationGroup,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSizeF,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import QGuiApplication, QRegion
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ide_bridge  # noqa: E402
import session_core  # noqa: E402
from gui_icons import build_mascot_icon  # (re-exported for tray/icon)
from gui_context import curate_inputs, suggest_chips, tool_activity  # noqa: E402
from gui_theme import METRICS, STR, build_qss, css, menu_qss, ui_font  # noqa: E402
from gui_widgets import (  # noqa: E402
    ActivityChip,
    ChatBubble,
    ChatView,
    ChipRow,
    DockWidget,
    IconButton,
    InputPill,
    MascotView,
    MorphOverlay,
    PanelFrame,
    PopoverMenu,
    RepoBadge,
    StatusIndicator,
    ToolChip,
    snapshot,
    start_window_drag,
)

DEFAULT_MODEL = session_core.DEFAULT_MODEL
FORMAT = session_core.FORMAT
CHANNELS = session_core.CHANNELS
SEND_SAMPLE_RATE = session_core.SEND_SAMPLE_RATE
RECEIVE_SAMPLE_RATE = session_core.RECEIVE_SAMPLE_RATE
CHUNK_SIZE = session_core.CHUNK_SIZE

HALF_DUPLEX_TAIL_MS = session_core.HALF_DUPLEX_TAIL_MS
BARGE_IN_GATE_ENABLED = session_core.BARGE_IN_GATE_ENABLED
BARGE_IN_LEVEL_THRESHOLD = session_core.BARGE_IN_LEVEL_THRESHOLD
PLAYBACK_FRAMES_PER_BUFFER = session_core.PLAYBACK_FRAMES_PER_BUFFER
JITTER_BUFFER_MS = session_core.JITTER_BUFFER_MS
JITTER_BUFFER_BYTES = session_core.JITTER_BUFFER_BYTES
DEBUG_LOG_PATH = session_core.DEBUG_LOG_PATH
SETTINGS_PATH = session_core.SETTINGS_PATH

_load_settings = session_core._load_settings
_save_settings = session_core._save_settings
_resample_pcm16 = session_core._resample_pcm16
_compute_pcm16_level = session_core._compute_pcm16_level

STREAM_FLUSH_MS = 50  # throttle markdown rendering while streaming
NEAR_BOTTOM_PX = 48


class MentorBridge(QObject):
    status_changed = pyqtSignal(str)  # pyright: ignore[reportCallIssue]
    error_occurred = pyqtSignal(str)  # pyright: ignore[reportCallIssue]
    append_bubble = pyqtSignal(str, str)  # pyright: ignore[reportCallIssue]  # role: "user" | "mentor" | "tool", text
    stream_mentor_delta = pyqtSignal(str)  # pyright: ignore[reportCallIssue]
    mic_state_changed = pyqtSignal(bool)  # pyright: ignore[reportCallIssue]
    mic_level_changed = pyqtSignal(float, float)  # pyright: ignore[reportCallIssue]  # level, peak
    typing_changed = pyqtSignal(bool)  # pyright: ignore[reportCallIssue]
    input_transcript = pyqtSignal(str, bool)  # pyright: ignore[reportCallIssue]  # text, interim
    speaking_changed = pyqtSignal(bool)  # pyright: ignore[reportCallIssue]


class LiveSessionWorker(session_core.LiveSessionCore):
    """Qt adapter for LiveSessionCore (connects callbacks to MentorBridge)."""

    def __init__(
        self,
        model: str,
        bridge: MentorBridge,
        input_device_spec: str | None = None,
        half_duplex: bool = False,
        no_noise: bool = False,
        debug: bool = False,
    ):
        self.bridge = bridge
        callbacks = session_core.SessionCallbacks(
            on_status=bridge.status_changed.emit,
            on_error=bridge.error_occurred.emit,
            on_bubble=bridge.append_bubble.emit,
            on_mentor_delta=bridge.stream_mentor_delta.emit,
            on_mic_state=bridge.mic_state_changed.emit,
            on_mic_level=bridge.mic_level_changed.emit,
            on_typing=bridge.typing_changed.emit,
            on_input_transcript=bridge.input_transcript.emit,
            on_speaking=bridge.speaking_changed.emit,
        )
        super().__init__(
            model=model,
            callbacks=callbacks,
            input_device_spec=input_device_spec,
            half_duplex=half_duplex,
            no_noise=no_noise,
            debug=debug,
        )


class HeaderBar(QWidget):
    """Panel header; the only draggable area of the window."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._drag_offset: QPoint | None = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if start_window_drag(self, event):
                self._drag_offset = None
            else:
                self._drag_offset = event.globalPosition().toPoint() - self.window().pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class FloatingMentorWindow(QWidget):
    """Frameless window: chat panel (left) + dock (right edge). Window size only changes at the ends of an animation."""

    def __init__(self, worker: LiveSessionWorker, bridge: MentorBridge):
        super().__init__()
        self.worker = worker
        self.bridge = bridge
        self._pinned = True
        self._expanded = True
        self._busy = False
        self._status = "Connecting..."
        self._has_error = False
        self._error_text = ""
        self._typing = False
        self._speaking = False
        self._activity = ""  # short label of the running tool (header)
        self._chips: ChipRow | None = None
        self._snapping = False
        self._tr_final = ""
        self._tr_interim = ""
        self._show_all_devices = False
        self._current_bubble: ChatBubble | None = None
        self._stream_text = ""
        self._stream_dirty = False
        self._transition: QParallelAnimationGroup | None = None

        self._stream_timer = QTimer(self)
        self._stream_timer.setSingleShot(True)
        self._stream_timer.setInterval(STREAM_FLUSH_MS)
        self._stream_timer.timeout.connect(self._flush_stream)
        self._snap_timer = QTimer(self)
        self._snap_timer.setSingleShot(True)
        self._snap_timer.setInterval(160)
        self._snap_timer.timeout.connect(self._snap_to_edge)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._init_flags()
        self.setStyleSheet(build_qss())
        self.setFont(ui_font(METRICS["font_body"]))
        self._build_ui()
        self._connect_signals()
        self._apply_mode(True)
        self.dock.set_compact_now(True)
        self._apply_mask()
        self._update_attached()
        self._notify_overlay_pill(False)
        self._show_empty_state()

    # --- construction ---------------------------------------------------------

    def _init_flags(self) -> None:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def _build_ui(self) -> None:
        self.panel = PanelFrame(self)
        self.dock = DockWidget(self)
        self.morph = MorphOverlay(self)

        root = QVBoxLayout(self.panel.content)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        header = HeaderBar()
        h = QHBoxLayout(header)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)
        self.avatar = MascotView(size=34)
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        title = QLabel(STR["app_title"])
        title.setFont(ui_font(METRICS["font_title"], ui_font().Weight.DemiBold))
        title.setStyleSheet(f"color: {css('text')};")
        self.status_indicator = StatusIndicator()
        title_box.addWidget(title)
        title_box.addWidget(self.status_indicator)

        self.pin_btn = IconButton("pin", size=32, icon_px=18)
        self.pin_btn.setToolTip(STR["tip_pin"])
        self.pin_btn.set_active(self._pinned)
        self.menu_btn = IconButton("ellipsis", size=32, icon_px=18)
        self.menu_btn.setToolTip(STR["tip_more"])
        self.close_btn = IconButton("x", size=32, icon_px=18)
        self.close_btn.setToolTip(STR["tip_close"])

        h.addWidget(self.avatar)
        h.addLayout(title_box)
        h.addStretch()
        h.addWidget(self.pin_btn)
        h.addWidget(self.menu_btn)
        h.addWidget(self.close_btn)
        root.addWidget(header)
        repo = session_core.tools.REPO_ROOT
        root.addWidget(RepoBadge(repo.name, str(repo)), alignment=Qt.AlignmentFlag.AlignLeft)

        self.error_bar = QWidget()
        self.error_bar.setObjectName("errorBar")
        eb = QHBoxLayout(self.error_bar)
        eb.setContentsMargins(12, 8, 8, 8)
        eb.setSpacing(8)
        self.error_lbl = QLabel("")
        self.error_lbl.setObjectName("errorBanner")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.reconnect_btn = QPushButton(STR["reconnect"])
        self.reconnect_btn.setObjectName("reconnect")
        self.reconnect_btn.setFixedHeight(26)
        self.reconnect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        eb.addWidget(self.error_lbl, stretch=1)
        eb.addWidget(self.reconnect_btn)
        self.error_bar.setVisible(False)
        root.addWidget(self.error_bar)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.viewport().setAutoFillBackground(False)
        self.chat = ChatView()
        self.scroll_area.setWidget(self.chat)
        self.chat.setAutoFillBackground(False)  # QScrollArea.setWidget turns it on
        root.addWidget(self.scroll_area, stretch=1)

        self.activity_chip = ActivityChip()
        self.activity_chip.setVisible(False)
        root.addWidget(self.activity_chip, alignment=Qt.AlignmentFlag.AlignLeft)

        self.transcript = QLabel("")
        self.transcript.setObjectName("transcript")
        self.transcript.setWordWrap(True)
        self.transcript.setMaximumHeight(44)
        self.transcript.setVisible(False)
        root.addWidget(self.transcript)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.pill = InputPill()
        self.input_box = self.pill.edit
        self.mic_btn = IconButton("mic-off", size=56, variant="mic", icon_px=24)
        row.addWidget(self.pill, stretch=1)
        row.addWidget(self.mic_btn)
        root.addLayout(row)

        self.meta_lbl = QLabel()
        self.meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.meta_lbl.setFont(ui_font(METRICS["font_footer"]))
        self.meta_lbl.setStyleSheet(f"color: {css('text_secondary')};")
        root.addWidget(self.meta_lbl)
        self._update_meta_label()
        self._refresh_state()

    def _connect_signals(self) -> None:
        b = self.bridge
        b.status_changed.connect(self._on_status_changed)
        b.error_occurred.connect(self._on_error_occurred)
        b.append_bubble.connect(self.add_bubble)
        b.stream_mentor_delta.connect(self._on_mentor_delta)
        b.mic_state_changed.connect(self._sync_mic_ui)
        b.mic_level_changed.connect(lambda lvl, _peak: self.mic_btn.set_level(lvl))
        b.input_transcript.connect(self._on_input_transcript)
        b.speaking_changed.connect(self._on_speaking_changed)
        b.typing_changed.connect(self._on_typing_changed)
        self.reconnect_btn.clicked.connect(self._on_reconnect)
        self.pin_btn.clicked.connect(self._toggle_pin)
        self.menu_btn.clicked.connect(lambda: self._open_settings(self.menu_btn))
        self.status_indicator.clicked.connect(lambda: self._open_settings(self.status_indicator))
        self.close_btn.clicked.connect(self.hide_to_mascot)
        self.mic_btn.clicked.connect(self._on_mic_clicked)
        self.pill.submitted.connect(self.worker.send_text_message)
        self.dock.toggled.connect(self._toggle_drawer)
        self.dock.plus_clicked.connect(self._open_dock_menu)

    # --- geometry & morph ---------------------------------------------------

    def _target_size(self, expanded: bool) -> tuple[int, int]:
        if expanded:
            s = METRICS["shadow"]
            return s + METRICS["panel_w"] + METRICS["dock_gap"] + self.dock.width(), METRICS["panel_h"] + 2 * s
        return self.dock.width(), self.dock.height()

    def _apply_mode(self, expanded: bool) -> None:
        """Resize the window keeping the right edge and vertical center fixed (the dock does not move)."""
        g = self.geometry()
        right, cy = g.x() + g.width(), g.y() + g.height() // 2
        w, h = self._target_size(expanded)
        screen = (QGuiApplication.screenAt(QPoint(right - 1, cy)) or QGuiApplication.primaryScreen()).availableGeometry()
        y = max(screen.top(), min(cy - h // 2, screen.bottom() + 1 - h))
        self._expanded = expanded
        self.setFixedSize(w, h)
        self.move(right - w, y)
        self.dock.move(w - self.dock.width(), (h - self.dock.height()) // 2)
        if expanded:
            self.panel.move(0, 0)
        else:
            self.clearMask()
        self.panel.setVisible(expanded)
        self._update_attached()

    def _mascot_origin(self) -> QPointF:
        m = self.dock.mascot
        return QPointF(m.mapTo(self, QPoint(m.width() // 2, m.height() // 2)))  # pyright: ignore[reportArgumentType, reportCallIssue]  (PyQt6 stub says Self)

    def _apply_mask(self) -> None:
        """While the panel is open only the panel + handle take the mouse; the rest of the dock clicks through."""
        handle = self.dock.handle_rect()
        handle.translate(self.dock.pos())
        self.setMask(QRegion(self.panel.geometry()).united(QRegion(handle)))

    def _start_transition(self, forward: bool, on_done) -> None:
        """Panel morph (scale+fade) and dock shape run in parallel; the group is deleted when done."""
        if self._transition is not None:
            self._transition.stop()
        morph = QVariantAnimation(self)
        morph.setDuration(METRICS["anim_morph_ms"])
        morph.setStartValue(0.0 if forward else 1.0)
        morph.setEndValue(1.0 if forward else 0.0)
        morph.setEasingCurve(QEasingCurve.Type.OutCubic)
        morph.valueChanged.connect(lambda v: self.morph.set_progress(float(v)))
        group = QParallelAnimationGroup(self)
        group.addAnimation(morph)
        group.addAnimation(self.dock.transition(compact=forward))

        def _finished() -> None:
            self.morph.end()
            self._transition = None
            on_done()

        group.finished.connect(_finished)
        self._transition = group
        group.start(QParallelAnimationGroup.DeletionPolicy.DeleteWhenStopped)

    def _expand(self) -> None:
        self._busy = True
        self._notify_overlay_pill(False)
        self._apply_mode(True)
        self.panel.show()
        pm = snapshot(self.panel)
        self.panel.hide()
        self.morph.begin(pm, self.panel.pos(), self._mascot_origin())

        def _done() -> None:
            self.panel.show()
            self._apply_mask()
            self._busy = False
            self.input_box.setFocus()

        self._start_transition(True, _done)

    def _collapse(self) -> None:
        self._busy = True
        self.clearMask()
        pm = snapshot(self.panel)
        self.panel.hide()
        self.morph.begin(pm, self.panel.pos(), self._mascot_origin())
        self.morph.set_progress(1.0)

        def _done() -> None:
            self._apply_mode(False)
            self._notify_overlay_pill(True)
            self._busy = False

        self._start_transition(False, _done)

    # --- screen edge: attached dock (square corners) / floating (rounded) + magnetic snap ---

    def _screen_geometry(self):
        return (QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()).availableGeometry()

    def _edge_gap(self) -> int:
        return self._screen_geometry().right() + 1 - (self.x() + self.width())

    def _update_attached(self) -> None:
        self.dock.set_attached(abs(self._edge_gap()) <= 1)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._update_attached()
        if self.isVisible() and not self._busy and not self._snapping:
            self._snap_timer.start()  # debounce: snap only after dragging stops

    def _snap_to_edge(self) -> None:
        """Pull to the right edge when released within snap distance. Skip while a mouse button is still down
        (the xcb WM drag is not finished) to avoid fighting the window manager over the position."""
        if QGuiApplication.mouseButtons() != Qt.MouseButton.NoButton:
            self._snap_timer.start()
            return
        gap = self._edge_gap()
        if gap == 0 or abs(gap) > METRICS["snap_px"]:
            return
        self._snapping = True
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(METRICS["snap_ms"])
        anim.setStartValue(self.pos())
        anim.setEndValue(QPoint(self.x() + gap, self.y()))
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def _done() -> None:
            self._snapping = False
            self._update_attached()

        anim.finished.connect(_done)
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _toggle_drawer(self) -> None:
        if self._busy:
            return
        self._collapse() if self._expanded else self._expand()

    def show_panel(self) -> None:
        if not self._expanded and not self._busy:
            self._expand()
        self.show()
        self.raise_()
        self.activateWindow()

    def hide_to_mascot(self) -> None:
        if self._expanded and not self._busy:
            self._collapse()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self._expanded:
            self.hide_to_mascot()
        else:
            super().keyPressEvent(event)

    def _toggle_pin(self) -> None:
        self._pinned = not self._pinned
        self.pin_btn.set_active(self._pinned)
        pos = self.pos()
        self._init_flags()
        self.move(pos)
        self.show()

    # --- popover ------------------------------------------------------------

    @staticmethod
    def _global_rect(w: QWidget) -> QRectF:
        return QRectF(QPointF(w.mapToGlobal(QPoint(0, 0))), QSizeF(w.size()))

    def show_context_menu(self, entries: list[tuple], global_pos: QPoint) -> None:
        PopoverMenu(entries, self).popup_at(None, "free", global_pos)

    def _curate_inputs(self, devices: list[tuple[int, str]]) -> tuple[list[tuple[int, str, str]], bool]:
        """Qt API data (QMediaDevices) -> gui_context.curate_inputs; QtMultimedia is imported lazily when the menu opens."""
        known_in: dict[str, str] = {}
        known_out: set[str] = set()
        try:
            from PyQt6.QtMultimedia import QMediaDevices

            known_in = {bytes(d.id()).decode(errors="ignore"): d.description() for d in QMediaDevices.audioInputs()}
            known_out = {bytes(d.id()).decode(errors="ignore") for d in QMediaDevices.audioOutputs()}
        except Exception:
            pass
        rows = curate_inputs(devices, known_in, known_out, self.worker.active_device_index, self._show_all_devices)
        return rows, bool(known_out)

    def _open_settings(self, anchor: QWidget, side: str = "below") -> None:
        try:
            devices = self.worker.list_input_devices()
        except Exception:
            devices = []
        rows, can_filter = self._curate_inputs(devices)
        entries: list[tuple] = [("section", STR["section_mic"])]
        if not rows:
            entries.append(("item", None, STR["no_input_device"], None, None, False))
        for idx, label, name in rows:
            entries.append(
                ("item", None, label, lambda i=idx, n=name: self.worker.switch_input_device(i, n),
                 idx == self.worker.active_device_index, True, name)
            )
        if can_filter:
            entries.append(
                ("item", None, STR["show_all_devices"], lambda: self._toggle_show_all(anchor, side),
                 self._show_all_devices, True)
            )
        half = self.worker.half_duplex
        entries += [
            ("sep",),
            ("section", STR["section_audio"]),
            ("item", None, STR["mode_half"], lambda: self._set_half_duplex(True), half, True, STR["mode_half_desc"]),
            ("item", None, STR["mode_full"], lambda: self._set_half_duplex(False), not half, True, STR["mode_full_desc"]),
            ("sep",),
            ("section", STR["section_actions"]),
            ("item", "refresh", STR["reconnect"], self._on_reconnect, None, True),
            ("item", "trash", STR["clear_chat"], self._clear_chat, None, True),
            ("item", "minimize", STR["collapse"], self.hide_to_mascot, None, True),
            ("item", "power", STR["quit"], QApplication.quit, None, True),
        ]
        PopoverMenu(entries, self).popup_at(self._global_rect(anchor), side)

    def _toggle_show_all(self, anchor: QWidget, side: str) -> None:
        self._show_all_devices = not self._show_all_devices
        self._open_settings(anchor, side)

    def _open_dock_menu(self) -> None:
        entries = [
            ("caption", STR["dock_caption"]),
            ("sep",),
            ("item", "settings", STR["dock_settings"], lambda: self._open_settings(self.dock.plus_btn, "left"), None, True),
        ]
        PopoverMenu(entries, self).popup_at(self._global_rect(self.dock.plus_btn), "left")

    def _set_half_duplex(self, enabled: bool) -> None:
        self.worker.set_half_duplex(enabled)
        self._update_meta_label()

    # --- unified state (header + mascot + mic button) -----------------------

    def _conv_state(self) -> str:
        """Idle | listening | thinking | tool | speaking | error."""
        if self._has_error or self._status == "Disconnected":
            return "error"
        if self._activity:
            return "tool"
        if self._typing:
            return "thinking"
        if self._speaking:
            return "speaking"
        if self.mic_btn.isChecked():
            return "listening"
        return "idle"

    def _refresh_state(self) -> None:
        st = self._conv_state()
        mascot = "thinking" if st == "tool" else st
        self.avatar.set_state(mascot)
        self.dock.mascot.set_state(mascot)
        detail = {
            "tool": self._activity or STR["detail_tool"],
            "thinking": STR["detail_thinking"],
            "speaking": STR["detail_speaking"],
            "listening": STR["detail_listening"],
        }.get(st, "")
        self.status_indicator.set_detail(detail)
        self.activity_chip.setVisible(bool(self._activity))
        mode = "speaking" if self._speaking else ("listening" if self.mic_btn.isChecked() else "off")
        self.mic_btn.set_mic_mode(mode)
        self.mic_btn.setEnabled(self._status != "Disconnected")
        self.mic_btn.setToolTip(
            {"speaking": STR["tip_stop"], "listening": STR["tip_mic_on"]}.get(mode, STR["tip_mic_off"])
        )

    def _refresh_banner(self) -> None:
        disconnected = self._status == "Disconnected"
        msg = self._error_text or (STR["disconnected_msg"] if disconnected else "")
        self.error_lbl.setText(msg)
        self.error_bar.setVisible(bool(msg))
        self.reconnect_btn.setVisible(disconnected)

    def _on_status_changed(self, status: str) -> None:
        self._status = status
        self.status_indicator.set_status(status)
        if status == "Disconnected":
            self._typing = self._speaking = False
            self._activity = ""
            self.chat.set_typing(False)
        self._refresh_banner()
        self._refresh_state()

    def _on_error_occurred(self, err: str) -> None:
        self._error_text = err
        self._has_error = bool(err)
        if err:
            self._typing = False
            self._activity = ""
            self.chat.set_typing(False)
        self._refresh_banner()
        self._refresh_state()

    def _on_reconnect(self) -> None:
        self._on_error_occurred("")
        self.worker.start()

    def _on_typing_changed(self, active: bool) -> None:
        if active:
            self._commit_transcript()
        else:
            self._activity = ""
        stick = self._near_bottom()
        self._typing = active
        self.chat.set_typing(active)
        self._scroll_if(stick or active)
        self._refresh_state()

    def _on_speaking_changed(self, speaking: bool) -> None:
        self._speaking = speaking
        self._refresh_state()

    def _on_mic_clicked(self) -> None:
        if self._speaking:
            self.worker.stop_speaking()  # while the tutor speaks, the mic button means Stop
        else:
            self.worker.set_mic_enabled(self.mic_btn.isChecked())

    def _sync_mic_ui(self, active: bool) -> None:
        self.mic_btn.setChecked(active)
        if not active:
            self._commit_transcript()
        self._refresh_state()

    def _update_meta_label(self) -> None:
        half = self.worker.half_duplex
        self.meta_lbl.setText(f"{self.worker.model} · {STR['mode_half'] if half else STR['mode_full']}")
        self.meta_lbl.setToolTip(STR["mode_half_desc"] if half else STR["mode_full_desc"])

    # --- user voice transcript -------------------------------------------

    def _on_input_transcript(self, text: str, interim: bool) -> None:
        if interim:
            self._tr_interim = text
        else:
            self._tr_final += text
            self._tr_interim = ""
        live = (self._tr_final + self._tr_interim).strip()
        self.transcript.setText(STR["transcript_hint"].format(text=live[-160:]))
        self.transcript.setVisible(bool(live))

    def _commit_transcript(self) -> None:
        """Turn the live transcript into a final user bubble (called when the tutor starts responding)."""
        text = (self._tr_final + self._tr_interim).strip()
        self._tr_final = self._tr_interim = ""
        self.transcript.setVisible(False)
        if text:
            self.add_bubble("user", text)

    def _notify_overlay_pill(self, visible: bool) -> None:
        """Hide the overlay status pill while the panel is open (the header already shows it). Best-effort."""
        ide_bridge.send_overlay({"type": "pill", "visible": visible})

    # --- chat ---------------------------------------------------------------

    def _near_bottom(self) -> bool:
        bar = self.scroll_area.verticalScrollBar()
        return bar.maximum() - bar.value() <= NEAR_BOTTOM_PX

    def _scroll_if(self, stick: bool) -> None:
        if stick:
            QTimer.singleShot(0, self._scroll_to_bottom)

    def _scroll_to_bottom(self) -> None:
        bar = self.scroll_area.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _show_empty_state(self) -> None:
        self.add_bubble("mentor", STR["greeting"].format(repo=session_core.tools.REPO_ROOT.name))
        self._chips = ChipRow(suggest_chips(session_core.tools.REPO_ROOT))
        self._chips.chosen.connect(self._on_chip)
        self.chat.add_item(self._chips)

    def _drop_chips(self) -> None:
        if self._chips is not None:
            self.chat.remove_item(self._chips)
            self._chips = None

    def _on_chip(self, prompt: str) -> None:
        self._drop_chips()
        self.worker.send_text_message(prompt)

    def _clear_chat(self) -> None:
        self._stream_timer.stop()
        self._stream_dirty = False
        self._current_bubble = None
        self._stream_text = ""
        self._chips = None
        self.chat.clear()
        self._show_empty_state()

    def add_bubble(self, role: str, text: str) -> None:
        self._flush_stream()
        if role != "user":
            self._commit_transcript()
        else:
            self._drop_chips()
        if role == "mentor" and not text:  # the core opens a turn with empty text; the bubble is created on the first delta
            self._current_bubble = None
            return
        stick = self._near_bottom()
        if role == "tool":
            self._activity, full = tool_activity(text)
            self.activity_chip.set_text(full)
            self._refresh_state()
            self.chat.add_item(ToolChip(text))
            self._current_bubble = None
        else:
            kind = "user" if role == "user" else "mentor"
            if kind == "mentor" and self._activity:
                self._activity = ""
                self._refresh_state()
            bubble = ChatBubble(kind, text)
            self.chat.add_item(bubble)
            self._current_bubble = bubble if kind == "mentor" else None
            self._stream_text = text if kind == "mentor" else ""
        self._scroll_if(stick)

    def _on_mentor_delta(self, delta: str) -> None:
        self._commit_transcript()
        if self._current_bubble is None:
            self.add_bubble("mentor", delta)
            return
        self._stream_text += delta
        self._stream_dirty = True
        if not self._stream_timer.isActive():
            self._stream_timer.start()

    def _flush_stream(self) -> None:
        if not self._stream_dirty or self._current_bubble is None:
            return
        self._stream_dirty = False
        stick = self._near_bottom()
        self._current_bubble.set_text(self._stream_text)
        self.chat.relayout()
        self._current_bubble.update()
        self._scroll_if(stick)


def _ensure_stdio() -> None:
    """Make stdout/stderr safe when launched without a terminal/TTY."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _notify_existing_instance(server_name: str) -> bool:
    """If an instance is already running, send it a show-panel signal and return True."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if sock.waitForConnected(200):
        sock.write(b"SHOW\n")
        sock.flush()
        sock.waitForBytesWritten(200)
        sock.disconnectFromServer()
        return True
    return False


def main():
    _ensure_stdio()

    parser = argparse.ArgumentParser(description="Floating PyQt6 Voice Mentor")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    parser.add_argument(
        "--input-device",
        type=str,
        default=None,
        help="Microphone device index or part of its name (case-insensitive, e.g. 'Mic1')",
    )
    parser.add_argument(
        "--half-duplex",
        action="store_true",
        help="Mute mic upload while the speaker is playing, to prevent echo",
    )
    parser.add_argument(
        "--no-noise",
        action="store_true",
        help="Silence ALSA/JACK stderr messages when accessing audio devices",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Log interrupted, turn_complete and output queue size to ~/.cache/voice-mentor.log",
    )
    session_core.tools.add_repo_arg(parser)
    args = parser.parse_args()
    session_core.tools.apply_repo_arg(parser, args.repo)

    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    app = QApplication(sys.argv)
    app.setApplicationName("voice-mentor")
    app.setDesktopFileName("voice-mentor")
    mascot_icon = build_mascot_icon()
    app.setWindowIcon(mascot_icon)

    server_name = f"voice-mentor-{os.getuid()}"
    if _notify_existing_instance(server_name):
        sys.exit(0)

    QLocalServer.removeServer(server_name)
    ipc_server = QLocalServer(app)
    ipc_server.listen(server_name)
    overlay_proc = ide_bridge.ensure_overlay()

    saved_half_duplex = bool(_load_settings().get("half_duplex", False))
    effective_half_duplex = True if args.half_duplex else saved_half_duplex

    bridge = MentorBridge()
    worker = LiveSessionWorker(
        model=args.model,
        bridge=bridge,
        input_device_spec=args.input_device,
        half_duplex=effective_half_duplex,
        no_noise=args.no_noise,
        debug=args.debug,
    )
    win = FloatingMentorWindow(worker=worker, bridge=bridge)
    win.setWindowIcon(mascot_icon)

    def _on_ipc_connection():
        while ipc_server.hasPendingConnections():
            conn = ipc_server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(100)
            payload = bytes(conn.readAll()).decode("utf-8", errors="ignore").strip()
            conn.close()
            if payload == "SHOW":
                win.show_panel()

    ipc_server.newConnection.connect(_on_ipc_connection)

    tray_icon = None
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray_icon = QSystemTrayIcon(mascot_icon, app)
        tray_icon.setToolTip(STR["app_title"])
        tray_menu = QMenu()
        tray_menu.setStyleSheet(menu_qss())
        tray_open = tray_menu.addAction(STR["open_panel"])
        tray_quit = tray_menu.addAction(STR["quit"])
        tray_open.triggered.connect(win.show_panel)
        tray_quit.triggered.connect(app.quit)
        tray_icon.setContextMenu(tray_menu)
        tray_icon.activated.connect(
            lambda reason: win.show_panel()
            if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
            else None
        )
        tray_icon.show()

    screen = app.primaryScreen().availableGeometry()
    # the dock sits on the right screen edge, vertically centered; the panel grows to the left
    win.move(screen.right() + 1 - win.width(), screen.center().y() - win.height() // 2)
    win.show()

    # Make sure Ctrl+C (SIGINT) and SIGTERM stop the application cleanly
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_args: QTimer.singleShot(0, app.quit))
    sig_wakeup_timer = QTimer(app)
    sig_wakeup_timer.setInterval(1000)
    sig_wakeup_timer.timeout.connect(lambda: None)
    sig_wakeup_timer.start()

    def _cleanup():
        for _sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(_sig, signal.SIG_IGN)  # a repeated Ctrl+C does not interrupt cleanup
        if tray_icon is not None:
            tray_icon.hide()
        ipc_server.close()
        worker.stop()
        ide_bridge.stop_overlay(overlay_proc)

    app.aboutToQuit.connect(_cleanup)
    worker.start()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
