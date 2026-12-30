"""Tests for CR23: held keys, guard release on abort/death, bounded repeat, watch-and-act, and EN/FR fast paths."""

from __future__ import annotations

import atexit
import json
import multiprocessing as mp
import subprocess  # noqa: S404 - used to spawn a real sleeper child process for the guard-kill test
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import element, snapshot, window
from openskydive import guard as guard_mod
from openskydive import inputs as inputs_mod
from openskydive import language, lookout, policy, repeat
from openskydive.agent import Agent, Step, progress
from openskydive.audit import Audit
from openskydive.background import FOREGROUND_QUESTION
from openskydive.config import Config
from openskydive.desktop import Desktop, EffectStatus, Interface, NeedsFreshLookError, Outcome, Question
from openskydive.guard import Guard, GuardDead, Interrupted, Stopped
from openskydive.history import describe_entry
from openskydive.inputs import MAX_HOLD_S, MIN_HOLD_S, InputError, Inputs
from openskydive.keys import UnknownKeyError, parse, parse_hold
from openskydive.limits import Constraints
from openskydive.modes import instruction
from openskydive.policy import Policy, Tier, is_ordinary_action, is_safe_watch_target
from openskydive.scope import Scope
from openskydive.session import Session
from openskydive.state import Element, Snapshot, Window
from openskydive.tools import TOOLS, Call, Choices, InvalidCallError, action_schema, validate
from openskydive.waiver import Waiver

# --- keys.parse_hold ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected", "codes"),
    [
        ("w", "w", [0x57]),
        ("W", "w", [0x57]),
        ("shift", "shift", [0x10]),
        ("ctrl", "ctrl", [0x11]),
        ("alt", "alt", [0x12]),
        ("win", "win", [0x5B]),
        ("ctrl+shift", "ctrl+shift", [0x11, 0x10]),
        ("shift+w", "shift+w", [0x10, 0x57]),
        ("space", "space", [0x20]),
        ("left", "left", [0x25]),
    ],
)
def test_parse_hold_accepts_keys_and_modifiers(text: str, expected: str, codes: list[int]) -> None:
    chord = parse_hold(text)
    assert str(chord) == expected
    assert chord.codes == codes


@pytest.mark.parametrize("text", ["", "ctrl+", "a+b", "hello", "ctrl+enter+x", "volume up", "\x00", "shift+shift"])
def test_parse_hold_rejects_invalid_keys(text: str) -> None:
    with pytest.raises(UnknownKeyError):
        parse_hold(text)


def test_parse_still_rejects_bare_ctrl_for_backward_compatibility() -> None:
    with pytest.raises(UnknownKeyError):
        parse("ctrl")


# --- inputs.hold & fake clock ---------------------------------------------------------------------------------------


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _FakeGuard:
    def __init__(self, fail_on_check: int | None = None, exc: type[Exception] = Interrupted) -> None:
        self.checks = 0
        self.fail_on_check = fail_on_check
        self.exc = exc
        self.held: tuple[int, ...] = ()
        self.held_history: list[tuple[int, ...]] = []

    def check(self, _since: float) -> None:
        self.checks += 1
        if self.fail_on_check is not None and self.checks >= self.fail_on_check:
            raise self.exc("aborted")

    def check_running(self) -> None:
        self.check(0.0)

    def wait_idle(self, quiet: float = 0.4, on_wait: Any = None) -> float:
        return 0.0

    def seen(self) -> int:
        return 0

    def confirm_seen(self, _before: int, _events: int) -> None:
        pass

    def set_held_keys(self, codes: tuple[int, ...] | list[int]) -> None:
        self.held = tuple(codes)
        self.held_history.append(self.held)


def _capture_keys(monkeypatch: pytest.MonkeyPatch, hwnd: int = 10) -> list[tuple[int, int]]:
    events: list[tuple[int, int]] = []

    def fake_send_input(count: int, array: Any, _size: int) -> int:
        for i in range(count):
            events.append((int(array[i].ki.wVk), int(array[i].ki.dwFlags)))
        return count

    monkeypatch.setattr(inputs_mod.user32, "SendInput", fake_send_input)
    monkeypatch.setattr(inputs_mod.user32, "GetForegroundWindow", lambda: hwnd)
    return events


def test_hold_w_for_two_seconds_timing_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _capture_keys(monkeypatch, hwnd=42)
    clock = _FakeClock()
    fake_guard = _FakeGuard()
    inp = Inputs(fake_guard)  # type: ignore[arg-type]  # test fake implements the Guard methods used by Inputs

    start = clock()
    inp.hold(parse_hold("w"), 2.0, 42, 0.0, clock=clock, sleep=clock.sleep)
    elapsed = clock() - start

    assert abs(elapsed - 2.0) <= 0.1
    assert all(s <= 0.05 + 1e-9 for s in clock.sleeps)
    assert events[0] == (0x57, 0)  # key down
    assert events[-1] == (0x57, inputs_mod._KEY_UP)  # key up
    assert fake_guard.held == ()
    assert (0x57,) in fake_guard.held_history
    assert fake_guard.checks >= 40


@pytest.mark.parametrize("bad_seconds", [0.0, 0.09, -1.0, 10.1, float("nan"), float("inf")])
def test_hold_rejects_out_of_range_durations(monkeypatch: pytest.MonkeyPatch, bad_seconds: float) -> None:
    events = _capture_keys(monkeypatch, hwnd=42)
    fake_guard = _FakeGuard()
    inp = Inputs(fake_guard)  # type: ignore[arg-type]  # test fake implements the Guard methods used by Inputs
    with pytest.raises(InputError):
        inp.hold(parse_hold("w"), bad_seconds, 42, 0.0)
    assert events == []
    assert MIN_HOLD_S == 0.1
    assert MAX_HOLD_S == 10.0


def test_hold_releases_on_foreground_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _capture_keys(monkeypatch, hwnd=99)
    inp = Inputs(_FakeGuard())  # type: ignore[arg-type]  # test fake implements the Guard methods used by Inputs
    with pytest.raises(InputError):
        inp.hold(parse_hold("w"), 1.0, 42, 0.0)
    assert events == []


@pytest.mark.parametrize("exc_cls", [Interrupted, Stopped, GuardDead])
def test_hold_releases_keys_on_abort_stop_or_guard_death(
    monkeypatch: pytest.MonkeyPatch, exc_cls: type[Exception]
) -> None:
    events = _capture_keys(monkeypatch, hwnd=42)
    clock = _FakeClock()
    fake_guard = _FakeGuard(fail_on_check=5, exc=exc_cls)
    inp = Inputs(fake_guard)  # type: ignore[arg-type]  # test fake implements the Guard methods used by Inputs

    with pytest.raises(exc_cls):
        inp.hold(parse_hold("ctrl+shift"), 2.0, 42, 0.0, clock=clock, sleep=clock.sleep)

    # Down in order (ctrl, shift), emergency up in reverse order (shift, ctrl).
    assert events == [
        (0x11, 0),
        (0x10, 0),
        (0x10, inputs_mod._KEY_UP),
        (0x11, inputs_mod._KEY_UP),
    ]
    assert fake_guard.held == ()


# --- guard death & app death key release ---------------------------------------------------------------------------


