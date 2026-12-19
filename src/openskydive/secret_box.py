"""Owner-only secret entry for CR21.

The planner selects :class:`SecretRequest`; the application shows :class:`SecretBoxWindow` in the Qt thread and returns
a mutable ``bytearray`` to the desktop worker. Only that worker writes the value after revalidating the target, then
wipes it. The panel never talks to UIA, models, history, audit, helpers, or the clipboard.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QCloseEvent, QKeyEvent
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout

from openskydive import theme
from openskydive.panels import _font, _Private, _sheet
from openskydive.state import SecretRequest, clean
from openskydive.theme import Palette

MAX_SECRET_CHARS = 4096


class _SecretLineEdit(QLineEdit):
    """A masked input that allows owner paste but offers no copy or cut path."""

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Block copy/cut shortcuts while leaving paste, navigation, Enter, and Escape usable."""
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() in {
            Qt.Key.Key_C,
            Qt.Key.Key_X,
        }:
            event.ignore()
            return
        super().keyPressEvent(event)


class SecretBoxWindow(_Private):
    """Collect one masked value without exposing it to captures, models, or the clipboard."""

    accepted = Signal(object)
    cancelled = Signal()

    def __init__(self, palette: Palette, request: SecretRequest, *, lang: str = "") -> None:
        """Build the panel for ``request``; ``lang='fr'`` selects the French labels."""
        super().__init__(None, Qt.WindowType.WindowStaysOnTopHint)
        self.request = request
        self._value: bytearray | None = None
        self._done = False
        french = lang == "fr"
        self.setWindowTitle("Saisie d'un secret" if french else "Secret box")
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self.setMinimumWidth(360)
        self.setMaximumWidth(520)

        title = QLabel("Ce champ nécessite votre secret" if french else "This needs your secret")
        title.setObjectName("secret_title")
        title.setWordWrap(True)
        title.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX + 2))
        explanation = QLabel(
            "Aucun modèle ne le lira. Il sera utilisé une seule fois, puis effacé."
            if french
            else "No model will see it. It is used once, then erased."
        )
        explanation.setWordWrap(True)
        destination = QLabel(f"{clean(request.element.name, 100)}\n{clean(request.window.title, 140)}")
        destination.setTextFormat(Qt.TextFormat.PlainText)
        destination.setWordWrap(True)
        address = QLabel(clean(request.address, 240) if request.address else clean(request.window.exe, 100))
        address.setTextFormat(Qt.TextFormat.PlainText)
        address.setWordWrap(True)
        address.setAccessibleName("Sign-in address" if not french else "Adresse de connexion")

        self.input = _SecretLineEdit()
        self.input.setEchoMode(QLineEdit.EchoMode.Password)
        self.input.setMaxLength(MAX_SECRET_CHARS)
        self.input.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.input.setAccessibleName("Secret" if not french else "Secret à saisir")
        self.input.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.input.returnPressed.connect(self.submit)

        self.enter = QPushButton("Saisir" if french else "Enter")
        self.enter.setAccessibleName("Enter secret once" if not french else "Saisir le secret une fois")
        self.enter.setDefault(True)
        self.enter.setEnabled(False)
        self.enter.clicked.connect(self.submit)
        self.input.textChanged.connect(lambda text: self.enter.setEnabled(bool(text)))
        self.cancel_button = QPushButton("Annuler" if french else "Cancel")
        self.cancel_button.setAccessibleName("Cancel secret entry" if not french else "Annuler la saisie du secret")
        self.cancel_button.clicked.connect(self.cancel)
        buttons = QHBoxLayout()
        buttons.setSpacing(theme.SPACE_S)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.enter)

        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        for widget in (title, explanation, destination, address, self.input):
            column.addWidget(widget)
        column.addLayout(buttons)
        self.setStyleSheet(_sheet(palette))
        self.input.setFocus()

    def bring(self) -> None:
        """Show beside the target when there is room, keeping the whole panel on its monitor."""
        self.show()
        self.adjustSize()
        centre = self.request.element.rect.center
        screen = QApplication.screenAt(QPoint(centre.x, centre.y)) or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            x = centre.x + 24
            if x + self.width() > area.right():
                x = centre.x - self.width() - 24
            x = max(area.left(), min(x, area.right() - self.width()))
            y = max(area.top(), min(centre.y - self.height() // 2, area.bottom() - self.height()))
            self.move(x, y)
        self.raise_()
        self.activateWindow()
        self.input.setFocus()

    def _discard(self) -> None:
        """Clear both the Qt field and any owned byte buffer without exposing either."""
        self.input.clear()
        if self._value is not None:
            self._value[:] = b"\0" * len(self._value)
            self._value = None

    def submit(self) -> None:
        """Transfer one UTF-8 bytearray to the application and close."""
        if self._done or not self.input.text():
            return
        self._done = True
        self._value = bytearray(self.input.text(), "utf-8")
        self.input.clear()
        value, self._value = self._value, None
        self.accepted.emit(value)
        self.close()

    def cancel(self) -> None:
        """Discard the value and notify the waiting worker that nothing was approved."""
        if self._done:
            return
        self._done = True
        self._discard()
        self.cancelled.emit()
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Treat the window close button exactly like Cancel."""
        if not self._done:
            self._done = True
            self._discard()
            self.cancelled.emit()
        super().closeEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Let Escape cancel from any control in the panel."""
        if event.key() == Qt.Key.Key_Escape:
            self.cancel()
            return
        super().keyPressEvent(event)
