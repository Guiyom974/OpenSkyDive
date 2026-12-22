"""Tests for CR14: task history, readable steps (EN/FR), 5-clock timings, picture masking, replay, and wipe."""

from __future__ import annotations

import datetime as dt
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QPushButton

from conftest import element, snapshot, window
from openskydive import cli, desktop, history, screens
from openskydive.agent import Agent, Result, Step
from openskydive.audit import Audit
from openskydive.config import Config, ConfigError, load
from openskydive.desktop import Desktop, EffectStatus, Outcome
from openskydive.geometry import Layout, Monitor, Rect
from openskydive.panels import HistoryWindow
from openskydive.policy import Policy
from openskydive.state import Snapshot
from openskydive.theme import DAY, NIGHT
from openskydive.tools import Call

# Ensure `tests/target_window.py` can be imported directly for the test-window masking test.
TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _solid_image(width: int = 800, height: int = 600, colour: tuple[int, int, int] = (240, 240, 240)) -> Image.Image:
    return Image.new("RGB", (width, height), colour)


def _write_day_log(log_dir: Path, day: dt.date, entries: list[dict[str, Any]]) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"{day.isoformat()}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


# --- Config defaults and validation --------------------------------------------------------------------------------


def test_history_config_defaults_and_validation(tmp_path: Path) -> None:
    cfg = Config()
    assert cfg.history_days == 30
    assert cfg.history_pictures is False
    assert cfg.history_picture_days == 7

    custom = tmp_path / "config.toml"
    custom.write_text("history_days = 14\nhistory_pictures = true\nhistory_picture_days = 3\n", encoding="utf-8")
    loaded = load(custom)
    assert (loaded.history_days, loaded.history_pictures, loaded.history_picture_days) == (14, True, 3)

    bad = tmp_path / "bad.toml"
    bad.write_text("history_days = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load(bad)


# --- Readable vocabulary (English and French) ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entry", "en_sub", "fr_sub"),
    [
        ({"event": "step", "tool": "open_app", "app": "Excel", "status": "ok"}, "Opened Excel", "Ouvert Excel"),
        ({"event": "step", "tool": "open_url", "status": "ok"}, "Opened a web page", "Ouvert une page web"),
        (
            {"event": "step", "tool": "switch_window", "app": "Notepad", "status": "ok"},
            "Switched to Notepad",
            "Basculé vers Notepad",
        ),
        (
            {"event": "step", "tool": "move_window", "args": {"screen": "left"}, "status": "ok"},
            "Moved window to the left screen",
            "Déplacé la fenêtre vers l'écran left",
        ),
        (
            {"event": "step", "tool": "arrange_window", "args": {"how": "maximize"}, "status": "ok"},
            "Maximized window",
            "Agrandi la fenêtre",
        ),
        (
            {"event": "step", "tool": "arrange_window", "args": {"how": "close"}, "status": "ok"},
            "Closed window",
            "Fermé la fenêtre",
        ),
        (
            {
                "event": "step",
                "tool": "click",
                "args": {"kind": "left"},
                "target": ["Button", "Save"],
                "status": "ok",
            },
            "Clicked Save",
            "Cliqué sur Save",
        ),
        (
            {
                "event": "step",
                "tool": "click",
                "args": {"kind": "double"},
                "target": ["ListItem", "report.pdf"],
                "status": "ok",
            },
            "Double-clicked report.pdf",
            "Double-cliqué sur report.pdf",
        ),
        (
            {
                "event": "step",
                "tool": "click",
                "args": {"kind": "right"},
                "target": ["Button", "More"],
                "status": "ok",
            },
            "Right-clicked More",
            "Clic droit sur More",
        ),
        (
            {
                "event": "step",
                "tool": "write",
                "args": {"text": "120 chars", "mode": "replace"},
                "target": ["Edit", "Body"],
                "status": "ok",
            },
            "Typed 120 characters",
            "Saisi 120 caractères",
        ),
        (
            {"event": "step", "tool": "write", "args": {"text": "[password]"}, "password": True, "status": "failed"},
            "password field",
            "mot de passe",
        ),
        ({"event": "step", "tool": "press", "keys": "ctrl+s", "status": "ok"}, "Pressed Ctrl+S", "Appuyé sur Ctrl+S"),
        (
            {"event": "step", "tool": "scroll", "args": {"direction": "down"}, "status": "ok"},
            "Scrolled down",
            "Défilé (vers le bas)",
        ),
        ({"event": "step", "tool": "click_by_sight", "status": "ok"}, "Clicked by sight", "Cliqué à vue"),
        ({"event": "step", "tool": "sketch", "status": "ok"}, "Drew a picture", "Dessiné une image"),
        ({"event": "step", "tool": "draw", "status": "ok"}, "Drew shapes", "Dessiné des formes"),
        ({"event": "step", "tool": "drag", "status": "ok"}, "Dragged on screen", "Glissé à l'écran"),
        (
            {"event": "step", "tool": "annotate", "status": "ok"},
            "Highlighted a control",
            "Mis en évidence une commande",
        ),
        (
            {"event": "step", "tool": "clear_annotations", "status": "ok"},
            "Cleared highlights",
            "Effacé les repères",
        ),
        (
            {"event": "step", "tool": "show_numbers", "status": "ok"},
            "Numbered controls",
            "Numéroté les commandes",
        ),
        ({"event": "step", "tool": "wait", "args": {"seconds": "2"}, "status": "ok"}, "Waited 2 s", "Attendu 2 s"),
        ({"event": "step", "tool": "remember", "status": "ok"}, "Saved a note", "Enregistré une note"),
        ({"event": "step", "tool": "look", "status": "ok"}, "Looked at the window", "Observé la fenêtre"),
        ({"event": "step", "tool": "read", "status": "ok"}, "Read a page or document", "Lu une page ou un document"),
        ({"event": "step", "tool": "mail", "status": "ok"}, "Drafted an email", "Préparé un brouillon de courriel"),
        (
            {"event": "step", "tool": "note", "status": "ok"},
            "Wrote a note in Notepad",
            "Écrit une note dans le Bloc-notes",
        ),
        ({"event": "step", "tool": "code", "status": "ok"}, "Wrote a program", "Écrit un programme"),
        ({"event": "step", "tool": "ask", "status": "ok"}, "Asked a helper model", "Consulté un modèle d'aide"),
        (
            {"event": "confirm", "strict": True, "approved": False, "question": "Send the mail?"},
            "Asked: Send the mail? You said no",
            "Demandé : Send the mail? Vous avez dit non",
        ),
        (
            {"event": "confirm", "strict": False, "approved": True, "question": "Delete file?"},
            "Asked: Delete file? You said yes",
            "Demandé : Delete file? Vous avez dit oui",
        ),
        (
            {"event": "confirm", "strict": False, "approved": True, "waived": True, "question": "Click Save?"},
            "Allowed by pause",
            "Autorisé par la pause",
        ),
    ],
)
def test_readable_steps_for_every_action_and_verdict(entry: dict[str, Any], en_sub: str, fr_sub: str) -> None:
    assert en_sub in history.describe_entry(entry, "en")
    assert fr_sub in history.describe_entry(entry, "fr")


