"""Voice Mentor GUI widgets: icon button, chat, input pill, dock, popover and morph overlay.

Presentation only: no session/audio logic. Animations start when needed and stop completely
afterwards (no timers while idle).
"""

import math
import time
from typing import Any

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRegion,
    QTextBlockFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextOption,
)
from PyQt6.QtWidgets import (
    QAbstractButton,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from gui_icons import draw_mascot, icon_pixmap
from gui_theme import (
    METRICS,
    STATUS_LABEL,
    STR,
    color,
    mix,
    mono_font,
    shadow_pixmap,
    ui_font,
)

HOVER_MS = METRICS["anim_hover_ms"]


def snapshot(widget: QWidget) -> QPixmap:
    """Render a widget to a transparent pixmap (grab() fills the palette background and breaks the shadow alpha)."""
    dpr = widget.devicePixelRatioF()
    pm = QPixmap(round(widget.width() * dpr), round(widget.height() * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    widget.render(pm, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return pm


def start_window_drag(widget: QWidget, event) -> bool:
    """Drag the parent window through the compositor; True if handled. The caller does the manual fallback."""
    handle = widget.window().windowHandle()
    return bool(event.button() == Qt.MouseButton.LeftButton and handle is not None and handle.startSystemMove())


# --- Icon button -------------------------------------------------------------


class IconButton(QAbstractButton):
    """Vector icon button with normal/hover/pressed/disabled/keyboard-focus states.

    variant: "ghost" (transparent), "round" (surface circle), "danger", "send" (grey -> accent when active), "mic".
    The "mic" variant has a mode: "off" | "listening" (ring follows RMS) | "speaking" (stop button).
    """

    def __init__(self, icon: str, size: int = 32, variant: str = "ghost", icon_px: int = 18, parent: QWidget | None = None):
        super().__init__(parent)
        self._icon = icon
        self._variant = variant
        self._icon_px = icon_px
        self._active = False
        self._hover = 0.0
        self._kbd_focus = False
        self._mode = "off"
        self._level = 0.0  # 0..1, already smoothed
        self._level_pct = -1
        self._level_t = 0.0
        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(HOVER_MS)
        self._hover_anim.valueChanged.connect(self._on_hover_value)
        self._level_anim = QVariantAnimation(self)
        self._level_anim.setDuration(90)
        self._level_anim.valueChanged.connect(self._on_level_value)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        if variant == "mic":
            self.setCheckable(True)
            self.toggled.connect(self._on_mic_toggled)

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self.update()

    def set_icon(self, name: str) -> None:
        if name != self._icon:
            self._icon = name
            self.update()

    def _is_on(self) -> bool:
        return self.isChecked() if self._variant == "mic" else self._active

    # --- mic: mode & RMS level (no timer; only a 90 ms animation per level update) ---
    def set_mic_mode(self, mode: str) -> None:
        if mode != self._mode:
            self._mode = mode
            self.set_icon({"speaking": "square", "listening": "mic"}.get(mode, "mic-off"))
            if mode != "listening":
                self._set_level_now(0.0)
            self.update()

    def nextCheckState(self) -> None:
        if self._mode != "speaking":  # while the tutor speaks, a click means stop, not mic toggle
            super().nextCheckState()

    def set_level(self, level: float) -> None:
        """The ring follows the real RMS; capped at ~30 fps and only when the visible percent changes."""
        if self._mode != "listening":
            return
        pct = int(max(0.0, min(1.0, level)) * 100)
        now = time.monotonic()
        if pct == self._level_pct or (now - self._level_t) * 1000 < METRICS["level_fps_ms"]:
            return
        self._level_pct, self._level_t = pct, now
        self._level_anim.stop()
        self._level_anim.setStartValue(self._level)
        self._level_anim.setEndValue(min(1.0, (pct / 100.0) ** 0.5))  # square root: normal speech is clearly visible
        self._level_anim.start()

    def _set_level_now(self, v: float) -> None:
        self._level_anim.stop()
        self._level, self._level_pct = v, -1
        self.update()

    def _on_level_value(self, v) -> None:
        self._level = float(v)
        self.update()

    def _on_mic_toggled(self, _on: bool) -> None:
        self._set_level_now(0.0)

    def animating(self) -> bool:
        return self._level_anim.state() == QVariantAnimation.State.Running or (
            self._hover_anim.state() == QVariantAnimation.State.Running
        )

    # --- hover ---
    def _on_hover_value(self, v) -> None:
        self._hover = float(v)
        self.update()

    def _animate_hover(self, to: float) -> None:
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover)
        self._hover_anim.setEndValue(to)
        self._hover_anim.start()

    def enterEvent(self, event) -> None:
        self._animate_hover(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._animate_hover(0.0)
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        self._kbd_focus = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        )
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:
        self._kbd_focus = False
        self.update()
        super().focusOutEvent(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.EnabledChange:
            self.setCursor(
                Qt.CursorShape.PointingHandCursor if self.isEnabled() else Qt.CursorShape.ArrowCursor
            )
        super().changeEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        enabled = self.isEnabled()
        pressed = self.isDown()
        on = self._is_on()
        hv = self._hover if enabled else 0.0
        mic = self._variant == "mic"
        core_d = min(w, h) - (8.0 if mic else 0.0)
        core = QRectF((w - core_d) / 2, (h - core_d) / 2, core_d, core_d)

        bg = QColor(0, 0, 0, 0)
        fg = mix(color("text_secondary"), color("text"), hv)
        border: QColor | None = None
        v = self._variant
        if v == "ghost":
            bg = mix(QColor(0, 0, 0, 0), color("hover"), hv)
            if on:
                fg = color("text")
                bg = mix(color("hover"), color("pressed"), hv)
            if pressed:
                bg = color("pressed")
        elif v == "round":
            bg = mix(color("surface"), color("surface_hover"), hv)
            border = color("border_strong")
            if pressed:
                bg = color("pressed")
        elif v == "danger":
            fg = color("danger")
            bg = mix(QColor(0, 0, 0, 0), color("danger_bg"), hv)
            if pressed:
                bg = color("danger_bg")
        elif v == "send":
            if enabled:
                bg = mix(color("accent"), color("accent").lighter(112), hv)
                fg = color("on_accent")
                if pressed:
                    bg = color("accent").darker(112)
            else:
                bg = color("bubble_user")
                fg = color("text_placeholder")
        elif mic:
            if self._mode in ("listening", "speaking"):
                ring = QColor(color("accent"))
                lvl = self._level if self._mode == "listening" else 0.0
                ring.setAlphaF(0.16 + 0.40 * lvl)
                d = core_d + (min(w, h) - core_d) * (0.25 + 0.75 * lvl)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(ring)
                p.drawEllipse(QRectF((w - d) / 2, (h - d) / 2, d, d))
                bg = mix(color("accent"), color("accent").lighter(110), hv)
                fg = color("on_accent")
                if pressed:
                    bg = color("accent").darker(112)
            else:
                bg = mix(color("surface"), color("surface_hover"), hv)
                border = color("border_strong")
                if pressed:
                    bg = color("pressed")
        if not enabled and v != "send":
            fg = color("text_placeholder")

        if bg.alpha() > 0:
            p.setPen(QPen(border, 1.0) if border else QPen(Qt.PenStyle.NoPen))
            p.setBrush(bg)
            p.drawEllipse(core.adjusted(0.5, 0.5, -0.5, -0.5))
        if self._kbd_focus:
            focus = QColor(color("accent"))
            focus.setAlphaF(0.6)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(focus, 1.0))
            p.drawEllipse(QRectF(0.5, 0.5, w - 1.0, h - 1.0))

        dpr = self.devicePixelRatioF()
        pm = icon_pixmap(self._icon, self._icon_px, fg, dpr)
        p.drawPixmap(QPointF((w - self._icon_px) / 2, (h - self._icon_px) / 2), pm)


# --- Mascot ---------------------------------------------------------------------


class MascotView(QWidget):
    """Static mascot with states; optional click/drag (used in the dock)."""

    clicked = pyqtSignal()  # pyright: ignore[reportCallIssue]

    def __init__(self, size: int = 36, interactive: bool = False, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._state = "idle"
        self._interactive = interactive
        self._press_global: QPoint | None = None
        self._drag_offset: QPoint | None = None
        self.setFixedSize(size, size)
        if interactive:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        draw_mascot(p, QRectF(self.rect()), self._state)

    def mousePressEvent(self, event) -> None:
        if self._interactive and event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            if not start_window_drag(self, event):
                self._drag_offset = self._press_global - self.window().pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._interactive and event.button() == Qt.MouseButton.LeftButton:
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


# --- Status -----------------------------------------------------------------------


class StatusIndicator(QWidget):
    """Status subtitle: dot + text + chevron. Clickable (opens connection settings)."""

    clicked = pyqtSignal()  # pyright: ignore[reportCallIssue]
    MAX_W = 184  # so it does not hit the header buttons; the rest is elided (ElideRight)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._status = "Connecting..."
        self._detail = ""
        self._kbd_focus = False
        self._hover = False
        self._pulse_timer: QTimer | None = None
        self._t0 = time.monotonic()
        self.setFixedHeight(18)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setToolTip(STR["tip_status"])
        self._refit()

    def _label(self) -> str:
        base = STATUS_LABEL.get(self._status, self._status)
        return f"{base} · {self._detail}" if self._detail and self._status == "Connected" else base

    def set_detail(self, detail: str) -> None:
        """Unified header status: 'Connected · Listening' and so on."""
        if detail != self._detail:
            self._detail = detail
            self._refit()
            self.update()

    def _refit(self) -> None:
        fm = QFontMetricsF(ui_font(METRICS["font_caption"]))
        self.setFixedWidth(min(self.MAX_W, math.ceil(14 + fm.horizontalAdvance(self._label()) + 6 + 12 + 2) + 2))
        self.setToolTip(f"{self._label()}\n{STR['tip_status']}")  # full label when elided

    def set_status(self, status: str) -> None:
        self._status = status
        self._refit()
        connecting = status not in ("Connected", "Disconnected")
        if connecting:
            if self._pulse_timer is None:
                self._pulse_timer = QTimer(self)
                self._pulse_timer.setInterval(50)
                self._pulse_timer.timeout.connect(self.update)
            self._t0 = time.monotonic()
            self._pulse_timer.start()
        elif self._pulse_timer is not None:
            self._pulse_timer.stop()
        self.update()

    def pulse_running(self) -> bool:
        return self._pulse_timer is not None and self._pulse_timer.isActive()

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        self._kbd_focus = event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason)
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:
        self._kbd_focus = False
        self.update()
        super().focusOutEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._status == "Connected":
            dot = color("ok")
        elif self._status == "Disconnected":
            dot = color("danger")
        else:
            dot = QColor(color("warn"))
            dot.setAlphaF(0.45 + 0.55 * (0.5 + 0.5 * math.sin((time.monotonic() - self._t0) * 2 * math.pi / 1.0)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot)
        p.drawEllipse(QRectF(1, self.height() / 2 - 3.5, 7, 7))
        fg = color("text") if self._hover else color("text_secondary")
        p.setFont(ui_font(METRICS["font_caption"]))
        p.setPen(fg)
        label = QFontMetricsF(p.font()).elidedText(self._label(), Qt.TextElideMode.ElideRight, self.width() - 14 - 6 - 12 - 2)
        tw = QFontMetricsF(p.font()).horizontalAdvance(label)
        p.drawText(QRectF(14, 0, tw + 2, self.height()), Qt.AlignmentFlag.AlignVCenter, label)
        p.drawPixmap(QPointF(14 + tw + 6, (self.height() - 12) / 2), icon_pixmap("chevron-down", 12, fg, self.devicePixelRatioF()))
        if self._kbd_focus:
            focus = QColor(color("accent"))
            focus.setAlphaF(0.6)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(focus, 1.0))
            p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)


# --- Chat --------------------------------------------------------------------------

GUTTER = 8  # space above each item for the 8px rise animation


def _enter_animation(item: Any) -> None:
    """Fade + 8px rise over 180 ms; stops by itself."""
    anim = QVariantAnimation(item)
    anim.setDuration(METRICS["anim_bubble_ms"])
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _on(v) -> None:
        item._enter = float(v)
        item.update()

    item._enter = 0.0
    anim.valueChanged.connect(_on)
    anim.start(QVariantAnimation.DeletionPolicy.DeleteWhenStopped)


class ChatBubble(QWidget):
    """Text bubble: markdown + monospace code blocks for the mentor, plain text for the user."""

    size_changed = pyqtSignal()  # pyright: ignore[reportCallIssue]

    def __init__(self, role: str, text: str, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.role = role
        self._enter = 1.0
        self._text = ""
        self._code_groups: list[tuple[int, int]] = []
        self._code_texts: list[str] = []
        self._copied = -1
        self._measure_cache: tuple[int, QSize] | None = None
        self.setMouseTracking(True)
        self._doc = QTextDocument(self)
        self._doc.setDocumentMargin(0)
        self._doc.setDefaultFont(ui_font(METRICS["font_body"]))
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self._doc.setDefaultTextOption(opt)
        self.set_text(text)

    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        self._text = text
        self._measure_cache = None
        if self.role == "user":
            self._doc.setPlainText(text)
            self._code_groups = []
        else:
            self._doc.setMarkdown(text)
            self._code_groups = self._style_blocks()
        self._code_texts = [
            "\n".join(self._doc.findBlockByNumber(k).text() for k in range(a, b + 1)) for a, b in self._code_groups
        ]

    def _style_blocks(self) -> list[tuple[int, int]]:
        """Line height 1.5, wrap code blocks, indent; return the code block groups in order (index, index)."""
        groups: list[tuple[int, int]] = []
        mono = mono_font(METRICS["font_body"] - 1)
        fence = QTextFormat.Property.BlockCodeFence
        cur = QTextCursor(self._doc)
        block = self._doc.begin()
        run_start = -1
        idx = 0
        last_code = -1
        while block.isValid():
            is_code = block.blockFormat().hasProperty(fence)
            cur.setPosition(block.position())
            bf = QTextBlockFormat()
            bf.setLineHeight(135.0 if is_code else 150.0, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            if is_code:
                bf.setNonBreakableLines(False)
                bf.setLeftMargin(12)
                bf.setRightMargin(12)
                prev_code = idx - 1 == last_code
                if not prev_code:
                    bf.setTopMargin(10)
                    run_start = idx
                last_code = idx
            else:
                if idx - 1 == last_code and last_code >= 0:
                    groups.append((run_start, last_code))
            cur.mergeBlockFormat(bf)
            if is_code:
                cf = cur.charFormat()
                cf.setFont(mono)
                cur.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
                cur.mergeCharFormat(cf)
            block = block.next()
            idx += 1
        if last_code == idx - 1 and last_code >= 0:
            groups.append((run_start, last_code))
        # bottom margin for the last code block of each group
        for _, end in groups:
            b = self._doc.findBlockByNumber(end)
            cur.setPosition(b.position())
            bf = QTextBlockFormat()
            bf.setBottomMargin(10)
            cur.mergeBlockFormat(bf)
        return groups

    def measure(self, max_w: int) -> QSize:
        if self._measure_cache is not None and self._measure_cache[0] == max_w:
            return self._measure_cache[1]
        padx, pady = METRICS["bubble_pad_x"], METRICS["bubble_pad_y"]
        inner_max = max(40, max_w - 2 * padx)
        self._doc.setTextWidth(-1)
        text_w = min(inner_max, math.ceil(self._doc.idealWidth()) + 1)
        self._doc.setTextWidth(text_w)
        size = QSize(text_w + 2 * padx, math.ceil(self._doc.size().height()) + 2 * pady + GUTTER)
        self._measure_cache = (max_w, size)
        return size

    def _code_rects(self) -> list[QRectF]:
        """Box of each code block in widget coordinates."""
        pady = METRICS["bubble_pad_y"]
        layout = self._doc.documentLayout()
        rects = []
        for first, last in self._code_groups:
            top = layout.blockBoundingRect(self._doc.findBlockByNumber(first))
            bot = layout.blockBoundingRect(self._doc.findBlockByNumber(last))
            rects.append(QRectF(8, GUTTER + pady + top.top() + 2, self.width() - 16, bot.bottom() - top.top() - 2))
        return rects

    @staticmethod
    def _copy_rect(code: QRectF) -> QRectF:
        return QRectF(code.right() - 30, code.top() + 5, 24, 24)

    def _copy_hit(self, pos: QPointF) -> int:
        for i, r in enumerate(self._code_rects()):
            if self._copy_rect(r).contains(pos):
                return i
        return -1

    def mouseMoveEvent(self, event) -> None:
        over = self._copy_hit(event.position()) >= 0
        self.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.ArrowCursor)
        self.setToolTip(STR["copy_code"] if over else "")
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            i = self._copy_hit(event.position())
            if i >= 0 and i < len(self._code_texts):
                QGuiApplication.clipboard().setText(self._code_texts[i])
                self._copied = i
                self.update()
                QTimer.singleShot(1200, self._reset_copied)  # one shot, not a repeating timer
        super().mouseReleaseEvent(event)

    def _reset_copied(self) -> None:
        self._copied = -1
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(self._enter)
        p.translate(0, (1.0 - self._enter) * GUTTER)
        padx, pady = METRICS["bubble_pad_x"], METRICS["bubble_pad_y"]
        body = QRectF(0, GUTTER, self.width(), self.height() - GUTTER)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color("bubble_user" if self.role == "user" else "bubble_assistant"))
        rad = min(float(METRICS["bubble_radius"]), body.height() / 2)
        p.drawRoundedRect(body, rad, rad)
        text_w = self.width() - 2 * padx
        if abs(self._doc.textWidth() - text_w) > 0.5:
            self._doc.setTextWidth(text_w)
        dpr = self.devicePixelRatioF()
        for i, rect in enumerate(self._code_rects()):
            p.setBrush(color("code_bg"))
            p.setPen(QPen(color("border"), 1.0))
            p.drawRoundedRect(rect, 12, 12)
            cr = self._copy_rect(rect)
            done = i == self._copied
            p.drawPixmap(
                QPointF(cr.left() + 4, cr.top() + 4),
                icon_pixmap("check" if done else "copy", 16, color("ok") if done else color("text_secondary"), dpr),
            )
        p.translate(padx, GUTTER + pady)
        ctx = QAbstractTextDocumentLayout.PaintContext()
        ctx.palette.setColor(QPalette.ColorRole.Text, color("text"))
        self._doc.documentLayout().draw(p, ctx)

    def contextMenuEvent(self, event) -> None:
        window: Any = self.window()
        window.show_context_menu(
            [("item", "copy", STR["copy"], lambda: QGuiApplication.clipboard().setText(self._text), None, True)],
            event.globalPos(),
        )


class ToolChip(QWidget):
    """Small monospace tool chip that can be expanded/collapsed."""

    size_changed = pyqtSignal()  # pyright: ignore[reportCallIssue]
    role = "tool"

    def __init__(self, text: str, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._enter = 1.0
        self._expanded = False
        first = text.splitlines()[0] if text else "tool"
        self._summary = first
        self._detail = QTextDocument(self)
        self._detail.setDocumentMargin(0)
        self._detail.setDefaultFont(mono_font(METRICS["font_caption"]))
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self._detail.setDefaultTextOption(opt)
        self._detail.setPlainText(text)
        self._max_w = 0
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def measure(self, max_w: int) -> QSize:
        self._max_w = max_w
        fm = QFontMetricsF(mono_font(METRICS["font_caption"]))
        head_w = 14 + 12 + 6 + fm.horizontalAdvance(self._summary) + 14
        w = min(max_w, math.ceil(head_w))
        if not self._expanded:
            return QSize(w, 30 + GUTTER)
        w = max_w
        self._detail.setTextWidth(w - 28)
        return QSize(w, 30 + 4 + math.ceil(self._detail.size().height()) + 10 + GUTTER)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._expanded = not self._expanded
            self.size_changed.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(self._enter)
        p.translate(0, (1.0 - self._enter) * GUTTER)
        body = QRectF(0.5, GUTTER + 0.5, self.width() - 1, self.height() - GUTTER - 1)
        p.setBrush(color("surface"))
        p.setPen(QPen(color("border"), 1.0))
        p.drawRoundedRect(body, 15, 15)
        fg = color("text_secondary")
        p.drawPixmap(
            QPointF(14, GUTTER + 9),
            icon_pixmap("chevron-down" if self._expanded else "chevron-right", 12, fg, self.devicePixelRatioF()),
        )
        font = mono_font(METRICS["font_caption"])
        p.setFont(font)
        p.setPen(fg)
        fm = QFontMetricsF(font)
        label = fm.elidedText(self._summary, Qt.TextElideMode.ElideRight, self.width() - 14 - 12 - 6 - 14)
        p.drawText(QRectF(14 + 12 + 6, GUTTER, self.width(), 30), Qt.AlignmentFlag.AlignVCenter, label)
        if self._expanded:
            p.translate(14, GUTTER + 34)
            ctx = QAbstractTextDocumentLayout.PaintContext()
            ctx.palette.setColor(QPalette.ColorRole.Text, color("text_secondary"))
            self._detail.documentLayout().draw(p, ctx)


class TypingDots(QWidget):
    """Three "thinking" dots; animates only while visible."""

    role = "typing"

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self.update)
        self.hide()

    def measure(self, _max_w: int) -> QSize:
        return QSize(64, 36 + GUTTER)

    def set_active(self, active: bool) -> None:
        if active:
            self._t0 = time.monotonic()
            self.show()
            self._timer.start()
        else:
            self._timer.stop()
            self.hide()

    def timer_running(self) -> bool:
        return self._timer.isActive()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color("bubble_assistant"))
        p.drawRoundedRect(QRectF(0, GUTTER, self.width(), self.height() - GUTTER), 18, 18)
        t = time.monotonic() - self._t0
        for i in range(3):
            phase = math.sin((t * 2 * math.pi / 1.1) - i * 0.9)
            c = QColor(color("text_secondary"))
            c.setAlphaF(0.45 + 0.55 * (0.5 + 0.5 * phase))
            p.setBrush(c)
            y = GUTTER + (self.height() - GUTTER) / 2 - 3 - 1.5 * max(0.0, phase)
            p.drawEllipse(QRectF(19 + i * 12, y, 6, 6))


class ChatView(QWidget):
    """Chat item list with manual layout (max width 85%, user right, assistant left)."""

    content_changed = pyqtSignal()  # pyright: ignore[reportCallIssue]

    SIDE = 4
    GAP = 4  # + GUTTER 8 = 12 visible spacing

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._items: list[Any] = []
        self._laying = False
        self.typing = TypingDots(self)

    def items(self) -> list[QWidget]:
        return self._items

    def add_item(self, item: QWidget, animate: bool = True) -> None:
        item.setParent(self)
        self._items.append(item)
        if hasattr(item, "size_changed"):
            getattr(item, "size_changed").connect(self.relayout)
        item.show()
        self.relayout()
        if animate:
            _enter_animation(item)

    def remove_item(self, item: QWidget) -> None:
        if item in self._items:
            self._items.remove(item)
            item.hide()  # deleteLater runs on the next iteration; do not show leftovers
            item.deleteLater()
            self.relayout()

    def clear(self) -> None:
        for it in self._items:
            it.hide()
            it.deleteLater()
        self._items.clear()
        self.relayout()

    def set_typing(self, active: bool) -> None:
        self.typing.set_active(active)
        self.relayout()

    def relayout(self) -> None:
        if self._laying:
            return
        self._laying = True
        try:
            width = self.width()
            avail = max(80, width - 2 * self.SIDE)
            max_w = int(avail * METRICS["bubble_max_ratio"])
            y = self.SIDE
            seq = [*self._items, self.typing] if self.typing.isVisible() else list(self._items)
            for it in seq:
                size = it.measure(max_w)
                x = width - self.SIDE - size.width() if getattr(it, "role", "") == "user" else self.SIDE
                it.setGeometry(x, y, size.width(), size.height())
                y += size.height() + self.GAP
            self.setMinimumHeight(y + self.SIDE)
        finally:
            self._laying = False
        self.content_changed.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.relayout()


# --- Input ------------------------------------------------------------------------


class InputPill(QWidget):
    """Pill-shaped input; the send button appears only with text; thin dim accent border on focus."""

    submitted = pyqtSignal(str)  # pyright: ignore[reportCallIssue]

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._focused = False
        self.setFixedHeight(52)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(STR["placeholder"])
        pal = self.edit.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, color("text_placeholder"))
        self.edit.setPalette(pal)
        self.edit.setFont(ui_font(METRICS["font_body"]))
        self.edit.installEventFilter(self)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.send_btn = IconButton("arrow-up", size=36, variant="send", icon_px=18)
        self.send_btn.setToolTip(STR["tip_send"])
        self.send_btn.setVisible(False)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 0, 8, 0)
        lay.setSpacing(4)
        lay.addWidget(self.edit, stretch=1)
        lay.addWidget(self.send_btn)
        self.edit.textChanged.connect(lambda t: self.send_btn.setVisible(bool(t.strip())))
        self.edit.returnPressed.connect(self._submit)
        self.send_btn.clicked.connect(self._submit)

    def _submit(self) -> None:
        text = self.edit.text().strip()
        if text:
            self.edit.clear()
            self.submitted.emit(text)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.edit and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._focused = event.type() == QEvent.Type.FocusIn
            self.update()
        return super().eventFilter(obj, event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(color("surface"))
        edge = QColor(color("accent"))
        edge.setAlphaF(0.35)
        p.setPen(QPen(edge if self._focused else color("border_strong"), 1.0))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)


