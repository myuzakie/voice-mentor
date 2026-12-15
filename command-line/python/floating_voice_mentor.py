import argparse
import os
from pathlib import Path
import signal
import sys

from PyQt6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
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

THEME = {
    "panel_width": 420,
    "panel_height": 620,
    "panel_radius": 24,
    "bg_panel": "#1b1b1d",
    "border_panel": "#2c2c2f",
    "bg_mentor_bubble": "#2a2a2d",
    "bg_user_bubble": "#34343a",
    "bg_tool_bubble": "#1e2530",
    "border_tool_bubble": "#2d3b4e",
    "text_tool": "#9cb8d9",
    "bg_input_pill": "#242428",
    "border_input_pill": "#35353a",
    "bg_send_btn": "#36363c",
    "bg_send_btn_hover": "#46464e",
    "text_primary": "#f3f4f6",
    "text_secondary": "#9ca3af",
    "text_muted": "#71717a",
    "mascot_red": "#d94b38",
    "mascot_eye": "#f5d7cf",
    "accent_pin": "#60a5fa",
    "status_connected": "#22c55e",
    "status_connecting": "#eab308",
    "status_disconnected": "#ef4444",
    "error_bg": "#2b1416",
    "error_border": "#7f1d1d",
    "error_text": "#fca5a5",
    "font_chat": "13px",
    "bubble_radius": 18,
    "bubble_padding": "12px 14px",
}


class MentorBridge(QObject):
    status_changed = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    append_bubble = pyqtSignal(str, str)  # role: "user" | "mentor" | "tool", text
    stream_mentor_delta = pyqtSignal(str)
    mic_state_changed = pyqtSignal(bool)
    mic_level_changed = pyqtSignal(float, float)  # level, peak
    typing_changed = pyqtSignal(bool)


class LiveSessionWorker(session_core.LiveSessionCore):
    """Adapter Qt untuk LiveSessionCore (menghubungkan callback ke MentorBridge)."""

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
        )
        super().__init__(
            model=model,
            callbacks=callbacks,
            input_device_spec=input_device_spec,
            half_duplex=half_duplex,
            no_noise=no_noise,
            debug=debug,
        )