def test_task_appears_in_history_with_plain_words_and_five_clocks(tmp_path: Path) -> None:
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    audit = Audit(log_dir, keep_days=30, pictures_dir=pic_dir, picture_days=7, save_pictures=False)

    class Planner:
        def __init__(self) -> None:
            self.calls = [
                Call("open_app", {"name": "Excel"}),
                Call("click", {"element": 1, "kind": "left"}),
                Call("done", {"message": "Done."}),
            ]

        def next_action(self, _sit: object) -> Call:
            return self.calls.pop(0)

    class Hands:
        last_react_ms = 24.4

        def observe(self, _goal: str) -> Any:
            return snapshot(element("Button", "Save", id=1))

        def perform(self, _call: Call, _seen: Any, _goal: str) -> Outcome:
            import time

            time.sleep(0.03)
            return Outcome("ok", "done", effect=EffectStatus.OBSERVED)

        def is_app(self, _name: str) -> bool:
            return False

    class Watch:
        def check_running(self) -> None:
            return

        def wait_idle(self, quiet: float = 0.0, on_wait: Any = None) -> float:
            return 0.0

    audit.begin("Open Excel and click Save", hear_ms=135.0)
    agent = Agent(Planner(), Hands(), Watch(), on_step=audit.step, hear_ms=135.0)  # type: ignore[arg-type] - minimal test double
    result = agent.run("Open Excel and click Save")
    audit.confirmation(strict=True, approved=False, question="Send the mail?")
    audit.result(result, 1.4)

    store = history.HistoryStore(log_dir, pic_dir)
    tasks = store.load_tasks()
    assert len(tasks) == 1
    task = tasks[0]
    assert task.request == "Open Excel and click Save"
    lines = [history.describe_entry(s.raw, "en") for s in task.steps]
    assert "Opened Excel" in lines[0]
    assert "Clicked Save" in lines[1]
    assert "Asked: Send the mail? You said no" in lines[2]
    assert task.steps[0].hear_ms == 135
    assert task.steps[0].react_ms == 24
    assert task.steps[0].check_ms >= 0
    assert not pic_dir.exists()


# --- Redaction & privacy -------------------------------------------------------------------------------------------


