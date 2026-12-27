"""The windows of the right-click menu: the box for pausing confirmations, the choice of a scope (CR12), and the chat
with the brain.

All use the bar's design tokens (:mod:`openskydive.theme`) and are left out of screen captures, so the vision models
never read the user's chat or click into these windows. They only display and collect input;
:mod:`openskydive.app` decides what happens.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QShowEvent,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from openskydive import theme
from openskydive.chat import ChatError
from openskydive.geometry import Monitor, Rect
from openskydive.history import HistoryStore, TaskRecord, group_tasks
from openskydive.scope import MIN_REGION_PX, Scope
from openskydive.talk import MAX_MESSAGE_CHARS, Conversation, Stopped
from openskydive.theme import Palette
from openskydive.waiver import MAX_HOURS, seconds_of
from openskydive.win32 import user32

log = logging.getLogger(__name__)

_EXCLUDE_FROM_CAPTURE = 0x11
CHAT_WIDTH_PX, CHAT_HEIGHT_PX = 560, 640
INPUT_HEIGHT_PX = 84
# A choice in the scope box is a whole row high, well above the 24 px a pointer target needs; a long list scrolls.
SCOPE_ROW_PX, SCOPE_LIST_PX = 32, 380


def _font(family: str, pixels: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    font = QFont(family)
    font.setPixelSize(pixels)
    font.setWeight(weight)
    return font


def _sheet(palette: Palette) -> str:
    """Return the style of both windows, made only of design tokens."""
    return (
        f"QWidget {{ background: {palette.strap}; color: {palette.ink}; }}"
        f"QLabel {{ background: transparent; }}"
        f"QSpinBox, QPlainTextEdit, QTextEdit, QLineEdit, QListWidget {{ background: {palette.face};"
        f" color: {palette.ink}; border: 1.5px solid {palette.edge}; border-radius: 8px; padding: {theme.SPACE_S}px; }}"
        f"QSpinBox:focus, QPlainTextEdit:focus, QTextEdit:focus, QLineEdit:focus, QListWidget:focus {{"
        f" border-color: {palette.active}; }}"
        f"QListWidget::item {{ padding: {theme.SPACE_S}px; border: 1.5px solid transparent; border-radius: 6px;"
        f" min-height: 28px; }}"
        f"QListWidget::item:selected {{ background: {palette.strap}; border-color: {palette.active};"
        f" color: {palette.ink}; }}"
        f"QPushButton {{ background: {palette.strap}; color: {palette.ink}; border: 1.5px solid {palette.edge};"
        f" border-radius: 8px; min-height: {theme.BUTTON_HEIGHT_PX}px; min-width: {theme.BUTTON_WIDTH_PX}px;"
        f" padding: 0 {theme.SPACE_M}px; }}"
        f"QPushButton:hover {{ border-color: {palette.ink}; }}"
        f"QPushButton:focus {{ border: 2.5px solid {palette.active}; }}"
        f"QPushButton:pressed {{ border-width: 3px; }}"
        f"QPushButton:default {{ background: {palette.button}; color: {palette.button_ink}; }}"
        f"QPushButton:disabled {{ background: {palette.face}; color: {palette.quiet}; }}"
        f"QRadioButton {{ background: transparent; min-height: {SCOPE_ROW_PX}px; padding: 0 {theme.SPACE_S}px;"
        f" border: 2px solid transparent; border-radius: 6px; spacing: {theme.SPACE_S}px; }}"
        f"QRadioButton:focus {{ border-color: {palette.active}; }}"
        # The circle of a choice is drawn here, so it shows in both themes: an outline, filled with a dot when chosen.
        f"QRadioButton::indicator {{ width: 14px; height: 14px; border: 2px solid {palette.quiet}; border-radius: 9px;"
        f" background: {palette.face}; }}"
        f"QRadioButton::indicator:checked {{ border-color: {palette.active}; background: qradialgradient(cx: 0.5,"
        f" cy: 0.5, radius: 0.5, fx: 0.5, fy: 0.5, stop: 0 {palette.active}, stop: 0.55 {palette.active},"
        f" stop: 0.6 {palette.face}, stop: 1 {palette.face}); }}"
        f"QScrollArea {{ border: none; }}"
    )


class _Private(QWidget):
    """A window that screen captures leave out, as the bar is."""

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the window out of every screen capture, including the assistant's own."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)


class PauseDialog(QDialog):
    """Asks how long to pause the ordinary confirmations, in hours, minutes and seconds."""

    def __init__(self, palette: Palette, parent: QWidget | None = None, default_minutes: int = 15) -> None:
        """Build the dialog with ``default_minutes`` filled in."""
        super().__init__(parent, Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("Pause confirmations")
        self.setStyleSheet(_sheet(palette))
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        explain = QLabel(
            "Until the time is up, questions about ordinary steps are answered yes without asking you. "
            "Deleting, replacing text, running commands, sending, mail, messages and publishing still ask."
        )
        explain.setWordWrap(True)
        explain.setMaximumWidth(theme.TEXT_WIDTH_PX)
        self.hours, self.minutes, self.seconds = (
            self._box(MAX_HOURS, " h"),
            self._box(59, " min"),
            self._box(59, " s"),
        )
        clamped = max(1, min(MAX_HOURS * 60 + 59, default_minutes))
        self.hours.setValue(clamped // 60)
        self.minutes.setValue(clamped % 60)
        grid = QGridLayout()
        grid.setHorizontalSpacing(theme.SPACE_M)
        for place, (text, box) in enumerate(
            (("Hours", self.hours), ("Minutes", self.minutes), ("Seconds", self.seconds))
        ):
            label = QLabel(f"&{text}")
            label.setBuddy(box)
            box.setAccessibleName(text)
            grid.addWidget(label, 0, place)
            grid.addWidget(box, 1, place)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.start = self.buttons.addButton("Pause", QDialogButtonBox.ButtonRole.AcceptRole)
        self.start.setDefault(True)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addWidget(explain)
        column.addLayout(grid)
        column.addWidget(self.buttons)
        # Connected only now that Pause exists; setting the first value above must not reach it.
        for box in (self.hours, self.minutes, self.seconds):
            box.valueChanged.connect(self._changed)
        self._changed()

    def _box(self, top: int, suffix: str) -> QSpinBox:
        box = QSpinBox()
        # Typing, the arrow keys and the wheel change the value; the tiny arrow buttons would be too small to hit.
        box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        box.setRange(0, top)
        box.setSuffix(suffix)
        box.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX))
        box.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        return box

    def _changed(self) -> None:
        """Allow Pause only for a length of at least one second."""
        self.start.setEnabled(self.duration() > 0)

    def duration(self) -> int:
        """Return the entered length in seconds, 0 if it is not a valid pause."""
        try:
            return seconds_of(self.hours.value(), self.minutes.value(), self.seconds.value())
        except ValueError:
            return 0

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the dialog out of screen captures."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)


def _shown(text: str) -> str:
    """Return ``text`` for a button label: a single ``&`` would otherwise underline the next letter as a shortcut."""
    return text.replace("&", "&&")


class ScopeDialog(QDialog):
    """Asks where OpenSkyDive may look and act: everywhere, the windows of one program, or one screen (CR12).

    The arrow keys move between the choices, Enter takes the one chosen and Esc leaves everything as it was.
    """

    def __init__(
        self, palette: Palette, offered: Sequence[Scope], current: Scope | None, parent: QWidget | None = None
    ) -> None:
        """Build the dialog with the current scope chosen.

        Args:
            palette: The theme of the bar.
            offered: The programs with an open window and the screens, from :func:`openskydive.scope.choices`.
            current: The scope that is set now, or ``None`` for everywhere.
            parent: The window it belongs to, if any.
        """
        super().__init__(parent, Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("Scope")
        self.setStyleSheet(_sheet(palette))
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        explain = QLabel(
            "Choose where OpenSkyDive may look and act until you change it or quit. It sees nothing outside and "
            "refuses steps there. Blocked windows and questions stay as they are."
        )
        explain.setWordWrap(True)
        explain.setMaximumWidth(theme.TEXT_WIDTH_PX)
        self._offered = list(offered)
        self._group = QButtonGroup(self)
        rows = QVBoxLayout()
        rows.setSpacing(2)
        everywhere = self._choice("Everywhere", "Every app and every screen", rows, -1)
        sections = (("Programs with an open window", "program"), ("Screens", "screen"))
        for heading, kind in sections:
            numbered = [(i, s) for i, s in enumerate(self._offered) if s.kind == kind]
            if not numbered:
                continue
            label = QLabel(heading)
            label.setStyleSheet(f"color: {palette.quiet}; padding-top: {theme.SPACE_S}px;")
            rows.addWidget(label)
            for number, choice in numbered:
                name = choice.name if kind == "program" else choice.name[:1].upper() + choice.name[1:]
                self._choice(name, f"Only {choice.name}", rows, number)
        rows.addStretch()
        inner = QWidget()
        inner.setLayout(rows)
        area = QScrollArea()
        area.setWidget(inner)
        area.setWidgetResizable(True)
        area.setMaximumHeight(SCOPE_LIST_PX)
        area.setMinimumWidth(theme.TEXT_WIDTH_PX)
        chosen = next((i for i, s in enumerate(self._offered) if s == current), -1) if current else -1
        (self._group.button(chosen) or everywhere).setChecked(True)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.use = self.buttons.addButton("Use this", QDialogButtonBox.ButtonRole.AcceptRole)
        self.use.setDefault(True)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addWidget(explain)
        column.addWidget(area)
        column.addWidget(self.buttons)
        # A style sheet stops the dialog's font from reaching its children, which would fall back to the system font.
        for child in self.findChildren(QWidget):
            child.setFont(self.font())
        (self._group.checkedButton() or everywhere).setFocus()

    def _choice(self, text: str, spoken: str, rows: QVBoxLayout, number: int) -> QRadioButton:
        """Add one choice; ``number`` is its place in the offered list, or -1 for everywhere."""
        button = QRadioButton(_shown(text))
        button.setAccessibleName(spoken)
        self._group.addButton(button, number)
        rows.addWidget(button)
        return button

    def chosen(self) -> Scope | None:
        """Return the scope that is chosen, or ``None`` for everywhere."""
        number = self._group.checkedId()
        return self._offered[number] if 0 <= number < len(self._offered) else None

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the dialog out of screen captures: it lists the user's programs."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)


class RegionOverlay(QDialog):
    """A dimmed screen the user drags a rectangle on; that area becomes a region scope (R14).

    Dragging with the left button draws the rectangle; releasing accepts it when it is at least ``MIN_REGION_PX`` on
    each side in desktop pixels. Esc or a right click cancels and changes nothing. The rectangle is translated from
    Qt's logical pixels to desktop pixels with the monitor's scale, as the bar and the pointer ring do.
    """

    def __init__(self, palette: Palette, monitor: Monitor, parent: QWidget | None = None) -> None:
        """Build the overlay on ``monitor``; :meth:`exec` waits for the drag."""
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
        super().__init__(parent, flags)
        self.setWindowTitle("Choose an area")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._palette = palette
        self._monitor = monitor
        self._start: QPointF | None = None
        self._current: QPointF | None = None
        self._chosen: Rect | None = None
        screens = QApplication.screens()
        wanted = monitor.device.rsplit("\\", 1)[-1]
        screen = next((s for s in screens if wanted and s.name().endswith(wanted)), screens[0] if screens else None)
        self._ratio = (screen.devicePixelRatio() or 1.0) if screen is not None else 1.0
        if screen is not None:
            self.setGeometry(screen.geometry())
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def chosen(self) -> Rect | None:
        """Return the rectangle that was dragged, in desktop pixels, or ``None`` when nothing was chosen."""
        return self._chosen

    def _physical(self, start: QPointF, end: QPointF) -> Rect:
        """Turn two logical points of this overlay into a desktop-pixel rectangle."""
        left, right = sorted((start.x(), end.x()))
        top, bottom = sorted((start.y(), end.y()))
        return Rect(
            self._monitor.rect.left + round(left * self._ratio),
            self._monitor.rect.top + round(top * self._ratio),
            self._monitor.rect.left + round(right * self._ratio),
            self._monitor.rect.top + round(bottom * self._ratio),
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt name
        """Start the rectangle on a left press; a right press cancels."""
        if event.button() == Qt.MouseButton.LeftButton:
            self._start = self._current = event.position()
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.reject()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt name
        """Follow the pointer while the button is held."""
        if self._start is not None:
            self._current = event.position()
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt name
        """Accept a large enough rectangle; a stray click starts over."""
        if self._start is None or event.button() != Qt.MouseButton.LeftButton:
            return
        self._current = event.position()
        rect = self._physical(self._start, self._current)
        if rect.width >= MIN_REGION_PX and rect.height >= MIN_REGION_PX:
            self._chosen = rect
            self.accept()
            return
        self._start = self._current = None
        self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Esc leaves everything as it was."""
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, _event: object) -> None:  # noqa: N802 - Qt name
        """Dim the screen, outline the dragged rectangle and say what to do."""
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 110))
        painter.setPen(QPen(QColor(self._palette.face), 3))
        painter.drawText(
            QRectF(0, 24, self.width(), 32),
            Qt.AlignmentFlag.AlignHCenter,
            "Drag a rectangle to choose the area. Esc cancels.",
        )
        if self._start is not None and self._current is not None:
            left, right = sorted((self._start.x(), self._current.x()))
            top, bottom = sorted((self._start.y(), self._current.y()))
            selection = QRectF(left, top, right - left, bottom - top)
            painter.fillRect(selection, QColor(self._palette.decide))
            painter.setPen(QPen(QColor(self._palette.face), 2))
            painter.drawRect(selection)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the overlay out of screen captures."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)


