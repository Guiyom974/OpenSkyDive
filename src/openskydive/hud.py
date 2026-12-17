"""What the user sees: the bar with its dial, the box for typed requests, and the outline around the next target.

The bar never takes the keyboard away from the app being worked in and is left out of screen captures, so the models do
not see it. It only displays; :mod:`openskydive.app` decides what and when.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QScreen,
    QShowEvent,
)
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from openskydive import theme
from openskydive.geometry import Monitor, Rect
from openskydive.recent import NUMBERS_S
from openskydive.theme import Palette, Tone
from openskydive.win32 import user32

Mode = Literal["loading", "ready", "listening", "thinking", "acting", "confirm", "waiting", "done", "failed", "stopped"]

# Dial ticks: one for every step a task may take (openskydive.agent.MAX_STEPS).
TICKS = 20
_EXCLUDE_FROM_CAPTURE = 0x11
MAX_ANNOTATIONS = 8
ANNOTATION_TTL_MS = 20_000
# Icons of "Segoe Fluent Icons", part of Windows 11.
_ICONS: dict[Mode, str] = {
    "loading": "\ue916", "ready": "\ue720", "listening": "\ue720", "thinking": "\ue9f5", "acting": "\ue8b0",
    "confirm": "\ue897", "waiting": "\ue769", "done": "\ue73e", "failed": "\ue711", "stopped": "\ue71a",
}  # fmt: skip
_TONES: dict[Mode, Tone] = {
    "loading": "calm", "ready": "calm", "listening": "active", "thinking": "active", "acting": "active",
    "confirm": "decide", "waiting": "calm", "done": "good", "failed": "bad", "stopped": "bad",
}  # fmt: skip


@dataclass(frozen=True)
class Display:
    """Everything the bar shows at one moment."""

    mode: Mode
    title: str
    detail: str = ""
    step: int = 0
    # For confirmations: whether a spoken yes is not enough, how long the question stays, and the spot in question.
    strict: bool = False
    seconds: float = 0.0
    picture: Any = None


def palette_for(setting: str) -> Palette:
    """Return the theme for a setting of ``light``, ``dark`` or ``system``."""
    if setting == "system":
        dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        return theme.NIGHT if dark else theme.DAY
    return theme.NIGHT if setting == "dark" else theme.DAY


def _font(family: str, pixels: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    font = QFont(family)
    font.setPixelSize(pixels)
    font.setWeight(weight)
    return font


class Dial(QWidget):
    """The altimeter: ticks for steps, a ring for loudness or time left, and an icon for the state."""

    def __init__(self, palette: Palette) -> None:
        super().__init__()
        self.setFixedSize(theme.DIAL_PX, theme.DIAL_PX)
        self.palette_ = palette
        self.display = Display("loading", "")
        self.level = 0.0
        self.remaining = 1.0
        self.still = not theme.motion_allowed()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the dial."""
        colours, mode = self.palette_, self.display.mode
        tone = QColor(colours.tone(_TONES[mode]))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        centre, radius = QPointF(self.width() / 2, self.height() / 2), self.width() / 2 - 1.5
        painter.setPen(QPen(QColor(colours.edge), 1.5))
        painter.setBrush(QColor(colours.face))
        painter.drawEllipse(centre, radius, radius)
        for number in range(TICKS):
            angle = math.radians(-90 + 360 * number / TICKS)
            direction = QPointF(math.cos(angle), math.sin(angle))
            passed = mode in {"thinking", "acting", "waiting", "confirm", "done"} and number < self.display.step
            painter.setPen(QPen(tone if passed else QColor(colours.tick), 2.5 if passed else 1.5))
            painter.drawLine(centre + direction * (radius - 3.5), centre + direction * (radius - 8.5))
        self._ring(painter, centre, radius - 12.5, tone)
        painter.setPen(tone)
        painter.setFont(_font(theme.ICON_FONT, theme.ICON_PX))
        painter.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, _ICONS[mode])

    def _ring(self, painter: QPainter, centre: QPointF, radius: float, tone: QColor) -> None:
        """Draw the arc whose length means something: loudness, time left, or plain activity."""
        mode, start, length = self.display.mode, 90.0, 0.0
        if mode == "listening":
            length = 360 * max(0.04, self.level)
            start += length / 2
        elif mode == "confirm":
            length = 360 * self.remaining
            start += length
        elif mode in {"thinking", "loading"}:
            length = 80
            start += 0 if self.still else -360 * ((time.perf_counter() / theme.SWEEP_S) % 1)
        elif mode in {"done", "failed", "stopped"}:
            length = 360
        if length:
            painter.setPen(QPen(tone, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            box = QRectF(centre.x() - radius, centre.y() - radius, 2 * radius, 2 * radius)
            painter.drawArc(box, round(start * 16), round(-length * 16))


Spot = Literal["bottom", "top", "top right", "top left", "bottom right", "bottom left"]
# In the order of preference.
SPOTS: tuple[Spot, ...] = get_args(Spot)


class Strap(QWidget):
    """A floating window in the shape of a dial on a strap, at the bottom centre of a screen."""

    def __init__(self, palette: Palette, extra: Qt.WindowType) -> None:
        super().__init__(
            None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool | extra
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle("OpenSkyDive")
        self.palette_ = palette
        self.dial = Dial(palette)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, theme.SPACE_L, 0)
        self.row.setSpacing(theme.SPACE_M)
        self.row.addWidget(self.dial, 0, Qt.AlignmentFlag.AlignTop)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the window out of every screen capture, including the assistant's own."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the strap; it starts behind the dial."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(self.palette_.edge), 1.5))
        painter.setBrush(QColor(self.palette_.strap))
        inset = theme.STRAP_INSET_PX
        body = QRectF(self.rect()).adjusted(theme.DIAL_PX / 2, inset, -1, -inset)
        painter.drawRoundedRect(body, theme.STRAP_RADIUS_PX, theme.STRAP_RADIUS_PX)

    def place(self, monitor: Monitor | None, spot: Spot = "bottom") -> None:
        """Move to ``spot`` of ``monitor``: the middle of an edge, or a corner."""
        self.adjustSize()
        area, margin = _screen_of(monitor).availableGeometry(), theme.SCREEN_MARGIN_PX
        x = area.center().x() - self.width() // 2
        if spot.endswith("left"):
            x = area.left() + margin
        elif spot.endswith("right"):
            x = area.right() - self.width() - margin
        y = area.top() + margin if spot.startswith("top") else area.bottom() - self.height() - margin
        self.move(x, y)

    def _style(self, widget: QWidget, colour: str) -> None:
        widget.setStyleSheet(f"color: {colour}; background: transparent;")


def _screen_of(monitor: Monitor | None) -> QScreen:
    screens = QGuiApplication.screens()
    wanted = monitor.device if monitor else ""
    return next((s for s in screens if wanted and s.name().endswith(wanted.rsplit("\\", 1)[-1])), screens[0])


class Bar(Strap):
    """Shows the state, and asks for confirmations."""

    # The user's click on Yes (True) or No (False).
    answered = Signal(bool)

    def __init__(self, palette: Palette) -> None:
        """Build the bar; nothing shows until :meth:`show_display`."""
        super().__init__(palette, Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.title, self.detail, self.hint, self.picture = QLabel(), QLabel(), QLabel(), QLabel()
        for label in (self.detail, self.hint):
            label.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        for label, colour in ((self.title, palette.ink), (self.detail, palette.quiet), (self.hint, palette.quiet)):
            # Titles and questions contain names from other apps, which must not be taken for markup.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            self._style(label, colour)
        self.no, self.yes = self._button("No", filled=False), self._button("Yes", filled=True)
        self.no.clicked.connect(lambda: self.answered.emit(False))
        self.yes.clicked.connect(lambda: self.answered.emit(True))
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, theme.SPACE_S, 0, 0)
        buttons.setSpacing(theme.SPACE_M)
        buttons.addWidget(self.no)
        buttons.addWidget(self.yes)
        buttons.addStretch()
        column = QVBoxLayout()
        column.setContentsMargins(0, theme.SPACE_M, 0, theme.SPACE_M)
        column.setSpacing(2)
        column.addStretch()
        for widget in (self.title, self.detail, self.picture):
            column.addWidget(widget)
        column.addLayout(buttons)
        column.addWidget(self.hint)
        column.addStretch()
        self.row.addLayout(column, 1)
        self.setMinimumHeight(theme.DIAL_PX)
        self.picture.setStyleSheet(f"border: 1.5px solid {palette.edge};")
        self._deadline = 0.0
        self._timer = QTimer(self, interval=theme.FRAME_MS)
        self._timer.timeout.connect(self._tick)

    def _button(self, text: str, *, filled: bool) -> QPushButton:
        button = QPushButton(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setFixedSize(theme.BUTTON_WIDTH_PX, theme.BUTTON_HEIGHT_PX)
        button.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))
        colours = self.palette_
        back, ink = (colours.button, colours.button_ink) if filled else (colours.strap, colours.ink)
        button.setStyleSheet(
            f"QPushButton {{ background: {back}; color: {ink}; "
            f"border: 1.5px solid {colours.edge}; border-radius: 8px; }}"
            f"QPushButton:hover {{ border-color: {colours.ink}; }}"
            f"QPushButton:pressed {{ border-width: 3px; }}"
            f"QPushButton:disabled {{ background: {colours.face}; color: {colours.quiet}; }}"
        )
        return button

    def show_display(self, display: Display, monitor: Monitor | None = None) -> None:
        """Show ``display`` on ``monitor``, growing or shrinking to fit."""
        asking = display.mode == "confirm"
        self.dial.display, self.dial.remaining = display, 1.0
        self.title.setText(display.title)
        # A status is a label; an answer of several lines is reading matter.
        is_text = len(display.title) > theme.LONG_TITLE
        self.title.setFont(
            _font(theme.TEXT_FONT, theme.TEXT_PX + 1)
            if is_text
            else _font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold)
        )
        self.detail.setText(display.detail)
        self.detail.setVisible(bool(display.detail))
        self.hint.setVisible(asking)
        self.picture.setVisible(asking and display.picture is not None)
        if asking and display.picture is not None:
            self.picture.setPixmap(_pixmap(display.picture))
        for button in (self.no, self.yes):
            button.setVisible(asking)
        self._deadline = time.monotonic() + display.seconds
        width = 0
        for label in (self.title, self.detail, self.hint):
            label.setMinimumWidth(0)
            if asking:
                self._update_hint()
            lines = label.text().splitlines() if label.isVisibleTo(self) else []
            natural = max((QFontMetrics(label.font()).horizontalAdvance(line) + 4 for line in lines), default=0)
            most = theme.LIST_WIDTH_PX if len(lines) > 2 else theme.TEXT_WIDTH_PX
            width = max(width, min(most, natural))
        label_width = max(width, 160)
        for label in (self.title, self.detail, self.hint):
            label.setFixedWidth(label_width)
            if label.isVisibleTo(self) and label.text():
                height = label.heightForWidth(label_width)
                if height < 0:
                    height = label.sizeHint().height()
                label.setFixedHeight(max(0, height))
            else:
                label.setFixedHeight(0)
        self.setAccessibleName(f"{display.title}. {display.detail}")
        moving = display.mode in {"listening", "confirm"} or (
            display.mode in {"thinking", "loading"} and not self.dial.still
        )
        self._timer.start() if moving else self._timer.stop()
        self.place(monitor)
        self.dial.update()
        self.update()
        self.show()

    def arm(self, ready: bool) -> None:
        """Make Yes clickable; it is not in the first moment, in case a click was already on its way."""
        self.yes.setEnabled(ready)

    def set_level(self, level: float) -> None:
        """Show how loud the microphone hears the user."""
        self.dial.level = 0.6 * self.dial.level + 0.4 * level

    def _update_hint(self) -> None:
        left = max(0, math.ceil(self._deadline - time.monotonic()))
        how = "Click, or hold the talk key and press Enter." if self.dial.display.strict else "Click, or say yes or no."
        self.hint.setText(f"{how} Counts as no in {left} s.")

    def _tick(self) -> None:
        if self.dial.display.mode == "confirm" and self.dial.display.seconds:
            self.dial.remaining = max(0.0, (self._deadline - time.monotonic()) / self.dial.display.seconds)
            self._update_hint()
        self.dial.update()


