"""Tests for CR57: honest audit & History, Lookout quiet/progress & observations, macro guards,
self-correcting/portable Experience, and MCP act observe depth."""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import element, snapshot, window
from openskydive import cli, experience, lookout, macro_run, macros, mcp_host, mcp_server
from openskydive.agent import Result, Step
from openskydive.audit import Audit
from openskydive.config import Config
from openskydive.desktop import EffectStatus, Outcome
from openskydive.experience import ExperienceStore, StoredStep, Way, export_ways, import_ways
from openskydive.geometry import Rect
from openskydive.history import HistoryStore, describe_entry
from openskydive.session import Session
from openskydive.tools import Call

# --- 1. Honest audit & History --------------------------------------------------------------------------------------


def test_audit_history_roundtrip_records_effect_channel_outcome_and_formats_new_tools(tmp_path: Path) -> None:
    audit = Audit(tmp_path)
    audit.begin("check invoice", origin="remote:deadbeef1234", hear_ms=42.0)
    audit.step(
        Step(
            1,
            Call("hold", {"keys": "ctrl", "seconds": 2}),
            Outcome("ok", "held", effect=EffectStatus.OBSERVED),
            plan_ms=10.0,
            act_ms=20.0,
        )
    )
    audit.step(
        Step(
            2,
            Call("release", {}),
            Outcome("ok", "released", effect=EffectStatus.VERIFIED),
            plan_ms=4.0,
            act_ms=5.0,
        )
    )
    audit.step(
        Step(
            3,
            Call("repeat", {"action": "press down", "times": 3}),
            Outcome("ok", "repeated", effect=EffectStatus.VERIFIED),
            plan_ms=8.0,
            act_ms=15.0,
        )
    )
    audit.step(
        Step(
            4,
            Call("office", {"op": "sort", "args": '{"column": "Date"}'}),
            Outcome("ok", "sorted", effect=EffectStatus.VERIFIED),
            plan_ms=9.0,
            act_ms=18.0,
        )
    )
    audit.step(
        Step(
            5,
            Call("search_web", {"query": "weather Paris", "how": "quick"}),
            Outcome("ok", "sunny", effect=EffectStatus.OBSERVED),
            plan_ms=11.0,
            act_ms=50.0,
        )
    )
    audit.confirmation(strict=False, approved=True, question="Allow action?", channel="voice")
    audit.confirmation(strict=False, approved=True, waived=True, question="Allow next?")
    audit.result(Result("done", "All set.", [], requires_review=True), seconds=2.5)

    store = HistoryStore(log_dir=tmp_path)
    tasks = store.load_tasks()
    assert len(tasks) == 1
    task = tasks[0]
    assert task.by_note == " (via Phone)"
    assert "deadbeef1234" not in task.by_note
    assert task.by_agent == ""
    assert task.requires_review is True
    assert task.outcome_kind == "unverified"

    step_entries = [s for s in task.steps if s.raw.get("event") == "step"]
    assert [s.effect for s in step_entries] == ["observed", "verified", "verified", "verified", "observed"]
    # Hold and repeat keep safe labels rather than turning into "4 chars".
    assert "Ctrl" in step_entries[0].describe("en")
    assert "Released held keys" in step_entries[1].describe("en")
    assert "press down" in step_entries[2].describe("en")
    assert "Office: sort" in step_entries[3].describe("en")
    assert "Searched the web" in step_entries[4].describe("en")
    # French descriptions also work cleanly.
    assert "Maintenu" in step_entries[0].describe("fr")
    assert "Relâché" in step_entries[1].describe("fr")
    assert "Répété" in step_entries[2].describe("fr")
    assert "Office : sort" in step_entries[3].describe("fr")
    assert "Recherché sur le web" in step_entries[4].describe("fr")

    confirm_entries = [s for s in task.steps if s.raw.get("event") == "confirm"]
    assert [c.channel for c in confirm_entries] == ["voice", "waiver"]


