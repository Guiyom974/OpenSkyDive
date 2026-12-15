"""Render every state of the bar in both themes into one picture per theme, to look at the design.

Usage: uv run python scripts/hud_gallery.py [FOLDER]
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from openskydive import theme
from openskydive.hud import Bar, Display, TypeBox

LONG = (
    "The invoice from the garage is due on 14 January and comes to 1,240 euros. It lists four winter tyres, the "
    "fitting, and the disposal of the old ones, and asks for payment by bank transfer."
)


def spot() -> Image.Image:
    """Draw a stand-in for the piece of screen shown with a question."""
    picture = Image.new("RGB", (420, 420), "#FFFFFF")
    draw = ImageDraw.Draw(picture)
    draw.ellipse((185, 185, 235, 235), fill="#2E7D32")
    draw.rectangle((179, 179, 241, 241), outline="magenta", width=3)
    return picture


STATES = [
    Display("loading", "Getting ready", "Loading the models. This takes about ten seconds."),
    Display("ready", "Ready", "Hold Right Alt and speak, or tap it to type."),
    Display("listening", "Listening", "Let go when you are done."),
    Display("thinking", "Open Notepad on the left screen and write hello", "Deciding what to do", step=1),
    Display("acting", "Open Notepad on the left screen and write hello", "Moving Untitled - Notepad to left", step=2),
    Display("waiting", "Open Notepad on the left screen and write hello", "Waiting until you let go of the mouse",
            step=2),  # fmt: skip
    Display("confirm", 'Click Button "Delete" in "Documents - File Explorer"?', "This may not be undone.", seconds=15),
    Display("confirm", 'Click "the green circle" in "Plan - Chrome"?', "Nothing says what this spot does.", strict=True,
            seconds=15, picture=spot()),
    Display("done", "Notepad is open on the left screen.", step=3),
    Display("done", LONG, step=1),
    Display("failed", "Slack is not installed.", step=1),
    Display("stopped", "Stopped"),
]  # fmt: skip


def main() -> int:
    """Write one sheet per theme."""
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")
    app = QApplication([])
    for name, palette, desk in (("night", theme.NIGHT, "#5B6B7C"), ("day", theme.DAY, "#C9D3DC")):
        shots = []
        for display in STATES:
            bar = Bar(palette)
            bar.show_display(display)
            bar.arm(display.mode == "confirm" and not display.strict)
            bar.dial.level, bar.dial.remaining = 0.45, 0.7
            app.processEvents()
            shots.append(bar.grab())
            bar.hide()
        box = TypeBox(palette)
        box.place(None)
        box.field.setText("put the calculator on the other screen")
        shots.append(box.grab())
        ratio = shots[0].devicePixelRatio()
        gap = round(16 * ratio)
        sheet = QPixmap(max(s.width() for s in shots) + 2 * gap, sum(s.height() + gap for s in shots) + gap)
        sheet.fill(QColor(desk))
        painter, y = QPainter(sheet), gap
        for shot in shots:
            shot.setDevicePixelRatio(1)
            painter.drawPixmap(gap, y, shot)
            y += shot.height() + gap
        painter.end()
        path = folder / f"bar-{name}.png"
        sheet.scaledToWidth(min(sheet.width(), 900), Qt.TransformationMode.SmoothTransformation).save(str(path))
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