class _SubprocessGuardProc:
    """Adapts a real OS subprocess to the ``is_alive()`` interface that ``Guard`` checks."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc

    def is_alive(self) -> bool:
        return self._proc.poll() is None

    def terminate(self) -> None:
        self._proc.terminate()

    def join(self, timeout: float = 2.0) -> None:
        self._proc.wait(timeout=timeout)


def test_killed_guard_process_releases_held_key_within_one_second(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real subprocess test: kill the guard process during a hold and verify key-up arrives in < 1 s."""
    events = _capture_keys(monkeypatch, hwnd=42)
    ctx = mp.get_context("spawn")
    raw_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])  # noqa: S603 - fixed local python sleeper
    proc = _SubprocessGuardProc(raw_proc)
    try:
        # Wire a real Guard instance pointing at our real OS child process so no real desktop hooks are installed.
        g = object.__new__(Guard)
        g._shared = ctx.Value(guard_mod._Shared, lock=False)
        g._shared.heartbeat = time.perf_counter()
        g._shared.last_user = 0.0
        g._shared.own_seen = 0
        g._shared.stops = 0
        g._process = proc  # type: ignore[assignment]  # substitute subprocess adapter for real daemon process
        g._stops_handled = 0
        g._local_stops = 0
        g._on_hold = False
        g._hotkey_thread_id = 0

        def confirm_instant(self: Guard, _before: int, _events: int, timeout: float = 0.3) -> None:
            return None

        monkeypatch.setattr(Guard, "confirm_seen", confirm_instant)

        def kill_soon() -> None:
            time.sleep(0.15)
            proc.terminate()
            proc.join(timeout=2.0)

        killer = threading.Thread(target=kill_soon, daemon=True)
        killer.start()
        inp = Inputs(g)
        started = time.perf_counter()
        with pytest.raises(GuardDead):
            inp.hold(parse_hold("w"), 5.0, 42, 0.0)
        elapsed = time.perf_counter() - started
        killer.join(timeout=2.0)

        assert elapsed < 1.0
        assert events[0] == (0x57, 0)
        assert events[-1] == (0x57, inputs_mod._KEY_UP)
        assert g.held_keys() == ()
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2.0)


def test_guard_release_held_keys_sends_key_ups_in_reverse_order() -> None:
    sent: list[tuple[int, int]] = []
    ctx = mp.get_context("spawn")
    shared = ctx.Value(guard_mod._Shared, lock=False)
    guard_mod.set_shared_held_keys(shared, (0x11, 0x25))  # ctrl + left (extended)
    assert guard_mod.get_shared_held_keys(shared) == (0x11, 0x25)

    def fake_send(events: list[Any]) -> int:
        for ev in events:
            sent.append((int(ev.ki.wVk), int(ev.ki.dwFlags)))
        return len(events)

    released = guard_mod.release_held_keys(shared, send=fake_send)
    assert released == (0x25, 0x11)
    assert sent[0] == (0x25, inputs_mod._KEY_UP | inputs_mod._KEY_EXTENDED)
    assert sent[1] == (0x11, inputs_mod._KEY_UP)
    assert guard_mod.get_shared_held_keys(shared) == ()


def test_guard_close_releases_tracked_held_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[int, int]] = []

    def fake_send(count: int, array: Any, _size: int) -> int:
        for i in range(count):
            sent.append((int(array[i].ki.wVk), int(array[i].ki.dwFlags)))
        return count

    monkeypatch.setattr(guard_mod.user32, "SendInput", fake_send)
    g = object.__new__(Guard)
    ctx = mp.get_context("spawn")
    g._shared = ctx.Value(guard_mod._Shared, lock=False)
    g._hotkey_thread_id = 0

    class _DeadProc:
        def is_alive(self) -> bool:
            return False

    g._process = _DeadProc()  # type: ignore[assignment]  # fake dead process avoids spawning OS hooks
    g.set_held_keys((0x10, 0x57))
    g.close()
    assert sent == [(0x57, inputs_mod._KEY_UP), (0x10, inputs_mod._KEY_UP)]
    assert g.held_keys() == ()


# --- policy.hold & is_ordinary_action ------------------------------------------------------------------------------


def test_policy_hold_rules() -> None:
    game = window("Racing Game", "game.exe")
    browser = window("Chat - Chrome", "chrome.exe")
    shell = window("Terminal", "powershell.exe")
    bank = window("Online Banking", "chrome.exe")
    admin = window("Setup", "setup.exe", elevated=True)
    pw_box = element("Edit", "Password", password=True)

    assert Policy("hold w for two seconds").hold(parse_hold("w"), 2.0, None, game).tier is Tier.RUN
    assert Policy("hold shift and click files").hold(parse_hold("shift"), 3.0, None, game).tier is Tier.RUN
    # Unrequested key hold must ask!
    assert Policy("play the game").hold(parse_hold("w"), 2.0, None, game).tier is Tier.ASK
    # Out-of-range duration refused.
    assert Policy("hold w").hold(parse_hold("w"), 12.0, None, game).tier is Tier.REFUSE
    assert Policy("hold w").hold(parse_hold("w"), 0.05, None, game).tier is Tier.REFUSE
    # Sensitive windows & password fields refused.
    assert Policy("hold w").hold(parse_hold("w"), 1.0, None, bank).tier is Tier.REFUSE
    assert Policy("hold w").hold(parse_hold("w"), 1.0, None, admin).tier is Tier.REFUSE
    assert Policy("hold w").hold(parse_hold("w"), 1.0, pw_box, game).tier is Tier.REFUSE
    assert Policy("hold w").hold(parse_hold("w"), 1.0, None, game, after_ocr_password=True).tier is Tier.REFUSE
    # Shell asks with lasting=True.
    shell_v = Policy("hold w").hold(parse_hold("w"), 1.0, None, shell)
    assert shell_v.tier is Tier.ASK and shell_v.lasting is True
    # Enter/Space in outward app asks strictly.
    assert Policy("hold enter for 1 second").hold(parse_hold("enter"), 1.0, None, browser).tier is Tier.ASK_STRICT
    assert Policy("hold space for 1 second").hold(parse_hold("space"), 1.0, None, browser).tier is Tier.ASK_STRICT
    # Delete outside text field asks lasting=True.
    del_v = Policy("hold delete for 1 second").hold(parse_hold("delete"), 1.0, None, game)
    assert del_v.tier is Tier.ASK and del_v.lasting is True


def test_is_ordinary_action_rejects_strict_lasting_refuse_and_non_click() -> None:
    assert is_ordinary_action(policy.Verdict(Tier.RUN), "click")[0] is True
    # Only Tier.RUN qualifies; unknown/non-lasting ASK must not run unattended.
    assert is_ordinary_action(policy.Verdict(Tier.ASK, "unknown", "Click?"), "click")[0] is False
    assert is_ordinary_action(policy.Verdict(Tier.ASK_STRICT, "send", "Send?"), "click")[0] is False
    assert is_ordinary_action(policy.Verdict(Tier.ASK, "delete", "Delete?", lasting=True), "click")[0] is False
    assert is_ordinary_action(policy.Verdict(Tier.REFUSE, "blocked"), "click")[0] is False
    assert is_ordinary_action(policy.Verdict(Tier.RUN), "write")[0] is False
    assert is_ordinary_action(policy.Verdict(Tier.RUN), "press")[0] is False

    # Quit Firefox, Approve, Sign-out, and unknown outward targets are rejected even if user-named.
    firefox = window("Document - Mozilla Firefox", "firefox.exe")
    quit_btn = element("Button", "Quit Firefox")
    quit_verdict = Policy("every time Quit Firefox appears, click it").click(quit_btn, firefox)
    assert is_ordinary_action(quit_verdict, "click", element=quit_btn, window=firefox)[0] is False
    assert is_safe_watch_target("Quit Firefox", outward=True)[0] is False
    assert is_safe_watch_target("Approve", outward=True)[0] is False
    assert is_safe_watch_target("Approve", outward=False)[0] is False
    assert is_safe_watch_target("Sign-out", outward=True)[0] is False
    assert is_safe_watch_target("Accept cookies", outward=True)[0] is False
    assert is_safe_watch_target("Random mystery", outward=True)[0] is False
    assert is_safe_watch_target("Skip ad", outward=True)[0] is True
    assert is_safe_watch_target("Dismiss", outward=True)[0] is True
    assert is_safe_watch_target("Not now", outward=True)[0] is True


# --- tools.validate ------------------------------------------------------------------------------------------------