def _pixmap(picture: Any, height: int = 150) -> QPixmap:
    """Turn a PIL picture into one for Qt, cut to a wide strip around its middle."""
    top = max(0, (picture.height - height) // 2)
    strip = picture.crop((0, top, picture.width, min(picture.height, top + height))).convert("RGB")
    data = strip.tobytes()
    return QPixmap.fromImage(QImage(data, strip.width, strip.height, strip.width * 3, QImage.Format.Format_RGB888))


class TypeBox(Strap):
    """Takes a typed request. Unlike the bar it needs the keyboard, so it is a window of its own."""

    submitted = Signal(str)
    closed = Signal()

    def __init__(self, palette: Palette) -> None:
        """Build the box; :meth:`open` shows it."""
        super().__init__(palette, Qt.WindowType.Widget)
        self.dial.display = Display("ready", "")
        self.field = QLineEdit()
        self.field.setPlaceholderText("Type what to do, then press Enter")
        self.field.setAccessibleName("What to do")
        # Long enough for the description of a macro.
        self.field.setMaxLength(2000)
        self.field.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX))
        self.field.setFixedSize(theme.TEXT_WIDTH_PX, theme.BUTTON_HEIGHT_PX)
        self.field.setStyleSheet(
            f"QLineEdit {{ color: {palette.ink}; background: transparent; border: none;"
            f" border-bottom: 2px solid {palette.active}; padding: 2px; placeholder-text-color: {palette.quiet}; }}"
        )
        self.field.returnPressed.connect(self._submit)
        self.row.addWidget(self.field, 1, Qt.AlignmentFlag.AlignVCenter)

    def open(self, monitor: Monitor | None) -> None:
        """Show an empty box."""
        self.field.clear()
        self.place(monitor)
        self.show()
        self.field.setFocus()

    def _submit(self) -> None:
        if text := self.field.text().strip():
            self.hide()
            self.submitted.emit(text)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Close on Esc."""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            self.closed.emit()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Treat Alt+F4 like Esc; the app itself goes on."""
        event.ignore()
        self.hide()
        self.closed.emit()


