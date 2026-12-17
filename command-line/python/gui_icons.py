"""Ikon garis (gaya Lucide, grid 24, stroke 1.5) dan mascot vektor orisinal, semuanya inline tanpa aset di disk."""

from functools import lru_cache

from PyQt6.QtCore import QByteArray, QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PyQt6.QtSvg import QSvgRenderer

from gui_theme import color

ICON_STROKE = 1.5

# Isi <svg> per ikon (path gaya Lucide, viewBox 0 0 24 24).
_ICONS: dict[str, str] = {
    "x": '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    "plus": '<path d="M5 12h14"/><path d="M12 5v14"/>',
    "arrow-up": '<path d="m5 12 7-7 7 7"/><path d="M12 19V5"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "ellipsis": '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>',
    "mic": (
        '<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/>'
        '<path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" x2="12" y1="19" y2="22"/>'
    ),
    "square": '<rect width="14" height="14" x="5" y="5" rx="2"/>',
    "mic-off": (
        '<line x1="2" x2="22" y1="2" y2="22"/><path d="M18.89 13.23A7.12 7.12 0 0 0 19 12v-2"/>'
        '<path d="M5 10v2a7 7 0 0 0 12 5"/><path d="M15 9.34V5a3 3 0 0 0-5.68-1.33"/>'
        '<path d="M9 9v3a3 3 0 0 0 5.12 2.12"/><line x1="12" x2="12" y1="19" y2="22"/>'
    ),
    "pin": (
        '<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>'
    ),
    "settings": (
        '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/>'
        '<circle cx="12" cy="12" r="3"/>'
    ),
    "refresh": (
        '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/>'
        '<path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>'
    ),
    "trash": (
        '<path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/>'
        '<line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/>'
    ),
    "power": '<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.77.04"/>',
    "minimize": (
        '<polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/>'
        '<line x1="14" x2="21" y1="10" y2="3"/><line x1="3" x2="10" y1="21" y2="14"/>'
    ),
    "folder": '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>',
    "check": '<path d="M20 6 9 17l-5-5"/>',
    "copy": (
        '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/>'
        '<path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>'
    ),
}


def _qc_key(c: QColor) -> int:
    return c.rgba()


@lru_cache(maxsize=512)
def _icon_pixmap(name: str, size: int, rgba: int, dpr: float) -> QPixmap:
    c = QColor.fromRgba(rgba)
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{c.name()}" stroke-opacity="{c.alphaF():.3f}" stroke-width="{ICON_STROKE}" '
        f'stroke-linecap="round" stroke-linejoin="round">{_ICONS[name]}</svg>'
    )
    px = int(round(size * dpr))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, px, px))
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


def icon_pixmap(name: str, size: int, col: QColor, dpr: float = 1.0) -> QPixmap:
    """Pixmap ikon ter-cache per (nama, ukuran, warna, dpr)."""
    return _icon_pixmap(name, size, _qc_key(col), round(dpr, 2))


# --- Mascot -----------------------------------------------------------------

MASCOT_STATES = ("idle", "listening", "thinking", "speaking", "error")


def _body_path(r: QRectF) -> QPainterPath:
    def pt(x: float, y: float) -> QPointF:
        return QPointF(r.left() + x * r.width(), r.top() + y * r.height())

    p = QPainterPath()
    p.moveTo(pt(0.50, 0.08))
    p.cubicTo(pt(0.60, 0.08), pt(0.68, 0.20), pt(0.80, 0.44))
    p.cubicTo(pt(0.92, 0.64), pt(0.96, 0.72), pt(0.93, 0.81))
    p.cubicTo(pt(0.90, 0.91), pt(0.82, 0.94), pt(0.72, 0.94))
    p.lineTo(pt(0.28, 0.94))
    p.cubicTo(pt(0.18, 0.94), pt(0.10, 0.91), pt(0.07, 0.81))
    p.cubicTo(pt(0.04, 0.72), pt(0.08, 0.64), pt(0.20, 0.44))
    p.cubicTo(pt(0.32, 0.20), pt(0.40, 0.08), pt(0.50, 0.08))
    p.closeSubpath()
    return p


