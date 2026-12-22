"""Render every state of the bar in both themes into one picture per theme, to look at the design.

Also, per theme, a made-up desktop with the marks of a preview, Guide's arrow, the pointer ring and the frame around the
screen in use, and the box for choosing a scope (CR12); and the bar while a coding agent drives OpenSkyDive (CR11).

Usage: uv run python scripts/hud_gallery.py [FOLDER]

Without a screen, or to keep windows off the desktop, set QT_QPA_PLATFORM=offscreen and QT_QPA_FONTDIR=C:/Windows/Fonts.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from openskydive import history, modes, theme
from openskydive.agents_voice import AgentAnswer
from openskydive.config import Config
from openskydive.desktop import WINDOWS_ASKS
from openskydive.experience import REPLAYED
from openskydive.geometry import Monitor, Point, Rect
from openskydive.hud import AnnotationOverlay, Bar, Display, PointerRing, ScreenBorder, TypeBox, _screen_of
from openskydive.macro_mode import HOW_TO_REVIEW
from openskydive.macros import describe, make
from openskydive.panels import AgentResultWindow, HistoryWindow, ScopeDialog
from openskydive.scope import Scope
from openskydive.settings_panel import SECTIONS, FirstRunWindow, SettingsWindow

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


SHEET = "https://docs.google.com/spreadsheets/d/" + "x" * 44 + "/edit?gid=0#gid=0"
MACRO = make(
    {
        "name": "sheet_link_checker",
        "description": "Visits each website of the list and marks it",
        "inputs": [
            {"name": "sheet", "type": "sheet", "default": SHEET},
            {"name": "first_row", "type": "number", "default": 2},
            {"name": "rows", "type": "number"},
        ],
        "steps": [
            {
                "do": "loop", "sheet": "{sheet}", "start": "{first_row}", "count": "{rows}",
                "skip_when": {"value": "{row.Status}", "test": "is not empty"},
                "steps": [
                    {"do": "open_page", "address": "{row.Website}"},
                    {"do": "click_result"},
                    {"do": "set_cell", "column": "Status", "value": "done"},
                ],
            }
        ],
    }
)  # fmt: skip
RAN = """Row 2: done
Row 3: done
Row 4: skipped, [Status] is not empty ('checked')
Row 5: failed, the page did not load
Row 6: done"""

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
    Display("done", "This is what I understood. Please check it. " + HOW_TO_REVIEW,
            f'"{MACRO.title()}"\n{describe(MACRO)}'),
    Display("done", "3 of 5 rows are done, 1 was skipped, 1 failed.", RAN),
    # CR22: what the safety checks show.
    Display("waiting", "Open System Configuration", WINDOWS_ASKS, step=1),
    Display("confirm", 'Open "System Configuration"?', "This program asks for administrator rights; Windows will ask "
            "you, and I cannot control it afterwards.", seconds=15),
    Display("confirm", 'Close the window in "● quarterly-report-final-version-3-with-all-the-corrections.py - Visual '
            'Studio Code"?', "The window shows unsaved work.", seconds=15),
    Display("confirm", 'Press alt+f4 in "Inbox - Outlook"?', "This closes the whole app.", seconds=15),
    Display("confirm", 'Press ctrl+t in "Budget.xlsx - Excel"?', "Ctrl+T may do something else outside a browser.",
            seconds=15),
    Display("failed", "I keep being refused; I stopped.", step=3),
    # CR18: a request repeated the way it worked before, without the planner.
    Display("done", REPLAYED, step=4),
]  # fmt: skip

LISTING = (
    '1. Type "quarterly report 2026 - final version with the corrections from Marek" in "File name"\n'
    '2. Click "Save"\n3. Press Enter\n'
    "Then: choose the folder in the dialog that opens (planned once it is on the screen)"
)
# CR12: what the bar shows with a mode or a scope.
BADGED = [
    ("Preview", Display("ready", modes.PREVIEW_READY, LISTING)),
    ("Preview · Only Excel", Display("acting", "Show me first how you would save this", 'Showing step 2: Click "Save"',
                                     step=2)),
    ("Guide", Display("acting", "Where do I turn on dark mode?", 'Your turn: Click "Personalization"', step=1)),
    ("Guide · Only the left screen", Display("thinking", "Where do I turn on dark mode?", "Looking again", step=2)),
    ("Only Microsoft Visual Studio Code", Display("failed", "I am limited to Microsoft Visual Studio Code; say 'you "
                                                  "may use everything' to lift it.", step=1)),
    ("", Display("ready", modes.MODE_SAID["preview"])),
    ("Preview", Display("confirm", 'Click Button "Delete" in "Documents - File Explorer"?', "This may not be undone.",
                        seconds=15)),
]  # fmt: skip
# CR13: live partial hypothesis, queued requests, and lit microphone while hands-free listens.
# Tuple: (badge, hands_free_tuple_or_None, queue_text, Display).
CR13_BARS = [
    (
        "",
        None,
        "",
        Display("listening", "open notepad and write good morning", "Let go when you are done.", partial=True),
    ),
    ("", None, "Next: open the budget file (+1 more)",
     Display("acting", "Close all open browser windows", "Working on step 2", step=2)),
    ("", (True, False), "",
     Display("ready", "Hands-free ready", 'Say "openskydive" or hold Right Alt.')),
    ("", (True, True), "Next: summarize the quarterly report in Word (+2 more)",
     Display("listening", "scroll down a bit more", "Listening...", partial=True)),
    ("Guide · Only Notepad", (True, False), "Next: open the budget file",
     Display("acting", "Open Notepad", "Clicking File", step=1)),
    # CR17: background mode bar with target app, small progress line, and foreground confirmation.
    ("Background", None, "",
     Display("acting", "Working in Settings in the background", "Clicking Night light", step=2)),
    ("Background · Only Settings", None, "",
     Display("confirm", "May I take the screen for a moment?", "This step needs the foreground.", seconds=15)),
]  # fmt: skip
# CR11: what the bar shows while a coding agent drives OpenSkyDive over MCP.
AGENT_BARS = [
    Display("acting", "Claude Code is working", "Looking at the screen"),
    Display("acting", "Claude Code is working in Excel", 'Click "Save"', step=2),
    Display("confirm", 'Click "Send" in "Inbox - Outlook"?', "Claude Code asks: this can send something out.",
            strict=True, seconds=15),
    Display("confirm", "Send pictures of your screen to Claude Code?", "They leave OpenSkyDive and go wherever Claude "
            "Code sends them, for a cloud agent to its provider; blocked windows and password fields are painted over.",
            strict=True, seconds=15),
    Display("confirm", "Claude Code is working. Stop it?", "You asked for something else.", seconds=15),
    Display("stopped", "Stopping"),
    Display("ready", "Claude Code is working in Excel", "Waiting for its next step"),
    Display("ready", "Okay, Claude Code goes on.", "Say it again when it has finished."),
    Display("ready", "I stopped Claude Code."),
]  # fmt: skip
# The made-up screen of the overlay sheet, in its own pixels.
SCREEN = Monitor("GALLERY", Rect(0, 0, 900, 560), Rect(0, 0, 900, 560), 1.0, True)


def _fake_desktop(painter: QPainter, palette: theme.Palette) -> None:
    """Draw a made-up app window: a title bar, a file name field, Save and Delete buttons, and a page of text."""
    painter.fillRect(0, 0, 900, 560, QColor("#3A4A5A" if palette is theme.NIGHT else "#D7DEE6"))
    painter.fillRect(60, 40, 780, 470, QColor("#FFFFFF"))
    painter.fillRect(60, 40, 780, 36, QColor("#E9EDF2"))
    painter.setPen(QColor("#1E2A36"))
    font = QFont("Segoe UI")
    font.setPixelSize(13)
    painter.setFont(font)
    painter.drawText(QRect(76, 40, 600, 36), Qt.AlignmentFlag.AlignVCenter, "quarterly-report.docx - Word")
    for left, label in ((90, "Save"), (190, "Delete"), (300, "Personalization")):
        painter.drawRect(left, 100, 90 if label != "Personalization" else 130, 30)
        painter.drawText(QRect(left, 100, 130 if label == "Personalization" else 90, 30),
                         Qt.AlignmentFlag.AlignCenter, label)  # fmt: skip
    painter.drawText(QRect(90, 150, 120, 30), Qt.AlignmentFlag.AlignVCenter, "File name")
    painter.drawRect(200, 150, 400, 30)
    for row in range(8):
        painter.fillRect(90, 220 + row * 30, 700 - (row % 3) * 120, 10, QColor("#C8D0D9"))


def overlay_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> Path:
    """Draw the marks of a preview, Guide's arrow, the pointer ring and the frame on a made-up desktop."""
    screen = _screen_of(SCREEN).geometry()
    monitor = Monitor("GALLERY", Rect(0, 0, screen.width(), screen.height()), Rect(0, 0, screen.width(),
                      screen.height()), 1.0, True)  # fmt: skip
    pictures = []
    for scene in ("preview", "guide"):
        picture = QPixmap(900, 560)
        painter = QPainter(picture)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _fake_desktop(painter, palette)
        overlay = AnnotationOverlay(palette)
        if scene == "preview":
            overlay.add_annotation(Rect(200, 150, 600, 180), "box", '1: "quarterly report 2026 - final"', monitor)
            overlay.add_annotation(Rect(90, 100, 180, 130), "circle", "2", monitor)
            overlay.add_annotation(Rect(390, 280, 510, 400), "arrow", "3: Press Enter", monitor)
        else:
            overlay.add_annotation(Rect(300, 100, 430, 130), "arrow", 'Click "Personalization"', monitor)
        app.processEvents()
        painter.drawPixmap(0, 0, overlay.grab())
        overlay.clear()
        border = ScreenBorder(palette)
        border.mark(monitor)
        border.resize(900, 560)
        app.processEvents()
        painter.drawPixmap(0, 0, border.grab())
        border.hide()
        ring = PointerRing(palette)
        ring.still = True
        ring.glide_to(Point(135, 115) if scene == "preview" else Point(365, 115), monitor, 0.25)
        app.processEvents()
        painter.drawPixmap(ring.pos(), ring.grab())
        ring.hide()
        painter.end()
        pictures.append(picture)
    sheet = QPixmap(900, 560 * 2 + 16)
    sheet.fill(QColor("#000000"))
    painter = QPainter(sheet)
    painter.drawPixmap(0, 0, pictures[0])
    painter.drawPixmap(0, 576, pictures[1])
    painter.end()
    path = folder / f"overlays-{name}.png"
    sheet.save(str(path))
    return path


