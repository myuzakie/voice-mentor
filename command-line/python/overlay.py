"""Overlay transparan click-through: status orb + callout singkat (PyQt6).

Jalankan terpisah: python overlay.py
Menerima JSON-lines lewat Unix socket (lihat ide_bridge.OVERLAY_SOCKET):
  {"type":"status","state":"listening|working|idle"}
  {"type":"callout","text":"...","line":12,"end_line":20}
  {"type":"clear"}
"""

import json
import os
import signal
import sys

from PyQt6.QtCore import QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter
from PyQt6.QtNetwork import QLocalServer
from PyQt6.QtWidgets import QApplication, QWidget

import ide_bridge

CALLOUT_TTL_MS = 6000
STATE_COLORS = {"listening": "#22c55e", "working": "#eab308", "idle": "#64748b"}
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
        screen = QApplication.primaryScreen().geometry()
        self.setGeometry(screen)
        self.state = "idle"
        self.callouts: list[str] = []
        self._buffers: dict = {}

    def apply(self, msg: dict) -> None:
        kind = msg.get("type")
        if kind == "status":
            self.state = msg.get("state") if msg.get("state") in STATE_COLORS else "idle"
        elif kind == "callout":
            text = ide_bridge.clamp_label(msg.get("text", ""))
            line = msg.get("line")
            if line:
                end = msg.get("end_line")
                text += f"  (L{line}-{end})" if end and end != line else f"  (L{line})"
            if text:
                self.callouts = (self.callouts + [text])[-3:]
                QTimer.singleShot(CALLOUT_TTL_MS, lambda t=text: self._expire(t))
        elif kind == "clear":
            self.callouts = []
        self.update()

    def _expire(self, text: str) -> None:
        if text in self.callouts:
            self.callouts.remove(text)
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont("Sans", 11)
        p.setFont(font)
        # Orb/pill status di tengah atas layar
        label = STATE_LABELS[self.state]
        pill = QRectF(self.width() / 2 - 70, 12, 140, 34)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 220))
        p.drawRoundedRect(pill, 17, 17)
        p.setBrush(QColor(STATE_COLORS[self.state]))
        p.drawEllipse(QRectF(pill.left() + 14, pill.top() + 11, 12, 12))
        p.setPen(QColor("white"))
        p.drawText(
            QRectF(pill.left() + 32, pill.top(), 100, 34),
            Qt.AlignmentFlag.AlignVCenter,
            label,
        )
        # Callout card di sisi kanan
        y = 70.0
        for text in self.callouts:
            width = min(420, 16 + p.fontMetrics().horizontalAdvance(text) + 16)
            card = QRectF(self.width() - width - 24, y, width, 36)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(30, 41, 59, 235))
            p.drawRoundedRect(card, 10, 10)
            p.setPen(QColor("#fde68a"))
            p.drawText(card.adjusted(14, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, text)
            y += 44


def main() -> int:
    app = QApplication(sys.argv)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    overlay = Overlay()
    server = QLocalServer()
    QLocalServer.removeServer(ide_bridge.OVERLAY_SOCKET)
    if not server.listen(ide_bridge.OVERLAY_SOCKET):
        print(f"Gagal listen di {ide_bridge.OVERLAY_SOCKET}", file=sys.stderr)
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
