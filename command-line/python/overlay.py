"""Transparent click-through overlay: status orb + short callouts (PyQt6).

Run separately: python overlay.py
Receives JSON lines over a Unix socket (see ide_bridge.OVERLAY_SOCKET):
  {"type":"status","state":"listening|working|idle"}
  {"type":"callout","text":"...","line":12,"end_line":20}
  {"type":"clear"}
"""

import json
import os
import signal
import sys

from PyQt6.QtCore import QRectF, Qt, QTimer, QVariantAnimation
from PyQt6.QtGui import QCursor, QFontMetricsF, QGuiApplication, QPainter, QPen
from PyQt6.QtNetwork import QLocalServer
from PyQt6.QtWidgets import QApplication, QWidget

import ide_bridge
from gui_theme import color, ui_font

CALLOUT_TTL_MS = 6000
FADE_MS = 200
MAX_CALLOUTS = 3
CARD_MAX_W = 420
STATE_COLORS = {"listening": "ok", "working": "warn", "idle": "text_secondary"}  # token names
STATE_LABELS = {"listening": "Listening", "working": "Working", "idle": "Idle"}


class Overlay(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._follow_screen()
        self.state = "idle"
        self.pill_visible = True
        self.callouts: list[dict] = []  # {"text": str, "alpha": float}
        self._buffers: dict = {}

    def _follow_screen(self) -> None:
        """Follow the monitor under the cursor (multi-monitor); no timer, only when a message arrives."""
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if self.geometry() != screen.geometry():
            self.setGeometry(screen.geometry())

    def _fade(self, item: dict, end: float, on_done=None) -> None:
        anim = QVariantAnimation(self)
        anim.setDuration(FADE_MS)
        anim.setStartValue(item["alpha"])
        anim.setEndValue(end)

        def _on(v) -> None:
            item["alpha"] = float(v)
            self.update()

        anim.valueChanged.connect(_on)
        if on_done is not None:
            anim.finished.connect(on_done)
        anim.finished.connect(anim.deleteLater)
        anim.start()

    def apply(self, msg: dict) -> None:
        self._follow_screen()
        kind = msg.get("type")
        if kind == "status":
            state = str(msg.get("state"))
            self.state = state if state in STATE_COLORS else "idle"
        elif kind == "pill":
            self.pill_visible = bool(msg.get("visible", True))
        elif kind == "callout":
            text = ide_bridge.clamp_label(msg.get("text", ""))
            line = msg.get("line")
            if line:
                end = msg.get("end_line")
                text += f"  (L{line}-{end})" if end and end != line else f"  (L{line})"
            if text:
                item = {"text": text, "alpha": 0.0}
                self.callouts = (self.callouts + [item])[-MAX_CALLOUTS:]
                self._fade(item, 1.0)
                QTimer.singleShot(CALLOUT_TTL_MS, lambda it=item: self._expire(it))
        elif kind == "clear":
            self.callouts = []
        self.update()

    def _expire(self, item: dict) -> None:
        if item in self.callouts:
            self._fade(item, 0.0, lambda: self._remove(item))

    def _remove(self, item: dict) -> None:
        if item in self.callouts:
            self.callouts.remove(item)
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(ui_font(13))
        fm = QFontMetricsF(p.font())
        # Status pill at the top center (hidden while the panel is open); width follows the text
        label = STATE_LABELS[self.state]
        pill_w = 16 + 10 + 8 + fm.horizontalAdvance(label) + 18
        if self.pill_visible:
            pill = QRectF((self.width() - pill_w) / 2, 14, pill_w, 34)
            p.setBrush(color("panel"))
            p.setPen(QPen(color("border_strong"), 1.0))
            p.drawRoundedRect(pill, 17, 17)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color(STATE_COLORS[self.state]))
            p.drawEllipse(QRectF(pill.left() + 16, pill.center().y() - 5, 10, 10))
            p.setPen(color("text"))
            p.drawText(QRectF(pill.left() + 34, pill.top(), pill_w - 34, pill.height()), Qt.AlignmentFlag.AlignVCenter, label)
        # Callout cards on the right; text is elided when too long
        y = 70.0
        for item in self.callouts:
            text = fm.elidedText(item["text"], Qt.TextElideMode.ElideRight, CARD_MAX_W - 32)
            width = 32 + fm.horizontalAdvance(text)
            card = QRectF(self.width() - width - 24, y, width, 36)
            p.setOpacity(item["alpha"])
            p.setBrush(color("panel"))
            p.setPen(QPen(color("border_strong"), 1.0))
            p.drawRoundedRect(card, 12, 12)
            p.setPen(color("text"))
            p.drawText(card.adjusted(16, 0, -16, 0), Qt.AlignmentFlag.AlignVCenter, text)
            y += 44
        p.setOpacity(1.0)


def main() -> int:
    app = QApplication(sys.argv)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    overlay = Overlay()
    server = QLocalServer()
    QLocalServer.removeServer(ide_bridge.OVERLAY_SOCKET)
    if not server.listen(ide_bridge.OVERLAY_SOCKET):
        print(f"Failed to listen on {ide_bridge.OVERLAY_SOCKET}", file=sys.stderr)
        return 1
    os.chmod(ide_bridge.OVERLAY_SOCKET, 0o600)

    def on_connection() -> None:
        while (conn := server.nextPendingConnection()) is not None:
            conn.readyRead.connect(lambda c=conn: read(c))
            conn.disconnected.connect(lambda c=conn: read(c))

    def read(conn) -> None:
        buf = overlay._buffers.get(conn, b"") + bytes(conn.readAll())
        *lines, rest = buf.split(b"\n")
        overlay._buffers[conn] = rest
        for raw in lines:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if isinstance(msg, dict):
                overlay.apply(msg)

    server.newConnection.connect(on_connection)
    overlay.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