class PracticeWindow(QDialog):
    """The "Try it" practice window: a sample note and the scripted demo over the real rules (R13).

    It needs no model, microphone or Windows permission. The Save and Send buttons belong to the simulated note;
    "Run the demo" plays the scripted task on a background worker thread so ``confirm()`` and ``highlight()`` on the
    main thread never deadlock (CR52).
    """

    _demo_finished = Signal(object, str)

    def __init__(self, palette: Palette, run_demo: Callable[[], Any], parent: QWidget | None = None) -> None:
        """Build the window; ``run_demo`` returns a practice result and may ask the owner a question."""
        super().__init__(parent, Qt.WindowType.WindowStaysOnTopHint)
        self.setModal(False)
        self.setWindowTitle("Try it — practice note")
        self.setStyleSheet(_sheet(palette))
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self._run_demo = run_demo
        self._running_demo = False
        self._demo_finished.connect(self._on_demo_finished)
        explain = QLabel(
            "This sample window needs no models, microphone or permissions. Typing and saving are simulated over the "
            "real safety rules; the send was not asked for, so the gate asks before it goes out."
        )
        explain.setWordWrap(True)
        explain.setMaximumWidth(theme.TEXT_WIDTH_PX)
        self.note = QPlainTextEdit()
        self.note.setPlainText("hello from practice")
        self.note.setAccessibleName("Practice note text")
        self.note.setMaximumHeight(120)
        self.save = QPushButton("Save")
        self.send = QPushButton("Send")
        self._result: QLabel = QLabel("")
        for button in (self.save, self.send):
            button.setToolTip("A simulated button of the sample note")
            button.clicked.connect(lambda _checked=False: self._result.setText("Use Run the demo to see the steps."))
        self.run_button = QPushButton("Run the demo")
        self.run_button.clicked.connect(lambda _checked=False: self._run())
        self._result.setWordWrap(True)
        self._result.setMaximumWidth(theme.TEXT_WIDTH_PX)
        self._result.setStyleSheet(f"color: {palette.quiet};")
        row = QHBoxLayout()
        row.addWidget(self.save)
        row.addWidget(self.send)
        row.addStretch()
        row.addWidget(self.run_button)
        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addWidget(explain)
        column.addWidget(self.note)
        column.addLayout(row)
        column.addWidget(self._result)
        for child in self.findChildren(QWidget):
            child.setFont(self.font())

    def _run(self) -> None:
        """Run the scripted demo off the Qt thread so bar questions and highlights never deadlock (CR52)."""
        if self._running_demo:
            return
        self._running_demo = True
        self.run_button.setEnabled(False)
        self._result.setText("Running the demo…")

        def worker() -> None:
            try:
                result = self._run_demo()
            except Exception as exc:  # noqa: BLE001 - the window must say what happened, never crash the app
                self._demo_finished.emit(None, str(exc))
                return
            self._demo_finished.emit(result, "")

        threading.Thread(target=worker, name="practice-demo", daemon=True).start()

    def _on_demo_finished(self, result: Any, error: str) -> None:
        """Render the finished demo steps back on the Qt thread."""
        self._running_demo = False
        self.run_button.setEnabled(True)
        if error or result is None:
            self._result.setText(f"The demo could not run: {error or 'unknown error'}")
            return
        lines = [f"{step.number}. {step.call.tool} -> {step.outcome.text}" for step in result.steps]
        self._result.setText("\n".join([*lines, "", result.message()]))

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt name
        """Keep the practice window out of screen captures."""
        super().showEvent(event)
        user32.SetWindowDisplayAffinity(int(self.winId()), _EXCLUDE_FROM_CAPTURE)