def test_history_reads_legacy_jsonl_without_cr57_fields(tmp_path: Path) -> None:
    legacy = tmp_path / "2026-01-15.jsonl"
    legacy.write_text(
        "\n".join(
            [
                json.dumps({"event": "task", "task": "legacy-1", "time": "10:00:00", "request": "open notepad"}),
                json.dumps(
                    {
                        "event": "step",
                        "task": "legacy-1",
                        "n": 1,
                        "tool": "open_app",
                        "app": "Notepad",
                        "args": {"name": "7 chars"},
                        "status": "ok",
                    }
                ),
                json.dumps(
                    {"event": "confirm", "task": "legacy-1", "strict": False, "approved": True, "question": "Open it?"}
                ),
                json.dumps({"event": "end", "task": "legacy-1", "end": "done", "steps": 1, "seconds": 0.4}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    tasks = HistoryStore(log_dir=tmp_path).load_tasks()
    assert len(tasks) == 1
    assert tasks[0].end == "done"
    assert tasks[0].outcome_kind == ""
    assert tasks[0].requires_review is False
    assert tasks[0].steps[0].effect == ""
    assert tasks[0].steps[1].channel == ""
    assert "Opened Notepad" in describe_entry(tasks[0].steps[0].raw, "en")


# --- 2. Lookout quiet/progress & RAM-only observations --------------------------------------------------------------


def test_lookout_quiet_and_progress_triggers_and_bounded_observations() -> None:
    assert lookout.understand("tell me when the window goes quiet") == lookout.Condition("quiet")
    assert lookout.understand("let me know when progress finishes") == lookout.Condition("progress")
    assert lookout.understand("tell me when the progress bar reaches 100%") == lookout.Condition("progress")

    now = [100.0]
    page = ["Compiling 10%"]
    lo = lookout.Lookout(lambda _h: page[0], lambda _h: True, lambda _m: None, clock=lambda: now[0])

    # Quiet watch resets on change and fires after quiet_s seconds unchanged.
    w_quiet = lookout._Watch(
        lookout.Condition("quiet", quiet_s=10.0),
        hwnd=11,
        before=page[0],
        until=300.0,
        last_words=["compiling", "10"],
        stable_since=100.0,
    )
    now[0] = 104.0
    page[0] = "Compiling 55%"
    assert lo._look(w_quiet) is None
    now[0] = 110.0
    assert lo._look(w_quiet) is None
    now[0] = 114.5
    fired = lo._look(w_quiet)
    assert fired is not None and "quiet" in fired.casefold()

    # Progress watch fires at 100%.
    w_prog = lookout._Watch(lookout.Condition("progress"), hwnd=12, before="Compiling 55%", until=300.0)
    assert lo._look(w_prog) is None
    page[0] = "Done 100%"
    assert lo._look(w_prog) == "Progress reached 100%."

    # Observations are bounded at MAX_OBSERVATIONS and never store raw page content.
    secret_page = ["SECRET_CONTENT_DO_NOT_LOG 42%"]
    lo2 = lookout.Lookout(lambda _h: secret_page[0], lambda _h: True, lambda _m: None, clock=lambda: now[0])
    w_many = lookout._Watch(lookout.Condition("shows", "Finished"), hwnd=13, before="", until=500.0)
    for _ in range(lookout.MAX_OBSERVATIONS + 20):
        lo2._look(w_many)
    obs = lo2.recent_observations()
    assert len(obs) == lookout.MAX_OBSERVATIONS
    assert all("SECRET_CONTENT" not in o.reason for o in obs)
    lo2.clear_observations()
    assert lo2.recent_observations() == ()


# --- 3. Macro post-navigation expectation guards --------------------------------------------------------------------


def test_macro_open_page_and_click_result_halt_on_unexpected_host_or_text() -> None:
    page = {
        "page.address": "https://login.evil.invalid/auth",
        "page.title": "Sign in",
        "page.text": "Enter password",
    }

    class FakeDesk:
        def open_address(self, _url: str) -> str:
            return page["page.address"]

        def click_result(self, _name: str = "") -> str:
            return "clicked"

        def page_values(self) -> dict[str, str]:
            return dict(page)

    runner = macro_run.MacroRunner.__new__(macro_run.MacroRunner)
    runner._desk = FakeDesk()  # type: ignore[assignment]
    bad_host = macros.OpenPage(address="https://docs.example.com/guide", expect_host="docs.example.com")
    with pytest.raises(macro_run.StepError, match="expected host"):
        runner._check_expectation(bad_host.expect_host, bad_host.expect_text, {})

    page["page.address"] = "https://docs.example.com/guide"
    bad_text = macros.ClickResult(name="API", expect_host="docs.example.com", expect_text="Reference Manual")
    with pytest.raises(macro_run.StepError, match="was not found"):
        runner._check_expectation(bad_text.expect_host, bad_text.expect_text, {})

    # Exact host and present text pass cleanly.
    page["page.text"] = "Welcome to the Reference Manual"
    runner._check_expectation(bad_text.expect_host, bad_text.expect_text, {})

    # Backward compatibility: existing saved macros without expect_host/expect_text still load cleanly.
    loaded = macros.Macro.model_validate(
        {
            "name": "legacy_macro",
            "description": "Legacy test",
            "steps": [{"do": "open_page", "address": "https://example.com"}],
        }
    )
    assert isinstance(loaded.steps[0], macros.OpenPage)
    assert loaded.steps[0].expect_host == "" and loaded.steps[0].expect_text == ""


# --- 4. Self-correcting & portable Experience -----------------------------------------------------------------------


def test_experience_self_correct_demote_and_portable_export_import(tmp_path: Path) -> None:
    assert experience.is_wrong_feedback("that's wrong")
    assert experience.is_wrong_feedback("Ce n'est pas bon")
    assert not experience.is_wrong_feedback("open the report")

    today = dt.date(2026, 12, 27)
    store = ExperienceStore(tmp_path / "exp.json", keep_days=30, today=lambda: today)
    way = Way(
        request="save my note",
        program="notepad.exe",
        worked=True,
        steps=(StoredStep(tool="press", exe="notepad.exe", args={"keys": "ctrl+s"}),),
        created=today,
        used=today,
    )
    store.keep(way)

    # First demote increments failures (still kept); second demote removes it at MAX_FAILURES (2).
    assert store.demote(("save my note", "notepad.exe")) is True
    found = store.find("save my note", "notepad.exe")
    assert found is not None and found.failures == 1
    assert store.demote(("save my note", "notepad.exe")) is True
    assert store.find("save my note", "notepad.exe") is None

    # Export and re-import into a fresh store via both API and CLI.
    store.keep(way)
    exported = tmp_path / "portable.json"
    assert cli._experience(store, export_path=exported) == 0
    raw = json.loads(exported.read_text(encoding="utf-8"))
    assert raw["advisory_only"] is True
    assert raw["version"] == 1
    assert isinstance(raw["checksum"], str) and len(raw["checksum"]) == 64

    target_store = ExperienceStore(tmp_path / "target.json", keep_days=30, today=lambda: today)
    assert cli._experience(target_store, import_path=exported) == 0
    assert target_store.find("save my note", "notepad.exe") is not None

    # Tampered checksum is rejected without touching target_store.
    tampered = tmp_path / "tampered.json"
    bad = dict(raw)
    bad["checksum"] = "0" * 64
    tampered.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        import_ways(target_store, tampered)

    # UNC path is rejected.
    with pytest.raises(ValueError, match="UNC"):
        export_ways(store, Path(r"\\attacker.invalid\share\exp.json"))

    # Outward element step or secret request is skipped safely on import.
    bad_way = Way(
        request="send message",
        program="chrome.exe",
        worked=True,
        steps=(StoredStep(tool="click", exe="chrome.exe", type="Button", name="Send", args={"kind": "left"}),),
        created=today,
        used=today,
    )
    unsafe_entries = [bad_way.model_dump(mode="json")]
    unsafe_file = tmp_path / "unsafe.json"
    unsafe_file.write_text(
        json.dumps(
            {
                "version": 1,
                "advisory_only": True,
                "checksum": experience._ways_checksum(unsafe_entries),
                "ways": unsafe_entries,
            }
        ),
        encoding="utf-8",
    )
    imported, skipped = import_ways(target_store, unsafe_file)
    assert imported == 0 and skipped == 1


def test_session_demotes_way_on_wrong_feedback_and_quick_repeat(tmp_path: Path) -> None:
    today = dt.date(2026, 12, 27)
    store = ExperienceStore(tmp_path / "exp.json", keep_days=30, today=lambda: today)
    way = Way(
        request="save note",
        program="notepad.exe",
        worked=True,
        steps=(StoredStep(tool="press", exe="notepad.exe", args={"keys": "ctrl+s"}),),
        created=today,
        used=today,
    )
    store.keep(way)

    sess = Session.__new__(Session)
    sess.mode = "act"
    sess.last_mode = "act"
    sess.background = False
    sess.experience = store
    sess.audit = SimpleNamespace(begin=lambda *_a, **_kw: None, result=lambda *_a, **_kw: None)  # type: ignore[assignment]
    sess._last_way = ("save note", "notepad.exe")
    sess._last_way_time = time.monotonic()

    # Saying "that's wrong" within the feedback window demotes the way.
    res = sess._run_task_body("that's wrong", None, None, None, None, None, 0.0, None, "")  # type: ignore[arg-type]
    assert res.end == "done"
    assert "fresh next time" in res.message
    found = store.find("save note", "notepad.exe")
    assert found is not None and found.failures == 1

    # Repeating the exact same request within 20 s of a replayed way demotes it again (removing it at MAX_FAILURES).
    sess._last_replayed = ("save note", "notepad.exe", time.monotonic())
    sess._carry_out = lambda *_a, **_kw: Result("done", "ok")  # type: ignore[method-assign]
    sess._request_constraints = None
    sess._request_said = ""
    sess._resume_note = None
    sess.macros = SimpleNamespace(
        expects=lambda *_a: False, handle=lambda *_a, **_kw: None, did=lambda *_a, **_kw: None
    )  # type: ignore[assignment]
    sess.routines = SimpleNamespace(load=lambda: {})  # type: ignore[assignment]
    sess.jobs = SimpleNamespace(handle=lambda *_a, **_kw: None)  # type: ignore[assignment]
    sess.preview = None
    sess._mode_command = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._notification = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._coding_agent = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._schedule = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._open_file = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._finished = []
    sess.config = Config()
    sess.guard = SimpleNamespace(clear_stop=lambda *_a: None)  # type: ignore[assignment]
    sess.lookout = SimpleNamespace(stop=lambda: 0)  # type: ignore[assignment]
    sess._remember_resume = lambda *_a, **_kw: None  # type: ignore[method-assign]
    sess._run_task_body("save note", None, None, None, None, None, 0.0, None, "")  # type: ignore[arg-type]
    assert store.find("save note", "notepad.exe") is None


# --- 5. MCP act observe depth ---------------------------------------------------------------------------------------


def test_mcp_act_observe_depth_none_and_focus_preserve_policy_and_review() -> None:
    assert (
        mcp_server.check_arguments("act", {"action": "press", "args": {"keys": "enter"}, "observe": "none"})["observe"]
        == "none"
    )
    assert (
        mcp_server.check_arguments("act", {"action": "press", "args": {"keys": "enter"}, "observe": "focus"})["observe"]
        == "focus"
    )
    with pytest.raises(mcp_server.ArgumentError):
        mcp_server.check_arguments("act", {"action": "press", "args": {"keys": "enter"}, "observe": "bogus"})

    # Test AgentHost forwarding observe parameter to Station.act.
    received: list[str] = []

    class FakeStation:
        def busy(self) -> str:
            return ""

        def pictures_allowed(self) -> bool:
            return False

        def ask(self, _q: object) -> bool:
            return False

        def observe(self, _c: str, _w: str, _p: bool) -> tuple[str, bytes | None]:
            return "obs", None

        def act(self, _c: str, _a: str, _args: dict[str, object], observe: str = "default") -> str:
            received.append(observe)
            return f"mode={observe}"

        def task(self, _c: str, _g: str, _p: object) -> mcp_host.Reply:
            return mcp_host.Reply(True, "done")

        def read(self, _c: str, _w: str) -> str:
            return "text"

        def stop(self) -> None:
            pass

        def status(self) -> dict[str, str]:
            return {"ready": "yes"}

    host = mcp_host.AgentHost(FakeStation())  # type: ignore[arg-type]
    r_none = host.handle(
        mcp_host.Request(
            session="a" * 32,
            client="claude",
            tool="act",
            args={"action": "press", "args": {"keys": "enter"}, "observe": "none"},
        )
    )
    r_focus = host.handle(
        mcp_host.Request(
            session="a" * 32,
            client="claude",
            tool="act",
            args={"action": "press", "args": {"keys": "enter"}, "observe": "focus"},
        )
    )
    assert r_none.ok is True and r_focus.ok is True
    assert received == ["none", "focus"]

    # Verify Session._agent_act skips post-action full UIA observe() for "none" and "focus" while preserving review.
    seen = snapshot(
        element("Button", "Save", id=1, rect=Rect(10, 10, 90, 40)),
        active=window("Notes - Notepad", "notepad.exe"),
    )
    observe_count = [0]
    observe_win_count = [0]
    review_asked: list[str] = []
    next_review = [False]

    class FakeDesk:
        def observe(self, *_a: object, **_kw: object) -> object:
            observe_count[0] += 1
            return seen

        def observe_windows(self) -> object:
            observe_win_count[0] += 1
            return seen

        def perform(self, *_a: object, **_kw: object) -> Outcome:
            eff = EffectStatus.UNKNOWN if next_review[0] else EffectStatus.VERIFIED
            return Outcome("unverified" if next_review[0] else "ok", "pressed", effect=eff)

    sess = Session.__new__(Session)
    sess.config = Config()
    sess.guard = SimpleNamespace(check_running=lambda: None)  # type: ignore[assignment]
    sess._review_ask = lambda msg: review_asked.append(msg)
    sess.audit = SimpleNamespace(
        begin=lambda *_a, **_kw: None,
        step=lambda *_a, **_kw: None,
        result=lambda *_a, **_kw: None,
    )  # type: ignore[assignment]
    from openskydive.policy import Policy

    sess._agent_hands = lambda _c, _i: (FakeDesk(), Policy.for_agent("claude"))  # type: ignore[method-assign]

    out_none = sess._agent_act(
        "claude",
        "press",
        {"keys": "enter"},
        None,
        lambda _t: None,
        lambda _t: None,
        observe="none",  # type: ignore[arg-type]
    )
    assert observe_count[0] == 1  # only the pre-action look ran; post-action observe was skipped
    assert "[effect: verified]" in out_none

    observe_count[0] = 0
    out_focus = sess._agent_act(
        "claude",
        "press",
        {"keys": "enter"},
        None,
        lambda _t: None,
        lambda _t: None,
        observe="focus",  # type: ignore[arg-type]
    )
    assert observe_count[0] == 1  # focus mode avoids a second full UIA snapshot
    assert observe_win_count[0] == 1
    assert "Notes - Notepad" in out_focus and "notepad.exe" in out_focus

    # Review enforcement remains active even under observe="none".
    next_review[0] = True
    with pytest.raises(mcp_host.AgentError, match="check the last step"):
        sess._agent_act(
            "claude",
            "press",
            {"keys": "enter"},
            None,
            lambda _t: None,
            lambda _t: None,
            observe="none",  # type: ignore[arg-type]
        )
    assert len(review_asked) == 1