def test_tools_validate_hold_and_repeat() -> None:
    assert "hold" in TOOLS
    assert "repeat" in TOOLS
    choices = Choices()

    call_hold = validate({"action": {"tool": "hold", "keys": "w", "seconds": "2"}}, choices)
    assert call_hold.tool == "hold" and call_hold.args == {"keys": "w", "seconds": "2"}

    call_rep = validate(
        {
            "action": {
                "tool": "repeat",
                "action": "click",
                "target": "Load more",
                "until": "gone",
                "value": "Load more",
                "max_rounds": "30",
            }
        },
        choices,
    )
    assert call_rep.tool == "repeat" and call_rep.args["max_rounds"] == "30"

    for bad_sec in ("0", "0.05", "10.1", "nan", "inf", "abc"):
        with pytest.raises(InvalidCallError):
            validate({"action": {"tool": "hold", "keys": "w", "seconds": bad_sec}}, choices)

    for bad_max in ("0", "-1", "501", "abc"):
        with pytest.raises(InvalidCallError):
            validate(
                {
                    "action": {
                        "tool": "repeat",
                        "action": "click",
                        "target": "Load more",
                        "until": "gone",
                        "value": "Load more",
                        "max_rounds": bad_max,
                    }
                },
                choices,
            )

    with pytest.raises(InvalidCallError):
        validate(
            {
                "action": {
                    "tool": "repeat",
                    "action": "scroll",
                    "target": "down",
                    "until": "time",
                    "value": "7201",
                    "max_rounds": "100",
                }
            },
            choices,
        )


# --- repeat fast paths & runner ------------------------------------------------------------------------------------


def test_understand_hold_fast_paths() -> None:
    assert repeat.understand_hold("hold W for two seconds") == repeat.HoldSpec("w", 2.0)
    assert repeat.understand_hold("Hold shift for 0.5 seconds.") == repeat.HoldSpec("shift", 0.5)
    assert repeat.understand_hold("hold space for 10 s") == repeat.HoldSpec("space", 10.0)
    assert repeat.understand_hold("hold left arrow for 3 sec") == repeat.HoldSpec("left", 3.0)
    assert repeat.understand_hold("hold ctrl+shift for 1.5 seconds") == repeat.HoldSpec("ctrl+shift", 1.5)
    assert repeat.understand_hold("hold w for 1 second") == repeat.HoldSpec("w", 1.0)
    assert repeat.understand_hold("open notepad") is None
    with pytest.raises(ValueError, match="between 0.1 and 10"):
        repeat.understand_hold("hold w for 20 seconds")


def test_understand_repeat_fast_paths() -> None:
    r1 = repeat.understand_repeat("keep clicking Load more until it disappears")
    assert r1 is not None
    assert r1.action == "click" and r1.target == "Load more"
    assert r1.stop.kind == "gone" and r1.stop.max_rounds == repeat.MAX_ROUNDS

    r2 = repeat.understand_repeat("Press Next until the page says Finished, at most 30 times.")
    assert r2 is not None
    assert r2.action == "press" and r2.target == "Next"
    assert r2.stop.kind == "text" and r2.stop.target == "Finished" and r2.stop.max_rounds == 30

    # Hard cap 500 rounds and 2 hours.
    r3 = repeat.understand_repeat("keep clicking Next until it disappears, at most 1000 times")
    assert r3 is not None and r3.stop.max_rounds == repeat.MAX_ROUNDS

    r4 = repeat.understand_repeat("keep pressing space for 3 hours")
    assert r4 is not None and r4.stop.kind == "time" and r4.stop.max_seconds == repeat.MAX_SECONDS

    r5 = repeat.understand_repeat("click Load more 5 times")
    assert r5 is not None and r5.stop.kind == "count" and r5.stop.max_rounds == 5

    r6 = repeat.understand_repeat("keep scrolling down until the page says End")
    assert r6 is not None and r6.action == "scroll" and r6.target == "down" and r6.stop.target == "End"


class _FakeUI:
    def __init__(self, answers: list[bool] | None = None) -> None:
        self.questions: list[Question] = []
        self._answers = list(answers) if answers is not None else []

    def confirm(self, question: Question) -> bool:
        self.questions.append(question)
        return self._answers.pop(0) if self._answers else True

    def highlight(self, rect: Any, *also: Any) -> None:
        pass

    def waiting(self, why: str = "") -> None:
        pass

    def resumed(self) -> None:
        pass

    def annotate(self, rect: Any, style: str, label: str, seconds: float = 0.0) -> None:
        pass

    def clear_annotations(self) -> None:
        pass

    def show_numbers(self, rects: Any) -> None:
        pass

    def point(self, at: Any, hold: float) -> float:
        return 0.0


class _FakeRepeatHands:
    """Simulates a window with a live policy evaluated freshly each round, matching Desktop's contract."""

    def __init__(
        self,
        snapshots: list[Snapshot],
        user_words: str,
        ui: Interface,
        outcomes: list[Outcome] | None = None,
    ) -> None:
        self._snapshots = list(snapshots)
        self._index = 0
        self._user_words = user_words
        self._ui = ui
        self._outcomes = list(outcomes) if outcomes is not None else []
        self.performed: list[tuple[Call, str]] = []

    def observe(self, _goal: str) -> Snapshot:
        return self._snapshots[min(self._index, len(self._snapshots) - 1)]

    def perform(self, call: Call, seen: Snapshot, _goal: str) -> Outcome:
        # Fresh Policy per round: guarantees no cross-target grant leaks across loop rounds.
        pol = Policy(self._user_words)
        win = seen.active
        assert win is not None
        if call.tool == "click":
            el = seen.element(call.args["element"])
            verdict = pol.click(el, win, call.args.get("kind", "left"))
            if verdict.tier is Tier.REFUSE:
                return Outcome("failed", verdict.why, refused=True, effect=EffectStatus.NOT_DISPATCHED)
            if verdict.tier is not Tier.RUN:
                q = Question(verdict.question, verdict.why, verdict.tier is Tier.ASK_STRICT, lasting=verdict.lasting)
                if not self._ui.confirm(q):
                    return Outcome("declined", "user said no", effect=EffectStatus.NOT_DISPATCHED)
            self.performed.append((call, el.name if el else ""))
        elif call.tool == "press":
            chord = parse(str(call.args["keys"]))
            verdict = pol.press(chord, None, win)
            if verdict.tier is Tier.REFUSE:
                return Outcome("failed", verdict.why, refused=True, effect=EffectStatus.NOT_DISPATCHED)
            if verdict.tier is not Tier.RUN:
                q = Question(verdict.question, verdict.why, verdict.tier is Tier.ASK_STRICT, lasting=verdict.lasting)
                if not self._ui.confirm(q):
                    return Outcome("declined", "user said no", effect=EffectStatus.NOT_DISPATCHED)
            self.performed.append((call, str(call.args["keys"])))
        else:
            self.performed.append((call, str(call.args.get("direction", ""))))
        self._index += 1
        return self._outcomes.pop(0) if self._outcomes else Outcome("ok", "done", effect=EffectStatus.OBSERVED)


def test_repeat_load_more_stops_when_gone_and_reports_rounds() -> None:
    win = window("Items", "app.exe")
    with_btn = snapshot(element("Button", "Load more", id=1), active=win)
    without_btn = snapshot(element("Text", "No more items", id=2), active=win)
    ui = _FakeUI()
    hands = _FakeRepeatHands([with_btn, with_btn, with_btn, without_btn], "keep clicking", ui)
    spec = repeat.understand_repeat("keep clicking Load more until it disappears")
    assert spec is not None

    runner = repeat.RepeatRunner(hands, _FakeGuard(), ui, sleep=lambda _s: None)
    res = runner.run(spec, "keep clicking Load more until it disappears")

    assert res.reason == "gone"
    assert res.rounds == 3
    assert "3" in res.message
    assert len(hands.performed) == 3
    # Ordinary question asked ONCE on round 1, reused on rounds 2 and 3.
    assert len(ui.questions) == 1