def _draw_mascot(painter: QPainter, size: int) -> None:
    """Gambar maskot merah konsisten untuk avatar header (36px) dan bubble dock (72px)."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = float(size)
    poly = QPolygonF([
        QPointF(s * 0.50, s * 0.10),
        QPointF(s * 0.90, s * 0.78),
        QPointF(s * 0.50, s * 0.90),
        QPointF(s * 0.10, s * 0.78),
    ])
    painter.setBrush(QColor(THEME["mascot_red"]))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPolygon(poly)

    painter.setBrush(QColor(THEME["mascot_eye"]))
    eye_w = max(3.0, s * 0.09)
    eye_h = max(4.5, s * 0.145)
    eye_y = s * 0.43
    painter.drawEllipse(QRectF(s * 0.35 - eye_w / 2, eye_y, eye_w, eye_h))
    painter.drawEllipse(QRectF(s * 0.65 - eye_w / 2, eye_y, eye_w, eye_h))
    painter.restore()


class MascotAvatar(QWidget):
    """Avatar maskot merah 36px di header panel."""

    def __init__(self, size: int = 36, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)

    def paintEvent(self, _event):
        painter = QPainter(self)
        _draw_mascot(painter, self._size)


class IconButton(QPushButton):
    """Tombol ikon vektor berbasis QPainter tanpa emoji."""

    def __init__(self, kind: str, size: int = 30, parent=None):
        super().__init__(parent)
        self.kind = kind
        self._size = size
        self._active = False
        self._hovered = False
        self._pulse_phase = 0.0
        self._pulse_dir = 1
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(45)
        self._pulse_timer.timeout.connect(self._tick_pulse)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def set_active(self, active: bool) -> None:
        self._active = active
        if self.kind == "mic":
            if active:
                self._pulse_timer.start()
            else:
                self._pulse_timer.stop()
                self._pulse_phase = 0.0
        self.update()

    def _tick_pulse(self) -> None:
        self._pulse_phase += 0.08 * self._pulse_dir
        if self._pulse_phase >= 1.0:
            self._pulse_phase = 1.0
            self._pulse_dir = -1
        elif self._pulse_phase <= 0.0:
            self._pulse_phase = 0.0
            self._pulse_dir = 1
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        cx, cy = w / 2.0, h / 2.0

        # Background
        if self.kind == "send":
            bg = THEME["bg_send_btn_hover"] if self._hovered else THEME["bg_send_btn"]
            painter.setBrush(QColor(bg))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))
        elif self.kind == "plus":
            bg = "#2c2c31" if self._hovered else "#222226"
            painter.setBrush(QColor(bg))
            painter.setPen(QPen(QColor(THEME["border_panel"]), 1.2))
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))
        elif self.kind == "mic" and self._active:
            ring_alpha = int(45 + 75 * self._pulse_phase)
            painter.setBrush(QColor(217, 75, 56, ring_alpha))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(0, 0, w, h))
            painter.setBrush(QColor(THEME["mascot_red"]))
            painter.drawEllipse(QRectF(3, 3, w - 6, h - 6))
        elif self._hovered:
            painter.setBrush(QColor(255, 255, 255, 22))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

        # Stroke color
        if self.kind == "pin" and self._active:
            fg = QColor(THEME["accent_pin"])
        elif self.kind == "mic" and self._active:
            fg = QColor("#ffffff")
        elif self._hovered:
            fg = QColor(THEME["text_primary"])
        else:
            fg = QColor(THEME["text_secondary"])

        pen = QPen(fg, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if self.kind == "pin":
            # Diagonal pushpin
            painter.drawLine(QPointF(cx + 2, cy - 6), QPointF(cx + 6, cy - 2))
            painter.drawLine(QPointF(cx + 4, cy - 4), QPointF(cx - 1, cy + 1))
            painter.drawLine(QPointF(cx - 4, cy - 1), QPointF(cx + 1, cy + 4))
            painter.drawLine(QPointF(cx - 2, cy + 2), QPointF(cx - 6, cy + 6))
        elif self.kind == "menu":
            painter.setBrush(fg)
            painter.setPen(Qt.PenStyle.NoPen)
            for dx in (-5.0, 0.0, 5.0):
                painter.drawEllipse(QRectF(cx + dx - 1.4, cy - 1.4, 2.8, 2.8))
        elif self.kind == "close":
            r = 4.8
            painter.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            painter.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))
        elif self.kind == "plus":
            r = 5.0
            painter.drawLine(QPointF(cx - r, cy), QPointF(cx + r, cy))
            painter.drawLine(QPointF(cx, cy - r), QPointF(cx, cy + r))
        elif self.kind == "send":
            painter.drawLine(QPointF(cx, cy + 5.5), QPointF(cx, cy - 5.5))
            painter.drawLine(QPointF(cx - 4.5, cy - 1.0), QPointF(cx, cy - 5.5))
            painter.drawLine(QPointF(cx + 4.5, cy - 1.0), QPointF(cx, cy - 5.5))
        elif self.kind == "mic":
            painter.drawRoundedRect(QRectF(cx - 3.2, cy - 7.5, 6.4, 9.5), 3.2, 3.2)
            painter.drawArc(QRectF(cx - 6.0, cy - 4.5, 12.0, 10.0), 180 * 16, 180 * 16)
            painter.drawLine(QPointF(cx, cy + 5.5), QPointF(cx, cy + 8.5))
            painter.drawLine(QPointF(cx - 3.5, cy + 8.5), QPointF(cx + 3.5, cy + 8.5))


class StatusIndicator(QWidget):
    """Subjudul status dengan titik warna (hijau/kuning/merah) dan chevron."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._status = "Connecting..."
        self._dot_color = QColor(THEME["status_connecting"])
        self.setFixedHeight(18)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._dot_spacer = QWidget()
        self._dot_spacer.setFixedSize(10, 14)

        self._label = QLabel(self._status)
        self._label.setStyleSheet(
            f"font-size: 11px; color: {THEME['text_secondary']}; border: none; background: transparent;"
        )

        self._chevron_spacer = QWidget()
        self._chevron_spacer.setFixedSize(10, 14)

        layout.addWidget(self._dot_spacer)
        layout.addWidget(self._label)
        layout.addWidget(self._chevron_spacer)
        layout.addStretch()

    def set_status(self, status: str) -> None:
        self._status = status
        self._label.setText(status)
        if status == "Connected":
            self._dot_color = QColor(THEME["status_connected"])
        elif status == "Disconnected":
            self._dot_color = QColor(THEME["status_disconnected"])
        else:
            self._dot_color = QColor(THEME["status_connecting"])
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        dot_pos = self._dot_spacer.pos()
        painter.setBrush(self._dot_color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QRectF(dot_pos.x() + 1, dot_pos.y() + 4, 7, 7))

        chev_pos = self._chevron_spacer.pos()
        pen = QPen(QColor(THEME["text_muted"]), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx = chev_pos.x() + 4.0
        cy = chev_pos.y() + 7.5
        painter.drawLine(QPointF(cx - 3, cy - 1.5), QPointF(cx, cy + 1.5))
        painter.drawLine(QPointF(cx, cy + 1.5), QPointF(cx + 3, cy - 1.5))


class ToolBubble(QFrame):
    """Bubble tool kecil monospace abu-biru yang bisa diciutkan/dibuka."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self._expanded = False
        first_line = text.splitlines()[0] if text else "tool"
        summary = first_line if len(first_line) <= 44 else first_line[:41] + "..."

        self.setStyleSheet(
            f"""
            QFrame {{
                background-color: {THEME['bg_tool_bubble']};
                border: 1px solid {THEME['border_tool_bubble']};
                border-radius: 12px;
            }}
            """
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(4)

        self._toggle_btn = QPushButton(f"▸ {summary}")
        self._toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._toggle_btn.setStyleSheet(
            f"""
            QPushButton {{
                background: transparent;
                border: none;
                color: {THEME['text_tool']};
                font-family: monospace;
                font-size: 11px;
                text-align: left;
                padding: 0;
            }}
            """
        )
        self._toggle_btn.clicked.connect(lambda: self._toggle(summary))

        self._detail_lbl = QLabel(text)
        self._detail_lbl.setWordWrap(True)
        self._detail_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._detail_lbl.setStyleSheet(
            f"color: {THEME['text_tool']}; font-family: monospace; font-size: 11px; border: none; background: transparent;"
        )
        self._detail_lbl.setVisible(False)

        layout.addWidget(self._toggle_btn)
        layout.addWidget(self._detail_lbl)

    def _toggle(self, summary: str) -> None:
        self._expanded = not self._expanded
        self._detail_lbl.setVisible(self._expanded)
        prefix = "▾" if self._expanded else "▸"
        self._toggle_btn.setText(f"{prefix} {summary}")


class TypingIndicator(QWidget):
    """Indikator mengetik tiga titik saat model memproses atau memanggil tool."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._step = 0
        self.setFixedSize(64, 34)
        self._timer = QTimer(self)
        self._timer.setInterval(260)
        self._timer.timeout.connect(self._advance)
        self.setVisible(False)

    def set_active(self, active: bool) -> None:
        self.setVisible(active)
        if active:
            self._timer.start()
        else:
            self._timer.stop()

    def _advance(self) -> None:
        self._step = (self._step + 1) % 3
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor(THEME["bg_mentor_bubble"]))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0, 0, self.width(), self.height()), 16, 16)

        for i in range(3):
            alpha = 230 if i == self._step else 95
            painter.setBrush(QColor(229, 231, 235, alpha))
            x = 15 + i * 14
            y = 14 if i == self._step else 15
            painter.drawEllipse(QRectF(x, y, 6, 6))