def test_history_redacts_secrets_passwords_and_web_helper_text(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    audit = Audit(log_dir)
    secret_key = "sk-testkey1234567890abcdef"
    page_text = "Confidential revenue from Acme page"
    audit.begin(f"Type {secret_key} and password hunter2")
    audit.step(
        Step(
            1,
            Call("write", {"element": 2, "text": page_text, "mode": "replace"}),
            Outcome("ok", page_text, effect=EffectStatus.OBSERVED),
            10.0,
            5.0,
            target=("Edit", "Password"),
            password=True,
        )
    )
    audit.step(
        Step(
            2,
            Call("write", {"element": 3, "text": "x" * 120, "mode": "replace"}),
            Outcome("ok", "wrote", effect=EffectStatus.OBSERVED),
            10.0,
            5.0,
            target=("Edit", "Body"),
        )
    )
    audit.confirmation(strict=True, approved=True, question=f'Type "{page_text}" in "Slack"?')
    audit.confirmation(strict=True, approved=True, question=f'Send this to Claude? "{page_text}"')
    policy = Policy("open something")
    sheet_source = "payroll-secrets.xlsx"
    sheet_mapping = "Email=alice.smith@corp.local, Salary=$250,000"
    host_leak = "internal-payroll.corp.local"
    search_leak = "confidential salary query"
    draft_leak = "Q4 Layoff List"
    q_fill_many = policy.fill_many(sheet_mapping, 3, sheet_source).question
    q_open_many = policy.open_many(
        frozenset({f"https://{host_leak}/1", "https://example.org/2"}), sheet_source
    ).question
    q_search = policy.search("Google", search_leak).question
    q_draft = policy.draft(draft_leak).question
    for q in (q_fill_many, q_open_many, q_search, q_draft):
        audit.confirmation(strict=True, approved=True, question=q)
    audit.result(Result("done", "Done."), 0.5)

    raw = (log_dir / f"{dt.date.today().isoformat()}.jsonl").read_text(encoding="utf-8")
    assert secret_key not in raw
    assert "hunter2" not in raw
    assert page_text not in raw
    for leaked in (sheet_source, sheet_mapping, host_leak, search_leak, draft_leak):
        assert leaked not in raw

    tasks = history.HistoryStore(log_dir, tmp_path / "pic").load_tasks()
    assert len(tasks) == 1
    assert tasks[0].redacted is True
    assert "120 characters" in history.describe_entry(tasks[0].steps[1].raw, "en")
    assert "password field" in history.describe_entry(tasks[0].steps[0].raw, "en")
    confirm_lines = [s.describe("en") for s in tasks[0].steps if s.raw.get("event") == "confirm"]
    assert any("Type values from 3 rows of" in line for line in confirm_lines)
    assert any("Open 2 web pages from" in line for line in confirm_lines)
    assert any("Search Google for" in line for line in confirm_lines)
    assert any("Put the draft" in line for line in confirm_lines)


# --- Pictures: off by default, masking password fields & blocked windows & bar -------------------------------------


def test_when_pictures_are_off_no_image_file_is_written(tmp_path: Path, monkeypatch) -> None:
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    audit = Audit(log_dir, pictures_dir=pic_dir, save_pictures=False)

    called = False

    def fail_capture(_region: Rect) -> Image.Image:
        nonlocal called
        called = True
        return _solid_image()

    monkeypatch.setattr(screens, "capture", fail_capture)
    desk = Desktop(
        guard=type("G", (), {"check_running": lambda s: None, "wait_idle": lambda s, **kw: 0.0})(),  # type: ignore[arg-type] - minimal test double
        uia=type("U", (), {})(),  # type: ignore[arg-type] - minimal test double
        policy=Policy("open Notepad"),
        interface=type("I", (), {})(),  # type: ignore[arg-type] - minimal test double
        installed=[],
        history_pictures=False,
    )
    seen = snapshot(element("Button", "OK", id=1), active=window("Untitled - Notepad", "notepad.exe"))
    assert desk.capture_step_picture(seen) is None
    assert audit.save_picture(1, _solid_image()) == ""
    assert called is False
    assert list(pic_dir.rglob("*.jpg")) == []


def test_saved_picture_masks_password_fields_blocked_windows_and_bar(tmp_path: Path, monkeypatch) -> None:
    import target_window

    app = QApplication.instance() or QApplication([])
    widget = target_window.Target()
    widget.resize(800, 600)
    widget.show()
    app.processEvents()

    from PySide6.QtWidgets import QLineEdit

    pw_edit = next(e for e in widget.findChildren(QLineEdit) if e.echoMode() == QLineEdit.EchoMode.Password)
    pw_edit.setStyleSheet("background: #FF0000; color: #FF0000;")
    app.processEvents()

    qimg = widget.grab().toImage().convertToFormat(QImage.Format.Format_RGB888)
    raw_bytes = bytes(qimg.constBits())
    win_img = Image.frombytes("RGB", (qimg.width(), qimg.height()), raw_bytes, "raw", "RGB")
    widget.hide()

    # Paint a bright green blocked-window area and bright blue bar area onto the simulated desktop capture.
    pw_geom = pw_edit.geometry()
    pw_rect = Rect(pw_geom.left(), pw_geom.top(), pw_geom.right() + 1, pw_geom.bottom() + 1)
    blocked_rect = Rect(20, 20, 220, 140)
    bar_rect = Rect(300, win_img.height - 60, 520, win_img.height - 10)

    desktop_img = win_img.copy()
    draw = ImageDraw.Draw(desktop_img)
    draw.rectangle((blocked_rect.left, blocked_rect.top, blocked_rect.right, blocked_rect.bottom), fill=(0, 255, 0))
    draw.rectangle((bar_rect.left, bar_rect.top, bar_rect.right, bar_rect.bottom), fill=(0, 0, 255))

    win_rect = Rect(0, 0, desktop_img.width, desktop_img.height)
    mon = Monitor("MAIN", win_rect, win_rect, 1.0, True)
    active_win = window("OpenSkyDive test target", "python.exe", hwnd=1, rect=win_rect)
    blocked_win = window("My Bank - Chrome", "chrome.exe", hwnd=2, rect=blocked_rect)
    seen = Snapshot(
        layout=Layout((mon,)),
        windows=(blocked_win, active_win),
        active=active_win,
        elements=(element("Edit", "Password", id=1, rect=pw_rect, hwnd=1, password=True),),
    )

    monkeypatch.setattr(desktop.screens, "capture", lambda _region: desktop_img)
    monkeypatch.setattr(desktop.windows, "rect_of", lambda _hwnd: win_rect)

    desk = Desktop(
        guard=type("G", (), {"check_running": lambda s: None, "wait_idle": lambda s, **kw: 0.0})(),  # type: ignore[arg-type] - minimal test double
        uia=type("U", (), {})(),  # type: ignore[arg-type] - minimal test double
        policy=Policy("open test target"),
        interface=type("I", (), {})(),  # type: ignore[arg-type] - minimal test double
        installed=[],
        history_pictures=True,
        bar_rect=lambda: bar_rect,
    )
    captured = desk.capture_step_picture(seen)
    assert captured is not None
    assert max(captured.size) <= 480

    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    audit = Audit(log_dir, pictures_dir=pic_dir, save_pictures=True)
    audit.begin("test")
    rel = audit.save_picture(1, captured)
    assert rel
    saved_path = pic_dir / rel
    assert saved_path.is_file()

    loaded = Image.open(saved_path)
    sx, sy = loaded.width / desktop_img.width, loaded.height / desktop_img.height
    for box, bad_channel in ((pw_rect, 0), (blocked_rect, 1), (bar_rect, 2)):
        cx = min(loaded.width - 1, max(0, round(((box.left + box.right) / 2) * sx)))
        cy = min(loaded.height - 1, max(0, round(((box.top + box.bottom) / 2) * sy)))
        pixel = loaded.getpixel((cx, cy))
        assert isinstance(pixel, tuple)
        # Mask fill is dark (18, 18, 22); JPEG compression keeps each channel well below 60, never 255 red/green/blue.
        assert pixel[bad_channel] < 60
        assert max(pixel) < 60


# --- Retention, grouping, search, delete, wipe, and timing medians -------------------------------------------------


def test_retention_prunes_old_logs_and_pictures(tmp_path: Path) -> None:
    today = dt.date.today()
    old_day = today - dt.timedelta(days=31)
    pic_old_day = today - dt.timedelta(days=8)
    recent_day = today - dt.timedelta(days=2)

    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    _write_day_log(log_dir, old_day, [{"event": "end", "end": "done", "steps": 0, "seconds": 0.1}])
    _write_day_log(log_dir, recent_day, [{"event": "end", "end": "done", "steps": 0, "seconds": 0.1}])

    for day in (pic_old_day, recent_day):
        folder = pic_dir / day.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "t1-1.jpg").write_bytes(b"jpg")

    Audit(log_dir, keep_days=30, pictures_dir=pic_dir, picture_days=7, save_pictures=True)
    assert not (log_dir / f"{old_day.isoformat()}.jsonl").exists()
    assert (log_dir / f"{recent_day.isoformat()}.jsonl").exists()
    assert not (pic_dir / pic_old_day.isoformat()).exists()
    assert (pic_dir / recent_day.isoformat() / "t1-1.jpg").exists()