def test_repeat_stops_when_text_appears_or_at_count_limit() -> None:
    win = window("Wizard", "app.exe")
    page1 = snapshot(element("Button", "Next", id=1), element("Text", "Step 1", id=2), active=win)
    page2 = snapshot(element("Button", "Next", id=1), element("Text", "Step 2", id=2), active=win)
    page3 = snapshot(element("Button", "Next", id=1), element("Text", "Finished", id=2), active=win)

    ui = _FakeUI()
    hands = _FakeRepeatHands([page1, page2, page3], "keep clicking Next", ui)
    spec = repeat.RepeatSpec("click", "Next", repeat.StopCondition("text", "Finished", max_rounds=30))
    res = repeat.RepeatRunner(hands, _FakeGuard(), ui, sleep=lambda _s: None).run(spec, "keep clicking Next")
    assert res.reason == "condition"
    assert res.rounds == 2
    assert "2" in res.message

    # Count limit reached before text ever appears.
    hands2 = _FakeRepeatHands([page1], "keep clicking Next", ui)
    spec2 = repeat.RepeatSpec("click", "Next", repeat.StopCondition("text", "Finished", max_rounds=4))
    res2 = repeat.RepeatRunner(hands2, _FakeGuard(), ui, sleep=lambda _s: None).run(spec2, "keep clicking Next")
    assert res2.reason == "count"
    assert res2.rounds == 4
    assert "4" in res2.message


def test_repeat_stops_at_time_limit() -> None:
    win = window("Pager", "app.exe")
    page = snapshot(element("Button", "Next", id=1), active=win)
    clock = _FakeClock()
    ui = _FakeUI()
    hands = _FakeRepeatHands([page], "keep clicking Next", ui)
    spec = repeat.RepeatSpec("click", "Next", repeat.StopCondition("time", "", max_rounds=500, max_seconds=1.5), 0.5)

    res = repeat.RepeatRunner(hands, _FakeGuard(), ui, clock=clock, sleep=clock.sleep).run(spec, "keep clicking Next")
    assert res.reason == "time"
    assert res.rounds == 3
    assert "3" in res.message


def test_repeat_strict_action_asks_every_single_round() -> None:
    win = window("Mail", "outlook.exe")
    snap = snapshot(element("Button", "Send", id=1), active=win)
    ui = _FakeUI()
    hands = _FakeRepeatHands([snap, snap, snap], "keep clicking Send", ui)
    spec = repeat.RepeatSpec("click", "Send", repeat.StopCondition("count", "", max_rounds=3))

    res = repeat.RepeatRunner(hands, _FakeGuard(), ui, sleep=lambda _s: None).run(spec, "keep clicking Send")
    assert res.rounds == 3
    assert len(ui.questions) == 3
    assert all(q.strict for q in ui.questions)


def test_repeat_lasting_destructive_action_asks_every_single_round() -> None:
    win = window("Files", "app.exe")
    snap = snapshot(element("Button", "Delete", id=1), active=win)
    ui = _FakeUI()
    hands = _FakeRepeatHands([snap, snap, snap], "keep clicking Delete", ui)
    spec = repeat.RepeatSpec("click", "Delete", repeat.StopCondition("count", "", max_rounds=3))

    res = repeat.RepeatRunner(hands, _FakeGuard(), ui, sleep=lambda _s: None).run(spec, "keep clicking Delete")
    assert res.rounds == 3
    assert len(ui.questions) == 3
    assert all(q.lasting for q in ui.questions)


def test_repeat_stops_on_double_esc() -> None:
    win = window("Items", "app.exe")
    snap = snapshot(element("Button", "Load more", id=1), active=win)
    ui = _FakeUI()
    hands = _FakeRepeatHands([snap], "keep clicking Load more", ui)
    spec = repeat.RepeatSpec("click", "Load more", repeat.StopCondition("count", "", max_rounds=10))
    # check 1: before round 1; check 2: interval after round 1; check 3: before round 2 -> stops after 1 round.
    res = repeat.RepeatRunner(hands, _FakeGuard(fail_on_check=3, exc=Stopped), ui, sleep=lambda _s: None).run(
        spec, "keep clicking Load more"
    )
    assert res.reason == "stopped"
    assert res.rounds == 1
    assert "1" in res.message


def test_loop_approver_reuses_only_matching_ordinary_target() -> None:
    ui = _FakeUI([True, True, True])
    approver = repeat.LoopApprover(ui)
    ordinary = Question('Click "Load more" in "Items"?', "I do not know this button", strict=False, lasting=False)
    other = Question('Click "Mystery" in "Items"?', "I do not know this button", strict=False, lasting=False)

    approver.begin_round("click", "Load more", hwnd=10)
    assert approver.confirm(ordinary) is True
    # Same action, target, window -> reused!
    approver.begin_round("click", "Load more", hwnd=10)
    assert approver.confirm(ordinary) is True
    assert len(ui.questions) == 1
    # Different target in same window -> asks again!
    approver.begin_round("click", "Mystery", hwnd=10)
    assert approver.confirm(other) is True
    assert len(ui.questions) == 2
    # Different window -> asks again!
    approver.begin_round("click", "Load more", hwnd=99)
    assert approver.confirm(ordinary) is True
    assert len(ui.questions) == 3


def test_desktop_do_hold_delegates_to_inputs_and_respects_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window("Racing Game", "game.exe", hwnd=55)
    snap = snapshot(element("Text", "Score", id=1), active=win)
    events = _capture_keys(monkeypatch, hwnd=55)
    desk = object.__new__(Desktop)
    desk._guard = _FakeGuard()  # type: ignore[assignment]  # test fake replaces Guard
    desk._policy = Policy("hold w for two seconds")
    desk._ui = _FakeUI()
    desk._inputs = Inputs(desk._guard)  # type: ignore[arg-type]  # test fake implements Guard methods used by Inputs
    desk._own_pids = frozenset({999999})
    desk._background = False
    desk._running_bg = False
    desk._ocr_password_hwnd = None

    class _FakeUia:
        def focused(self) -> Element | None:
            return None

    desk._uia = _FakeUia()  # type: ignore[assignment]  # test fake replaces Uia
    monkeypatch.setattr(desk, "_ready", lambda _w: 0.0)
    monkeypatch.setattr(desk, "_pixels", lambda _w: None)
    monkeypatch.setattr(desk, "_require_same_window", lambda _w: None)
    monkeypatch.setattr("openskydive.desktop.windows.foreground", lambda _own: 55)

    outcome = desk._do_hold(Call("hold", {"keys": "w", "seconds": "0.1"}), snap, "hold w for 0.1 seconds")
    assert outcome.status in {"ok", "unverified"}
    assert events[0] == (0x57, 0)
    assert events[-1] == (0x57, inputs_mod._KEY_UP)


# --- lookout watch-and-act -----------------------------------------------------------------------------------------


def test_lookout_understand_action_and_refusals() -> None:
    w1 = lookout.understand_action(
        "Every time a 'Skip ad' button shows up in this tab, click it, for the next 20 minutes."
    )
    assert w1 is not None
    assert w1.target == "Skip ad"
    assert w1.duration_s == 20 * 60.0

    w2 = lookout.understand_action("Whenever Accept cookies appears, click it for 5 minutes")
    assert w2 is not None
    assert w2.target == "Accept cookies"
    assert w2.duration_s == 300.0

    w3 = lookout.understand_action("Every time Continue shows up, click it, at most 10 times")
    assert w3 is not None
    assert w3.target == "Continue"
    assert w3.max_times == 10

    # Typing / sending / deleting phrases do not match as click watch-and-act.
    assert lookout.understand_action("every time a box shows up, type hello") is None
    assert lookout.understand_action("every time Send appears, send it") is None