class _Relay(QObject):
    """Carries the reply from the chat worker to the window; Qt queues signals that cross threads."""

    piece = Signal(str)
    ended = Signal(str, str)


class ChatWindow(_Private):
    """A chat with the brain that the user can hide and bring back; the conversation stays until the app quits."""

    def __init__(self, palette: Palette, conversation: Conversation, model: str) -> None:
        """Build the window; :meth:`bring` shows it.

        Args:
            palette: The theme of the bar.
            conversation: Where messages go.
            model: The model's name, for the title and the labels.
        """
        super().__init__(None, Qt.WindowType.Window)
        self._palette, self._conversation, self.model = palette, conversation, model
        self.setWindowTitle(f"OpenSkyDive chat: {model}")
        self.setStyleSheet(_sheet(palette))
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self.resize(CHAT_WIDTH_PX, CHAT_HEIGHT_PX)
        self.transcript = QTextEdit(readOnly=True)
        self.transcript.setAccessibleName("Conversation")
        self.transcript.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX + 1))
        self.transcript.setPlaceholderText(f"Write to {model} below. It only talks; it cannot see or use your screen.")
        self.field = QPlainTextEdit()
        self.field.setAccessibleName("Your message")
        self.field.setPlaceholderText("Write a message. Enter sends, Shift+Enter starts a new line.")
        self.field.setFixedHeight(INPUT_HEIGHT_PX)
        self.field.installEventFilter(self)
        self.status = QLabel("")
        self.status.setStyleSheet(f"color: {palette.quiet};")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.send_button, self.stop_button = QPushButton("Send"), QPushButton("Stop")
        self.clear_button, self.hide_button = QPushButton("New chat"), QPushButton("Hide")
        self.send_button.setDefault(True)
        self.send_button.clicked.connect(self._send)
        self.stop_button.clicked.connect(self._stop_reply)
        self.clear_button.clicked.connect(self._clear)
        self.hide_button.clicked.connect(self.hide)
        buttons = QHBoxLayout()
        buttons.setSpacing(theme.SPACE_M)
        for button in (self.clear_button, self.hide_button):
            buttons.addWidget(button)
        buttons.addStretch()
        for button in (self.stop_button, self.send_button):
            buttons.addWidget(button)
        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addWidget(self.transcript, 1)
        column.addWidget(self.field)
        column.addWidget(self.status)
        column.addLayout(buttons)
        self._relay = _Relay()
        self._relay.piece.connect(self._add_piece)
        self._relay.ended.connect(self._ended)
        self._worker = ThreadPoolExecutor(1, "chat")
        self._stop = threading.Event()
        self._busy = False
        self._show_busy(False)

    # --- showing -----------------------------------------------------------------------------------------------------

    def bring(self) -> None:
        """Show the window in front with the cursor in the message field."""
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        self.field.setFocus()

    def _write(self, who: str, text: str) -> None:
        """Add a turn to the transcript as plain text; the model's words are never read as markup."""
        cursor = self.transcript.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not self.transcript.document().isEmpty():
            cursor.insertBlock()
            cursor.insertBlock()
        name = QTextCharFormat()
        name.setFontWeight(QFont.Weight.DemiBold)
        name.setForeground(QColor(self._palette.ink))
        cursor.insertText(f"{who}\n", name)
        cursor.insertText(text, QTextCharFormat())
        self.transcript.setTextCursor(cursor)
        self.transcript.ensureCursorVisible()

    def _add_piece(self, text: str) -> None:
        cursor = self.transcript.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text, QTextCharFormat())
        self.transcript.setTextCursor(cursor)
        self.transcript.ensureCursorVisible()

    def _show_busy(self, busy: bool) -> None:
        self._busy = busy
        self.send_button.setEnabled(not busy)
        self.clear_button.setEnabled(not busy)
        self.stop_button.setEnabled(busy)

    # --- sending -----------------------------------------------------------------------------------------------------

    def _send(self) -> None:
        text = self.field.toPlainText().strip()
        if self._busy or not text:
            return
        if len(text) > MAX_MESSAGE_CHARS:
            self.status.setText(f"That message is too long: at most {MAX_MESSAGE_CHARS} characters.")
            return
        self.field.clear()
        self._write("You", text)
        self._write(self.model, "")
        self._stop.clear()
        self._show_busy(True)
        self.status.setText(f"{self.model} is writing")
        self._worker.submit(self._reply, text)

    def _reply(self, text: str) -> None:
        """Get the reply, in the chat worker; whatever happens, the window hears that it ended."""
        try:
            self._conversation.send(text, self._relay.piece.emit, self._stop)
        except Stopped:
            self._relay.ended.emit("stopped", "")
        except ChatError:
            self._relay.ended.emit("failed", text)
        except Exception:  # noqa: BLE001 - whatever it is, the window must leave the writing state
            log.exception("chat failed")
            self._relay.ended.emit("failed", text)
        else:
            self._relay.ended.emit("done", "")

    def _ended(self, how: str, text: str) -> None:
        self._show_busy(False)
        if how == "done":
            self.status.setText("")
        elif how == "stopped":
            self.status.setText("Stopped.")
        else:
            self._add_piece("(no reply)")
            self.status.setText(f"{self.model} did not answer. Check that Magnitude runs, then send the message again.")
            if not self.field.toPlainText().strip():
                self.field.setPlainText(text)
        self.field.setFocus()

    def _stop_reply(self) -> None:
        self._stop.set()

    def _clear(self) -> None:
        if self._busy:
            return
        self._conversation.clear()
        self.transcript.clear()
        self.status.setText("")

    def close_for_good(self) -> None:
        """Stop a reply that is being written and let the worker go; called when the app quits."""
        self._stop.set()
        self._worker.shutdown(wait=False, cancel_futures=True)
        self.hide()

    # --- keys and closing --------------------------------------------------------------------------------------------

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt name
        """Send on Enter in the message field; Shift+Enter makes a new line."""
        if (
            watched is self.field
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}
            and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self._send()
            return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Hide on Esc; the conversation stays."""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Closing only hides the window, so the conversation is still there next time."""
        event.ignore()
        self.hide()