def test_grouping_search_delete_and_wipe_report_counts(tmp_path: Path) -> None:
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    earlier = today - dt.timedelta(days=4)

    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    _write_day_log(
        log_dir,
        today,
        [
            {"time": f"{today}T10:00:00+00:00", "event": "task", "task": "t1", "request": "Open Excel", "hear_ms": 100},
            {
                "time": f"{today}T10:00:01+00:00",
                "event": "step",
                "task": "t1",
                "n": 1,
                "tool": "open_app",
                "app": "Excel",
                "status": "ok",
                "picture": f"{today}/t1-1.jpg",
            },
            {
                "time": f"{today}T10:00:02+00:00",
                "event": "end",
                "task": "t1",
                "end": "done",
                "steps": 1,
                "seconds": 2.0,
            },
            {"time": f"{today}T11:00:00+00:00", "event": "task", "task": "t2", "request": "Open Paint", "hear_ms": 120},
            {
                "time": f"{today}T11:00:01+00:00",
                "event": "end",
                "task": "t2",
                "end": "done",
                "steps": 0,
                "seconds": 0.5,
            },
        ],
    )
    _write_day_log(
        log_dir,
        yesterday,
        [
            {"time": f"{yesterday}T09:00:00+00:00", "event": "task", "task": "t3", "request": "Check mail"},
            {
                "time": f"{yesterday}T09:00:01+00:00",
                "event": "end",
                "task": "t3",
                "end": "done",
                "steps": 0,
                "seconds": 0.4,
            },
        ],
    )
    _write_day_log(
        log_dir,
        earlier,
        [
            {"time": f"{earlier}T09:00:00+00:00", "event": "task", "task": "t4", "request": "Scroll down"},
            {
                "time": f"{earlier}T09:00:01+00:00",
                "event": "end",
                "task": "t4",
                "end": "done",
                "steps": 0,
                "seconds": 0.2,
            },
        ],
    )
    (pic_dir / today.isoformat()).mkdir(parents=True, exist_ok=True)
    _solid_image(100, 80).save(pic_dir / today.isoformat() / "t1-1.jpg", "JPEG")
    (pic_dir / yesterday.isoformat()).mkdir(parents=True, exist_ok=True)
    _solid_image(100, 80).save(pic_dir / yesterday.isoformat() / "t3-1.jpg", "JPEG")

    store = history.HistoryStore(log_dir, pic_dir)
    all_tasks = store.load_tasks()
    assert [t.task_id for t in all_tasks] == ["t2", "t1", "t3", "t4"]
    grouped = history.group_tasks(all_tasks, today=today)
    assert [name for name, _items in grouped] == ["Today", "Yesterday", "Earlier"]

    filtered = store.load_tasks(search="excel")
    assert [t.task_id for t in filtered] == ["t1"]

    # Delete single task removes only its log lines and its picture.
    deleted_one = store.delete_task(filtered[0])
    assert deleted_one.pictures == 1
    assert not (pic_dir / today.isoformat() / "t1-1.jpg").exists()
    assert [t.task_id for t in store.load_tasks()] == ["t2", "t3", "t4"]

    # Wipe removes remaining logs, pictures, and calls memory-clear hook.
    memory_cleared = False

    def clear_mem() -> None:
        nonlocal memory_cleared
        memory_cleared = True

    wiped = store.wipe(on_wipe_memory=clear_mem)
    assert memory_cleared is True
    assert wiped.log_files == 3
    assert wiped.pictures == 1
    assert list(log_dir.glob("*.jsonl")) == []
    assert list(pic_dir.rglob("*.jpg")) == []
    assert store.load_tasks() == []