def scope_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> Path:
    """Draw the box for choosing a scope, with long program names and the current choice."""
    offered = [
        Scope("program", "excel.exe", "Excel"),
        Scope("program", "chrome.exe", "Google Chrome"),
        Scope("program", "code.exe", "Microsoft Visual Studio Code"),
        Scope("program", "rd.exe", "R&D Planner"),
        Scope("screen", "DISPLAY5", "the left screen"),
        Scope("screen", "DISPLAY1", "the main screen"),
    ]
    dialog = ScopeDialog(palette, offered, offered[0])
    dialog.show()
    dialog.activateWindow()
    app.processEvents()
    path = folder / f"scope-{name}.png"
    dialog.grab().save(str(path))
    dialog.hide()
    return path


def history_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> list[Path]:
    """Render the History window (steps view and replay view) in ``palette`` for visual review (CR14)."""
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    earlier = today - dt.timedelta(days=5)
    saved: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="osd-gallery-hist-") as tmp:
        root = Path(tmp)
        log_dir, pic_dir = root / "log", root / "history"
        log_dir.mkdir(parents=True, exist_ok=True)
        (pic_dir / today.isoformat()).mkdir(parents=True, exist_ok=True)

        # Synthetic 480x270 preview picture with a masked password rectangle and blocked-window rectangle.
        shot = Image.new("RGB", (480, 270), "#FFFFFF")
        draw = ImageDraw.Draw(shot)
        draw.rectangle((0, 0, 480, 28), fill="#E9EDF2")
        draw.text((12, 8), "quarterly-report.xlsx - Excel", fill="#1E2A36")
        draw.rectangle((24, 52, 130, 82), outline="#0067B1", width=2)
        draw.text((40, 60), "Save", fill="#10243B")
        draw.rectangle((160, 52, 300, 82), fill=(18, 18, 22))  # masked password field
        draw.rectangle((320, 44, 460, 140), fill=(18, 18, 22))  # masked blocked window
        shot.save(pic_dir / today.isoformat() / "t1-2.jpg", "JPEG", quality=85)

        (log_dir / f"{today.isoformat()}.jsonl").write_text(
            "\n".join(
                json.dumps(e)
                for e in (
                    {
                        "time": f"{today}T14:22:00+08:00",
                        "event": "task",
                        "task": "t1",
                        "request": (
                            "Open Excel, update the quarterly total and click Save "
                            "(with a very long task name that tests wrapping)"
                        ),
                        "hear_ms": 145,
                    },
                    {
                        "time": f"{today}T14:22:01+08:00",
                        "event": "step",
                        "task": "t1",
                        "n": 1,
                        "tool": "open_app",
                        "app": "Excel",
                        "status": "ok",
                        "hear_ms": 145,
                        "plan_ms": 620,
                        "act_ms": 190,
                        "react_ms": 340,
                        "check_ms": 42,
                    },
                    {
                        "time": f"{today}T14:22:02+08:00",
                        "event": "step",
                        "task": "t1",
                        "n": 2,
                        "tool": "click",
                        "args": {"kind": "left"},
                        "target": ["Button", "Save"],
                        "status": "ok",
                        "plan_ms": 580,
                        "act_ms": 95,
                        "react_ms": 110,
                        "check_ms": 38,
                        "picture": f"{today}/t1-2.jpg",
                    },
                    {
                        "time": f"{today}T14:22:03+08:00",
                        "event": "confirm",
                        "task": "t1",
                        "strict": True,
                        "approved": False,
                        "question": "Send the mail?",
                    },
                    {
                        "time": f"{today}T14:22:04+08:00",
                        "event": "end",
                        "task": "t1",
                        "end": "done",
                        "steps": 2,
                        "seconds": 2.4,
                    },
                    {
                        "time": f"{today}T09:10:00+08:00",
                        "event": "task",
                        "task": "t2",
                        "request": "Scroll down",
                        "hear_ms": 92,
                    },
                    {
                        "time": f"{today}T09:10:01+08:00",
                        "event": "end",
                        "task": "t2",
                        "end": "done",
                        "steps": 1,
                        "seconds": 0.4,
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )
        (log_dir / f"{yesterday.isoformat()}.jsonl").write_text(
            json.dumps(
                {
                    "time": f"{yesterday}T17:45:00+08:00",
                    "event": "task",
                    "task": "t3",
                    "request": "Draft email to Marek",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "time": f"{yesterday}T17:45:03+08:00",
                    "event": "end",
                    "task": "t3",
                    "end": "fail",
                    "steps": 3,
                    "seconds": 3.1,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (log_dir / f"{earlier.isoformat()}.jsonl").write_text(
            json.dumps(
                {
                    "time": f"{earlier}T11:05:00+08:00",
                    "event": "task",
                    "task": "t4",
                    "request": "Draw a sailboat in Paint",
                }
            )
            + "\n"
            + json.dumps(
                {
                    "time": f"{earlier}T11:05:12+08:00",
                    "event": "end",
                    "task": "t4",
                    "end": "done",
                    "steps": 4,
                    "seconds": 12.0,
                }
            )
            + "\n",
            encoding="utf-8",
        )

        store = history.HistoryStore(log_dir, pic_dir)
        win = HistoryWindow(palette, store, history_days=30, picture_days=7, pictures_enabled=True)
        win.show()
        win.activateWindow()
        win.search_box.setFocus()
        app.processEvents()
        steps_path = folder / f"history-steps-{name}.png"
        win.grab().save(str(steps_path))
        saved.append(steps_path)

        win.replay_button.click()
        win.next_step_button.click()
        win.next_step_button.setFocus()
        app.processEvents()
        replay_path = folder / f"history-replay-{name}.png"
        win.grab().save(str(replay_path))
        saved.append(replay_path)
        win.close_for_good()
    return saved


def replayed_history_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> Path:
    """Render the History window with a task that was repeated the way it worked before (CR18)."""
    today = dt.date.today()
    targets = ("Personalization", "Colors", "Choose your mode", "Dark")

    def steps(task: str, at: str, replayed: bool) -> list[dict[str, object]]:
        return [
            {
                "time": f"{today}T{at}:0{n}+08:00",
                "event": "step",
                "task": task,
                "n": n,
                "tool": "click",
                "args": {"kind": "left"},
                "target": ["ComboBox" if target == "Choose your mode" else "ListItem", target],
                "status": "ok",
                "plan_ms": 0 if replayed else 710,
                "act_ms": 120,
                "react_ms": 180,
                "check_ms": (60 if n < len(targets) else 240) if replayed else 150,
                **({"replayed": True} if replayed else {}),
            }
            for n, target in enumerate(targets, 1)
        ]

    entries: list[dict[str, object]] = [
        {"time": f"{today}T16:05:00+08:00", "event": "task", "task": "r2", "request": "Turn on dark mode in Settings"},
        *steps("r2", "16:05", replayed=True),
        {"time": f"{today}T16:05:05+08:00", "event": "end", "task": "r2", "end": "done", "steps": 4, "seconds": 1.1,
         "replayed": 4},
        {"time": f"{today}T10:40:00+08:00", "event": "task", "task": "r1", "request": "Turn on dark mode in Settings"},
        *steps("r1", "10:40", replayed=False),
        {"time": f"{today}T10:40:06+08:00", "event": "end", "task": "r1", "end": "done", "steps": 4, "seconds": 4.6},
    ]  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="osd-gallery-replayed-") as tmp:
        log_dir = Path(tmp) / "log"
        log_dir.mkdir()
        (log_dir / f"{today.isoformat()}.jsonl").write_text(
            "\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8"
        )
        win = HistoryWindow(palette, history.HistoryStore(log_dir, Path(tmp) / "history"), history_days=30)
        win.show()
        win.activateWindow()
        app.processEvents()
        path = folder / f"history-replayed-{name}.png"
        win.grab().save(str(path))
        win.close_for_good()
    return path


def settings_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> list[Path]:
    """Render every section of the Settings window and the First-Run wizard in ``palette`` (CR19)."""
    saved: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="osd-gallery-set-") as tmp:
        root = Path(tmp)
        sample_cfg = Config(
            talk_key="f9",
            voice="af_heart",
            speech_speed=0.9,
            theme="dark" if palette is theme.NIGHT else "light",
            bar_size="large",
            your_name="Claire",
            contacts={"marek": "marek@example.com", "support": "help@example.org"},
            brain="magnitude",
            background="when-possible",
            macro_folders=("D:/Reports",),
        )
        win = SettingsWindow(
            palette,
            sample_cfg,
            config_path=root / "config.toml",
            marker_path=root / "setup-done",
            loaded_summary="Holo3.1-4B (loaded), d1-2B (loaded), Brain: Qwen4-35B",
            microphones=["Windows default", "USB Condenser Microphone"],
        )
        win.show()
        win.activateWindow()
        for key, _title in SECTIONS:
            win.select_section(key)
            app.processEvents()
            out = folder / f"settings-{key}-{name}.png"
            win.grab().save(str(out))
            saved.append(out)
        win.close_for_good()

        wizard = FirstRunWindow(
            palette,
            sample_cfg,
            config_path=root / "config.toml",
            marker_path=root / "setup-done",
            microphones=["Windows default", "USB Condenser Microphone"],
            run_doctor=lambda _c: [],
        )
        wizard.doctor_output.setPlainText(
            "OK      Models: 14 files, 5.2 GB\n"
            "OK      GPU: 11200 MiB free, 8000 MiB needed\n"
            "OK      Capture: overlays excluded from screenshots"
        )
        wizard.show()
        wizard.activateWindow()
        for step in range(3):
            wizard._go(step)
            app.processEvents()
            out = folder / f"setup-step{step + 1}-{name}.png"
            wizard.grab().save(str(out))
            saved.append(out)
        wizard.close_for_good()
    return saved


def _stack(shots: list[QPixmap], desk: str, path: Path) -> Path:
    """Put ``shots`` one below the other on a desktop-coloured sheet and save it at most 900 px wide."""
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
    sheet.scaledToWidth(min(sheet.width(), 900), Qt.TransformationMode.SmoothTransformation).save(str(path))
    return path


def agent_result_sheet(app: QApplication, palette: theme.Palette, name: str, folder: Path) -> Path:
    """Render the private coding-agent result window (CR26) with realistic synthetic content."""
    sample = AgentAnswer(
        agent="claude",
        agent_title="Claude Code",
        project="billing",
        question="why do the invoice tests fail",
        summary=(
            "The invoice rounding test fails because subtotal uses float instead of Decimal. "
            "Switch tax calculation in invoice.py to Decimal with ROUND_HALF_UP."
        ),
        full_text=(
            "Root cause\n"
            "----------\n"
            "tests/test_invoice.py::test_vat_rounding expects 12.35 but receives 12.349999999999998.\n\n"
            "Where it happens\n"
            "----------------\n"
            "src/billing/invoice.py:84 computes `subtotal * tax_rate` using Python float.\n"
            "Because 0.19 cannot be represented exactly in binary floating point, repeating totals drift.\n\n"
            "Suggested fix\n"
            "-------------\n"
            "1. Parse rates and line prices as Decimal.\n"
            "2. Round totals with `.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)`.\n"
            "3. Re-run `pytest tests/test_invoice.py`.\n\n"
            "Long line check: " + "invoice_line_item_verification_token " * 4
        ),
        write=False,
        elapsed_s=14.2,
        timed_out=True,
        truncated=False,
    )
    win = AgentResultWindow(palette, sample)
    win.show()
    app.processEvents()
    path = folder / f"agent-result-{name}.png"
    win.grab().save(str(path))
    win.hide()
    win.close()
    return path


def agents_sheet(app: QApplication, palette: theme.Palette, name: str, desk: str, folder: Path) -> Path:
    """Render the bar while a coding agent drives OpenSkyDive, with its questions and stops (CR11)."""
    shots = []
    for display in AGENT_BARS:
        bar = Bar(palette)
        bar.show_display(display)
        bar.arm(display.mode == "confirm" and not display.strict)
        bar.dial.level, bar.dial.remaining = 0.45, 0.7
        app.processEvents()
        shots.append(bar.grab())
        bar.hide()
    return _stack(shots, desk, folder / f"agents-{name}.png")


def main() -> int:
    """Write one sheet per theme."""
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")
    app = QApplication([])
    if app.platformName() == "offscreen":
        # With QT_QPA_PLATFORM=offscreen (and QT_QPA_FONTDIR=C:/Windows/Fonts), Qt knows the variable font only by its
        # family name, where Windows itself resolves the "Text" instance; without this the texts come out as symbols.
        QFont.insertSubstitution(theme.TEXT_FONT, "Segoe UI Variable")
    for name, palette, desk in (("night", theme.NIGHT, "#5B6B7C"), ("day", theme.DAY, "#C9D3DC")):
        shots = []
        for badge, display in [("", state) for state in STATES] + BADGED:
            bar = Bar(palette)
            bar.set_badge(badge)
            bar.show_display(display)
            bar.arm(display.mode == "confirm" and not display.strict)
            bar.dial.level, bar.dial.remaining = 0.45, 0.7
            app.processEvents()
            shots.append(bar.grab())
            bar.hide()
        for badge, hf, q_text, display in CR13_BARS:
            bar = Bar(palette)
            bar.set_badge(badge)
            if hf is not None:
                bar.set_hands_free(hf[0], window=hf[1])
            bar.set_queue(q_text)
            bar.show_display(display)
            bar.dial.level = 0.45
            app.processEvents()
            shots.append(bar.grab())
            bar.hide()
        box = TypeBox(palette)
        box.place(None)
        box.field.setText("put the calculator on the other screen")
        shots.append(box.grab())
        print(overlay_sheet(app, palette, name, folder))
        print(scope_sheet(app, palette, name, folder))
        for hist_path in history_sheet(app, palette, name, folder):
            print(hist_path)
        print(replayed_history_sheet(app, palette, name, folder))
        for set_path in settings_sheet(app, palette, name, folder):
            print(set_path)
        print(agents_sheet(app, palette, name, desk, folder))
        print(agent_result_sheet(app, palette, name, folder))
        print(_stack(shots, desk, folder / f"bar-{name}.png"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