HISTORY_WIDTH_PX, HISTORY_HEIGHT_PX = 900, 620
REPLAY_INTERVAL_MS = 1200


class HistoryWindow(_Private):
    """Task history, five-clock timings, read-only step replay, and one-step wipe (CR14).

    Excluded from screen captures via :class:`_Private`. Replay displays saved pictures and readable lines only; it
    has no path to input injection.
    """

    rerun_requested = Signal(str)
    wiped = Signal()

    def __init__(
        self,
        palette: Palette,
        store: HistoryStore,
        history_days: int = 30,
        picture_days: int = 7,
        pictures_enabled: bool = False,
        lang: str = "en",
        on_wipe_memory: Callable[[], None] | None = None,
    ) -> None:
        """Build the history window; :meth:`bring` refreshes and shows it."""
        super().__init__(None, Qt.WindowType.Window)
        self._palette = palette
        self._store = store
        self._history_days = history_days
        self._picture_days = picture_days
        self._pictures_enabled = pictures_enabled
        self._lang = lang
        self._on_wipe_memory = on_wipe_memory
        self._tasks: list[TaskRecord] = []
        self._current_task: TaskRecord | None = None
        self._replay_index = 0
        self._play_timer = QTimer(self, interval=REPLAY_INTERVAL_MS)
        self._play_timer.timeout.connect(self._advance_replay)

        self.setWindowTitle("OpenSkyDive history")
        self.setStyleSheet(_sheet(palette))
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self.resize(HISTORY_WIDTH_PX, HISTORY_HEIGHT_PX)
        self.setMinimumSize(720, 480)

        self.search_box = QLineEdit()
        self.search_box.setAccessibleName("Search history")
        self.search_box.setPlaceholderText("Search tasks and steps")
        self.search_box.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.search_box.textChanged.connect(lambda _text: self.refresh())

        self.lang_button = QPushButton("EN" if self._lang == "en" else "FR")
        self.lang_button.setAccessibleName("Switch step language")
        self.lang_button.setMinimumWidth(64)
        self.lang_button.clicked.connect(self._toggle_language)

        effective_picture_days = min(history_days, picture_days)
        pic_note = (
            f"pictures on ({effective_picture_days} days)"
            if pictures_enabled
            else f"pictures off ({effective_picture_days} days)"
        )
        self.retention_label = QLabel(f"Kept {history_days} days · {pic_note}")
        self.retention_label.setTextFormat(Qt.TextFormat.PlainText)
        self.retention_label.setStyleSheet(f"color: {palette.quiet};")

        top_bar = QHBoxLayout()
        top_bar.setSpacing(theme.SPACE_M)
        top_bar.addWidget(self.search_box, 1)
        top_bar.addWidget(self.lang_button)
        top_bar.addWidget(self.retention_label)

        self.task_list = QListWidget()
        self.task_list.setAccessibleName("Past tasks")
        self.task_list.setMinimumWidth(310)
        self.task_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.task_list.currentRowChanged.connect(self._on_task_selected)

        self.task_header = QLabel("Select a task")
        self.task_header.setTextFormat(Qt.TextFormat.PlainText)
        self.task_header.setWordWrap(True)
        self.task_meta = QLabel("")
        self.task_meta.setTextFormat(Qt.TextFormat.PlainText)
        self.task_meta.setWordWrap(True)
        self.task_meta.setStyleSheet(f"color: {palette.quiet};")

        self.step_list = QListWidget()
        self.step_list.setAccessibleName("Task steps")
        self.step_list.setWordWrap(True)

        steps_page = QWidget()
        steps_layout = QVBoxLayout(steps_page)
        steps_layout.setContentsMargins(0, 0, 0, 0)
        steps_layout.setSpacing(theme.SPACE_S)
        steps_layout.addWidget(self.task_header)
        steps_layout.addWidget(self.task_meta)
        steps_layout.addWidget(self.step_list, 1)

        self.replay_picture = QLabel("No picture saved for this step.")
        self.replay_picture.setTextFormat(Qt.TextFormat.PlainText)
        self.replay_picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.replay_picture.setMinimumHeight(260)
        self.replay_picture.setStyleSheet(
            f"background: {palette.face}; color: {palette.quiet}; border: 1.5px solid {palette.edge};"
            f" border-radius: 8px; padding: {theme.SPACE_S}px;"
        )
        self.replay_caption = QLabel("")
        self.replay_caption.setTextFormat(Qt.TextFormat.PlainText)
        self.replay_caption.setWordWrap(True)
        self.replay_timing = QLabel("")
        self.replay_timing.setTextFormat(Qt.TextFormat.PlainText)
        self.replay_timing.setWordWrap(True)
        self.replay_timing.setStyleSheet(f"color: {palette.quiet};")

        self.prev_step_button = QPushButton("Previous")
        self.play_button = QPushButton("Play")
        self.next_step_button = QPushButton("Next")
        self.back_button = QPushButton("Back to steps")
        self.prev_step_button.clicked.connect(lambda: self._step_replay(-1))
        self.play_button.clicked.connect(self._toggle_play)
        self.next_step_button.clicked.connect(lambda: self._step_replay(1))
        self.back_button.clicked.connect(self._exit_replay)

        replay_controls = QHBoxLayout()
        replay_controls.setSpacing(theme.SPACE_S)
        for btn in (self.prev_step_button, self.play_button, self.next_step_button):
            replay_controls.addWidget(btn)
        replay_controls.addStretch()
        replay_controls.addWidget(self.back_button)

        replay_page = QWidget()
        replay_layout = QVBoxLayout(replay_page)
        replay_layout.setContentsMargins(0, 0, 0, 0)
        replay_layout.setSpacing(theme.SPACE_S)
        replay_layout.addWidget(self.replay_picture, 1)
        replay_layout.addWidget(self.replay_caption)
        replay_layout.addWidget(self.replay_timing)
        replay_layout.addLayout(replay_controls)

        self.detail_stack = QStackedWidget()
        self.detail_stack.addWidget(steps_page)
        self.detail_stack.addWidget(replay_page)

        body = QHBoxLayout()
        body.setSpacing(theme.SPACE_M)
        body.addWidget(self.task_list, 2)
        body.addWidget(self.detail_stack, 3)

        self.confirm_wipe_bar = QWidget()
        confirm_layout = QHBoxLayout(self.confirm_wipe_bar)
        confirm_layout.setContentsMargins(theme.SPACE_S, theme.SPACE_S, theme.SPACE_S, theme.SPACE_S)
        confirm_layout.setSpacing(theme.SPACE_M)
        confirm_text = QLabel(
            "Delete all task logs, saved pictures and learned ways? Recent request memory will be cleared."
        )
        confirm_text.setTextFormat(Qt.TextFormat.PlainText)
        confirm_text.setWordWrap(True)
        self.confirm_wipe_button = QPushButton("Delete everything")
        self.cancel_wipe_button = QPushButton("Cancel")
        self.confirm_wipe_button.clicked.connect(self._confirm_wipe)
        self.cancel_wipe_button.clicked.connect(self._cancel_wipe)
        confirm_layout.addWidget(confirm_text, 1)
        confirm_layout.addWidget(self.cancel_wipe_button)
        confirm_layout.addWidget(self.confirm_wipe_button)
        self.confirm_wipe_bar.setStyleSheet(
            f"background: {palette.face}; border: 1.5px solid {palette.decide}; border-radius: 8px;"
        )
        self.confirm_wipe_bar.hide()

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setStyleSheet(f"color: {palette.quiet};")

        self.rerun_button = QPushButton("Run again")
        self.replay_button = QPushButton("Replay")
        self.delete_task_button = QPushButton("Delete this task")
        self.delete_all_button = QPushButton("Delete all history")
        self.hide_button = QPushButton("Hide")
        self.rerun_button.setDefault(True)

        self.rerun_button.clicked.connect(self._rerun_selected)
        self.replay_button.clicked.connect(self._enter_replay)
        self.delete_task_button.clicked.connect(self._delete_selected)
        self.delete_all_button.clicked.connect(self._ask_wipe)
        self.hide_button.clicked.connect(self.close_for_good)

        buttons = QHBoxLayout()
        buttons.setSpacing(theme.SPACE_S)
        buttons.addWidget(self.rerun_button)
        buttons.addWidget(self.replay_button)
        buttons.addWidget(self.delete_task_button)
        buttons.addWidget(self.delete_all_button)
        buttons.addStretch()
        buttons.addWidget(self.hide_button)

        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addLayout(top_bar)
        column.addLayout(body, 1)
        column.addWidget(self.confirm_wipe_bar)
        column.addWidget(self.status_label)
        column.addLayout(buttons)

        # Keep widget fonts consistent under offscreen style sheets.
        for child in self.findChildren(QWidget):
            child.setFont(self.font())
        self.task_header.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))
        self.retention_label.setFont(_font(theme.TEXT_FONT, theme.BADGE_PX))
        self.refresh()

    def bring(self) -> None:
        """Refresh entries and show the window in front."""
        self.refresh()
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        self.search_box.setFocus()

    def set_palette(self, palette: Palette) -> None:
        """Apply ``palette`` to the history window live (CR19)."""
        self._palette = palette
        self.setStyleSheet(_sheet(palette))
        for label in (self.retention_label, self.task_meta, self.replay_timing, self.status_label):
            label.setStyleSheet(f"color: {palette.quiet};")
        self.replay_picture.setStyleSheet(
            f"background: {palette.face}; color: {palette.quiet}; border: 1.5px solid {palette.edge};"
            f" border-radius: 8px; padding: {theme.SPACE_S}px;"
        )
        self.confirm_wipe_bar.setStyleSheet(
            f"background: {palette.face}; border: 1.5px solid {palette.decide}; border-radius: 8px;"
        )
        for child in self.findChildren(QWidget):
            child.setFont(self.font())
        self.task_header.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))
        self.retention_label.setFont(_font(theme.TEXT_FONT, theme.BADGE_PX))
        self.refresh()

    def set_pictures_enabled(self, enabled: bool) -> None:
        """Update the retention banner when ``history_pictures`` changes live (CR19)."""
        self._pictures_enabled = enabled
        effective_picture_days = min(self._history_days, self._picture_days)
        pic_note = (
            f"pictures on ({effective_picture_days} days)"
            if enabled
            else f"pictures off ({effective_picture_days} days)"
        )
        self.retention_label.setText(f"Kept {self._history_days} days · {pic_note}")

    def refresh(self) -> None:
        """Reload task records matching the current search text."""
        self._exit_replay()
        self._tasks = self._store.load_tasks(search=self.search_box.text(), lang=self._lang)
        self.task_list.blockSignals(True)
        self.task_list.clear()
        first_task_row = -1
        for heading, items in group_tasks(self._tasks):
            header = QListWidgetItem(heading)
            header.setFlags(Qt.ItemFlag.NoItemFlags)
            header.setForeground(QColor(self._palette.quiet))
            font = _font(theme.TEXT_FONT, theme.BADGE_PX, QFont.Weight.DemiBold)
            header.setFont(font)
            self.task_list.addItem(header)
            for task in items:
                raw_label = task.request or ("[secret omitted]" if task.redacted else "(unnamed task)")
                raw_label += task.by_note
                label = raw_label if len(raw_label) <= 30 else raw_label[:29].rstrip() + "…"
                clock = task.started_at[11:16] if len(task.started_at) >= 16 else ""
                outcome = task.end or "incomplete"
                summary = f"{label}\n{clock} · {outcome} · {len(task.steps)} step(s)"
                item = QListWidgetItem(summary)
                item.setData(Qt.ItemDataRole.UserRole, task.task_id)
                item.setToolTip(raw_label)
                self.task_list.addItem(item)
                if first_task_row < 0:
                    first_task_row = self.task_list.count() - 1
        self.task_list.blockSignals(False)
        self.delete_all_button.setEnabled(bool(self._tasks) or bool(self._store.load_tasks()))
        if first_task_row >= 0:
            self.task_list.setCurrentRow(first_task_row)
        else:
            self._show_task(None)

    def _on_task_selected(self, row: int) -> None:
        if row < 0:
            self._show_task(None)
            return
        item = self.task_list.item(row)
        tid = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        task = next((t for t in self._tasks if t.task_id == tid), None)
        self._show_task(task)

    def _show_task(self, task: TaskRecord | None) -> None:
        self._current_task = task
        self._exit_replay()
        self.step_list.clear()
        if task is None:
            self.task_header.setText("No matching tasks" if self.search_box.text().strip() else "No task history yet")
            self.task_meta.setText("")
            self.rerun_button.setEnabled(False)
            self.replay_button.setEnabled(False)
            self.delete_task_button.setEnabled(False)
            return
        title = task.request or ("[secret omitted]" if task.redacted else "(unnamed task)")
        self.task_header.setText(title + task.by_note)
        hear, plan, act, react, check = task.total_clocks()
        self.task_meta.setText(
            f"{task.date.isoformat()} · {task.end or 'incomplete'} ({task.seconds:.1f} s)\n"
            f"hear {hear:.0f} · plan {plan:.0f} · act {act:.0f} · react {react:.0f} · check {check:.0f} ms"
        )
        for step in task.steps:
            pic_tag = "  [picture]" if step.picture else ""
            timing = f"\n    {step.timing_text()}" if step.raw.get("event") == "step" else ""
            text = f"{step.number}. {step.describe(self._lang)}{pic_tag}{timing}"
            item = QListWidgetItem(text)
            self.step_list.addItem(item)
        # Another agent's goal is not the user's words (CR11): run again, it would act as if the user had said it.
        self.rerun_button.setEnabled(bool(task.request) and not task.redacted and not task.origin)
        self.rerun_button.setToolTip(
            f"{task.by_agent or 'An agent'} asked for this task, so only it can ask again" if task.origin else ""
        )
        self.replay_button.setEnabled(bool(task.steps))
        self.delete_task_button.setEnabled(True)

    def _toggle_language(self) -> None:
        self._lang = "fr" if self._lang == "en" else "en"
        self.lang_button.setText("EN" if self._lang == "en" else "FR")
        self._show_task(self._current_task)

    def _rerun_selected(self) -> None:
        task = self._current_task
        if task is None or task.redacted or not task.request or task.origin:
            return
        self.status_label.setText(f'Running again: "{task.request}"')
        self.rerun_requested.emit(task.request)

    def _enter_replay(self) -> None:
        task = self._current_task
        if task is None or not task.steps:
            return
        self._replay_index = 0
        self.detail_stack.setCurrentIndex(1)
        self._render_replay()

    def _exit_replay(self) -> None:
        self._play_timer.stop()
        self.play_button.setText("Play")
        self.detail_stack.setCurrentIndex(0)

    def _toggle_play(self) -> None:
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.play_button.setText("Play")
        else:
            self._play_timer.start()
            self.play_button.setText("Pause")

    def _advance_replay(self) -> None:
        task = self._current_task
        if task is None or not task.steps:
            self._exit_replay()
            return
        if self._replay_index + 1 >= len(task.steps):
            self._play_timer.stop()
            self.play_button.setText("Play")
            return
        self._step_replay(1)

    def _step_replay(self, delta: int) -> None:
        task = self._current_task
        if task is None or not task.steps:
            return
        self._replay_index = max(0, min(len(task.steps) - 1, self._replay_index + delta))
        self._render_replay()

    def _render_replay(self) -> None:
        task = self._current_task
        if task is None or not task.steps:
            return
        step = task.steps[self._replay_index]
        total = len(task.steps)
        self.replay_caption.setText(f"Step {self._replay_index + 1} of {total}: {step.describe(self._lang)}")
        self.replay_timing.setText(step.timing_text() if step.raw.get("event") == "step" else "")
        self.prev_step_button.setEnabled(self._replay_index > 0)
        self.next_step_button.setEnabled(self._replay_index + 1 < total)
        path = self._store.picture_path(step.picture) if step.picture else None
        if path is not None:
            pix = QPixmap(str(path))
            if not pix.isNull():
                self.replay_picture.setPixmap(
                    pix.scaled(480, 320, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                )
                return
        self.replay_picture.setPixmap(QPixmap())
        self.replay_picture.setText("No picture was saved for this step.")

    def _delete_selected(self) -> None:
        task = self._current_task
        if task is None:
            return
        res = self._store.delete_task(task)
        self.status_label.setText(f"Deleted task ({res.pictures} picture(s)).")
        self.refresh()

    def _ask_wipe(self) -> None:
        self.confirm_wipe_bar.show()
        self.cancel_wipe_button.setFocus()

    def _cancel_wipe(self) -> None:
        self.confirm_wipe_bar.hide()
        self.delete_all_button.setFocus()

    def _confirm_wipe(self) -> None:
        self.confirm_wipe_bar.hide()
        res = self._store.wipe(on_wipe_memory=self._on_wipe_memory)
        self.status_label.setText(res.summary())
        self.wiped.emit()
        self.refresh()

    def close_for_good(self) -> None:
        """Stop replay playback and hide; called when hiding or quitting."""
        self._play_timer.stop()
        self.play_button.setText("Play")
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Cancel wipe confirmation, leave replay, or hide on Esc; step replay with Left/Right."""
        if event.key() == Qt.Key.Key_Escape:
            if self.confirm_wipe_bar.isVisible():
                self._cancel_wipe()
            elif self.detail_stack.currentIndex() == 1:
                self._exit_replay()
            else:
                self.close_for_good()
        elif self.detail_stack.currentIndex() == 1 and event.key() == Qt.Key.Key_Left:
            self._step_replay(-1)
        elif self.detail_stack.currentIndex() == 1 and event.key() == Qt.Key.Key_Right:
            self._step_replay(1)
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Closing only hides the window."""
        event.ignore()
        self._play_timer.stop()
        self.play_button.setText("Play")
        self.hide()


AGENT_RESULT_WIDTH_PX, AGENT_RESULT_HEIGHT_PX = 680, 560


class AgentResultWindow(_Private):
    """Private plain-text viewer for the full answer of a coding agent run (CR26).

    Screen captures always exclude this window via :class:`_Private`. Untrusted output from the agent is inserted via
    ``setPlainText`` so HTML/markup can never render or execute.
    """

    def __init__(self, palette: Palette, answer: object | None = None) -> None:
        """Build the result window; optionally populate it with ``answer``."""
        super().__init__(None, Qt.WindowType.Window)
        self._palette = palette
        text_font = _font(theme.TEXT_FONT, theme.TEXT_PX)
        self.setWindowTitle("Coding agent answer")
        self.setFont(text_font)
        self.resize(AGENT_RESULT_WIDTH_PX, AGENT_RESULT_HEIGHT_PX)

        header_row = QHBoxLayout()
        header_row.setSpacing(theme.SPACE_S)
        self.header_label = QLabel("")
        self.header_label.setTextFormat(Qt.TextFormat.PlainText)
        self.header_label.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))
        self.header_label.setWordWrap(True)
        self.mode_badge = QLabel("")
        self.mode_badge.setTextFormat(Qt.TextFormat.PlainText)
        self.mode_badge.setFont(text_font)
        self.mode_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mode_badge.setMinimumHeight(24)
        header_row.addWidget(self.header_label, 1)
        header_row.addWidget(self.mode_badge, 0, Qt.AlignmentFlag.AlignTop)

        self.summary_label = QLabel("")
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setFont(text_font)
        self.summary_label.setWordWrap(True)
        self.summary_label.setAccessibleName("Summary")

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setFont(text_font)
        self.status_label.setWordWrap(True)

        self.body = QPlainTextEdit()
        self.body.setReadOnly(True)
        self.body.setAccessibleName("Full coding agent answer")
        self.body.setFont(text_font)
        self.body.setPlaceholderText("No coding agent answer yet.")

        self.copy_button = QPushButton("Copy answer")
        self.copy_button.setFont(text_font)
        self.close_button = QPushButton("Close")
        self.close_button.setFont(text_font)
        self.close_button.setDefault(True)
        self.copy_button.clicked.connect(self._copy)
        self.close_button.clicked.connect(self.hide)

        buttons = QHBoxLayout()
        buttons.setSpacing(theme.SPACE_M)
        buttons.addWidget(self.status_label, 1)
        buttons.addWidget(self.copy_button)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        layout.setSpacing(theme.SPACE_M)
        layout.addLayout(header_row)
        layout.addWidget(self.summary_label)
        layout.addWidget(self.body, 1)
        layout.addLayout(buttons)

        self.setStyleSheet(_sheet(palette))
        if answer is not None:
            self.set_answer(answer)

    def set_palette(self, palette: Palette) -> None:
        """Apply updated light/dark theme tokens."""
        self._palette = palette
        self.setStyleSheet(_sheet(palette))

    def set_answer(self, answer: object) -> None:
        """Display ``answer`` safely as plain text."""
        agent_title = str(getattr(answer, "agent_title", "Coding agent"))
        project = str(getattr(answer, "project", ""))
        summary = str(getattr(answer, "summary", ""))
        full_text = str(getattr(answer, "full_text", ""))
        write = bool(getattr(answer, "write", False))
        timed_out = bool(getattr(answer, "timed_out", False))
        truncated = bool(getattr(answer, "truncated", False))
        elapsed_s = float(getattr(answer, "elapsed_s", 0.0))

        self.setWindowTitle(f"{agent_title} answer: {project}" if project else f"{agent_title} answer")
        self.header_label.setText(f"{agent_title} on {project}" if project else agent_title)
        if write:
            self.mode_badge.setText("Write allowed")
            self.mode_badge.setStyleSheet(
                f"background: {self._palette.face}; color: {self._palette.decide};"
                f" border: 1.5px solid {self._palette.decide}; border-radius: 6px; padding: 2px {theme.SPACE_S}px;"
            )
        else:
            self.mode_badge.setText("Read-only")
            self.mode_badge.setStyleSheet(
                f"background: {self._palette.face}; color: {self._palette.good};"
                f" border: 1.5px solid {self._palette.good}; border-radius: 6px; padding: 2px {theme.SPACE_S}px;"
            )
        self.summary_label.setText(summary)
        self.body.setPlainText(full_text)

        notes = [f"Finished in {elapsed_s:.1f} s"]
        if timed_out:
            notes.insert(0, "Timed out (partial answer)")
        if truncated:
            notes.append("Output cut at the size limit")
        self.status_label.setText(" · ".join(notes))
        self.status_label.setStyleSheet(
            f"color: {self._palette.decide if (timed_out or truncated) else self._palette.quiet};"
        )

    def bring(self, answer: object | None = None) -> None:
        """Optionally update ``answer`` and show the window in front."""
        if answer is not None:
            self.set_answer(answer)
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        self.body.setFocus()

    def _copy(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.body.toPlainText())
            self.status_label.setText("Copied answer to clipboard.")
            self.status_label.setStyleSheet(f"color: {self._palette.good};")

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Hide on Esc for full keyboard operation."""
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Closing only hides the window."""
        event.ignore()
        self.hide()