def test_timing_cli_prints_medians_for_at_least_20_tasks(tmp_path: Path, monkeypatch, capsys) -> None:
    today = dt.date.today()
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    entries: list[dict[str, Any]] = []
    # Create 25 tasks; newest 20 have hear_ms = 100..290 (median = 195).
    for i in range(25):
        tid = f"t{i:02d}"
        ts = f"{today}T10:{i:02d}:00+00:00"
        hear = 1000 if i < 5 else 100 + (i - 5) * 10
        plan = 1000 if i < 5 else 200 + (i - 5) * 10
        act = 1000 if i < 5 else 300 + (i - 5) * 10
        react = 1000 if i < 5 else 400 + (i - 5) * 10
        check = 1000 if i < 5 else 50 + (i - 5) * 10
        entries.extend(
            [
                {"time": ts, "event": "task", "task": tid, "request": f"Task {i}", "hear_ms": hear},
                {
                    "time": ts,
                    "event": "step",
                    "task": tid,
                    "n": 1,
                    "tool": "click",
                    "target": ["Button", "OK"],
                    "status": "ok",
                    "hear_ms": hear,
                    "plan_ms": plan,
                    "act_ms": act,
                    "react_ms": react,
                    "check_ms": check,
                },
                {"time": ts, "event": "end", "task": tid, "end": "done", "steps": 1, "seconds": 1.0},
            ]
        )
    _write_day_log(log_dir, today, entries)
    monkeypatch.setattr(cli, "HISTORY_STORE", history.HistoryStore(log_dir, pic_dir))
    assert cli.main(["history", "--timing"]) == 0
    out = capsys.readouterr().out
    assert "20 tasks" in out
    assert "195 ms" in out
    assert "295 ms" in out
    assert "395 ms" in out
    assert "495 ms" in out
    assert "145 ms" in out

    assert cli.main(["history", "--wipe"]) == 0
    wipe_out = capsys.readouterr().out
    assert "1 log file" in wipe_out


# --- HistoryWindow, Replay (no injector path), and path traversal rejection ----------------------------------------