class ChipRow(QWidget):
    """Quick action chips in the empty state; click = send the prompt."""

    role = "chips"
    chosen = pyqtSignal(str)  # pyright: ignore[reportCallIssue]

    def __init__(self, chips: list[tuple[str, str]], parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._chips = chips
        self._rects: list[QRectF] = []
        self._hover = -1
        self._enter = 1.0
        self.setMouseTracking(True)

    def measure(self, max_w: int) -> QSize:
        fm = QFontMetricsF(ui_font(12))
        self._rects = []
        x, y = 0.0, float(GUTTER)
        for label, _ in self._chips:
            w = math.ceil(fm.horizontalAdvance(label)) + 28
            if x > 0 and x + w > max_w:
                x, y = 0.0, y + 40
            self._rects.append(QRectF(x, y, w, 32))
            x += w + 8
        return QSize(max_w, int(y + 32))

    def _hit(self, pos: QPointF) -> int:
        return next((i for i, r in enumerate(self._rects) if r.contains(pos)), -1)

    def mouseMoveEvent(self, event) -> None:
        i = self._hit(event.position())
        if i != self._hover:
            self._hover = i
            self.setCursor(Qt.CursorShape.PointingHandCursor if i >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = -1
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        i = self._hit(event.position())
        if event.button() == Qt.MouseButton.LeftButton and i >= 0:
            self.chosen.emit(self._chips[i][1])
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(self._enter)
        p.translate(0, (1.0 - self._enter) * GUTTER)
        p.setFont(ui_font(12))
        for i, (rect, (label, _)) in enumerate(zip(self._rects, self._chips)):
            p.setBrush(color("surface_hover") if i == self._hover else color("surface"))
            p.setPen(QPen(color("border_strong"), 1.0))
            p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 16, 16)
            p.setPen(color("text"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)


class ActivityChip(QWidget):
    """Tool activity chip ('Reading pom.xml…') above the input; hidden by the caller when the tool finishes."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._text = ""
        self.setFixedHeight(26)

    def set_text(self, text: str) -> None:
        self._text = text
        fm = QFontMetricsF(ui_font(METRICS["font_caption"]))
        self.setFixedWidth(min(300, math.ceil(fm.horizontalAdvance(text)) + 32))
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(color("surface"))
        p.setPen(QPen(color("border_strong"), 1.0))
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        p.setBrush(color("accent"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(11, self.height() / 2 - 2.5, 5, 5))
        font = ui_font(METRICS["font_caption"])
        p.setFont(font)
        p.setPen(color("text_secondary"))
        text = QFontMetricsF(font).elidedText(self._text, Qt.TextElideMode.ElideMiddle, self.width() - 32)
        p.drawText(QRectF(22, 0, self.width() - 26, self.height()), Qt.AlignmentFlag.AlignVCenter, text)


class RepoBadge(QWidget):
    """Active repo badge (folder icon + name, ElideMiddle when long)."""

    def __init__(self, name: str, path: str, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._name = name
        fm = QFontMetricsF(ui_font(METRICS["font_caption"]))
        self.setFixedSize(min(240, int(14 + 6 + fm.horizontalAdvance(name) + 4)), 20)
        self.setToolTip(STR["repo_tip"].format(path=path))

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.drawPixmap(QPointF(0, 3), icon_pixmap("folder", 14, color("text_secondary"), self.devicePixelRatioF()))
        font = ui_font(METRICS["font_caption"])
        p.setFont(font)
        p.setPen(color("text_secondary"))
        text = QFontMetricsF(font).elidedText(self._name, Qt.TextElideMode.ElideMiddle, self.width() - 20)
        p.drawText(QRectF(20, 0, self.width() - 20, self.height()), Qt.AlignmentFlag.AlignVCenter, text)


# --- Popover ----------------------------------------------------------------------

# entry: ("caption", text) | ("section", text) | ("sep",) | ("item", icon|None, label, callback, checked|None, enabled)


class _PopRow(QWidget):
    def __init__(self, icon, label, callback, checked, enabled, tip=None, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._icon, self._cb, self._checked, self._enabled = icon, callback, checked, enabled
        avail = PopoverMenu.WIDTH - 12 - (28 if icon else 12) - 36  # margin popover + indent + room for the check mark
        self._label = QFontMetricsF(ui_font(METRICS["font_body"])).elidedText(label, Qt.TextElideMode.ElideMiddle, avail)
        if tip or self._label != label:
            self.setToolTip(tip or label)
        self._hover = False
        self.setFixedHeight(36)
        self.setCursor(Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor)
        self.setMouseTracking(True)

    def enterEvent(self, event) -> None:
        self._hover = self._enabled
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._enabled and event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            pop = self.window()
            pop.close()
            if self._cb:
                QTimer.singleShot(0, self._cb)  # after the popup closes so focus / the next menu behave
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._hover:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color("hover"))
            p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        fg = color("text") if self._enabled else color("text_placeholder")
        x = 12.0
        dpr = self.devicePixelRatioF()
        if self._icon:
            p.drawPixmap(QPointF(x, (self.height() - 18) / 2), icon_pixmap(self._icon, 18, fg, dpr))
            x += 28
        p.setFont(ui_font(METRICS["font_body"]))
        p.setPen(fg)
        p.drawText(QRectF(x, 0, self.width() - x - 36, self.height()), Qt.AlignmentFlag.AlignVCenter, self._label)
        if self._checked:
            p.drawPixmap(QPointF(self.width() - 30, (self.height() - 16) / 2), icon_pixmap("check", 16, color("accent"), dpr))


class _PopText(QWidget):
    def __init__(self, text: str, section: bool, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self._text, self._section = text, section
        self.setFixedHeight(26 if section else 40)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setFont(ui_font(METRICS["font_caption"] if self._section else METRICS["font_body"]))
        p.setPen(color("text_secondary") if self._section else color("text_placeholder"))
        flags = Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap
        p.drawText(QRectF(12, 0, self.width() - 24, self.height()), int(flags), self._text)


class _PopSep(QWidget):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.setFixedHeight(9)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.fillRect(QRectF(0, 4, self.width(), 1), color("border"))


class PopoverMenu(QWidget):
    """Dark popover in the reference style; replaces the default QMenu."""

    WIDTH = 248

    def __init__(self, entries: list[tuple], parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.setWindowFlags(
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(0)
        for e in entries:
            kind = e[0]
            if kind == "caption":
                lay.addWidget(_PopText(e[1], section=False))
            elif kind == "section":
                lay.addWidget(_PopText(e[1], section=True))
            elif kind == "sep":
                lay.addWidget(_PopSep())
            else:
                _, icon, label, cb, checked, enabled, *rest = e
                lay.addWidget(_PopRow(icon, label, cb, checked, enabled, rest[0] if rest else None))
        self.setFixedWidth(self.WIDTH)
        self.adjustSize()
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(HOVER_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))

    def popup_at(self, anchor: QRectF | None, side: str, global_pos: QPoint | None = None) -> None:
        """anchor = global rect. side: "left" (left of anchor, centered), "below" (right aligned), or free position."""
        self.adjustSize()
        w, h = self.width(), self.height()
        if global_pos is not None:
            x, y = global_pos.x(), global_pos.y()
        elif side == "left":
            x = int(anchor.left()) - w - 8
            y = int(anchor.center().y()) - h // 2
        else:
            x = int(anchor.right()) - w
            y = int(anchor.bottom()) + 6
        screen = QGuiApplication.screenAt(QPoint(x, y)) or QGuiApplication.primaryScreen()
        g = screen.availableGeometry()
        x = max(g.left() + 4, min(x, g.right() - w - 4))
        y = max(g.top() + 4, min(y, g.bottom() - h - 4))
        self.move(x, y)
        self.setWindowOpacity(0.0)
        self.show()
        self._fade.start()

    def closeEvent(self, event) -> None:
        par = self.parentWidget()
        if par is not None:  # focus returns to the window (neutral), not the last button
            par.setFocus(Qt.FocusReason.PopupFocusReason)
        super().closeEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(color("panel"))
        p.setPen(QPen(color("border_strong"), 1.0))
        p.drawRoundedRect(r, 16, 16)


# --- Panel, dock, overlay morph ---------------------------------------------------


class PanelFrame(QWidget):
    """Rounded dark panel + cached shadow. All content goes in `content` (margin = shadow)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        s = METRICS["shadow"]
        self.setFixedSize(METRICS["panel_w"] + 2 * s, METRICS["panel_h"] + 2 * s)
        self.content = QWidget(self)
        self.content.setGeometry(s, s, METRICS["panel_w"], METRICS["panel_h"])

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = METRICS["shadow"]
        pm = shadow_pixmap(METRICS["panel_w"], METRICS["panel_h"], METRICS["panel_radius"], self.devicePixelRatioF())
        p.drawPixmap(0, 0, pm)
        body = QRectF(s, s, METRICS["panel_w"], METRICS["panel_h"]).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setBrush(color("panel"))
        p.setPen(QPen(color("border"), 1.0))
        p.drawRoundedRect(body, METRICS["panel_radius"], METRICS["panel_radius"])


def dock_path(rect: QRectF, radius: float, attached: bool) -> QPainterPath:
    """Dock silhouette: attached (square right corners follow the screen edge) or floating (all corners rounded)."""
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    if attached:
        strip = QPainterPath()
        strip.addRect(QRectF(rect.right() - radius, rect.top(), radius, rect.height()))
        path = path.united(strip)
    return path


class DockWidget(QWidget):
    """Dock on the right edge: mascot + '+' button. Shrinks to a thin handle (~6 px) while the panel is open."""

    toggled = pyqtSignal()  # pyright: ignore[reportCallIssue]
    plus_clicked = pyqtSignal()  # pyright: ignore[reportCallIssue]

    BODY_H = 150
    HANDLE_W = 6
    HANDLE_H = 64

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.setFixedSize(METRICS["dock_w"], self.BODY_H)
        self._compact = 0.0
        self._attached = True
        self.mascot = MascotView(size=56, interactive=True)
        self.mascot.clicked.connect(self.toggled.emit)
        self.plus_btn = IconButton("plus", size=30, variant="ghost", icon_px=18)
        self.plus_btn.setToolTip(STR["tip_dock"])
        self.plus_btn.clicked.connect(self.plus_clicked.emit)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 18, 0, 12)
        lay.setSpacing(10)
        lay.addWidget(self.mascot, alignment=Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self.plus_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch()

    def _get_compact(self) -> float:
        return self._compact

    def _set_compact(self, v: float) -> None:
        self._compact = float(v)
        self.update()

    compact = pyqtProperty(float, _get_compact, _set_compact)

    def is_compact(self) -> bool:
        return self._compact >= 0.99

    def set_compact_now(self, compact: bool) -> None:
        self._compact = 1.0 if compact else 0.0
        for child in (self.mascot, self.plus_btn):
            child.setVisible(not compact)
        self.setCursor(Qt.CursorShape.PointingHandCursor if compact else Qt.CursorShape.ArrowCursor)
        self.update()

    def set_attached(self, attached: bool) -> None:
        if attached != self._attached:
            self._attached = attached
            self.update()

    def handle_rect(self) -> QRect:
        """Handle click area (widened so it is easy to hit)."""
        return QRect(self.width() - self.HANDLE_W - 10, (self.height() - self.HANDLE_H) // 2 - 8, self.HANDLE_W + 10, self.HANDLE_H + 16)

    def transition(self, compact: bool) -> QParallelAnimationGroup:
        """Parallel group: dock shape shrinks/grows + content fades (opacity effect only during the animation)."""
        group = QParallelAnimationGroup(self)
        shape = QPropertyAnimation(self, b"compact", group)
        shape.setDuration(METRICS["anim_morph_ms"])
        shape.setStartValue(self._compact)
        shape.setEndValue(1.0 if compact else 0.0)
        shape.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(shape)
        for child in (self.mascot, self.plus_btn):
            child.setVisible(True)
            eff = QGraphicsOpacityEffect(child)
            eff.setOpacity(0.0 if not compact else 1.0)
            child.setGraphicsEffect(eff)
            fade = QPropertyAnimation(eff, b"opacity", group)
            fade.setDuration(METRICS["anim_morph_ms"] * 2 // 3)
            fade.setStartValue(0.0 if not compact else 1.0)
            fade.setEndValue(1.0 if not compact else 0.0)
            fade.setEasingCurve(QEasingCurve.Type.OutCubic)
            group.addAnimation(fade)

        def _finish() -> None:
            for c in (self.mascot, self.plus_btn):
                c.setGraphicsEffect(None)
            self.set_compact_now(compact)

        group.finished.connect(_finish)
        return group

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = self._compact
        w, h = float(self.width()), float(self.height())
        right = w if self._attached else w - 4
        left = (4.0 if not self._attached else 4.0) * (1 - c) + (w - self.HANDLE_W) * c
        height = h * (1 - c) + self.HANDLE_H * c
        top = (h - height) / 2
        radius = 30.0 * (1 - c) + (self.HANDLE_W / 2) * c
        p.setBrush(color("panel"))
        p.setPen(QPen(color("border"), 1.0))
        p.drawPath(dock_path(QRectF(left, top, right - left, height), radius, self._attached))

    def mousePressEvent(self, event) -> None:
        if self.is_compact():
            if self.handle_rect().contains(event.position().toPoint()) and event.button() == Qt.MouseButton.LeftButton:
                self.toggled.emit()
            return
        if not start_window_drag(self, event):
            super().mousePressEvent(event)


class MorphOverlay(QWidget):
    """Paint the panel snapshot (scale + fade from the mascot) during open/close animations."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)  # pyright: ignore[reportArgumentType]  (PyQt6 stub says Self)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._pm: QPixmap | None = None
        self._pos = QPoint()
        self._origin = QPointF()
        self._t = 0.0
        self.hide()

    def begin(self, pm: QPixmap, panel_pos: QPoint, origin: QPointF) -> None:
        self._pm, self._pos, self._origin, self._t = pm, panel_pos, origin, 0.0
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()

    def set_progress(self, t: float) -> None:
        self._t = t
        self.update()

    def end(self) -> None:
        self._pm = None
        self.hide()

    def paintEvent(self, _event) -> None:
        if self._pm is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        t = self._t
        p.setOpacity(max(0.0, min(1.0, t * 1.6)))
        s = 0.35 + 0.65 * t
        p.translate(self._origin)
        p.scale(s, s)
        p.translate(-self._origin)
        p.drawPixmap(self._pos, self._pm)
