"""What the user sees: the bar with its dial, the box for typed requests, the outline around the next target, the
pointer ring that rests on a target before a click, and the frame around the screen in use (CR12).

The bar never takes the keyboard away from the app being worked in and is left out of screen captures, so the models do
not see it; so are the outline, the ring, the frame and the annotations. They only display; :mod:`openskydive.app`
decides what and when.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QContextMenuEvent,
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

from openskydive import marks, theme
from openskydive.geometry import Monitor, Point, Rect
from openskydive.recent import NUMBERS_S
from openskydive.theme import Palette, Tone
from openskydive.win32 import user32

Mode = Literal[
    "loading", "ready", "listening", "thinking", "acting", "confirm", "waiting", "paused", "done", "failed", "stopped"
]

# Dial ticks: one for every step a task may take (openskydive.agent.MAX_STEPS).
TICKS = 20
_EXCLUDE_FROM_CAPTURE = 0x11
MAX_ANNOTATIONS = 8
ANNOTATION_TTL_MS = 20_000
# Icons of "Segoe Fluent Icons", part of Windows 11.
_ICONS: dict[Mode, str] = {
    "loading": "\ue916", "ready": "\ue720", "listening": "\ue720", "thinking": "\ue9f5", "acting": "\ue8b0",
    "confirm": "\ue897", "waiting": "\ue769", "paused": "\ue769", "done": "\ue73e", "failed": "\ue711",
    "stopped": "\ue71a",
}  # fmt: skip
_TONES: dict[Mode, Tone] = {
    "loading": "calm", "ready": "calm", "listening": "active", "thinking": "active", "acting": "active",
    "confirm": "decide", "waiting": "calm", "paused": "decide", "done": "good", "failed": "bad",
    "stopped": "bad",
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
    partial: bool = False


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
        self.hands_free = False
        self.still = not theme.motion_allowed()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the dial."""
        colours, mode = self.palette_, self.display.mode
        tone_name: Tone = "active" if mode == "ready" and self.hands_free else _TONES[mode]
        tone = QColor(colours.tone(tone_name))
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
        elif mode in {"done", "failed", "stopped"} or (mode == "ready" and self.hands_free):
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
        body = QRectF(self.rect()).adjusted(self.dial.width() / 2, inset, -1, -inset)
        painter.drawRoundedRect(body, theme.STRAP_RADIUS_PX, theme.STRAP_RADIUS_PX)

    def set_palette(self, palette: Palette) -> None:
        """Apply a new theme palette live (CR19)."""
        self.palette_ = palette
        self.dial.palette_ = palette
        self.dial.update()
        self.update()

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
    # Pause controls (round 3, R12): Continue resumes the pause shown; Stop ends the task. Neither is an answer.
    resumed = Signal()
    stop_wanted = Signal()
    # A right click on the bar, at this point of the desktop; the app shows its menu there.
    menu_wanted = Signal(QPoint)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt name
        """Ask for the right-click menu."""
        self.menu_wanted.emit(event.globalPos())
        event.accept()

    def __init__(self, palette: Palette, bar_size: str = "normal") -> None:
        """Build the bar; nothing shows until :meth:`show_display`."""
        super().__init__(palette, Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._bar_size = bar_size if bar_size in theme.BAR_SCALES else "normal"
        self._scale = theme.BAR_SCALES[self._bar_size]
        self.title, self.detail, self.hint, self.picture = QLabel(), QLabel(), QLabel(), QLabel()
        self.queued = QLabel()
        self.no, self.yes = self._button("No", filled=False), self._button("Yes", filled=True)
        self.no.clicked.connect(lambda: self.answered.emit(False))
        self.yes.clicked.connect(lambda: self.answered.emit(True))
        self.continue_, self.stop = self._button("Continue", filled=True), self._button("Stop", filled=False)
        self.continue_.clicked.connect(lambda: self.resumed.emit())
        self.stop.clicked.connect(lambda: self.stop_wanted.emit())
        # The mode and the scope (CR12), such as "Preview · Only Excel"; hidden in Act mode without a scope.
        self.badge = QLabel()
        self.badge.setTextFormat(Qt.TextFormat.PlainText)
        self.badge.hide()
        # Lit microphone indicator shown whenever hands-free listening is active (CR13).
        self.mic_pill = QWidget()
        self.mic_pill.setObjectName("mic_pill")
        self.mic_pill.setAccessibleName("Hands-free listening")
        mic_row = QHBoxLayout(self.mic_pill)
        mic_row.setContentsMargins(theme.SPACE_S, 1, theme.SPACE_S, 1)
        mic_row.setSpacing(4)
        self._mic_icon = QLabel("\ue720")
        self._mic_text = QLabel("Hands-free")
        self._mic_text.setTextFormat(Qt.TextFormat.PlainText)
        mic_row.addWidget(self._mic_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        mic_row.addWidget(self._mic_text, 0, Qt.AlignmentFlag.AlignVCenter)
        self.mic_pill.hide()
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 2)
        header.setSpacing(theme.SPACE_S)
        header.addWidget(self.mic_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch()
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, theme.SPACE_S, 0, 0)
        buttons.setSpacing(theme.SPACE_M)
        buttons.addWidget(self.no)
        buttons.addWidget(self.yes)
        buttons.addWidget(self.continue_)
        buttons.addWidget(self.stop)
        buttons.addStretch()
        column = QVBoxLayout()
        column.setContentsMargins(0, theme.SPACE_M, 0, theme.SPACE_M)
        column.setSpacing(2)
        column.addStretch()
        column.addLayout(header)
        for widget in (self.title, self.detail, self.queued, self.picture):
            column.addWidget(widget)
        column.addLayout(buttons)
        column.addWidget(self.hint)
        column.addStretch()
        self.row.addLayout(column, 1)
        for label in (self.title, self.detail, self.hint, self.queued):
            # Titles and questions contain names from other apps, which must not be taken for markup.
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        self.queued.hide()
        self._apply_dimensions()
        self._apply_palette_styles()
        self._deadline = 0.0
        self._last_hint_key: tuple[int, bool, bool] | None = None
        self._timer = QTimer(self, interval=theme.FRAME_MS)
        self._timer.timeout.connect(self._tick)

    def _scaled(self, pixels: int, floor: int = 1) -> int:
        return max(floor, round(pixels * self._scale))

    def _apply_dimensions(self) -> None:
        dial_px = self._scaled(theme.DIAL_PX, 40)
        self.dial.setFixedSize(dial_px, dial_px)
        self.setMinimumHeight(dial_px)
        btn_w = self._scaled(theme.BUTTON_WIDTH_PX, 64)
        btn_h = self._scaled(theme.BUTTON_HEIGHT_PX, 24)
        for button in (self.no, self.yes, self.continue_, self.stop):
            button.setFixedSize(btn_w, btn_h)
            button.setFont(_font(theme.STATUS_FONT, self._scaled(theme.STATUS_PX), QFont.Weight.DemiBold))
        for label in (self.detail, self.hint):
            label.setFont(_font(theme.TEXT_FONT, self._scaled(theme.TEXT_PX)))
        self.queued.setFont(_font(theme.TEXT_FONT, self._scaled(theme.BADGE_PX), QFont.Weight.DemiBold))
        self.badge.setFont(_font(theme.TEXT_FONT, self._scaled(theme.BADGE_PX), QFont.Weight.DemiBold))
        self._mic_icon.setFont(_font(theme.ICON_FONT, self._scaled(theme.BADGE_PX)))
        self._mic_text.setFont(_font(theme.TEXT_FONT, self._scaled(theme.BADGE_PX), QFont.Weight.DemiBold))

    def _apply_palette_styles(self) -> None:
        palette = self.palette_
        self._style(self.title, palette.quiet if self.dial.display.partial else palette.ink)
        for label in (self.detail, self.hint, self.queued):
            self._style(label, palette.quiet)
        for button, filled in ((self.no, False), (self.yes, True), (self.continue_, True), (self.stop, False)):
            back, ink = (palette.button, palette.button_ink) if filled else (palette.strap, palette.ink)
            button.setStyleSheet(
                f"QPushButton {{ background: {back}; color: {ink}; "
                f"border: 1.5px solid {palette.edge}; border-radius: 8px; }}"
                f"QPushButton:hover {{ border-color: {palette.ink}; }}"
                f"QPushButton:pressed {{ border-width: 3px; }}"
                f"QPushButton:disabled {{ background: {palette.face}; color: {palette.quiet}; }}"
            )
        self.badge.setStyleSheet(
            f"color: {palette.ink}; background: {palette.face}; border: 1px solid {palette.edge};"
            f" border-radius: 6px; padding: 1px {theme.SPACE_S}px;"
        )
        self.mic_pill.setStyleSheet(
            f"QWidget#mic_pill {{ background: {palette.face}; border: 1px solid {palette.active};"
            f" border-radius: 6px; }}"
        )
        self._mic_icon.setStyleSheet(f"color: {palette.active}; background: transparent;")
        self._mic_text.setStyleSheet(f"color: {palette.ink}; background: transparent;")
        self.picture.setStyleSheet(f"border: 1.5px solid {palette.edge};")

    def set_palette(self, palette: Palette) -> None:
        """Apply ``palette`` to the bar immediately (CR19)."""
        super().set_palette(palette)
        self._apply_palette_styles()
        if self.isVisible():
            self.update()

    def set_bar_size(self, bar_size: str) -> None:
        """Apply ``bar_size`` (``small``, ``normal``, or ``large``) immediately (CR19)."""
        self._bar_size = bar_size if bar_size in theme.BAR_SCALES else "normal"
        self._scale = theme.BAR_SCALES[self._bar_size]
        self._apply_dimensions()
        if self.isVisible():
            self.show_display(self.dial.display)
        else:
            self.adjustSize()

    def _button(self, text: str, *, filled: bool) -> QPushButton:
        button = QPushButton(text)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return button

    def show_display(self, display: Display, monitor: Monitor | None = None) -> None:
        """Show ``display`` on ``monitor``, growing or shrinking to fit."""
        asking = display.mode == "confirm"
        self.dial.display, self.dial.remaining = display, 1.0
        self.title.setText(display.title)
        self._style(self.title, self.palette_.quiet if display.partial else self.palette_.ink)
        # A status is a label; an answer of several lines is reading matter.
        is_text = len(display.title) > theme.LONG_TITLE
        self.title.setFont(
            _font(theme.TEXT_FONT, self._scaled(theme.TEXT_PX) + 1)
            if is_text
            else _font(theme.STATUS_FONT, self._scaled(theme.STATUS_PX), QFont.Weight.DemiBold)
        )
        self.detail.setText(display.detail)
        self.detail.setVisible(bool(display.detail))
        self.queued.setVisible(bool(self.queued.text()))
        self.hint.setVisible(asking)
        self.picture.setVisible(asking and display.picture is not None)
        if asking and display.picture is not None:
            self.picture.setPixmap(_pixmap(display.picture))
        for button in (self.no, self.yes):
            button.setVisible(asking)
        for button in (self.continue_, self.stop):
            button.setVisible(display.mode == "paused")
        self._deadline = time.monotonic() + display.seconds
        self._last_hint_key = None
        self._layout_labels(asking)
        badge = self.badge.text()
        self.badge.setVisible(bool(badge))
        self.mic_pill.setVisible(self.dial.hands_free)
        queued = self.queued.text()
        self.setAccessibleName(
            f"{badge + '. ' if badge else ''}{display.title}. {display.detail}{' ' + queued if queued else ''}"
        )
        moving = display.mode in {"listening", "confirm"} or (
            display.mode in {"thinking", "loading"} and not self.dial.still
        )
        self._timer.start() if moving else self._timer.stop()
        self.place(monitor)
        self.dial.update()
        self.update()
        self.show()

    def _layout_labels(self, asking: bool = False) -> None:
        width = 0
        for label in (self.title, self.detail, self.queued, self.hint):
            label.setMinimumWidth(0)
            if asking and label is self.hint:
                self._update_hint(force=True)
            lines = label.text().splitlines() if label.isVisibleTo(self) else []
            natural = max((QFontMetrics(label.font()).horizontalAdvance(line) + 4 for line in lines), default=0)
            most = self._scaled(theme.LIST_WIDTH_PX) if len(lines) > 2 else self._scaled(theme.TEXT_WIDTH_PX)
            width = max(width, min(most, natural))
        label_width = max(width, self._scaled(160))
        for label in (self.title, self.detail, self.queued, self.hint):
            label.setFixedWidth(label_width)
            if label.isVisibleTo(self) and label.text():
                height = label.heightForWidth(label_width)
                if height < 0:
                    height = label.sizeHint().height()
                label.setFixedHeight(max(0, height))
            else:
                label.setFixedHeight(0)

    def arm(self, ready: bool) -> None:
        """Make Yes clickable; it is not in the first moment, in case a click was already on its way."""
        self.yes.setEnabled(ready)

    def set_badge(self, text: str) -> None:
        """Show ``text`` (the mode and the scope, CR12) above every display from now on; empty hides it."""
        self.badge.setText(text)
        if self.isVisible():
            self.badge.setVisible(bool(text))
            self.adjustSize()
            self.update()

    def set_queue(self, text: str) -> None:
        """Show the queued request summary on the bar, or hide it when empty (CR13)."""
        self.queued.setText(text)
        self.queued.setVisible(bool(text))
        self._layout_labels(self.dial.display.mode == "confirm")
        if self.isVisible():
            self.adjustSize()
            self.update()

    def set_hands_free(self, active: bool, window: bool = False) -> None:
        """Show or hide the lit microphone state on the bar (CR13)."""
        self.dial.hands_free = active
        self._mic_text.setText("Listening" if window else "Hands-free")
        self.mic_pill.setVisible(active)
        self.mic_pill.setAccessibleName("Hands-free listening window" if window else "Hands-free listening")
        self.dial.update()
        if self.isVisible():
            self.adjustSize()
            self.update()

    def yes_area(self, frame: Rect) -> Rect:
        """Return where Yes is on the desktop, given where Windows shows the bar; both in physical pixels.

        Qt places the button in device-independent pixels, which the screen's factor turns into physical ones. The
        guard reports where the real mouse button went down in physical pixels, and only there may a click on Yes count.
        """
        scale = self.devicePixelRatioF()
        corner = self.yes.mapTo(self, QPoint(0, 0))
        return Rect(
            frame.left + math.floor(corner.x() * scale),
            frame.top + math.floor(corner.y() * scale),
            frame.left + math.ceil((corner.x() + self.yes.width()) * scale),
            frame.top + math.ceil((corner.y() + self.yes.height()) * scale),
        )

    def set_level(self, level: float) -> None:
        """Show how loud the microphone hears the user."""
        self.dial.level = 0.6 * self.dial.level + 0.4 * level

    def _update_hint(self, *, force: bool = False) -> None:
        left = max(0, math.ceil(self._deadline - time.monotonic()))
        key = (left, self.dial.display.strict, self.dial.hands_free)
        if not force and key == getattr(self, "_last_hint_key", None):
            return
        self._last_hint_key = key
        if self.dial.display.strict:
            how = "Click, or hold the talk key and press Enter."
        elif self.dial.hands_free:
            how = "Click, or say yes or no."
        else:
            how = "Click, or hold the talk key and say yes or no."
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

    def __init__(self, palette: Palette, bar_size: str = "normal") -> None:
        """Build the box; :meth:`open` shows it."""
        super().__init__(palette, Qt.WindowType.Widget)
        self._bar_size = bar_size if bar_size in theme.BAR_SCALES else "normal"
        self._scale = theme.BAR_SCALES[self._bar_size]
        self.dial.display = Display("ready", "")
        self.field = QLineEdit()
        self.field.setPlaceholderText("Type what to do, then press Enter")
        self.field.setAccessibleName("What to do")
        # Long enough for the description of a macro.
        self.field.setMaxLength(2000)
        self.field.returnPressed.connect(self._submit)
        self.row.addWidget(self.field, 1, Qt.AlignmentFlag.AlignVCenter)
        self._apply_dimensions()
        self._apply_palette_styles()

    def _apply_dimensions(self) -> None:
        dial_px = max(40, round(theme.DIAL_PX * self._scale))
        self.dial.setFixedSize(dial_px, dial_px)
        self.field.setFont(_font(theme.STATUS_FONT, max(12, round(theme.STATUS_PX * self._scale))))
        self.field.setFixedSize(
            max(280, round(theme.TEXT_WIDTH_PX * self._scale)),
            max(28, round(theme.BUTTON_HEIGHT_PX * self._scale)),
        )

    def _apply_palette_styles(self) -> None:
        palette = self.palette_
        self.field.setStyleSheet(
            f"QLineEdit {{ color: {palette.ink}; background: transparent; border: none;"
            f" border-bottom: 2px solid {palette.active}; padding: 2px; placeholder-text-color: {palette.quiet}; }}"
        )

    def set_palette(self, palette: Palette) -> None:
        """Apply ``palette`` to the typed box live (CR19)."""
        super().set_palette(palette)
        self._apply_palette_styles()

    def set_bar_size(self, bar_size: str) -> None:
        """Apply ``bar_size`` to the typed box live (CR19)."""
        self._bar_size = bar_size if bar_size in theme.BAR_SCALES else "normal"
        self._scale = theme.BAR_SCALES[self._bar_size]
        self._apply_dimensions()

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


AnnotationStyle = Literal["circle", "box", "arrow", "underline", "line"]

#: The six mark colours (round 3, R17); they read on light and dark because every stroke carries a dark rim.
_MARK_COLOURS: dict[str, str] = {
    "red": "#E05548",
    "yellow": "#E8B33A",
    "green": "#3FA96A",
    "blue": "#4A8FD4",
    "purple": "#9B6FD0",
    "pink": "#D96FA8",
}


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
        self._numbers: list[tuple[int, Rect]] = []
        self._board: marks.Board | None = None
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.clear)
        # Every mark expires alone: one repeating 100 ms tick, running only while marks exist (round 3, R17).
        self._tick = QTimer(self)
        self._tick.setInterval(100)
        self._tick.timeout.connect(self._expire)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Exclude the annotation layer from captures so vision models see the real screen underneath."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def set_board(self, board: marks.Board) -> None:
        """Use the application's shared mark board (round 3, R17)."""
        self._board = board

    def _own_board(self) -> marks.Board:
        """The board of this overlay; one built on its own keeps its own board (round 3, R17)."""
        if self._board is None:
            self._board = marks.Board()
        return self._board

    def add_annotation(
        self, rect: Rect, style: AnnotationStyle, label: str, monitor: Monitor, milliseconds: int = ANNOTATION_TTL_MS
    ) -> None:
        """Add ``label`` callout on ``monitor``; this mark alone stays ``milliseconds`` from now (round 3, R17)."""
        try:
            self._own_board().add(rect, style, label, ttl=max(0, milliseconds) / 1000.0)
        except ValueError:
            return
        self._numbers.clear()
        self._appear(monitor)
        if not self._tick.isActive():
            self._tick.start()

    def show_numbers(self, numbered: Sequence[tuple[int, Rect]], monitor: Monitor) -> None:
        """Put each number at the corner of its control on ``monitor``, in place of everything shown before."""
        if self._board is not None:
            self._board.clear()
        self._numbers = list(numbered)
        self._appear(monitor)
        self._timer.start(round(NUMBERS_S * 1000))

    def _appear(self, monitor: Monitor) -> None:
        screen = _screen_of(monitor)
        self._monitor = monitor
        self._ratio = screen.devicePixelRatio()
        self.setGeometry(screen.geometry())
        self.show()
        self.update()

    def clear(self) -> None:
        """Remove all marks and numbers and hide the overlay."""
        self._timer.stop()
        self._tick.stop()
        if self._board is not None:
            self._board.clear()
        self._numbers.clear()
        self.hide()

    def _expire(self) -> None:
        """One 100 ms tick: drop what is due, repaint only on change, hide when nothing is left (R17, CR54)."""
        board = self._board
        if board is None:
            self._tick.stop()
            return
        changed = board.expire()
        if board.items():
            if changed:
                self.update()
            return
        self._tick.stop()
        self._numbers.clear()
        self.hide()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Render every live mark of this monitor with high-contrast double strokes (round 3, R17)."""
        items: tuple[marks.Mark, ...] = ()
        if self._monitor is not None and self._board is not None:
            mon = self._monitor.rect
            items = tuple(
                mark
                for mark in self._board.items()
                if mark.rect.left < mon.left + mon.width
                and mark.rect.left + mark.rect.width > mon.left
                and mark.rect.top < mon.top + mon.height
                and mark.rect.top + mark.rect.height > mon.top
            )
        if self._monitor is None or not (items or self._numbers):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = _font(theme.TEXT_FONT, theme.TEXT_PX, QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = QFontMetrics(font)

        for mark in items:
            box = self._local_rect(mark.rect)
            self._draw_shape(painter, mark.style, box, _MARK_COLOURS.get(mark.color, self._palette.decide))
            if mark.label.strip():
                self._draw_label(painter, metrics, mark.label.strip(), box)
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

    def _draw_shape(self, painter: QPainter, style: str, box: QRectF, colour: str | None = None) -> None:
        """Draw the shape with a dark rim first, so it reads on light and dark (round 3, R17)."""
        painter.setBrush(Qt.BrushStyle.NoBrush)
        stroke = colour if colour else self._palette.decide
        for ink, width in ((theme.NIGHT.face, 6.0), (stroke, 3.0)):
            pen = QPen(QColor(ink), width)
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
            elif style == "underline":
                y = box.bottom() - 4.0
                painter.drawLine(QPointF(box.left(), y), QPointF(box.right(), y))
            elif style == "line":
                painter.drawLine(QPointF(box.left(), box.bottom()), QPointF(box.right(), box.top()))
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


def _logical(point: Point, monitor: Monitor) -> QPointF:
    """Turn a desktop pixel, which is physical, into Qt's coordinates on the screen that shows ``monitor``."""
    screen = _screen_of(monitor)
    ratio, origin = screen.devicePixelRatio() or 1.0, screen.geometry().topLeft()
    return QPointF(
        origin.x() + (point.x - monitor.rect.left) / ratio, origin.y() + (point.y - monitor.rect.top) / ratio
    )


