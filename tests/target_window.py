"""A window with known controls that reports what really happens to it. Run as its own process by the live tests.

Usage: python target_window.py X Y WIDTH HEIGHT [--log FILE]  (physical px; JSON lines to file or stdout)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGridLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from openskydive.win32 import SWP_NOZORDER, user32

SINK = (
    Path(sys.argv[sys.argv.index("--log") + 1]).open("w", encoding="utf-8")  # noqa: SIM115 - held for process life
    if "--log" in sys.argv
    else sys.stdout
)
SHAPES = {"red": (20, 14), "blue": (130, 46), "green": (240, 20), "orange": (350, 50), "purple": (460, 16)}


def emit(event: str, name: str) -> None:
    """Report one event to the test."""
    print(json.dumps({"event": event, "name": name}), flush=True, file=SINK)


class Canvas(QWidget):
    """Coloured circles that accessibility does not know about; only vision can find them."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(520, 90)
        self.picked = ""

    def paintEvent(self, _event: object) -> None:  # noqa: N802 - Qt name
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("white"))
        for colour, (x, y) in SHAPES.items():
            painter.setPen(QPen(QColor("black"), 4 if colour == self.picked else 1))
            painter.setBrush(QColor(colour))
            painter.drawEllipse(QRect(x, y, 26, 26))

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt name
        spot = event.position().toPoint()
        for colour, (x, y) in SHAPES.items():
            if (spot - QPoint(x + 13, y + 13)).manhattanLength() <= 22:
                emit("shape", colour)
                self.picked = colour
                self.update()
                return
        emit("shape", "nothing")


class Target(QWidget):
    """The test window."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("OpenSkyDive test target")
        grid = QGridLayout(self)
        for number in range(12):
            button = QPushButton(f"Button {number + 1}")
            button.clicked.connect(lambda _=False, n=number + 1: emit("click", f"Button {n}"))
            grid.addWidget(button, number // 4, number % 4)
        rows = QListWidget()
        rows.addItems([f"Row {n}" for n in range(1, 5)])
        rows.setMaximumHeight(110)
        rows.itemClicked.connect(lambda item: emit("row", item.text()))
        rows.itemDoubleClicked.connect(lambda item: emit("row-double", item.text()))
        grid.addWidget(rows, 3, 0, 1, 2)
        check = QCheckBox("Night light")
        check.toggled.connect(lambda on: emit("check", str(on)))
        grid.addWidget(check, 3, 2)
        menu_button = QPushButton("Menu")
        menu = QMenu(menu_button)
        for name in ("Rename", "Duplicate", "Delete"):
            menu.addAction(name, lambda n=name: emit("menu", n))
        menu_button.setMenu(menu)
        grid.addWidget(menu_button, 3, 3)
        line = QLineEdit()
        line.setAccessibleName("Title")
        line.returnPressed.connect(lambda: emit("enter", line.text()))
        grid.addWidget(line, 4, 0, 1, 2)
        secret = QLineEdit()
        secret.setAccessibleName("Password")
        secret.setEchoMode(QLineEdit.EchoMode.Password)
        grid.addWidget(secret, 4, 2)
        combo = QComboBox()
        combo.setAccessibleName("Size")
        combo.addItems(["Small", "Medium", "Large"])
        combo.currentTextChanged.connect(lambda text: emit("combo", text))
        grid.addWidget(combo, 4, 3)
        text = QPlainTextEdit()
        text.setAccessibleName("Notes")
        text.textChanged.connect(lambda: emit("text", text.toPlainText()))
        grid.addWidget(text, 5, 0, 1, 4)
        grid.addWidget(QLabel("Pictures"), 6, 0)
        # Drawing these once loads the fonts, so the typing tests do not measure font loading.
        grid.addWidget(QLabel("\u2713 \u65e5\u672c\u8a9e \U0001f642 \U0001f680"), 6, 1)
        grid.addWidget(Canvas(), 7, 0, 1, 4)

    def mousePressEvent(self, _event: QMouseEvent) -> None:  # noqa: N802 - Qt name
        emit("click", "background")


def main() -> int:
    """Show the window at the requested physical position."""
    x, y, width, height = map(int, sys.argv[1:5])
    app = QApplication([])
    window = Target()
    window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, "--top" in sys.argv)
    window.show()
    hwnd = int(window.winId())
    for _ in range(2):  # twice, because crossing to another scaling factor resizes the window
        user32.SetWindowPos(hwnd, None, x, y, width, height, SWP_NOZORDER)
        app.processEvents()
    emit("ready", str(hwnd))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
