"""Regression tests for CR52: reliability, concurrency, and R1-R16 defect fixes."""

from __future__ import annotations

import datetime as dt
import errno
import json
import queue
import threading
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image
from PySide6.QtWidgets import QApplication

from conftest import element, snapshot, window
from openskydive import (
    connect,
    desktop,
    experience,
    guard,
    inputs,
    macro_run,
    macros,
    mcp_host,
    mcp_server,
    panels,
    practice,
    repeat,
    screens,
    talk,
    theme,
    voice,
    webdesk,
)
from openskydive.agent import CIRCLES_STEPS, Agent, Result
from openskydive.approval import QuestionExpired
from openskydive.config import RESTART_REQUIRED_KEYS, Config
from openskydive.desktop import EffectStatus, NeedsFreshLookError, Outcome, Question
from openskydive.execution import ExecutionLease
from openskydive.geometry import Rect
from openskydive.hud import Bar, Display
from openskydive.inbox import TaskControl
from openskydive.jobs import base as jobs_base
from openskydive.jobs import cleanup as jobs_cleanup
from openskydive.jobs import mail as jobs_mail
from openskydive.jobs import tidy as jobs_tidy
from openskydive.keys import parse_hold
from openskydive.policy import Policy
from openskydive.session import Session
from openskydive.settings_panel import SettingsWindow
from openskydive.state import SecretRequest
from openskydive.tools import Call


def _qt_app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def test_scroll_direction_matches_true_content_movement() -> None:
    rows = [(y * 37) % 256 for y in range(64)]

    def make_img(vals: list[int]) -> Image.Image:
        img = Image.new("L", (64, 64))
        px = img.load()
        assert px is not None
        for y in range(64):
            for x in range(64):
                px[x, y] = vals[y % len(vals)] if x < 56 else 200
        return img

    before = make_img(rows)
    after_down = make_img([*rows[8:], *rows[:8]])
    after_up = make_img([*rows[-8:], *rows[:-8]])
    assert screens.scroll_direction(before, after_down) == "down"
    assert screens.scroll_direction(before, after_up) == "up"


def test_replay_gate_delegates_ask_secret_and_blocks_during_replay() -> None:
    seen_req: list[SecretRequest] = []

    class Inner:
        def confirm(self, _q: Question) -> bool:
            return True

        def ask_secret(self, request: SecretRequest) -> bytearray | None:
            seen_req.append(request)
            return bytearray(b"pw")

        def highlight(self, *_a: Any) -> None:
            pass

        def waiting(self, _w: str = "") -> None:
            pass

        def resumed(self) -> None:
            pass

        def annotate(self, *_a: Any, **_k: Any) -> None:
            pass

        def clear_annotations(self) -> None:
            pass

        def show_numbers(self, *_a: Any) -> None:
            pass

        def point(self, *_a: Any) -> float:
            return 0.0

    gate = experience.ReplayGate(Inner())  # type: ignore[arg-type]
    req = SecretRequest(window("Sign in", "chrome.exe"), element("Edit", "Password", password=True))
    got = gate.ask_secret(req)
    assert got == bytearray(b"pw")
    assert gate.strict_asked is True
    assert seen_req == [req]

    gate.replaying = True
    with pytest.raises(experience.NeedsStrictQuestionError):
        gate.ask_secret(req)


def test_practice_window_runs_demo_off_gui_thread() -> None:
    qt = _qt_app()
    caller_threads: list[int] = []
    main_tid = threading.get_ident()
    done_ev = threading.Event()

    def run_demo() -> practice.PracticeResult:
        caller_threads.append(threading.get_ident())
        res = practice.run(practice.SilentInterface())
        done_ev.set()
        return res

    win = panels.PracticeWindow(theme.DAY, run_demo)
    assert win.isModal() is False
    win._run()
    assert done_ev.wait(timeout=3.0)
    assert caller_threads and caller_threads[0] != main_tid
    deadline = time.monotonic() + 2.0
    while win._running_demo and time.monotonic() < deadline:
        qt.processEvents()
        time.sleep(0.01)
    assert not win._running_demo
    assert "Practice done" in win._result.text()
    win.close()