def _overlay_flags() -> Qt.WindowType:
    """Return the window flags of everything drawn over other apps: on top, no frame, no focus, clicks pass through."""
    return (
        Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.Tool
        | Qt.WindowType.WindowTransparentForInput
        | Qt.WindowType.WindowDoesNotAcceptFocus
    )


class PointerRing(QWidget):
    """A ring that glides to where a click is about to land and rests there, so the person sees it first (CR12).

    Clicks pass through it and screen captures leave it out, like the bar, so it changes neither what the models see
    nor where a click lands. With animations switched off in Windows it appears in place without moving.
    """

    def __init__(self, palette: Palette) -> None:
        """Build the ring; :meth:`glide_to` shows it."""
        super().__init__(None, _overlay_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._palette = palette
        # Room for the larger ring with which it appears.
        self.setFixedSize(theme.POINTER_PX * 2, theme.POINTER_PX * 2)
        self.still = not theme.motion_allowed()
        self._start = self._end = QPointF()
        self._began = 0.0
        self._glide = 0.0
        self._appearing = False
        self._frames = QTimer(self, interval=theme.FRAME_MS)
        self._frames.timeout.connect(self._frame)
        self._linger = QTimer(self, singleShot=True)
        self._linger.timeout.connect(self.hide)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the ring out of every screen capture, so the models and the checks before a click never see it."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def glide_to(self, at: Point, monitor: Monitor, hold: float) -> float:
        """Move to ``at`` on ``monitor``: from where the ring is while it still shows, else appear there.

        Args:
            at: Where the click will land, in desktop pixels.
            monitor: The monitor that shows ``at``.
            hold: How long the ring rests there before the click, in seconds.

        Returns:
            The seconds until the click may come: the glide and ``hold``.
        """
        end = _logical(at, monitor)
        moving = self.isVisible() and not self.still
        self._start, self._end = (self._centre() if moving else end), end
        self._appearing = not moving and not self.still
        self._glide = 0.0 if self.still else theme.POINTER_GLIDE_S
        self._began = time.monotonic()
        self._place(self._start)
        self.show()
        self.raise_()
        if self._glide:
            self._frames.start()
        total = self._glide + hold
        # It stays a moment after the click, so the person can see where it went.
        self._linger.start(round((total + theme.POINTER_LINGER_S) * 1000))
        return total

    def progress(self) -> float:
        """Return how far the glide has come, from 0 to 1."""
        if not self._glide:
            return 1.0
        return min(1.0, (time.monotonic() - self._began) / self._glide)

    def _eased(self) -> float:
        """Return the progress slowed towards the end, so the ring settles onto the target instead of hitting it."""
        return 1.0 - (1.0 - self.progress()) ** 3

    def _frame(self) -> None:
        if not self._appearing:
            self._place(self._start + (self._end - self._start) * self._eased())
        self.update()
        if self.progress() >= 1.0:
            self._frames.stop()

    def _centre(self) -> QPointF:
        return QPointF(self.x() + self.width() / 2, self.y() + self.height() / 2)

    def _place(self, centre: QPointF) -> None:
        self.move(round(centre.x() - self.width() / 2), round(centre.y() - self.height() / 2))

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the ring in the theme's accent with a light halo and a dark rim, so it shows on any background."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        centre = QPointF(self.width() / 2, self.height() / 2)
        radius = theme.POINTER_PX / 2
        if self._appearing:
            # It appears larger and closes in on the target.
            radius *= 1.0 + 0.6 * (1.0 - self._eased())
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for colour, width, inset in (
            (theme.HALO, 8.0, 0.0),
            (self._palette.active, 4.0, 0.0),
            (theme.NIGHT.face, 1.5, 2.75),
        ):
            painter.setPen(QPen(QColor(colour), width))
            painter.drawEllipse(centre, radius - inset, radius - inset)
        painter.setPen(Qt.PenStyle.NoPen)
        for colour, size in ((theme.HALO, 4.5), (self._palette.active, 3.0)):
            painter.setBrush(QColor(colour))
            painter.drawEllipse(centre, size, size)


class ScreenBorder(QWidget):
    """A thin frame around the screen that a task works on, while it runs (CR12).

    Clicks pass through it and screen captures leave it out, so it is never part of what the models see.
    """

    def __init__(self, palette: Palette) -> None:
        """Build the frame; :meth:`mark` shows it."""
        super().__init__(None, _overlay_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._palette = palette
        self.device = ""

    def set_palette(self, palette: Palette) -> None:
        """Update the screen border palette live (CR19)."""
        self._palette = palette
        if self.isVisible():
            self.update()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the frame out of every screen capture."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)

    def mark(self, monitor: Monitor) -> None:
        """Frame ``monitor``, moving the frame there if it showed another screen."""
        geometry = _screen_of(monitor).geometry()
        if self.isVisible() and self.device == monitor.device and self.geometry() == geometry:
            return
        self.device = monitor.device
        self.setGeometry(geometry)
        self.show()
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802 - Qt name
        """Draw the frame in the theme's accent, with a dark edge that keeps it visible on light content."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        width = float(theme.BORDER_PX)
        for colour, pen in ((theme.NIGHT.face, width + 2.0), (self._palette.active, width)):
            painter.setPen(QPen(QColor(colour), pen))
            painter.drawRect(QRectF(self.rect()).adjusted(pen / 2, pen / 2, -pen / 2, -pen / 2))