def test_lookout_action_clicks_ordinary_target_and_stops_on_limit_or_risk() -> None:
    win = window("Video - Chrome", "chrome.exe", hwnd=7)
    skip_btn = element("Button", "Skip ad", id=1, hwnd=7)
    send_btn = element("Button", "Send", id=2, hwnd=7)
    present: list[Element | None] = [skip_btn]
    clicked: list[str] = []
    news: list[str] = []

    def check_ordinary(el: Element, w: Window, said: str, constraints: Any) -> tuple[bool, str]:
        verdict = Policy(said, constraints=constraints).click(el, w)
        return is_ordinary_action(verdict, "click")

    def act(_hwnd: int, el: Element, _said: str, _constraints: Any) -> Outcome:
        clicked.append(el.name)
        return Outcome("ok", f"clicked {el.name}", effect=EffectStatus.OBSERVED)

    watcher = lookout.Lookout(
        read=lambda _h: "",
        exists=lambda _h: True,
        tell=news.append,
        every=0.05,
        find_control=lambda _h, _name: present[0],
        act_on_control=act,
        check_ordinary=check_ordinary,
        describe_window=lambda _h: win,
        action_cooldown_s=0.0,
    )

    # Risky target refused at setup!
    ok_send, msg_send = watcher.add_action(
        lookout.ActionWish("Send", duration_s=60.0), 7, "every time Send appears, click it", window=win
    )
    assert ok_send is False
    assert "ordinary" in msg_send.casefold() or "send" in msg_send.casefold()

    ok_del, _ = watcher.add_action(
        lookout.ActionWish("Delete", duration_s=60.0), 7, "every time Delete appears, click it", window=win
    )
    assert ok_del is False

    # Ordinary target accepted and fires up to max_times.
    ok, _ = watcher.add_action(
        lookout.ActionWish("Skip ad", duration_s=60.0, max_times=2),
        7,
        "every time a 'Skip ad' button shows up in this tab, click it",
        window=win,
    )
    assert ok is True
    assert watcher.count == 1
    try:
        deadline = time.monotonic() + 2.0
        while len(clicked) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert clicked == ["Skip ad", "Skip ad"]
        deadline = time.monotonic() + 1.0
        while watcher.count > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert watcher.count == 0
        assert any("2" in m for m in news)
    finally:
        watcher.stop()

    # If a control turns risky live, it stops and refuses instead of clicking.
    clicked.clear()
    news.clear()
    present[0] = send_btn
    ok2, _ = watcher.add_action(
        lookout.ActionWish("Skip ad", duration_s=60.0),
        7,
        "every time a 'Skip ad' button shows up in this tab, click it",
        window=win,
    )
    assert ok2 is True
    try:
        deadline = time.monotonic() + 1.0
        while watcher.count > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert clicked == []
        assert watcher.count == 0
        assert news
    finally:
        watcher.stop()


# --- French fast paths ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("french", "kind"),
    [
        ("maintiens w pendant deux secondes", "hold"),
        ("maintiens w pendant 0.5 secondes", "hold"),
        ("maintiens maj pendant 2 secondes", "hold"),
        ("garde espace appuyée pendant 2 secondes", "hold"),
        ("tiens shift pendant 3 secondes", "hold"),
        ("continue à cliquer sur Charger plus jusqu'à ce qu'il disparaisse", "repeat"),
        ("continue à cliquer sur Charger plus pendant 5 minutes", "repeat"),
        ("appuie sur Suivant jusqu'à ce que la page dise Terminé, au plus 30 fois", "repeat"),
        ("clique sur Charger plus 5 fois", "repeat"),
        (
            "chaque fois qu'un bouton Passer l'annonce apparaît dans cet onglet, "
            "clique dessus pendant les 20 prochaines minutes",
            "watch_action",
        ),
    ],
)
def test_french_fast_paths_translate_to_english_twins(french: str, kind: str) -> None:
    tr = language.to_english(french)
    assert tr is not None, f"no French rule for {french!r}"
    assert tr.code == "fr"
    if kind == "hold":
        assert repeat.understand_hold(tr.text) is not None, tr.text
    elif kind == "repeat":
        assert repeat.understand_repeat(tr.text) is not None, tr.text
    else:
        assert lookout.understand_action(tr.text) is not None, tr.text


# --- progress, instruction, history descriptions -------------------------------------------------------------------


def test_progress_instruction_and_history_describe_hold_and_repeat() -> None:
    snap = snapshot(element("Button", "Load more", id=1))
    hold_call = Call("hold", {"keys": "w", "seconds": "2"})
    rep_call = Call(
        "repeat", {"action": "click", "target": "Load more", "until": "gone", "value": "Load more", "max_rounds": "30"}
    )
    assert "W" in progress(hold_call, snap) or "w" in progress(hold_call, snap)
    assert "Load more" in progress(rep_call, snap)
    assert "2" in instruction(hold_call, snap)
    assert "Load more" in instruction(rep_call, snap)

    en_hold = describe_entry({"event": "step", "tool": "hold", "args": {"keys": "w", "seconds": "2"}, "status": "ok"})
    fr_hold = describe_entry(
        {"event": "step", "tool": "hold", "args": {"keys": "w", "seconds": "2"}, "status": "ok"}, lang="fr"
    )
    assert "2" in en_hold and "2" in fr_hold

    en_rep = describe_entry(
        {"event": "step", "tool": "repeat", "args": {"action": "click", "target": "Load more"}, "status": "ok"}
    )
    fr_rep = describe_entry(
        {"event": "step", "tool": "repeat", "args": {"action": "click", "target": "Load more"}, "status": "ok"},
        lang="fr",
    )
    assert "Load more" in en_rep and "Load more" in fr_rep

    dirty_rep = describe_entry(
        {
            "event": "step",
            "tool": "repeat",
            "args": {"action": "click\nnow", "target": "X" * 100},
            "status": "ok",
        }
    )
    assert "\n" not in dirty_rep
    assert "X" * 70 not in dirty_rep


# --- CR23 review fix regression tests ------------------------------------------------------------------------------


def test_hold_down_arrow_and_until_gone_explicit_target() -> None:
    assert repeat.understand_hold("hold down arrow for 2 seconds") == repeat.HoldSpec("down", 2.0)
    assert repeat.understand_hold("hold down key for 2 seconds") == repeat.HoldSpec("down", 2.0)
    assert repeat.understand_hold("hold down w for 2 seconds") == repeat.HoldSpec("w", 2.0)

    r_explicit = repeat.understand_repeat("keep clicking Load more until Finish disappears")
    assert r_explicit is not None
    assert r_explicit.stop.kind == "gone"
    assert r_explicit.stop.target == "Finish"

    r_pronoun = repeat.understand_repeat("keep clicking Load more until it disappears")
    assert r_pronoun is not None
    assert r_pronoun.stop.target == ""

    r_dbl = repeat.understand_repeat("keep double-clicking Next until it disappears for 5 minutes")
    assert r_dbl is not None
    assert r_dbl.click_kind == "double"
    assert r_dbl.stop.max_seconds == 300.0


def test_find_target_excludes_password_fields() -> None:
    win = window("Login", "app.exe")
    snap = snapshot(element("Edit", "Password", id=1, password=True), active=win)
    assert repeat.find_target("Password", snap) is None


def test_loop_approver_never_reuses_foreground_or_different_page_or_question() -> None:
    ui = _FakeUI([True, True, True, True, True])
    approver = repeat.LoopApprover(ui)
    fg = Question(FOREGROUND_QUESTION, "this step needs the foreground", strict=False, lasting=False)
    page_a = Question('Click "Load more" in "Page A"?', "I do not know this button", strict=False, lasting=False)
    page_b = Question('Click "Load more" in "Page B"?', "I do not know this button", strict=False, lasting=False)

    # Approving foreground handoff must never approve a button click.
    approver.begin_round("click", "Load more", hwnd=10, window_title="Page A")
    assert approver.confirm(fg) is True
    assert approver.confirm(page_a) is True
    assert len(ui.questions) == 2

    # Different window title in the same hwnd must ask again.
    approver.begin_round("click", "Load more", hwnd=10, window_title="Page B")
    assert approver.confirm(page_b) is True
    assert len(ui.questions) == 3

    # Foreground question on a subsequent round of the same approved action must still ask.
    approver.begin_round("click", "Load more", hwnd=10, window_title="Page A")
    assert approver.confirm(fg) is True
    assert len(ui.questions) == 4