def draw_mascot(p: QPainter, rect: QRectF, state: str = "idle") -> None:
    """Gumdrop merah glossy dengan dua mata; ekspresi mengikuti state."""
    p.save()
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    w, h = rect.width(), rect.height()

    def pt(x: float, y: float) -> QPointF:
        return QPointF(rect.left() + x * w, rect.top() + y * h)

    # alas lembut agar terasa "duduk" di dock
    ground = QRadialGradient(pt(0.5, 0.95), w * 0.42)
    ground.setColorAt(0.0, QColor(0, 0, 0, 90))
    ground.setColorAt(1.0, QColor(0, 0, 0, 0))
    p.setBrush(ground)
    p.drawEllipse(QRectF(rect.left() + w * 0.08, rect.top() + h * 0.88, w * 0.84, h * 0.12))

    body = _body_path(rect)
    grad = QLinearGradient(pt(0.30, 0.10), pt(0.72, 1.0))
    grad.setColorAt(0.0, color("mascot_light"))
    grad.setColorAt(0.45, color("mascot_mid"))
    grad.setColorAt(1.0, color("mascot_dark"))
    p.setBrush(grad)
    p.drawPath(body)

    # cahaya pantul bawah (rim) + gloss atas
    rim = QRadialGradient(pt(0.5, 1.02), w * 0.5)
    rim.setColorAt(0.0, QColor(255, 140, 110, 70))
    rim.setColorAt(1.0, QColor(255, 140, 110, 0))
    p.setClipPath(body)
    p.setBrush(rim)
    p.drawEllipse(QRectF(rect.left(), rect.top() + h * 0.70, w, h * 0.40))
    gloss = QRadialGradient(pt(0.40, 0.34), w * 0.30)
    gloss.setColorAt(0.0, color("mascot_gloss"))
    gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.setBrush(gloss)
    p.drawEllipse(QRectF(rect.left() + w * 0.20, rect.top() + h * 0.18, w * 0.40, h * 0.34))
    p.setClipping(False)

    eye = color("mascot_eye")
    ink = color("mascot_ink")
    ew, eh, ey = w * 0.085, h * 0.15, 0.52
    gap = 0.12
    if state == "listening":
        eh, ey, gap = h * 0.19, 0.50, 0.125
    elif state == "thinking":
        ew, eh, ey = w * 0.075, h * 0.11, 0.47
    if state == "error":
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(ink, max(1.2, w * 0.03), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for sx in (-1, 1):
            cx = 0.5 + sx * gap
            p.drawLine(pt(cx - 0.05, 0.60), pt(cx + 0.05, 0.60))
    else:
        p.setBrush(eye)
        for sx in (-1, 1):
            cx = 0.5 + sx * gap
            p.drawRoundedRect(QRectF(rect.left() + cx * w - ew / 2, rect.top() + ey * h, ew, eh), ew / 2, ew / 2)
        if state == "speaking":
            p.setBrush(ink)
            p.drawEllipse(QRectF(rect.left() + w * 0.44, rect.top() + h * 0.74, w * 0.12, h * 0.07))
    p.restore()


def mascot_pixmap(size: int, state: str = "idle", dpr: float = 1.0) -> QPixmap:
    px = int(round(size * dpr))
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    draw_mascot(p, QRectF(0, 0, px, px), state)
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


def build_mascot_icon(size: int = 128) -> QIcon:
    """QIcon multi-ukuran @2x untuk tray dan ikon jendela."""
    icon = QIcon()
    for s in (16, 24, 32, 48, 64, size):
        icon.addPixmap(mascot_pixmap(s, "idle", 2.0))
    return icon