def test_hands_free_listener_recovers_from_endpoint_overflow() -> None:
    class AlwaysSpeech:
        def speech_probability(self, _frame: Any) -> float:
            return 0.99

    listening_events: list[bool] = []
    listener = voice.HandsFreeListener(
        AlwaysSpeech(),
        lambda _samples: "hello",
        lambda _text, _started: None,
        on_listening=listening_events.append,
        live_words=False,
    )
    listener.start_capture()
    assert listener.capturing is True
    frame = np.ones(voice.VAD_FRAME, dtype=np.float32) * 0.1
    # Feed enough speech frames to exceed MAX_SECONDS (30 s -> ~940 frames) and trigger overflow.
    for _ in range(960):
        listener.feed(frame)
        if not listener.capturing:
            break
    assert listener.capturing is False
    assert listening_events[-1] is False


def test_guard_watcher_stationary_corner_tick_and_nonblocking_queue() -> None:
    q: queue.Queue[Any] = queue.Queue(maxsize=1)
    q.put_nowait(("esc", 0.0))
    shared = SimpleNamespace(stops=0, last_user=0.0, last_key=0.0, talking=False, prompt_open=False)
    watcher = guard._Watcher(shared, q, 0xA5, 0)  # type: ignore[arg-type]
    watcher._monitor_rects = [(0, 0, 1919, 1079), (1920, 400, 3199, 1119)]
    # L-shaped second monitor corner (1922, 402) is recognized as a real corner.
    assert watcher._in_corner((1922, 402))
    assert not watcher._in_corner((1922, 100))
    # Stationary pointer in corner fires stop on tick() without further WM_MOUSEMOVE events.
    watcher._last = (1922, 402)
    watcher._corner_since = 10.0
    watcher.tick(10.1)
    assert shared.stops == 0
    watcher.tick(10.5)
    assert shared.stops == 1
    assert watcher._corner_fired is True
    # Full queue did not block and now contains the stop event.
    assert q.get_nowait()[0] == "stop"


def test_guard_set_held_keys_respects_release_existing_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    g = object.__new__(guard.Guard)
    g._shared = SimpleNamespace(
        held_slots=[[0] * guard.MAX_HELD_KEYS, [0] * guard.MAX_HELD_KEYS],
        held_counts=[0, 0],
        held_turn=0,
    )
    released = 0

    def fake_release() -> tuple[int, ...]:
        nonlocal released
        released += 1
        return ()

    monkeypatch.setattr(g, "release_held_keys", fake_release)
    g.set_held_keys((0x11,))
    assert g.held_keys() == (0x11,)
    # Updating held keys while keeping existing keys must NOT release them.
    g.update_held_keys((0x11, 0x10))
    assert released == 0
    assert g.held_keys() == (0x11, 0x10)