class Outline(QWidget):
    """A frame around the control that is about to be used. Clicks pass through it."""

    def __init__(self, palette: Palette) -> None:
        """Build the frame; :meth:`around` shows it."""
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._colour = palette.decide
        self._timer = QTimer(self, singleShot=True, interval=900)
        self._timer.timeout.connect(self.hide)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the frame out of screen captures, so it never counts as a change on the screen."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def around(self, rect: Rect, monitor: Monitor) -> None:
        """Frame ``rect``, which is in desktop pixels, for a moment."""
        screen = _screen_of(monitor)
        ratio, origin, pad = screen.devicePixelRatio(), screen.geometry().topLeft(), 4
        self.setGeometry(
            origin.x() + round((rect.left - monitor.rect.left) / ratio) - pad,
            origin.y() + round((rect.top - monitor.rect.top) / ratio) - pad,
            round(rect.width / ratio) + 2 * pad,
            round(rect.height / ratio) + 2 * pad,
        )
        self.show()
        self._timer.start()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the frame with a dark rim, so it shows on any background."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(self.rect()).adjusted(2.5, 2.5, -2.5, -2.5)
        for colour, width in ((theme.NIGHT.face, 5.0), (theme.NIGHT.decide, 2.5)):
            painter.setPen(QPen(QColor(colour), width))
            painter.drawRoundedRect(box, 6, 6)