def test_replay_has_no_injector_path_and_history_window_works_in_both_themes(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    today = dt.date.today()
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    (pic_dir / today.isoformat()).mkdir(parents=True, exist_ok=True)
    _solid_image(320, 200, (40, 80, 120)).save(pic_dir / today.isoformat() / "t1-1.jpg", "JPEG")
    _write_day_log(
        log_dir,
        today,
        [
            {"time": f"{today}T12:00:00+00:00", "event": "task", "task": "t1", "request": "Open Excel", "hear_ms": 80},
            {
                "time": f"{today}T12:00:01+00:00",
                "event": "step",
                "task": "t1",
                "n": 1,
                "tool": "open_app",
                "app": "Excel",
                "status": "ok",
                "hear_ms": 80,
                "plan_ms": 300,
                "act_ms": 120,
                "react_ms": 40,
                "check_ms": 20,
                "picture": f"{today}/t1-1.jpg",
            },
            {
                "time": f"{today}T12:00:02+00:00",
                "event": "step",
                "task": "t1",
                "n": 2,
                "tool": "click",
                "args": {"kind": "left"},
                "target": ["Button", "Save"],
                "status": "ok",
                "plan_ms": 250,
                "act_ms": 90,
                "react_ms": 30,
                "check_ms": 15,
            },
            {
                "time": f"{today}T12:00:03+00:00",
                "event": "end",
                "task": "t1",
                "end": "done",
                "steps": 2,
                "seconds": 1.1,
            },
        ],
    )

    # An injector that fails on any call must never be touched during Replay.
    from openskydive import inputs

    def explode(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("injector must never be called during replay")

    monkeypatch.setattr(inputs.Inputs, "click", explode)
    monkeypatch.setattr(inputs.Inputs, "press", explode)
    monkeypatch.setattr(inputs.Inputs, "type_text", explode)

    store = history.HistoryStore(log_dir, pic_dir)
    # Path traversal outside pictures_dir must be rejected even when the outside file exists.
    (tmp_path / "secret.jpg").write_bytes(b"outside")
    assert store.picture_path("../secret.jpg") is None

    for palette in (DAY, NIGHT):
        win = HistoryWindow(palette, store, history_days=30, picture_days=7, pictures_enabled=True)
        win.show()
        app.processEvents()
        assert win.task_list.count() >= 2  # "Today" header + task item
        win.replay_button.click()
        app.processEvents()
        assert "Opened Excel" in win.replay_caption.text()
        win.next_step_button.click()
        app.processEvents()
        assert "Clicked Save" in win.replay_caption.text()
        win.back_button.click()
        app.processEvents()

        # Run again emits the original request.
        reran: list[str] = []
        win.rerun_requested.connect(reran.append)
        win.rerun_button.click()
        assert reran == ["Open Excel"]

        # Delete all history asks inline and then deletes logs and pictures and reports count.
        win.delete_all_button.click()
        assert win.confirm_wipe_bar.isVisible()
        win.confirm_wipe_button.click()
        assert "Deleted" in win.status_label.text()
        assert list(log_dir.glob("*.jsonl")) == []
        assert list(pic_dir.rglob("*.jpg")) == []
        win.close_for_good()
        break  # one full wipe per test; second theme verified with non-destructive view below

    win_night = HistoryWindow(NIGHT, store, history_days=30, picture_days=7, pictures_enabled=False)
    win_night.show()
    app.processEvents()
    for btn in win_night.findChildren(QPushButton):
        assert btn.minimumHeight() >= 24
    assert win_night.windowTitle() == "OpenSkyDive history"
    assert Qt.WindowType.Window in win_night.windowFlags()
    win_night.close_for_good()


def test_app_menu_has_history_and_wipe_clears_routine_memory(tmp_path: Path) -> None:
    from collections import deque

    from PySide6.QtWidgets import QMenu

    from openskydive.app import App
    from openskydive.session import Session

    QApplication.instance() or QApplication([])
    dummy_session = Session.__new__(Session)
    dummy_session.mode = "act"
    dummy_session.scope = None
    dummy_session.waiver = type("W", (), {"until": lambda s: ""})()  # type: ignore[assignment] - minimal test double
    dummy_session._finished = deque(["open Notepad", "scroll down"], maxlen=10)
    dummy_session.recent = type("R", (), {"hide": lambda s: None})()  # type: ignore[assignment] - minimal test double

    dummy_app = App.__new__(App)
    dummy_app.config = Config()
    dummy_app.session = dummy_session
    menu = QMenu()
    dummy_app._add_menu_entries(menu)
    assert any(a.objectName() == "history" and "History" in a.text() for a in menu.actions())

    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    _write_day_log(
        log_dir,
        dt.date.today(),
        [{"event": "task", "task": "t1", "request": "open Notepad"}],
    )
    store = history.HistoryStore(log_dir, pic_dir)
    res = store.wipe(on_wipe_memory=dummy_session.clear_recent_requests)
    assert res.cleared_memory is True
    assert list(dummy_session._finished) == []


def test_french_history_cli_and_ui_toggle(tmp_path: Path, monkeypatch, capsys) -> None:
    today = dt.date.today()
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    _write_day_log(
        log_dir,
        today,
        [
            {"time": f"{today}T14:00:00+00:00", "event": "task", "task": "t1", "request": "Fais défiler vers le bas"},
            {
                "time": f"{today}T14:00:01+00:00",
                "event": "step",
                "task": "t1",
                "n": 1,
                "tool": "scroll",
                "args": {"direction": "down"},
                "status": "ok",
            },
            {
                "time": f"{today}T14:00:02+00:00",
                "event": "end",
                "task": "t1",
                "end": "done",
                "steps": 1,
                "seconds": 0.3,
            },
        ],
    )
    store = history.HistoryStore(log_dir, pic_dir)
    monkeypatch.setattr(cli, "HISTORY_STORE", store)
    assert cli.main(["history", "--lang", "fr"]) == 0
    out = capsys.readouterr().out
    assert "Défilé (vers le bas)" in out

    app = QApplication.instance() or QApplication([])
    win = HistoryWindow(DAY, store, lang="en")
    win.show()
    app.processEvents()
    assert "Scrolled down" in win.step_list.item(0).text()
    win.lang_button.click()
    app.processEvents()
    assert "Défilé (vers le bas)" in win.step_list.item(0).text()
    win.close_for_good()


def test_unfocused_password_fields_beyond_rank_cap_are_masked_and_none_active_skips(monkeypatch) -> None:
    from openskydive import uia as uia_module
    from openskydive.uia import UIA, Uia

    pw_rect = Rect(40, 260, 240, 300)
    win_rect = Rect(0, 0, 800, 600)
    mon = Monitor("MAIN", win_rect, win_rect, 1.0, True)
    active_win = window("Dense Form", "chrome.exe", hwnd=1, rect=win_rect)

    class FakeRef:
        def __init__(self, props: dict[int, Any]) -> None:
            self._props = props

        def GetCachedPropertyValue(self, prop: int) -> Any:  # noqa: N802 - COM method name
            return self._props.get(prop)

        def GetCachedPropertyValueEx(self, prop: int, _ignore_default: bool) -> Any:  # noqa: N802 - COM method name
            return self._props.get(prop)

    buttons = [
        FakeRef(
            {
                UIA.UIA_ControlTypePropertyId: UIA.UIA_ButtonControlTypeId,
                UIA.UIA_NamePropertyId: f"Save item {i}",
                UIA.UIA_BoundingRectanglePropertyId: (10, 10 + (i % 10) * 20, 80, 18),
                UIA.UIA_IsEnabledPropertyId: True,
                UIA.UIA_IsPasswordPropertyId: False,
                UIA.UIA_HasKeyboardFocusPropertyId: False,
            }
        )
        for i in range(65)
    ]
    pw_ref = FakeRef(
        {
            UIA.UIA_ControlTypePropertyId: UIA.UIA_EditControlTypeId,
            UIA.UIA_NamePropertyId: "Secret PIN",
            UIA.UIA_BoundingRectanglePropertyId: (
                pw_rect.left,
                pw_rect.top,
                pw_rect.width,
                pw_rect.height,
            ),
            UIA.UIA_IsEnabledPropertyId: True,
            UIA.UIA_IsPasswordPropertyId: True,
            UIA.UIA_HasKeyboardFocusPropertyId: False,
        }
    )

    fake_uia = Uia.__new__(Uia)
    fake_uia._references = uia_module._References()
    fake_uia._mine = threading.local()
    fake_uia._descendants = lambda _hwnd: [*buttons, pw_ref]  # type: ignore[method-assign] - test stub for UIA tree
    fake_uia._call = lambda fn, _t=0: fn()  # type: ignore[method-assign] - run synchronously in test

    monkeypatch.setattr(uia_module, "_frame_of", lambda _hwnd: win_rect)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: Layout((mon,)))
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _pids: [active_win])
    monkeypatch.setattr(desktop.windows, "foreground", lambda _pids: 1)
    monkeypatch.setattr(desktop.windows, "popups_of", lambda _w, _pids: [])
    monkeypatch.setattr(desktop.windows, "rect_of", lambda _hwnd: win_rect)

    desktop_img = _solid_image(800, 600)
    ImageDraw.Draw(desktop_img).rectangle((pw_rect.left, pw_rect.top, pw_rect.right, pw_rect.bottom), fill=(255, 0, 0))
    monkeypatch.setattr(desktop.screens, "capture", lambda _region: desktop_img)

    desk = Desktop(
        guard=type("G", (), {"check_running": lambda s: None, "wait_idle": lambda s, **kw: 0.0})(),  # type: ignore[arg-type] - minimal test double
        uia=fake_uia,
        policy=Policy("save item"),
        interface=type("I", (), {})(),  # type: ignore[arg-type] - minimal test double
        installed=[],
        history_pictures=True,
    )
    seen = desk.observe("save item", beyond=False)
    assert len(seen.elements) == 60
    assert not any(e.password for e in seen.elements)
    assert pw_rect in seen.password_rects

    captured = desk.capture_step_picture(seen)
    assert captured is not None
    sx, sy = captured.width / desktop_img.width, captured.height / desktop_img.height
    cx = round(((pw_rect.left + pw_rect.right) / 2) * sx)
    cy = round(((pw_rect.top + pw_rect.bottom) / 2) * sy)
    pixel = captured.getpixel((cx, cy))
    assert isinstance(pixel, tuple)
    assert pixel[0] < 60

    no_active = Snapshot(layout=Layout((mon,)), windows=(active_win,), active=None, elements=())
    assert desk.capture_step_picture(no_active) is None