def test_inputs_hold_preserves_kept_keys_without_releasing_them(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_ups: list[int] = []

    class FakeGuard:
        def __init__(self) -> None:
            self.held: tuple[int, ...] = ()
            self.updates: list[tuple[int, ...]] = []
            self.resets: list[tuple[int, ...]] = []

        def check(self, _s: float) -> None:
            pass

        def seen(self) -> int:
            return 0

        def confirm_seen(self, _b: int, _n: int) -> None:
            pass

        def set_held_keys(self, codes: Any) -> None:
            self.held = tuple(codes)
            self.resets.append(self.held)

        def update_held_keys(self, codes: Any) -> None:
            self.held = tuple(codes)
            self.updates.append(self.held)

    fg = FakeGuard()
    inp = inputs.Inputs(fg)  # type: ignore[arg-type]
    monkeypatch.setattr(inputs.user32, "GetForegroundWindow", lambda: 10)

    def fake_send(n: int, arr: Any, _sz: int) -> int:
        for i in range(n):
            if arr[i].ki.dwFlags & inputs._KEY_UP:
                sent_ups.append(arr[i].ki.wVk)
        return n

    monkeypatch.setattr(inputs.user32, "SendInput", fake_send)
    inp.hold_kept(parse_hold("ctrl"), 10, 0.0)
    assert inp._kept == [0x11]
    t = [0.0]

    def clock() -> float:
        return t[0]

    def sleep(dt_s: float) -> None:
        t[0] += dt_s

    inp.hold(parse_hold("ctrl+w"), 0.1, 10, 0.0, clock=clock, sleep=sleep)
    # Ctrl was kept, so only W was released; Ctrl stays tracked via update_held_keys.
    assert 0x11 not in sent_ups
    assert 0x57 in sent_ups
    assert fg.held == (0x11,)


def test_agent_form_filling_progress_does_not_trip_circles_and_nested_agent_leaves_control() -> None:
    from test_agent import CalmWatch, ScriptedPlanner

    class FormHands:
        def __init__(self) -> None:
            self.fields = [f"Field {i}" for i in range(1, CIRCLES_STEPS + 3)]
            self.values = {name: "" for name in self.fields}

        def observe(self, _goal: str) -> Any:
            els = [
                element("Edit", name, id=idx, value=self.values[name], patterns=frozenset({"Value"}))
                for idx, name in enumerate(self.fields, 1)
            ]
            return snapshot(*els, active=window("Form", "app.exe", hwnd=10))

        def perform(self, call: Call, _seen: Any, _goal: str) -> Outcome:
            name = self.fields[int(call.args["element"]) - 1]
            self.values[name] = str(call.args["text"])
            return Outcome("ok", f'wrote "{call.args["text"]}"', effect=EffectStatus.VERIFIED)

        def is_app(self, _name: str) -> bool:
            return False

    class CheckPlanner(ScriptedPlanner):
        def next_action(self, situation: Any, *, check: Any = None) -> Call:
            return super().next_action(situation)

    calls = [Call("write", {"element": i, "text": f"val{i}", "mode": "replace"}) for i in range(1, CIRCLES_STEPS + 3)]
    calls.append(Call("done", {"message": "Filled all fields."}))
    control = TaskControl()
    control.attach()
    agent = Agent(CheckPlanner(*calls), FormHands(), CalmWatch(), control=control, steerable=False)  # type: ignore[arg-type]
    result = agent.run("fill all fields")
    assert result.end == "done"
    # Non-steerable (nested) agent must not detach parent TaskControl.
    assert control.change(SimpleNamespace(text="fix", goal="fix", said="fix", constraints=None))  # type: ignore[arg-type]


def test_session_run_task_centrally_locks_review_and_hands_supports_subclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    session = object.__new__(Session)
    session.config = Config(send_grace_s=2.5, aim_offsets={"DISPLAY1": [3, -2]})
    session.guard = SimpleNamespace(clear_stop=lambda *_a: None, check_running=lambda: None)  # type: ignore[assignment]
    session.execution = ExecutionLease()
    session._uia = SimpleNamespace()  # type: ignore[assignment]
    session.audit = SimpleNamespace(confirmation=lambda *_a, **_k: None)  # type: ignore[assignment]
    session.waiver = SimpleNamespace()  # type: ignore[assignment]
    session._installed = []
    session._grounder = None
    session._decider = None
    session._composer = None
    session.memory = None  # type: ignore[assignment]
    session.recent = None  # type: ignore[assignment]
    session.scope = None
    desk = session.hands(webdesk.WebDesk, Policy("test"), practice.SilentInterface())
    assert desk._send_grace_s == 2.5
    assert desk._stored_offset("DISPLAY1") == (3, -2)

    review_res = Result("fail", "Check the screen.", [], requires_review=True)
    monkeypatch.setattr(session, "_run_task_body", lambda *_a, **_k: review_res)
    out = session.run_task("test", practice.SilentInterface())
    assert out.requires_review is True
    assert session.execution.review is not None


def test_macro_runner_propagates_requires_review_fatally_out_of_loops() -> None:
    from test_agent import CalmWatch

    class FakeDesk:
        def open_tabs(self) -> frozenset[tuple[int, ...]]:
            return frozenset()

        def close_new_tabs(self, _before: frozenset[tuple[int, ...]]) -> None:
            pass

    macro = macros.make(
        {
            "name": "rev_loop",
            "steps": [
                {"do": "loop", "count": "3", "on_error": "continue", "steps": [{"do": "request", "text": "do x"}]}
            ],
        }
    )
    calls = 0

    def fake_agent(_req: str) -> Result:
        nonlocal calls
        calls += 1
        return Result("fail", "Unknown effect.", [], requires_review=True)

    runner = macro_run.MacroRunner(FakeDesk(), fake_agent, CalmWatch(), lambda _t: None)  # type: ignore[arg-type]
    result = runner.run(macro, {})
    assert calls == 1  # fatal: did not continue to turn 2 even with on_error="skip"
    assert result.requires_review is True
    assert result.end == "fail"


def test_repeat_runner_stops_on_requires_review_and_rejects_ambiguous_targets() -> None:
    from test_agent import CalmWatch

    dup_snap = snapshot(
        element("Button", "Delete", id=1, rect=Rect(10, 10, 80, 40)),
        element("Button", "Delete", id=2, rect=Rect(10, 100, 80, 130)),
    )
    assert repeat.find_target("Delete", dup_snap) is None

    single_snap = snapshot(element("Button", "Next", id=1, rect=Rect(10, 10, 80, 40)))

    class ReviewHands:
        def observe(self, _g: str) -> Any:
            return single_snap

        def perform(self, _c: Call, _s: Any, _g: str) -> Outcome:
            return Outcome("unverified", "effect unknown", effect=EffectStatus.UNKNOWN)

    spec = repeat.RepeatSpec("click", "Next", repeat.StopCondition("count", max_rounds=5))
    res = repeat.RepeatRunner(ReviewHands(), CalmWatch(), practice.SilentInterface()).run(spec, "click next")  # type: ignore[arg-type]
    assert res.reason == "review"
    assert res.rounds == 0


def test_webdesk_called_rejects_ambiguous_links() -> None:
    links = (
        element("Hyperlink", "Details", id=1, value="https://a.example/1", rect=Rect(0, 0, 50, 20)),
        element("Hyperlink", "Details", id=2, value="https://a.example/2", rect=Rect(0, 40, 50, 60)),
    )
    with pytest.raises(webdesk.StepError, match="2 different links"):
        webdesk._called("Details", links)


def test_settings_preserves_magnitude_brain_and_hud_hint_respects_hands_free() -> None:
    _qt_app()
    win = SettingsWindow(theme.DAY, Config(brain="magnitude"))
    assert win.brain_combo.currentText() == "magnitude"
    assert win._collect_changes()["brain"] == "magnitude"
    win.close()

    bar = Bar(theme.DAY)
    bar.dial.display = Display("confirm", "Click Save?", "reason", strict=False, seconds=10)
    bar._deadline = time.monotonic() + 5
    bar.dial.hands_free = False
    bar._update_hint()
    assert "hold the talk key" in bar.hint.text()
    bar.dial.hands_free = True
    bar._update_hint()
    assert "hold the talk key" not in bar.hint.text()
    bar.close()

    assert "mic_thresholds" in RESTART_REQUIRED_KEYS


def test_talk_conversation_sends_model_and_bounds_history(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def fake_chat(_client: Any, body: dict[str, Any], _check: Any, on_piece: Any, on_finish: Any = None) -> str:
        seen_bodies.append(dict(body))
        if on_finish:
            on_finish("stop")
        reply = "r" * 400
        on_piece(reply)
        return reply

    monkeypatch.setattr(talk, "chat", fake_chat)
    conv = talk.Conversation(SimpleNamespace(), budget_chars=500, model="qwen-big")  # type: ignore[arg-type]
    monkeypatch.setattr(talk, "MAX_HISTORY_CHARS", 1200)
    for idx in range(6):
        conv.send(f"question {idx} " + ("x" * 200), lambda _p: None, threading.Event())
    assert seen_bodies[0]["model"] == "qwen-big"
    assert sum(len(t["content"]) for t in conv.turns) <= 1200


def test_desktop_ocr_recheck_updates_rect_and_frame_age_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_safety_parity import Asker, fake_desktop

    shifted_rect = Rect(120, 120, 200, 150)

    class FakeOcr:
        def read_region(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(words=[SimpleNamespace(text="Save", rect=shifted_rect)])

    desk = fake_desktop(Policy("click Save"), Asker())
    desk._ocr = FakeOcr()  # type: ignore[assignment]
    monkeypatch.setattr(desktop.windows, "exists", lambda _h: True)
    monkeypatch.setattr(desktop.windows, "rect_of", lambda _h: Rect(0, 0, 800, 600))
    ocr_el = element("Text", "Save", id=1, rect=Rect(100, 100, 180, 130), ocr=True)
    seen = snapshot(ocr_el, active=window("App", "app.exe", rect=Rect(0, 0, 800, 600)))
    updated = desk._recheck(ocr_el, seen)
    assert updated.rect == shifted_rect

    old_seen = replace(seen, taken_at=time.monotonic() - 30)
    with pytest.raises(NeedsFreshLookError):
        desk._require_fresh(old_seen)


def test_mcp_host_picture_expiry_does_not_cache_false_and_cancel_pool_exists() -> None:
    class ExpiringStation:
        def busy(self) -> str:
            return ""

        def pictures_allowed(self) -> bool:
            return True

        def ask(self, _q: Question) -> bool:
            raise QuestionExpired("timed out")

        def observe(self, _c: str, _w: str, _p: bool) -> tuple[str, bytes | None]:
            return "ok", None

        def act(self, *_a: Any) -> str:
            return "ok"

        def task(self, *_a: Any) -> mcp_host.Reply:
            return mcp_host.Reply(True, "ok")

        def read(self, *_a: Any) -> str:
            return "ok"

        def stop(self) -> None:
            pass

        def status(self) -> dict[str, str]:
            return {}

    host = mcp_host.AgentHost(ExpiringStation())  # type: ignore[arg-type]
    req = mcp_host.Request("s1", "Codex", "observe", {"picture": True})
    assert host._may_send_picture(req) is False
    assert "s1" not in host._sessions.pictures

    server = mcp_server.McpServer(lambda: SimpleNamespace(), SimpleNamespace(write=lambda _b: 0, flush=lambda: None))  # type: ignore[arg-type]
    assert hasattr(server, "_cancel_pool")
    server._calls.shutdown(wait=False)
    server._cancel_pool.shutdown(wait=False)


def test_jobs_exdev_fallback_tidy_undo_retention_and_xlsx_zip_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Cross-drive EXDEV fallback in UndoList.move and mail._file.
    src = tmp_path / "a.txt"
    dst = tmp_path / "sub" / "a.txt"
    src.write_text("hi", encoding="utf-8")
    undo_list = jobs_base.UndoList(tmp_path / "jobs", "test", dt.datetime.now(dt.UTC))
    real_rename = Path.rename

    def raise_exdev(self: Path, target: Path) -> Path:
        if self == src:
            raise OSError(errno.EXDEV, "cross-device")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", raise_exdev)
    undo_list.move(src, dst)
    assert dst.read_text(encoding="utf-8") == "hi"

    inv = tmp_path / "inv.pdf"
    inv.write_bytes(b"pdf")
    monkeypatch.setattr(jobs_mail, "read_invoice", lambda _p: jobs_mail.Facts(dt.date(2026, 12, 1), "10.00 EUR"))

    def raise_exdev_inv(self: Path, target: Path) -> Path:
        if self == inv:
            raise OSError(errno.EXDEV, "cross-device")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", raise_exdev_inv)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    moved = jobs_mail._file(inv, out_dir, jobs_mail.Row("r", "Acme", "Invoice", "", dt.date(2026, 12, 1)))
    assert moved.is_file()

    # 2. tidy.undo keeps failed moves on disk instead of unlinking undo JSON.
    undo_dir = tmp_path / "tidydata"
    undo_dir.mkdir()
    missing_file = tmp_path / "gone.txt"
    orig_file = tmp_path / "orig.txt"
    undo_path = undo_dir / "undo-20261227-000000.json"
    undo_path.write_text(
        json.dumps({"name": "sorting", "moves": [{"old": str(orig_file), "new": str(missing_file)}]}),
        encoding="utf-8",
    )
    fake_world = SimpleNamespace(data=undo_dir, origin="", check=lambda: None)
    job = jobs_base.Job(
        "undo",
        fake_world,  # type: ignore[arg-type]
        answers={"Undo sorting? 1 files get their old place and name back. Say go ahead or no.": "yes"},
    )
    jobs_tidy.undo(job)
    assert undo_path.exists()
    kept = json.loads(undo_path.read_text(encoding="utf-8"))
    assert len(kept["moves"]) == 1

    # 3. _Xlsx rejects archives with >1000 entries before openpyxl loads them.
    bomb = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w") as zf:
        for i in range(1005):
            zf.writestr(f"xl/x{i}.xml", b"a")
    with pytest.raises(ValueError, match="too many entries"):
        jobs_cleanup._Xlsx(job, bomb)


def test_connect_toml_inline_comment_atomic_and_preserves_original_backup(tmp_path: Path) -> None:
    home = tmp_path / "home"
    codex = connect.config_path("codex", home)
    codex.parent.mkdir(parents=True)
    original = '[model]\nname = "o3"\n\n[mcp_servers.openskydive] # custom comment\ncommand = "old"\nargs = []\n'
    codex.write_text(original, encoding="utf-8")
    first = connect.connect("codex", ["python", "-m", "openskydive", "mcp"], home=home)
    assert first.changed and first.backup is not None
    assert first.backup.read_text(encoding="utf-8") == original
    text = codex.read_text(encoding="utf-8")
    assert text.count("[mcp_servers.openskydive]") == 1
    assert 'command = "old"' not in text

    # A second update preserves the original .bak untouched.
    second = connect.connect("codex", ["python", "-m", "openskydive", "mcp", "--extra"], home=home)
    assert second.changed and second.backup is not None
    assert second.backup.read_text(encoding="utf-8") == original