AnnotationStyle = Literal["circle", "box", "arrow"]


@dataclass(frozen=True)
class Annotation:
    """One persistent on-screen visual callout shown in desktop pixel coordinates."""

    rect: Rect
    style: AnnotationStyle
    label: str


class AnnotationOverlay(QWidget):
    """Per-monitor click-through overlay that draws circles, boxes, arrows and labels."""

    def __init__(self, palette: Palette) -> None:
        """Build the overlay; :meth:`add_annotation` places and shows it."""
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._palette = palette
        self._monitor: Monitor | None = None
        self._ratio = 1.0
        self._items: list[Annotation] = []
        self._numbers: list[tuple[int, Rect]] = []
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.clear)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Exclude the annotation layer from captures so vision models see the real screen underneath."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def add_annotation(self, rect: Rect, style: AnnotationStyle, label: str, monitor: Monitor) -> None:
        """Add ``label`` callout on ``monitor`` and refresh the auto-hide timer."""
        self._numbers.clear()
        self._items.append(Annotation(rect, style, label))
        if len(self._items) > MAX_ANNOTATIONS:
            self._items = self._items[-MAX_ANNOTATIONS:]
        self._appear(monitor, ANNOTATION_TTL_MS)

    def show_numbers(self, numbered: Sequence[tuple[int, Rect]], monitor: Monitor) -> None:
        """Put each number at the corner of its control on ``monitor``, in place of everything shown before."""
        self._items.clear()
        self._numbers = list(numbered)
        self._appear(monitor, round(NUMBERS_S * 1000))

    def _appear(self, monitor: Monitor, milliseconds: int) -> None:
        screen = _screen_of(monitor)
        self._monitor = monitor
        self._ratio = screen.devicePixelRatio()
        self.setGeometry(screen.geometry())
        self.show()
        self.update()
        self._timer.start(milliseconds)

    def clear(self) -> None:
        """Remove all annotations and hide the overlay."""
        self._timer.stop()
        self._items.clear()
        self._numbers.clear()
        self.hide()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Render all active callouts with high-contrast double strokes."""
        if self._monitor is None or not (self._items or self._numbers):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = _font(theme.TEXT_FONT, theme.TEXT_PX, QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = QFontMetrics(font)

        for item in self._items:
            box = self._local_rect(item.rect)
            self._draw_shape(painter, item.style, box)
            if item.label.strip():
                self._draw_label(painter, metrics, item.label.strip(), box)
        self._draw_numbers(painter)

    def _draw_numbers(self, painter: QPainter) -> None:
        """Draw the number badges over the top left corner of each control, inside the screen."""
        font = _font(theme.TEXT_FONT, theme.BADGE_PX, QFont.Weight.Bold)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        for number, rect in self._numbers:
            text = str(number)
            height = float(metrics.height()) + 2.0
            width = max(height, metrics.horizontalAdvance(text) + 8.0)
            corner = self._local_rect(rect).topLeft()
            # Mostly outside the control, so that the beginning of its name stays readable.
            left = min(max(0.0, corner.x() - 6.0), self.width() - width)
            top = min(max(0.0, corner.y() - 4.0), self.height() - height)
            badge = QRectF(left, top, width, height)
            painter.setPen(QPen(QColor(theme.NIGHT.face), 1.0))
            painter.setBrush(QColor(theme.NIGHT.decide))
            painter.drawRoundedRect(badge, 4, 4)
            painter.setPen(QColor(theme.NIGHT.face))
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)

    def _local_rect(self, rect: Rect) -> QRectF:
        assert self._monitor is not None  # noqa: S101 - checked by paintEvent
        ratio = self._ratio or 1.0
        lx = (rect.left - self._monitor.rect.left) / ratio - 6.0
        ly = (rect.top - self._monitor.rect.top) / ratio - 6.0
        lw = max(18.0, rect.width / ratio + 12.0)
        lh = max(18.0, rect.height / ratio + 12.0)
        return QRectF(lx, ly, lw, lh)

    def _draw_shape(self, painter: QPainter, style: AnnotationStyle, box: QRectF) -> None:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for colour, width in ((theme.NIGHT.face, 6.0), (self._palette.decide, 3.0)):
            pen = QPen(QColor(colour), width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            if style == "circle":
                painter.drawEllipse(box)
            elif style == "arrow":
                tip = QPointF(box.center().x(), box.top() + 2.0)
                tail = QPointF(max(12.0, tip.x() - 48.0), max(12.0, tip.y() - 56.0))
                painter.drawLine(tail, tip)
                angle = math.atan2(tip.y() - tail.y(), tip.x() - tail.x())
                head = 14.0
                for delta in (2.5, -2.5):
                    wing = QPointF(tip.x() + head * math.cos(angle + delta), tip.y() + head * math.sin(angle + delta))
                    painter.drawLine(tip, wing)
            else:
                painter.drawRoundedRect(box, 8, 8)

    def _draw_label(self, painter: QPainter, metrics: QFontMetrics, text: str, box: QRectF) -> None:
        pad_x, pad_y = 10.0, 5.0
        text_w = metrics.horizontalAdvance(text)
        text_h = metrics.height()
        pill_w = min(float(self.width() - 16), text_w + 2 * pad_x)
        pill_h = text_h + 2 * pad_y
        px = min(max(8.0, box.center().x() - pill_w / 2.0), max(8.0, self.width() - pill_w - 8.0))
        above = box.top() - pill_h - 8.0
        py = above if above >= 8.0 else min(max(8.0, box.bottom() + 8.0), max(8.0, self.height() - pill_h - 8.0))
        pill = QRectF(px, py, pill_w, pill_h)
        painter.setPen(QPen(QColor(self._palette.decide), 1.5))
        painter.setBrush(QColor(theme.NIGHT.face))
        painter.drawRoundedRect(pill, 6, 6)
        painter.setPen(QColor(theme.NIGHT.ink))
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, text)
