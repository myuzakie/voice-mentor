"""Design tokens, UI strings, fonts and shadow cache for the Voice Mentor GUI.

All colors and visual sizes live here; other GUI modules must not write their own hex values.
Alpha colors use the Qt "#AARRGGBB" format.
"""

from typing import Any

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QFont, QFontDatabase, QPainter, QPixmap

TOKENS: dict[str, str] = {
    "panel": "#0D0D0D",
    "surface": "#1A1A1A",
    "surface_hover": "#222222",
    "bubble_assistant": "#1E1E1E",
    "bubble_user": "#2A2A2A",
    "code_bg": "#141414",
    "border": "#0FFFFFFF",  # rgba(255,255,255,0.06)
    "border_strong": "#1FFFFFFF",
    "hover": "#14FFFFFF",
    "pressed": "#24FFFFFF",
    "text": "#E6E6E6",
    "text_secondary": "#8A8A8A",
    "text_placeholder": "#6B6B6B",
    "on_accent": "#FFFFFF",
    "accent": "#E5533D",
    "accent_soft": "#33E5533D",
    "ok": "#34C759",
    "warn": "#F5B83D",
    "danger": "#F0524F",
    "danger_bg": "#24F0524F",
    "shadow": "#B3000000",
    "mascot_light": "#FF8A6B",
    "mascot_mid": "#E5533D",
    "mascot_dark": "#A8321F",
    "mascot_eye": "#FFF4F0",
    "mascot_ink": "#5A1A10",
    "mascot_gloss": "#66FFFFFF",
}

METRICS: dict[str, Any] = {
    "panel_w": 400,
    "panel_h": 600,
    "panel_radius": 24,
    "bubble_radius": 20,
    "bubble_pad_x": 16,
    "bubble_pad_y": 12,
    "bubble_max_ratio": 0.85,
    "shadow": 32,  # shadow margin; must be >= blur + offset
    "shadow_blur": 24,
    "shadow_dy": 6,
    "dock_w": 80,
    "dock_gap": 10,
    "font_body": 13,
    "font_caption": 11,
    "font_footer": 12,
    "level_fps_ms": 33,  # ~30 fps cap for the RMS mic ring
    "font_title": 15,
    "anim_morph_ms": 280,
    "anim_bubble_ms": 140,
    "snap_px": 32,  # maximum distance to the screen edge for the window to snap
    "snap_ms": 180,
    "anim_hover_ms": 120,
    "pulse_ms": 1200,
}

from gui_strings import STATUS_LABEL, STR, TOOL_ACTIVITY, TOOL_ACTIVITY_FULL  # noqa: E402,F401

_FONT_PREFERENCE = ("Inter", "Geist", "Noto Sans", "Ubuntu", "Cantarell", "DejaVu Sans")
_font_family: str | None = None


def color(name: str) -> QColor:
    return QColor(TOKENS[name])


def css(name: str) -> str:
    """Token -> QSS rgba() string (QSS does not understand #AARRGGBB)."""
    c = color(name)
    return f"rgba({c.red()},{c.green()},{c.blue()},{c.alpha()})"


def mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
        round(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


def font_family() -> str:
    global _font_family
    if _font_family is None:
        families = set(QFontDatabase.families())
        _font_family = next((f for f in _FONT_PREFERENCE if f in families), "")
        if not _font_family:
            _font_family = QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont).family()
    return _font_family


def ui_font(px: int = 13, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    f = QFont(font_family())
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def mono_font(px: int = 12) -> QFont:
    f = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    f.setPixelSize(px)
    return f


_shadow_cache: dict[tuple, QPixmap] = {}


def shadow_pixmap(w: int, h: int, radius: int, dpr: float) -> QPixmap:
    """Soft shadow for a w x h box (inside the METRICS['shadow'] margin); drawn once, then cached."""
    key = (w, h, radius, round(dpr, 2))
    pm = _shadow_cache.get(key)
    if pm is not None:
        return pm
    m = METRICS["shadow"]
    blur = METRICS["shadow_blur"]
    dy = METRICS["shadow_dy"]
    pm = QPixmap(round((w + 2 * m) * dpr), round((h + 2 * m) * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    base = color("shadow")
    steps = blur
    for i in range(steps):
        spread = blur * (1 - i / steps)  # outside -> in
        c = QColor(base)
        c.setAlphaF(base.alphaF() * (1.0 / steps) * 1.6 * (i / steps + 0.15))
        p.setBrush(c)
        p.drawRoundedRect(
            QRectF(m - spread, m - spread + dy, w + 2 * spread, h + 2 * spread),
            radius + spread,
            radius + spread,
        )
    p.end()
    if len(_shadow_cache) > 8:
        _shadow_cache.clear()
    _shadow_cache[key] = pm
    return pm


def build_qss() -> str:
    """Global QSS for the remaining standard widgets (input, scrollbar, tooltip)."""
    return f"""
    QLineEdit {{
        background: transparent; border: none; color: {css('text')};
        selection-background-color: {css('accent_soft')}; selection-color: {css('text')};
        font-size: {METRICS['font_body']}px;
    }}
    QScrollArea {{ border: none; background: transparent; }}
    #qt_scrollarea_viewport {{ background: transparent; }}
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 4px 2px; }}
    QScrollBar::handle:vertical {{ background: {css('border_strong')}; border-radius: 2px; min-height: 28px; }}
    QScrollBar::handle:vertical:hover {{ background: {css('text_placeholder')}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QToolTip {{
        background-color: {css('surface')}; color: {css('text')};
        border: 1px solid {css('border_strong')}; border-radius: 8px; padding: 4px 8px;
        font-size: {METRICS['font_caption']}px;
    }}
    QLabel#errorBanner {{
        background: transparent; color: {css('danger')}; border: none;
        font-size: {METRICS['font_caption']}px;
    }}
    QWidget#errorBar {{
        background-color: {css('danger_bg')}; border-radius: 14px;
    }}
    QPushButton#reconnect {{
        background-color: {css('danger_bg')}; color: {css('danger')};
        border: none; border-radius: 12px; padding: 0 12px;
        font-size: {METRICS['font_caption']}px; font-weight: 600;
    }}
    QPushButton#reconnect:hover {{ background-color: {css('pressed')}; }}
    QPushButton#reconnect:focus {{ border: 1px solid {css('danger')}; }}
    QLabel#transcript {{
        background: transparent; color: {css('text_secondary')}; border: none;
        font-size: {METRICS['font_body']}px;
    }}
    """


def menu_qss() -> str:
    """QSS for the system tray QMenu (the only QMenu left; other menus use PopoverMenu)."""
    return f"""
    QMenu {{ background-color: {css('panel')}; color: {css('text')};
             border: 1px solid {css('border_strong')}; border-radius: 10px; padding: 6px; }}
    QMenu::item {{ padding: 6px 18px; border-radius: 6px; }}
    QMenu::item:selected {{ background-color: {css('hover')}; }}
    """