class MascotBubble(QWidget):
    """Maskot docked 72px di tepi kanan layar."""

    clicked = pyqtSignal()

    def __init__(self, size: int = 72, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drag_offset: QPoint | None = None
        self._press_global: QPoint | None = None

    def paintEvent(self, _event):
        painter = QPainter(self)
        _draw_mascot(painter, self._size)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            handle = self.window().windowHandle()
            if handle is not None and handle.startSystemMove():
                self._drag_offset = None
            else:
                self._drag_offset = self._press_global - self.window().pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            moved = (
                (event.globalPosition().toPoint() - self._press_global).manhattanLength()
                if self._press_global is not None
                else 0
            )
            self._drag_offset = None
            self._press_global = None
            if moved < 6:
                self.clicked.emit()
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(_dark_menu_style())
        open_act = menu.addAction("Buka panel")
        quit_act = menu.addAction("Keluar")
        action = menu.exec(event.globalPos())
        win = self.window()
        if action == open_act and hasattr(win, "show_panel"):
            win.show_panel()
        elif action == quit_act:
            QApplication.quit()


def _dark_menu_style() -> str:
    return f"""
        QMenu {{
            background-color: {THEME['bg_panel']};
            color: {THEME['text_primary']};
            border: 1px solid {THEME['border_panel']};
            border-radius: 10px;
            padding: 6px;
        }}
        QMenu::item {{ padding: 6px 14px; border-radius: 6px; }}
        QMenu::item:selected {{ background-color: #2f2f35; }}
    """


def build_mascot_icon(size: int = 128) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    _draw_mascot(painter, size)
    painter.end()
    return QIcon(pixmap)


class MascotDock(QWidget):
    """Dock kanan berisi maskot 72px dan tombol '+' di bawahnya."""

    toggled = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.mascot = MascotBubble(size=72)
        self.mascot.clicked.connect(self.toggled.emit)

        self.plus_btn = IconButton("plus", size=28)
        self.plus_btn.setToolTip("Buka / Tutup Panel Mentor")
        self.plus_btn.clicked.connect(self.toggled.emit)

        layout.addWidget(self.mascot, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.plus_btn, alignment=Qt.AlignmentFlag.AlignHCenter)


class MicLevelBar(QWidget):
    """Bar level mic dengan indikator peak sederhana untuk mendeteksi device hening."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._level = 0.0
        self._peak = 0.0
        self._pct = (0, 0)
        self.setFixedHeight(5)
        self.setToolTip("Level mic: 0% (peak: 0%)")

    def set_levels(self, level: float, peak: float) -> None:
        level = max(0.0, min(1.0, level))
        peak = max(0.0, min(1.0, peak))
        pct = (int(level * 100), int(peak * 100))
        if pct == self._pct:  # hindari setToolTip + repaint untuk perubahan tak terlihat
            return
        self._pct = pct
        self._level, self._peak = level, peak
        self.setToolTip(f"Level mic: {pct[0]}% (peak: {pct[1]}%)")
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        painter.setBrush(QColor("#252529"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(0, 0, w, h), 2.5, 2.5)

        if self._level > 0.0:
            painter.setBrush(QColor(THEME["mascot_red"]))
            painter.drawRoundedRect(QRectF(0, 0, max(3.0, w * self._level), h), 2.5, 2.5)

        if self._peak > 0.02:
            px = min(w - 2.0, max(0.0, w * self._peak - 1.0))
            painter.setBrush(QColor("#f5d7cf"))
            painter.drawRect(QRectF(px, 0, 2.0, h))


class FloatingMentorWindow(QWidget):
    def __init__(self, worker: LiveSessionWorker, bridge: MentorBridge):
        super().__init__()
        self.worker = worker
        self.bridge = bridge
        self._pinned = True
        self._current_mentor_label: QLabel | None = None
        self._drag_pos: QPoint | None = None
        self._scroll_anim: QPropertyAnimation | None = None

        self._init_flags()
        self._build_ui()
        self._connect_signals()

    def _init_flags(self):
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def _build_ui(self):
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(16, 16, 12, 16)
        root_layout.setSpacing(12)

        self.drawer = QFrame()
        self.drawer.setFixedSize(THEME["panel_width"], THEME["panel_height"])
        self.drawer.setStyleSheet(
            f"""
            QFrame#mentorPanel {{
                background-color: {THEME['bg_panel']};
                border: 1px solid {THEME['border_panel']};
                border-radius: {THEME['panel_radius']}px;
                color: {THEME['text_primary']};
            }}
            """
        )
        self.drawer.setObjectName("mentorPanel")

        shadow = QGraphicsDropShadowEffect(self.drawer)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 150))
        self.drawer.setGraphicsEffect(shadow)

        drawer_layout = QVBoxLayout(self.drawer)
        drawer_layout.setContentsMargins(18, 16, 18, 14)
        drawer_layout.setSpacing(10)

        # Header
        header = QHBoxLayout()
        header.setSpacing(10)

        avatar = MascotAvatar(size=36)
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        title = QLabel("Repo Mentor")
        title.setStyleSheet(
            f"font-size: 15px; font-weight: 700; color: {THEME['text_primary']}; border: none; background: transparent;"
        )
        self.status_indicator = StatusIndicator()
        title_box.addWidget(title)
        title_box.addWidget(self.status_indicator)

        self.reconnect_btn = QPushButton("Reconnect")
        self.reconnect_btn.setFixedHeight(26)
        self.reconnect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reconnect_btn.setToolTip("Sambungkan ulang ke Gemini Live")
        self.reconnect_btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {THEME['error_bg']};
                color: {THEME['error_text']};
                border-radius: 10px;
                border: 1px solid {THEME['error_border']};
                padding: 0 10px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: #3f181c; }}
            """
        )
        self.reconnect_btn.clicked.connect(self._on_reconnect)
        self.reconnect_btn.setVisible(False)

        self.pin_btn = IconButton("pin", size=30)
        self.pin_btn.setToolTip("Toggle Always on Top")
        self.pin_btn.set_active(self._pinned)
        self.pin_btn.clicked.connect(self._toggle_pin)

        self.menu_btn = IconButton("menu", size=30)
        self.menu_btn.setToolTip("Menu")
        self.menu_btn.clicked.connect(self._open_menu)

        close_btn = IconButton("close", size=30)
        close_btn.setToolTip("Kecilkan ke maskot")
        close_btn.clicked.connect(self._toggle_drawer)

        header.addWidget(avatar)
        header.addLayout(title_box)
        header.addStretch()
        header.addWidget(self.reconnect_btn)
        header.addWidget(self.pin_btn)
        header.addWidget(self.menu_btn)
        header.addWidget(close_btn)
        drawer_layout.addLayout(header)

        # Error banner (lengkap, word-wrap)
        self.error_lbl = QLabel("")
        self.error_lbl.setWordWrap(True)
        self.error_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.error_lbl.setStyleSheet(
            f"""
            background-color: {THEME['error_bg']};
            color: {THEME['error_text']};
            border: 1px solid {THEME['error_border']};
            border-radius: 12px;
            padding: 8px 12px;
            font-size: 11px;
            """
        )
        self.error_lbl.setVisible(False)
        drawer_layout.addWidget(self.error_lbl)

        # Chat area
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            """
            QScrollArea { border: none; background: transparent; }
            QScrollBar:vertical { background: transparent; width: 6px; margin: 2px; }
            QScrollBar::handle:vertical { background: #38383e; border-radius: 3px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            """
        )
        self.chat_container = QWidget()
        self.chat_container.setStyleSheet("background: transparent;")
        self.chat_layout = QVBoxLayout(self.chat_container)
        self.chat_layout.setContentsMargins(2, 4, 4, 4)
        self.chat_layout.setSpacing(10)
        self.chat_layout.addStretch()

        self.typing_indicator = TypingIndicator()
        self.chat_layout.addWidget(self.typing_indicator, alignment=Qt.AlignmentFlag.AlignLeft)

        self.scroll.setWidget(self.chat_container)
        drawer_layout.addWidget(self.scroll, stretch=1)

        # Footer input pill + send button
        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        input_pill = QFrame()
        input_pill.setFixedHeight(48)
        input_pill.setObjectName("inputPill")
        input_pill.setStyleSheet(
            f"""
            QFrame#inputPill {{
                background-color: {THEME['bg_input_pill']};
                border: 1px solid {THEME['border_input_pill']};
                border-radius: 24px;
            }}
            """
        )
        pill_layout = QHBoxLayout(input_pill)
        pill_layout.setContentsMargins(16, 4, 6, 4)
        pill_layout.setSpacing(6)

        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("Tanya kode atau klik mic...")
        self.input_box.setStyleSheet(
            f"""
            QLineEdit {{
                background: transparent;
                border: none;
                color: {THEME['text_primary']};
                font-size: 13px;
            }}
            """
        )
        self.input_box.returnPressed.connect(self._on_send_text)

        self.mic_btn = IconButton("mic", size=34)
        self.mic_btn.setCheckable(True)
        self.mic_btn.setToolTip("Aktifkan / Matikan Mikrofon")
        self.mic_btn.clicked.connect(self._on_toggle_mic)

        pill_layout.addWidget(self.input_box, stretch=1)
        pill_layout.addWidget(self.mic_btn)

        send_btn = IconButton("send", size=44)
        send_btn.setToolTip("Kirim teks")
        send_btn.clicked.connect(self._on_send_text)

        input_row.addWidget(input_pill, stretch=1)
        input_row.addWidget(send_btn)
        drawer_layout.addLayout(input_row)

        self.mic_level_bar = MicLevelBar()
        drawer_layout.addWidget(self.mic_level_bar)

        mode_label = "half-duplex" if self.worker.half_duplex else "full-duplex"
        self.meta_lbl = QLabel(f"{self.worker.model} · {mode_label}")
        self.meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.meta_lbl.setStyleSheet(
            f"font-size: 11px; color: {THEME['text_muted']}; border: none; background: transparent;"
        )
        drawer_layout.addWidget(self.meta_lbl)

        self.dock = MascotDock()
        self.dock.toggled.connect(self._toggle_drawer)

        root_layout.addWidget(self.drawer)
        root_layout.addWidget(self.dock, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.add_bubble("mentor", f"Siap membedah {session_core.tools.REPO_ROOT.name}. Nyalakan mic atau ketik pertanyaan.")

    def _connect_signals(self):
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.error_occurred.connect(self._on_error_occurred)
        self.bridge.append_bubble.connect(self.add_bubble)
        self.bridge.stream_mentor_delta.connect(self._on_mentor_delta)
        self.bridge.mic_state_changed.connect(self._sync_mic_ui)
        self.bridge.mic_level_changed.connect(self._on_mic_level)
        self.bridge.typing_changed.connect(self._on_typing_changed)

    def _on_status_changed(self, status: str):
        self.status_indicator.set_status(status)
        self.reconnect_btn.setVisible(status == "Disconnected")
        if status == "Disconnected":
            self.typing_indicator.set_active(False)

    def _on_error_occurred(self, err: str):
        if err:
            self.error_lbl.setText(err)
            self.error_lbl.setVisible(True)
            self.typing_indicator.set_active(False)
        else:
            self.error_lbl.clear()
            self.error_lbl.setVisible(False)

    def _on_reconnect(self):
        self._on_error_occurred("")
        self.worker.start()

    def _on_mic_level(self, level: float, peak: float):
        self.mic_level_bar.set_levels(level, peak)

    def _on_typing_changed(self, active: bool):
        self.typing_indicator.set_active(active)
        if active:
            self._scroll_to_bottom()

    def _open_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(_dark_menu_style())
        reconnect_act = menu.addAction("Reconnect")

        mic_menu = menu.addMenu("Mikrofon")
        mic_menu.setStyleSheet(_dark_menu_style())
        mic_actions = {}
        try:
            devices = self.worker.list_input_devices()
        except Exception:
            devices = []
        if not devices:
            empty_act = mic_menu.addAction("(Tidak ada device input)")
            empty_act.setEnabled(False)
        else:
            for idx, name in devices:
                act = mic_menu.addAction(f"[{idx}] {name}")
                act.setCheckable(True)
                act.setChecked(idx == self.worker.active_device_index)
                mic_actions[act] = (idx, name)

        half_duplex_act = menu.addAction("Half-duplex")
        half_duplex_act.setCheckable(True)
        half_duplex_act.setChecked(self.worker.half_duplex)

        clear_act = menu.addAction("Bersihkan Chat")
        hide_act = menu.addAction("Sembunyikan ke maskot")
        menu.addSeparator()
        quit_act = menu.addAction("Keluar")
        action = menu.exec(self.menu_btn.mapToGlobal(QPoint(0, self.menu_btn.height() + 4)))
        if action in mic_actions:
            idx, name = mic_actions[action]
            self.worker.switch_input_device(idx, name)
        elif action == half_duplex_act:
            self.worker.set_half_duplex(half_duplex_act.isChecked())
            self._update_meta_label()
        elif action == reconnect_act:
            self._on_reconnect()
        elif action == clear_act:
            self._clear_chat()
        elif action == hide_act:
            self.hide_to_mascot()
        elif action == quit_act:
            QApplication.quit()

    def _update_meta_label(self):
        mode_label = "half-duplex" if self.worker.half_duplex else "full-duplex"
        self.meta_lbl.setText(f"{self.worker.model} · {mode_label}")

    def show_panel(self):
        self.drawer.setVisible(True)
        self.adjustSize()
        self.show()
        self.raise_()
        self.activateWindow()

    def hide_to_mascot(self):
        self.drawer.setVisible(False)
        self.adjustSize()

    def _clear_chat(self):
        self._current_mentor_label = None
        while self.chat_layout.count() > 2:
            item = self.chat_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def _toggle_pin(self):
        self._pinned = not self._pinned
        self.pin_btn.set_active(self._pinned)
        pos = self.pos()
        self._init_flags()
        self.move(pos)
        self.show()

    def _toggle_drawer(self):
        self.drawer.setVisible(not self.drawer.isVisible())
        self.adjustSize()

    def _on_toggle_mic(self):
        self.worker.set_mic_enabled(self.mic_btn.isChecked())

    def _sync_mic_ui(self, active: bool):
        self.mic_btn.setChecked(active)
        self.mic_btn.set_active(active)

    def _on_send_text(self):
        txt = self.input_box.text().strip()
        if not txt:
            return
        self.input_box.clear()
        self.worker.send_text_message(txt)

    def add_bubble(self, role: str, text: str):
        insert_idx = max(0, self.chat_layout.count() - 2)
        if role == "tool":
            bubble = ToolBubble(text)
            self.chat_layout.insertWidget(insert_idx, bubble, alignment=Qt.AlignmentFlag.AlignLeft)
            self._current_mentor_label = None
            self._scroll_to_bottom()
            return

        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        if role == "user":
            lbl.setStyleSheet(
                f"""
                background-color: {THEME['bg_user_bubble']};
                color: {THEME['text_primary']};
                border-radius: {THEME['bubble_radius']}px;
                padding: {THEME['bubble_padding']};
                font-size: {THEME['font_chat']};
                margin-left: 56px;
                """
            )
            align = Qt.AlignmentFlag.AlignRight
            self._current_mentor_label = None
        else:
            lbl.setStyleSheet(
                f"""
                background-color: {THEME['bg_mentor_bubble']};
                color: {THEME['text_primary']};
                border-radius: {THEME['bubble_radius']}px;
                padding: {THEME['bubble_padding']};
                font-size: {THEME['font_chat']};
                margin-right: 36px;
                """
            )
            align = Qt.AlignmentFlag.AlignLeft
            self._current_mentor_label = lbl

        self.chat_layout.insertWidget(insert_idx, lbl, alignment=align)
        self._scroll_to_bottom()

    def _on_mentor_delta(self, delta: str):
        if self._current_mentor_label is None:
            self.add_bubble("mentor", delta)
            return
        self._current_mentor_label.setText(self._current_mentor_label.text() + delta)
        self._scroll_to_bottom()

    def _scroll_to_bottom(self):
        QTimer.singleShot(15, self._animate_scroll_to_bottom)

    def _animate_scroll_to_bottom(self):
        bar = self.scroll.verticalScrollBar()
        target = bar.maximum()
        if bar.value() >= target:
            return
        if self._scroll_anim is not None:
            self._scroll_anim.stop()
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(140)
        anim.setStartValue(bar.value())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.start()
        self._scroll_anim = anim

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.windowHandle()
            if handle is not None and handle.startSystemMove():
                self._drag_pos = None
            else:
                self._drag_pos = event.globalPosition().toPoint() - self.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = None
        super().mouseReleaseEvent(event)


def _ensure_stdio() -> None:
    """Pastikan stdout/stderr aman saat dijalankan dari launcher tanpa terminal/TTY."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _notify_existing_instance(server_name: str) -> bool:
    """Jika instance sudah berjalan, kirim sinyal tampilkan panel dan kembalikan True."""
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
        help="Indeks atau potongan nama device mikrofon (case-insensitive, mis. 'Mic1')",
    )
    parser.add_argument(
        "--half-duplex",
        action="store_true",
        help="Bisukan pengiriman audio mic saat speaker sedang memutar untuk mencegah echo",
    )
    parser.add_argument(
        "--no-noise",
        action="store_true",
        help="Tekan pesan stderr ALSA/JACK saat mengakses perangkat audio",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Catat event interrupted, turn_complete, dan ukuran antrean output ke ~/.cache/voice-mentor.log",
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
        tray_icon.setToolTip("Repo Mentor")
        tray_menu = QMenu()
        tray_menu.setStyleSheet(_dark_menu_style())
        tray_open = tray_menu.addAction("Buka")
        tray_quit = tray_menu.addAction("Keluar")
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
    win.move(screen.right() - win.width() - 20, screen.top() + 50)
    win.show()

    # Pastikan Ctrl+C (SIGINT) dan SIGTERM menghentikan aplikasi dengan bersih
    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, lambda *_args: QTimer.singleShot(0, app.quit))
    sig_wakeup_timer = QTimer(app)
    sig_wakeup_timer.setInterval(1000)
    sig_wakeup_timer.timeout.connect(lambda: None)
    sig_wakeup_timer.start()

    def _cleanup():
        for _sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(_sig, signal.SIG_IGN)  # Ctrl+C berulang tidak memotong cleanup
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