def test_repeat_runner_handles_stop_and_guard_dead_during_wait_idle() -> None:
    win = window("Items", "app.exe")
    snap = snapshot(element("Button", "Load more", id=1), active=win)

    class _InterruptHands:
        def observe(self, _goal: str) -> Snapshot:
            return snap

        def perform(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
            raise Interrupted("user moved mouse")

    class _FailWaitGuard(_FakeGuard):
        def __init__(self, exc: type[Exception]) -> None:
            super().__init__()
            self._wait_exc = exc

        def wait_idle(self, quiet: float = 0.4, on_wait: Any = None) -> float:
            raise self._wait_exc("ended during wait")

    spec = repeat.RepeatSpec("click", "Load more", repeat.StopCondition("count", "", max_rounds=3))
    r_stop = repeat.RepeatRunner(_InterruptHands(), _FailWaitGuard(Stopped), _FakeUI()).run(spec, "go")
    assert r_stop.reason == "stopped"
    r_dead = repeat.RepeatRunner(_InterruptHands(), _FailWaitGuard(GuardDead), _FakeUI()).run(spec, "go")
    assert r_dead.reason == "failed"


def test_repeat_strict_press_asks_every_round() -> None:
    win = window("Mail", "outlook.exe")
    snap = snapshot(element("Edit", "Body", id=1), active=win)
    ui = _FakeUI()
    hands = _FakeRepeatHands([snap, snap, snap], "keep pressing enter", ui)
    spec = repeat.RepeatSpec("press", "enter", repeat.StopCondition("count", "", max_rounds=3))

    res = repeat.RepeatRunner(hands, _FakeGuard(), ui, sleep=lambda _s: None).run(spec, "keep pressing enter")
    assert res.rounds == 3
    assert len(ui.questions) == 3
    assert all(q.strict for q in ui.questions)


def test_hold_registers_before_send_and_releases_partial_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[int, int]] = []
    held_during_send: list[tuple[int, ...]] = []
    fake_guard = _FakeGuard()

    def partial_send(count: int, array: Any, _size: int) -> int:
        held_during_send.append(fake_guard.held)
        for i in range(count):
            events.append((int(array[i].ki.wVk), int(array[i].ki.dwFlags)))
        # Simulate Windows accepting only the first key of a 2-key chord.
        return 1 if count == 2 else count

    monkeypatch.setattr(inputs_mod.user32, "SendInput", partial_send)
    monkeypatch.setattr(inputs_mod.user32, "GetForegroundWindow", lambda: 42)
    inp = Inputs(fake_guard)  # type: ignore[arg-type]  # test fake implements Guard methods used by Inputs

    with pytest.raises(InputError):
        inp.hold(parse_hold("ctrl+shift"), 1.0, 42, 0.0)

    assert held_during_send[0] == (0x11, 0x10)
    # Accepted first key (ctrl=0x11) must be released before raising.
    assert events[-1] == (0x11, inputs_mod._KEY_UP)
    assert fake_guard.held == ()


def test_guard_watch_parent_death_releases_held_keys() -> None:
    ctx = mp.get_context("spawn")
    shared = ctx.Value(guard_mod._Shared, lock=False)
    guard_mod.set_shared_held_keys(shared, (0x10, 0x57))
    sent: list[tuple[int, int]] = []

    class _Parent:
        def __init__(self, alive: bool) -> None:
            self._alive = alive

        def is_alive(self) -> bool:
            return self._alive

    def fake_send(events: list[Any]) -> int:
        for ev in events:
            sent.append((int(ev.ki.wVk), int(ev.ki.dwFlags)))
        return len(events)

    assert guard_mod._release_if_parent_dead(_Parent(True), shared, send=fake_send) is False
    assert sent == []
    assert guard_mod.get_shared_held_keys(shared) == (0x10, 0x57)

    assert guard_mod._release_if_parent_dead(_Parent(False), shared, send=fake_send) is True
    assert sent == [(0x57, inputs_mod._KEY_UP), (0x10, inputs_mod._KEY_UP)]
    assert guard_mod.get_shared_held_keys(shared) == ()


def test_guard_close_unregisters_atexit(monkeypatch: pytest.MonkeyPatch) -> None:
    unregistered: list[Any] = []
    monkeypatch.setattr(atexit, "unregister", unregistered.append)
    monkeypatch.setattr(guard_mod.user32, "SendInput", lambda count, _arr, _sz: count)
    g = object.__new__(Guard)
    ctx = mp.get_context("spawn")
    g._shared = ctx.Value(guard_mod._Shared, lock=False)
    g._hotkey_thread_id = 0

    class _DeadProc:
        def is_alive(self) -> bool:
            return False

    g._process = _DeadProc()  # type: ignore[assignment]  # fake dead process avoids OS hooks
    g.close()
    assert g.release_held_keys in unregistered


def test_policy_hold_shift_delete_lasting_and_simple_apps_unnamed_disruptive() -> None:
    game = window("Game", "game.exe")
    notepad = window("Untitled - Notepad", "notepad.exe")

    v_hold = Policy("hold shift+delete for 2 seconds").hold(parse_hold("shift+delete"), 2.0, None, game)
    assert v_hold.tier is Tier.ASK and v_hold.lasting is True

    v_press = Policy("press shift+delete").press(parse("shift+delete"), None, game)
    assert v_press.tier is Tier.ASK and v_press.lasting is True

    for key in ("ctrl", "alt", "win", "ctrl+w", "ctrl+x"):
        verdict = Policy("do something").hold(parse_hold(key), 1.0, None, notepad)
        assert verdict.tier is Tier.ASK, f"expected ASK for unnamed {key} in Notepad, got {verdict}"