def test_app_bar_rect_marshals_to_gui_thread_and_hear_ms_does_not_leak(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from PySide6.QtCore import QThread

    from openskydive import app as app_module
    from openskydive.app import App, _Relay
    from openskydive.session import RequestQueue

    qt = QApplication.instance() or QApplication([])
    expected_rect = Rect(100, 200, 500, 250)
    seen_threads: list[QThread] = []

    class FakeBar:
        def isVisible(self) -> bool:  # noqa: N802 - Qt method name
            seen_threads.append(QThread.currentThread())
            return True

        def winId(self) -> int:  # noqa: N802 - Qt method name
            seen_threads.append(QThread.currentThread())
            return 4242

    monkeypatch.setattr(app_module.windows, "rect_of", lambda _hwnd: expected_rect)

    dummy = App.__new__(App)
    dummy._relay = _Relay()
    dummy.bar = FakeBar()  # type: ignore[assignment] - minimal bar double
    gui_thread = dummy._relay.thread()

    # Main thread call works without deadlocking.
    assert dummy._bar_rect() == expected_rect
    assert seen_threads == [gui_thread, gui_thread]

    # Worker thread call must marshal onto the Qt GUI thread via _Relay.
    seen_threads.clear()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(dummy._bar_rect)
        while not future.done():
            qt.processEvents()
        assert future.result(timeout=2) == expected_rect
    assert seen_threads == [gui_thread, gui_thread]

    # _heard -> early return in _request must not leak hear_ms to subsequent non-voice requests.
    submitted: list[tuple[Any, ...]] = []
    dummy.config = Config()
    dummy.guard = type("G", (), {"stops": 0, "request_stop": lambda s: None})()  # type: ignore[assignment] - minimal guard double
    dummy.session = type(
        "S",
        (),
        {
            "queue": RequestQueue(),
            "macros": None,
            "macro_running": False,
            "guiding": False,
            "is_mode_command": lambda s, t: False,
        },
    )()  # type: ignore[assignment] - minimal session double
    dummy._running = 0
    dummy._pending = None
    dummy._earlier = None
    dummy._earlier_ended = 0.0
    dummy._open_question = None
    dummy._language = ""
    dummy._show = lambda *_a, **_kw: None  # type: ignore[method-assign] - no-op display in test
    dummy._update_queue = lambda: None  # type: ignore[method-assign] - no-op queue banner in test
    dummy._mark_screen = lambda: None  # type: ignore[method-assign] - no-op border in test
    dummy._tasks = type("T", (), {"submit": lambda s, *args: submitted.append(args)})()  # type: ignore[assignment] - fake executor

    dummy._heard("clear the queue", hear_ms=275.0)
    assert submitted == []
    dummy._request("open Notepad")
    assert [request.hear_ms for _work, request in submitted] == [0.0]
    dummy._running = 0
    dummy._heard("open Notepad", hear_ms=310.0)
    assert [request.hear_ms for _work, request in submitted] == [0.0, 310.0]


def test_history_legacy_delete_malformed_numbers_retention_clamp_and_hide_stops_timer(tmp_path: Path) -> None:
    today = dt.date.today()
    log_dir, pic_dir = tmp_path / "log", tmp_path / "history"
    _write_day_log(
        log_dir,
        today,
        [
            {"time": f"{today}T08:00:00+00:00", "event": "step", "n": "bad", "tool": "open_app", "app": "Notepad"},
            {"time": f"{today}T08:00:01+00:00", "event": "end", "end": "done", "steps": 1, "seconds": "oops"},
            {"time": f"{today}T09:00:00+00:00", "event": "step", "n": 1, "tool": "scroll", "args": {"direction": "up"}},
            {"time": f"{today}T09:00:01+00:00", "event": "end", "end": "done", "steps": 1, "seconds": 0.4},
            {
                "time": f"{today}T10:00:00+00:00",
                "event": "task",
                "task": "t3",
                "request": "Open Paint",
                "hear_ms": "bad",
            },
            {
                "time": f"{today}T10:00:01+00:00",
                "event": "end",
                "task": "t3",
                "end": "done",
                "steps": 1,
                "seconds": 0.2,
            },
        ],
    )
    # Append a raw JSONL step containing 1e500 (parsed as float('inf')) to ensure _safe_int handles non-finite floats.
    log_path = log_dir / f"{today.isoformat()}.jsonl"
    raw_lines = log_path.read_text(encoding="utf-8").splitlines()
    inf_step = (
        f'{{"time": "{today}T10:00:00+00:00", "event": "step", "task": "t3", '
        f'"n": 1e500, "tool": "open_app", "app": "Paint"}}'
    )
    log_path.write_text("\n".join([*raw_lines[:-1], inf_step, raw_lines[-1]]) + "\n", encoding="utf-8")

    store = history.HistoryStore(log_dir, pic_dir)
    tasks = store.load_tasks()
    assert [t.task_id for t in tasks] == ["t3", f"{today}-legacy-2", f"{today}-legacy-1"]
    assert tasks[0].steps[0].number == 1
    assert history._safe_int(float("inf"), 7) == 7
    assert history._safe_int(float("-inf"), 7) == 7
    assert history._safe_int(float("nan"), 7) == 7
    legacy_one = tasks[2]
    assert legacy_one.seconds == 0.0
    assert legacy_one.steps[0].number == 1

    store.delete_task(legacy_one)
    remaining = store.load_tasks()
    assert len(remaining) == 2
    assert all("Notepad" not in (t.request or "") for t in remaining)

    app = QApplication.instance() or QApplication([])
    win = HistoryWindow(DAY, store, history_days=3, picture_days=7, pictures_enabled=True)
    assert win.retention_label.text() == "Kept 3 days · pictures on (3 days)"
    win.show()
    app.processEvents()
    win.replay_button.click()
    app.processEvents()
    win.play_button.click()
    assert win._play_timer.isActive()
    win.hide_button.click()
    app.processEvents()
    assert not win._play_timer.isActive()
    assert not win.isVisible()