def test_desktop_do_hold_checks_same_window_even_on_run(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window("Racing Game", "game.exe", hwnd=55)
    snap = snapshot(element("Text", "Score", id=1), active=win)
    events = _capture_keys(monkeypatch, hwnd=99)  # focus switched away!
    desk = object.__new__(Desktop)
    desk._guard = _FakeGuard()  # type: ignore[assignment]  # test fake replaces Guard
    desk._policy = Policy("hold w for 0.1 seconds")
    desk._ui = _FakeUI()
    desk._inputs = Inputs(desk._guard)  # type: ignore[arg-type]  # test fake implements Guard methods
    desk._own_pids = frozenset({999999})
    desk._background = False
    desk._running_bg = False
    desk._ocr_password_hwnd = None

    class _FakeUia:
        def focused(self) -> Element | None:
            return None

    desk._uia = _FakeUia()  # type: ignore[assignment]  # test fake replaces Uia
    monkeypatch.setattr(desk, "_ready", lambda _w: 0.0)
    monkeypatch.setattr("openskydive.desktop.windows.foreground", lambda _own: 99)

    # First: _require_same_window must run even on RUN verdicts (fake hwnd 55 does not exist on the test machine).
    with pytest.raises(NeedsFreshLookError):
        desk._do_hold(Call("hold", {"keys": "w", "seconds": "0.1"}), snap, "hold w for 0.1 seconds")
    assert events == []

    # Second: even when _require_same_window passes, passing window.hwnd (55) aborts if foreground moved to 99.
    monkeypatch.setattr(desk, "_require_same_window", lambda _w: None)
    with pytest.raises(InputError):
        desk._do_hold(Call("hold", {"keys": "w", "seconds": "0.1"}), snap, "hold w for 0.1 seconds")
    assert events == []


def test_desktop_do_repeat_gone_round_zero_fails_and_forwards_click_kind_and_max_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    win = window("Items", "app.exe", hwnd=55)
    empty_snap = snapshot(element("Text", "Empty", id=1), active=win)
    desk = object.__new__(Desktop)
    desk._guard = _FakeGuard()  # type: ignore[assignment]  # test fake replaces Guard
    desk._policy = Policy("keep clicking Load more")
    desk._ui = _FakeUI()
    desk._own_pids = frozenset({999999})
    monkeypatch.setattr(desk, "observe", lambda _g: empty_snap)

    outcome = desk._do_repeat(
        Call(
            "repeat",
            {"action": "click", "target": "Load more", "until": "gone", "value": "Load more", "max_rounds": "5"},
        ),
        empty_snap,
        "keep clicking Load more",
    )
    assert outcome.status == "failed"

    seen_specs: list[repeat.RepeatSpec] = []

    def fake_run(self: repeat.RepeatRunner, spec: repeat.RepeatSpec, _goal: str) -> repeat.RepeatResult:
        seen_specs.append(spec)
        return repeat.RepeatResult(1, "time", "Done: ran 1 round before the time limit.")

    monkeypatch.setattr(repeat.RepeatRunner, "run", fake_run)
    desk._do_repeat(
        Call(
            "repeat",
            {
                "action": "click",
                "target": "Next",
                "until": "gone",
                "value": "Next",
                "max_rounds": "500",
                "click_kind": "double",
                "max_seconds": "300",
            },
        ),
        empty_snap,
        "keep double-clicking Next until it disappears for 5 minutes",
    )
    assert seen_specs[0].click_kind == "double"
    assert seen_specs[0].stop.max_seconds == 300.0


def test_tools_validate_bounds_strict_numeric_and_time_range() -> None:
    choices = Choices()
    for bad_time in ("0.0001", "0.09", "1_0", "7201", "٢"):
        with pytest.raises(InvalidCallError):
            validate(
                {
                    "action": {
                        "tool": "repeat",
                        "action": "scroll",
                        "target": "down",
                        "until": "time",
                        "value": bad_time,
                        "max_rounds": "10",
                    }
                },
                choices,
            )
    for bad_sec in ("1_0", "0.0_5", "٢"):
        with pytest.raises(InvalidCallError):
            validate({"action": {"tool": "hold", "keys": "w", "seconds": bad_sec}}, choices)
    ok = validate(
        {
            "action": {
                "tool": "repeat",
                "action": "scroll",
                "target": "down",
                "until": "time",
                "value": "0.1",
                "max_rounds": "10",
            }
        },
        choices,
    )
    assert ok.tool == "repeat"


def test_mcp_task_excludes_hold_and_repeat() -> None:
    choices = Choices()
    schema = action_schema(choices, exclude={"hold", "repeat"})
    consts = {opt["properties"]["tool"]["const"] for opt in schema["properties"]["action"]["anyOf"]}
    assert "hold" not in consts and "repeat" not in consts

    with pytest.raises(InvalidCallError):
        validate({"action": {"tool": "hold", "keys": "w", "seconds": "1"}}, choices, exclude={"hold", "repeat"})
    with pytest.raises(InvalidCallError):
        validate(
            {
                "action": {
                    "tool": "repeat",
                    "action": "scroll",
                    "target": "down",
                    "until": "count",
                    "value": "2",
                    "max_rounds": "2",
                }
            },
            choices,
            exclude={"hold", "repeat"},
        )

    seen_excluded: list[frozenset[str]] = []

    class _FakePlanner:
        def next_action(self, situation: Any) -> Call:
            seen_excluded.append(situation.excluded_tools)
            return Call("done", {"message": "ok"})

    win = window("Notes", "notepad.exe")
    snap = snapshot(element("Text", "Hello", id=1), active=win)

    class _FakeHands:
        def observe(self, _goal: str) -> Snapshot:
            return snap

        def perform(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
            return Outcome("ok", "ok", effect=EffectStatus.OBSERVED)

        def is_app(self, _name: str) -> bool:
            return False

    agent = Agent(_FakePlanner(), _FakeHands(), _FakeGuard(), hidden=lambda _w: False)  # type: ignore[arg-type]  # test fakes
    agent.run("do something")
    assert seen_excluded == [frozenset({"hold", "release", "repeat", "run_code", "watch_and_click"})]


def test_lookout_requires_describe_window_and_custom_blocked_windows() -> None:
    no_desc = lookout.Lookout(
        read=lambda _h: "",
        exists=lambda _h: True,
        tell=lambda _t: None,
        find_control=lambda _h, _n: None,
        act_on_control=lambda _h, _e, _s, _c: Outcome("ok", "ok", effect=EffectStatus.OBSERVED),
        check_ordinary=lambda _e, _w, _s, _c: (True, ""),
        describe_window=None,
    )
    ok, _ = no_desc.add_action(lookout.ActionWish("Skip ad", 60.0), 1, "skip ad")
    assert ok is False

    vault = window("MySecretVault", "app.exe", hwnd=9)
    custom = lookout.Lookout(
        read=lambda _h: "",
        exists=lambda _h: True,
        tell=lambda _t: None,
        find_control=lambda _h, _n: None,
        act_on_control=lambda _h, _e, _s, _c: Outcome("ok", "ok", effect=EffectStatus.OBSERVED),
        check_ordinary=lambda _e, _w, _s, _c: (True, ""),
        describe_window=lambda _h: vault,
        blocked_windows=("mysecretvault",),
    )
    ok_vault, _ = custom.add_action(lookout.ActionWish("Skip ad", 60.0), 9, "skip ad", window=vault)
    assert ok_vault is False


def test_watch_action_waiver_scope_drift_and_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window("Video - Chrome", "chrome.exe", hwnd=7)
    skip_btn = element("Button", "Skip ad", id=1, hwnd=7)
    drifted_btn = element("Button", "Upgrade now", id=1, hwnd=7)
    ocr_skip = element("Text", "Skip ad", id=2, hwnd=7, ocr=True)

    sess = object.__new__(Session)
    sess.config = Config()
    sess.waiver = Waiver()
    sess.waiver.start(30)
    sess.scope = None
    sess.lookout = lookout.Lookout(
        read=lambda _h: "",
        exists=lambda _h: True,
        tell=lambda _t: None,
        find_control=sess._find_watch_control,
        act_on_control=sess._act_watch_control,
        check_ordinary=sess._check_watch_ordinary,
        describe_window=lambda _h: win,
        blocked_windows=sess.config.blocked_windows,
    )
    recorded_steps: list[tuple[Step, str | None, str | None]] = []

    class _FakeAudit:
        def confirmation(self, *_a: Any, **_k: Any) -> None:
            pass

        def step(self, step: Step, *, task: str | None = None, origin: str | None = None) -> None:
            recorded_steps.append((step, task, origin))

    sess.audit = _FakeAudit()  # type: ignore[assignment]  # minimal fake Audit for unit test
    monkeypatch.setattr("openskydive.session.windows.describe", lambda _h: win)

    class _FakeDesk:
        def observe(self, _goal: str, *, beyond: bool = False) -> Snapshot:
            return snapshot(skip_btn, active=win)

    # Active Waiver must NOT silently approve watch-and-act setup (Question has lasting=True).
    ui = _FakeUI([False])
    res = sess._watch_action(
        lookout.ActionWish("Skip ad", 1200.0),
        _FakeDesk(),  # type: ignore[arg-type]  # minimal fake Desktop
        Policy("every time a 'Skip ad' button shows up, click it"),
        ui,
    )
    assert res.end == "fail"
    assert len(ui.questions) == 1 and ui.questions[0].lasting is True

    # Scope mismatch must block _watch_action, _find_watch_control, and _act_watch_control.
    sess.scope = Scope("program", "notepad.exe", "Notepad")
    ui2 = _FakeUI([True])
    res_scope = sess._watch_action(
        lookout.ActionWish("Skip ad", 1200.0),
        _FakeDesk(),  # type: ignore[arg-type]  # minimal fake Desktop
        Policy("every time a 'Skip ad' button shows up, click it"),
        ui2,
    )
    assert res_scope.end == "fail"
    assert ui2.questions == []
    assert sess._find_watch_control(7, "Skip ad") is None
    assert sess._act_watch_control(7, skip_btn, "skip ad", Constraints()).refused is True
    sess.scope = None

    # _find_watch_control must skip OCR elements.
    class _FakeWatchUia:
        def __init__(self, elements: list[Element], live_el: Element) -> None:
            self._elements = elements
            self._live = live_el

        def snapshot(self, _h: int, _t: Any, _n: str, *, beyond: bool = False) -> tuple[list[Element], int]:
            return self._elements, len(self._elements)

        def live(self, _el: Element) -> Element:
            return self._live

        def activate(self, _el: Element, *, background: bool = False) -> bool:
            return True

    sess._watching_uia = _FakeWatchUia([ocr_skip], skip_btn)  # type: ignore[assignment]  # minimal fake Uia
    assert sess._find_watch_control(7, "Skip ad") is None

    # _act_watch_control must refuse drifted live.name ("Upgrade now").
    sess._watching_uia = _FakeWatchUia([skip_btn], drifted_btn)  # type: ignore[assignment]  # minimal fake Uia
    drift_out = sess._act_watch_control(7, skip_btn, "skip ad", Constraints())
    assert drift_out.refused is True

    # Matching ordinary safe click succeeds and records an audit step with watch origin and no task id.
    sess._watching_uia = _FakeWatchUia([skip_btn], skip_btn)  # type: ignore[assignment]  # minimal fake Uia
    ok_out = sess._act_watch_control(7, skip_btn, "skip ad", Constraints())
    assert ok_out.status == "ok"
    assert len(recorded_steps) == 1
    assert recorded_steps[0][1] == ""
    assert recorded_steps[0][2] == "watch"


def test_session_fast_paths_forward_repeat_options_and_record_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window("Items", "app.exe", hwnd=55)
    snap = snapshot(element("Button", "Load more", id=1), active=win)
    performed_calls: list[Call] = []
    emitted_steps: list[Step] = []
    audited_steps: list[Step] = []

    class _FakeHands:
        def observe(self, _goal: str, *, beyond: bool = False) -> Snapshot:
            return snap

        def perform(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
            performed_calls.append(call)
            return Outcome("ok", "ok", effect=EffectStatus.OBSERVED)

    class _FakeAudit:
        def step(self, step: Step) -> None:
            audited_steps.append(step)

    sess = object.__new__(Session)
    sess.config = Config()
    sess.waiver = Waiver()
    sess._workflow = object()  # type: ignore[assignment]  # non-None sentinel checked by _carry_out
    sess.macros = object()  # type: ignore[assignment]  # non-None sentinel checked by _carry_out
    sess.audit = _FakeAudit()  # type: ignore[assignment]  # minimal fake Audit
    monkeypatch.setattr(sess, "hands", lambda *_a, **_k: _FakeHands())

    sess._carry_out("hold w for 1 second", "hold w for 1 second", _FakeUI(), emitted_steps.append, lambda _t: None)
    sess._carry_out(
        "keep double-clicking Load more until it disappears for 5 minutes",
        "keep double-clicking Load more until it disappears for 5 minutes",
        _FakeUI(),
        emitted_steps.append,
        lambda _t: None,
    )
    assert performed_calls[0].tool == "hold"
    assert performed_calls[1].tool == "repeat"
    assert performed_calls[1].args["click_kind"] == "double"
    assert performed_calls[1].args["max_seconds"] == "300"
    assert len(emitted_steps) == 2
    assert len(audited_steps) == 2


# --- CR23 second-pass review fix regression tests ------------------------------------------------------------------


def test_french_time_limited_repeat_does_not_swallow_until_clause() -> None:
    tr_gone = language.to_english("continue à cliquer sur Charger plus jusqu'à ce qu'il disparaisse pendant 5 minutes")
    assert tr_gone is not None
    spec_gone = repeat.understand_repeat(tr_gone.text)
    assert spec_gone is not None
    assert spec_gone.action == "click"
    assert spec_gone.target == "Charger plus"
    assert spec_gone.stop.kind == "gone"
    assert spec_gone.stop.target == ""
    assert spec_gone.stop.max_seconds == 300.0

    tr_gone_s = language.to_english(
        "continue à cliquer sur Charger plus jusqu'à ce qu'il disparaisse pendant 30 secondes"
    )
    assert tr_gone_s is not None
    spec_gone_s = repeat.understand_repeat(tr_gone_s.text)
    assert spec_gone_s is not None
    assert spec_gone_s.target == "Charger plus"
    assert spec_gone_s.stop.kind == "gone"
    assert spec_gone_s.stop.max_seconds == 30.0

    tr_text = language.to_english(
        "continue à cliquer sur Suivant jusqu'à ce que la page dise Terminé pendant 5 minutes"
    )
    assert tr_text is not None
    spec_text = repeat.understand_repeat(tr_text.text)
    assert spec_text is not None
    assert spec_text.target == "Suivant"
    assert spec_text.stop.kind == "text"
    assert spec_text.stop.target == "Terminé"
    assert spec_text.stop.max_seconds == 300.0

    tr_text_s = language.to_english(
        "continue à cliquer sur Suivant jusqu'à ce que la page dise Terminé pendant 30 secondes"
    )
    assert tr_text_s is not None
    spec_text_s = repeat.understand_repeat(tr_text_s.text)
    assert spec_text_s is not None
    assert spec_text_s.target == "Suivant"
    assert spec_text_s.stop.kind == "text"
    assert spec_text_s.stop.target == "Terminé"
    assert spec_text_s.stop.max_seconds == 30.0

    assert language.to_english("continue à cliquer sur Charger plus jusqu'à ce qu'il change pendant 5 minutes") is None


def test_until_gone_strips_the_and_button_or_control_and_hold_arrow_key() -> None:
    win = window("Items", "app.exe")
    snap = snapshot(element("Button", "Finish", id=1), active=win)

    spec = repeat.understand_repeat("keep clicking Load more until the Finish button disappears")
    assert spec is not None
    assert spec.stop.kind == "gone"
    assert spec.stop.target == "Finish"
    assert repeat.find_target(spec.stop.target, snap) is not None

    spec_quoted = repeat.understand_repeat("keep clicking Load more until the 'Finish' button disappears")
    assert spec_quoted is not None
    assert spec_quoted.stop.target == "Finish"

    spec_ctrl = repeat.understand_repeat("keep clicking Load more until the Done control disappears")
    assert spec_ctrl is not None
    assert spec_ctrl.stop.target == "Done"

    spec_pronoun = repeat.understand_repeat("keep clicking Load more until the button disappears")
    assert spec_pronoun is not None
    assert spec_pronoun.stop.target == ""

    assert repeat.understand_hold("hold down arrow key for 2 seconds") == repeat.HoldSpec("down", 2.0)
    assert repeat.understand_hold("hold left arrow key for 1 second") == repeat.HoldSpec("left", 1.0)


def test_watch_target_blocks_french_consent_and_close_app_targets() -> None:
    for label in ("Approuver", "Approuvé", "Oui", "Refuser", "Rejeter", "Rejeté", "D'accord", "d’accord"):
        assert is_safe_watch_target(label, outward=False)[0] is False, label

    for ok_label in ("Non merci", "Plus tard", "Charger plus"):
        assert is_safe_watch_target(ok_label, outward=False)[0] is True, ok_label

    notepad = window("Untitled - Notepad", "notepad.exe")
    firefox = window("Document - Mozilla Firefox", "firefox.exe")
    assert is_safe_watch_target("Close Notepad", outward=False, window=notepad)[0] is False
    assert is_safe_watch_target("Fermer Notepad", outward=False, window=notepad)[0] is False
    assert is_safe_watch_target("Close Firefox", outward=False, window=firefox)[0] is False
    assert is_safe_watch_target("Close tab", outward=False, window=notepad)[0] is True


def test_audit_watch_step_does_not_inherit_concurrent_mcp_task(tmp_path: Path) -> None:
    audit = Audit(folder=tmp_path)
    task_id = audit.begin("open notepad", origin="mcp:claude")
    watch_step = Step(
        1,
        Call("click", {"element": 1, "kind": "left"}),
        Outcome("ok", "clicked", effect=EffectStatus.OBSERVED),
        0.0,
        5.0,
    )
    fg_step = Step(
        2, Call("press", {"keys": "enter"}), Outcome("ok", "pressed", effect=EffectStatus.OBSERVED), 0.0, 2.0
    )
    audit.step(watch_step, task="", origin="watch")
    audit.step(fg_step)

    files = list(tmp_path.glob("*.jsonl"))
    assert len(files) == 1
    entries = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    steps = [e for e in entries if e["event"] == "step"]
    assert len(steps) == 2
    assert steps[0]["origin"] == "watch"
    assert "task" not in steps[0]
    assert steps[1]["origin"] == "mcp:claude"
    assert steps[1]["task"] == task_id
