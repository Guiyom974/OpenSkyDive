"""Tests for CR17: background mode capabilities, focus guard, guard rules, policy, UI, CLI, and doctor."""

from __future__ import annotations

import ctypes
import itertools
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from PySide6.QtWidgets import QApplication, QMenu

from conftest import TWO_SCREENS, element, window
from openskydive import background, doctor, history, language, screens, windows
from openskydive import config as cfg
from openskydive.agent import Agent, Result, Step
from openskydive.app import App
from openskydive.audit import Audit
from openskydive.cli import parser
from openskydive.config import Config, ConfigError
from openskydive.desktop import Desktop, EffectStatus, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.guard import Guard, Interrupted, Stopped, _Shared, _Watcher
from openskydive.hud import Bar, Display
from openskydive.inbox import TaskControl
from openskydive.planner import Situation
from openskydive.policy import Policy, Tier, Verdict
from openskydive.session import Session
from openskydive.settings_panel import SettingsWindow
from openskydive.state import Element, Snapshot
from openskydive.theme import DAY, NIGHT
from openskydive.tools import Call
from openskydive.uia import Uia, UiaError
from openskydive.win32 import MSLLHOOKSTRUCT, WM_LBUTTONDOWN

NOTEPAD = window("notes.txt - Notepad", "notepad.exe", hwnd=101, rect=Rect(80, 80, 780, 600))
SETTINGS = window("Settings", "SystemSettings.exe", hwnd=202, rect=Rect(120, 120, 1100, 820))
CHROME = window("Mail - Google Chrome", "chrome.exe", hwnd=303, rect=Rect(150, 100, 1200, 900))
BANK = window("My Bank - Google Chrome", "chrome.exe", hwnd=404, rect=Rect(100, 100, 1000, 800))


class FakeGuard:
    """Guard stand-in tracking check_running, wait_idle, and target-window input checks."""

    def __init__(self, *, target_interrupted: bool = False, stop_after: int | None = None) -> None:
        self.running_checks = 0
        self.input_checks = 0
        self.waits: list[float] = []
        self.target_interrupted = target_interrupted
        self.stop_after = stop_after
        self.stops = 0

    def check_running(self) -> None:
        self.running_checks += 1
        if self.stop_after is not None and self.running_checks > self.stop_after:
            raise Stopped("stopped by the user")

    def check(self, _since: float) -> None:
        self.check_running()
        self.input_checks += 1

    def check_target_input(self, target_hwnd: int, since: float, **_kwargs: Any) -> None:
        self.check_running()
        if self.target_interrupted:
            raise Interrupted("the user acted in the target window")

    def wait_idle(self, quiet: float = 0.4, on_wait: Any = None) -> float:
        self.waits.append(quiet)
        return time.perf_counter()

    def clear_stop(self, _upto: int | None = None) -> None:
        return None


class FakeUi:
    """Interface double recording confirmations, highlights, and waits."""

    def __init__(self, answer: bool = True, answers: list[bool] | None = None) -> None:
        self.answer = answer
        self.answers = list(answers or [])
        self.questions: list[Question] = []
        self.highlighted: list[Rect] = []
        self.pointed: list[Point] = []
        self.waits: list[str] = []

    def confirm(self, question: Question) -> bool:
        self.questions.append(question)
        if self.answers:
            return self.answers.pop(0)
        return self.answer

    def highlight(self, rect: Rect, *also: Rect) -> None:
        self.highlighted.append(rect)

    def waiting(self, why: str = "") -> None:
        self.waits.append(why)

    def resumed(self) -> None:
        return None

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        return None

    def clear_annotations(self) -> None:
        return None

    def show_numbers(self, rects: Any) -> None:
        return None

    def point(self, at: Point, hold: float) -> float:
        self.pointed.append(at)
        return 0.0


class FakeUia:
    """UIA double supporting patterns, RangeValue, Scroll, and optional foreground stealing."""

    def __init__(
        self,
        snapshots: dict[int, tuple[Element, ...]],
        *,
        can_scroll_hwnds: set[int] | None = None,
        steal_on_invoke: set[int] | None = None,
        on_activate: Any = None,
    ) -> None:
        self.snapshots = {hwnd: list(els) for hwnd, els in snapshots.items()}
        self.can_scroll_hwnds = can_scroll_hwnds or set()
        self.steal_on_invoke = steal_on_invoke or set()
        self.on_activate = on_activate
        self.activated: list[tuple[int, bool]] = []
        self.values_set: list[tuple[int, str]] = []
        self.ranges_set: list[tuple[int, float]] = []
        self.scrolled: list[tuple[int, str]] = []
        self.focused_el: Element | None = None
        self.focus_calls: list[int] = []

    def snapshot(
        self, hwnd: int, _popups: list[int], _goal: str, *, beyond: bool = True
    ) -> tuple[tuple[Element, ...], int]:
        els = tuple(self.snapshots.get(hwnd, ()))
        return els, len(els)

    def live(self, el: Element) -> Element:
        for item in self.snapshots.get(el.hwnd, ()):
            if item.id == el.id:
                return item
        raise UiaError("element gone")

    def activate(self, el: Element, *, background: bool = False) -> str | None:
        self.activated.append((el.id, background))
        if self.on_activate is not None:
            self.on_activate(el)
        if el.id in self.steal_on_invoke and background:
            # Simulate an owner-drawn control that steals foreground when invoked in background.
            return "Invoke"
        # Flip toggle/selection/expanded state so Desktop._verify observes the UIA change.
        els = self.snapshots.get(el.hwnd, [])
        for idx, item in enumerate(els):
            if item.id == el.id:
                if "Toggle" in item.patterns:
                    els[idx] = Element(**{**item.__dict__, "on": not bool(item.on)})
                    return "Toggle"
                if "SelectionItem" in item.patterns:
                    els[idx] = Element(**{**item.__dict__, "selected": True})
                    return "SelectionItem"
                if "ExpandCollapse" in item.patterns:
                    els[idx] = Element(**{**item.__dict__, "expanded": not bool(item.expanded)})
                    return "ExpandCollapse"
                if "Invoke" in item.patterns:
                    els[idx] = Element(**{**item.__dict__, "name": f"{item.name} done"})
                    return "Invoke"
        return None

    def set_value(self, el: Element, text: str) -> bool:
        if "Value" not in el.patterns or "ReadOnly" in el.patterns:
            return False
        self.values_set.append((el.id, text))
        els = self.snapshots.get(el.hwnd, [])
        for idx, item in enumerate(els):
            if item.id == el.id:
                els[idx] = Element(**{**item.__dict__, "value": text})
        return True

    def set_range_value(self, el: Element, value: float) -> bool:
        if "RangeValue" not in el.patterns or "RangeReadOnly" in el.patterns:
            return False
        self.ranges_set.append((el.id, value))
        els = self.snapshots.get(el.hwnd, [])
        for idx, item in enumerate(els):
            if item.id == el.id:
                els[idx] = Element(**{**item.__dict__, "value": f"{value:g}"})
        return True

    def can_scroll(self, hwnd: int) -> bool:
        return hwnd in self.can_scroll_hwnds

    def scroll(self, hwnd: int, direction: str) -> bool:
        if hwnd not in self.can_scroll_hwnds:
            return False
        self.scrolled.append((hwnd, direction))
        els = self.snapshots.get(hwnd, [])
        if els:
            first = els[0]
            els[0] = Element(
                **{
                    **first.__dict__,
                    "rect": Rect(first.rect.left, first.rect.top - 40, first.rect.right, first.rect.bottom - 40),
                }
            )
        return True

    def focus(self, el: Element) -> None:
        self.focus_calls.append(el.id)
        self.focused_el = el

    def focused(self) -> Element | None:
        return self.focused_el

    def has_focus(self, el: Element) -> bool:
        return self.focused_el is not None and self.focused_el.id == el.id

    def scroll_into_view(self, _el: Element) -> bool:
        return True

    def hits(self, _el: Element, _pt: Point) -> bool:
        return True


def test_capability_decisions_per_action_and_control_type(tmp_path: Path) -> None:
    btn = element("Button", "Apply", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"Invoke"}))
    chk = element("CheckBox", "Night light", id=2, hwnd=SETTINGS.hwnd, patterns=frozenset({"Toggle"}))
    tab = element("TabItem", "System", id=3, hwnd=SETTINGS.hwnd, patterns=frozenset({"SelectionItem"}))
    cmb = element("ComboBox", "Scale", id=4, hwnd=SETTINGS.hwnd, patterns=frozenset({"ExpandCollapse"}))
    row = element("ListItem", "Bluetooth", id=5, hwnd=SETTINGS.hwnd, patterns=frozenset({"SelectionItem"}))
    edt_val = element("Edit", "Name", id=6, hwnd=SETTINGS.hwnd, patterns=frozenset({"Value"}))
    edt_no_val = element("Edit", "Notes", id=7, hwnd=SETTINGS.hwnd, patterns=frozenset())
    slider = element("Slider", "Brightness", id=8, hwnd=SETTINGS.hwnd, patterns=frozenset({"RangeValue"}))
    ocr_btn = element("Text", "Export", id=9, hwnd=SETTINGS.hwnd, ocr=True)
    doc = element("Document", "Body", id=10, hwnd=SETTINGS.hwnd, patterns=frozenset({"Text"}))
    ro_edt = element("Edit", "Version", id=11, hwnd=SETTINGS.hwnd, patterns=frozenset({"Value", "ReadOnly"}))
    seen = Snapshot(
        TWO_SCREENS,
        (NOTEPAD, SETTINGS),
        SETTINGS,
        (btn, chk, tab, cmb, row, edt_val, edt_no_val, slider, ocr_btn, doc, ro_edt),
        11,
    )

    assert background.capability(Call("click", {"element": 1, "kind": "left"}), seen).background is True
    assert background.capability(Call("click", {"element": 2, "kind": "left"}), seen).background is True
    assert background.capability(Call("click", {"element": 3, "kind": "left"}), seen).background is True
    assert background.capability(Call("click", {"element": 4, "kind": "left"}), seen).background is True
    assert background.capability(Call("click", {"element": 5, "kind": "left"}), seen).background is True
    assert background.capability(Call("click", {"element": 1, "kind": "double"}), seen).background is False
    assert background.capability(Call("click", {"element": 1, "kind": "right"}), seen).background is False
    assert background.capability(Call("click", {"element": 9, "kind": "left"}), seen).background is False
    assert background.capability(Call("click", {"element": 10, "kind": "left"}), seen).background is False

    assert (
        background.capability(Call("write", {"element": 6, "text": "Alice", "mode": "replace"}), seen).background
        is True
    )
    assert (
        background.capability(Call("write", {"element": 7, "text": "Alice", "mode": "replace"}), seen).background
        is False
    )
    assert (
        background.capability(Call("write", {"element": 11, "text": "Alice", "mode": "replace"}), seen).background
        is False
    )
    assert (
        background.capability(Call("write", {"element": 8, "text": "75", "mode": "replace"}), seen).background is True
    )
    assert (
        background.capability(Call("write", {"element": 8, "text": "bright", "mode": "replace"}), seen).background
        is False
    )

    assert background.capability(Call("scroll", {"direction": "down"}), seen, can_scroll=True).background is True
    assert background.capability(Call("scroll", {"direction": "down"}), seen, can_scroll=False).background is False
    assert background.capability(Call("switch_window", {"window": 2}), seen).background is True
    assert background.capability(Call("move_window", {"window": 2, "screen": "left"}), seen).background is True
    assert background.capability(Call("arrange_window", {"window": 2, "how": "maximize"}), seen).background is True

    for fg_call in (
        Call("press", {"keys": "enter"}),
        Call("click_by_sight", {"what": "the blue icon"}),
        Call("drag", {"start": "10,10", "end": "100,100"}),
        Call("draw", {"shapes": "rect 10,10 100,100"}),
        Call("sketch", {"what": "a cat"}),
        Call("open_app", {"name": "Calculator"}),
        Call("open_url", {"url": "https://example.com"}),
    ):
        assert background.capability(fg_call, seen).background is False

    learned = background.ForegroundControlStore(tmp_path / "fg.json")
    learned.mark(SETTINGS.exe, btn)
    assert (
        background.capability(Call("click", {"element": 1, "kind": "left"}), seen, learned=learned).background is False
    )


def test_background_pattern_task_leaves_notepad_foreground_caret_and_mouse_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fg_state = windows.FocusState(
        hwnd=NOTEPAD.hwnd,
        thread_id=1001,
        focus_hwnd=1011,
        caret_hwnd=1011,
        caret_rect=Rect(20, 40, 22, 58),
        cursor=Point(450, 320),
    )
    focus_calls: list[int] = []
    send_input_calls: list[str] = []

    chk = element("CheckBox", "Night light", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"Toggle"}), on=False)
    edt = element("Edit", "Your name", id=2, hwnd=SETTINGS.hwnd, patterns=frozenset({"Value"}), value="")
    slider = element("Slider", "Brightness", id=3, hwnd=SETTINGS.hwnd, patterns=frozenset({"RangeValue"}), value="40")
    btn = element("Button", "Apply", id=4, hwnd=SETTINGS.hwnd, patterns=frozenset({"Invoke"}))
    uia = FakeUia({SETTINGS.hwnd: (chk, edt, slider, btn), NOTEPAD.hwnd: ()}, can_scroll_hwnds={SETTINGS.hwnd})

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): fg_state.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): fg_state)
    monkeypatch.setattr(windows, "focus", lambda hwnd: focus_calls.append(hwnd) or True)
    monkeypatch.setattr(
        windows, "restore_focus", lambda state, _own=frozenset(): focus_calls.append(state.hwnd) or True
    )

    guard = FakeGuard()
    ui = FakeUi()
    desk = Desktop(
        guard,
        uia,  # type: ignore[arg-type] - test fake
        Policy(
            "turn on night light, set your name to Alice, set brightness to 80, scroll down, click apply in Settings"
        ),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    monkeypatch.setattr(desk._inputs, "click", lambda *a: send_input_calls.append("click"))
    monkeypatch.setattr(desk._inputs, "type_text", lambda *a: send_input_calls.append("type"))
    monkeypatch.setattr(desk._inputs, "press", lambda *a: send_input_calls.append("press"))

    # First observe targets Settings automatically without changing Notepad foreground.
    seen = desk.observe("turn on night light in Settings")
    assert seen.active is not None and seen.active.hwnd == SETTINGS.hwnd

    for call in (
        Call("click", {"element": 1, "kind": "left"}),
        Call("write", {"element": 2, "text": "Alice", "mode": "replace"}),
        Call("write", {"element": 3, "text": "80", "mode": "replace"}),
        Call("scroll", {"direction": "down"}),
        Call("click", {"element": 4, "kind": "left"}),
    ):
        outcome = desk.perform(call, seen, "fill in Settings")
        assert outcome.status == "ok", f"{call} failed: {outcome}"
        assert desk.last_step_background is True
        assert desk.last_took_foreground is False
        seen = desk.observe("fill in Settings")

    assert focus_calls == []
    assert send_input_calls == []
    assert ui.questions == []
    assert ui.pointed == []
    assert guard.waits == []
    assert uia.values_set == [(2, "Alice")]
    assert uia.ranges_set == [(3, 80.0)]
    assert uia.scrolled == [(SETTINGS.hwnd, "down")]
    assert fg_state.hwnd == NOTEPAD.hwnd
    assert fg_state.caret_hwnd == 1011
    assert fg_state.cursor == Point(450, 320)


def test_foreground_step_asks_waits_2s_and_restores_focus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    current_fg = [NOTEPAD.hwnd]
    focus_history: list[tuple[str, int]] = []
    fg_before = windows.FocusState(
        hwnd=NOTEPAD.hwnd, thread_id=1, focus_hwnd=1011, caret_hwnd=1011, cursor=Point(10, 20)
    )
    edt = element("Edit", "Notes", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset())
    uia = FakeUia({SETTINGS.hwnd: (edt,)})

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(windows, "describe", lambda hwnd: SETTINGS if hwnd == SETTINGS.hwnd else NOTEPAD)
    monkeypatch.setattr(windows, "describe", lambda hwnd: SETTINGS if hwnd == SETTINGS.hwnd else NOTEPAD)
    monkeypatch.setattr(
        windows,
        "capture_focus",
        lambda _own=frozenset(): fg_before if current_fg[0] == NOTEPAD.hwnd else windows.FocusState(hwnd=current_fg[0]),
    )

    def fake_focus(hwnd: int) -> bool:
        current_fg[0] = hwnd
        focus_history.append(("focus", hwnd))
        return True

    def fake_restore(state: windows.FocusState, _own=frozenset()) -> bool:
        current_fg[0] = state.hwnd
        focus_history.append(("restore", state.hwnd))
        return True

    monkeypatch.setattr(windows, "focus", fake_focus)
    monkeypatch.setattr(windows, "restore_focus", fake_restore)

    guard = FakeGuard()
    ui = FakeUi(answer=True)
    desk = Desktop(
        guard,
        uia,  # type: ignore[arg-type] - test fake
        Policy("press enter in Settings"),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    typed_keys: list[str] = []
    monkeypatch.setattr(desk._inputs, "press", lambda chord, _hwnd, _since: typed_keys.append(str(chord)))
    monkeypatch.setattr(desk, "_pixels", lambda _w: (SETTINGS.rect, None))
    monkeypatch.setattr(desk, "_verify", lambda *_a: Outcome("ok", "pressed", effect=EffectStatus.OBSERVED))

    seen = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (edt,), 1)
    outcome = desk.perform(Call("press", {"keys": "enter"}), seen, "press enter in Settings")
    assert outcome.status == "ok"
    assert any(q.text == background.FOREGROUND_QUESTION and not q.strict for q in ui.questions)
    assert any(w >= 2.0 for w in guard.waits)
    assert typed_keys == ["enter"]
    assert ("focus", SETTINGS.hwnd) in focus_history
    assert focus_history[-1] == ("restore", NOTEPAD.hwnd)
    assert current_fg[0] == NOTEPAD.hwnd

    # Negative: if the user declines giving up the screen, nothing is focused or sent.
    ui_no = FakeUi(answer=False)
    desk_no = Desktop(
        FakeGuard(),
        uia,  # type: ignore[arg-type] - test fake
        Policy("press enter in Settings"),
        ui_no,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg2.json"),
    )
    typed_keys.clear()
    declined = desk_no.perform(Call("press", {"keys": "enter"}), seen, "press enter in Settings")
    assert declined.status == "declined"
    assert typed_keys == []
    assert current_fg[0] == NOTEPAD.hwnd


def test_focus_guard_restores_stolen_focus_logs_and_learns_control(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current_fg = [NOTEPAD.hwnd]
    restored: list[int] = []
    menu_btn = element("MenuItem", "File", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"Invoke"}))

    def steal(_el: Element) -> None:
        current_fg[0] = SETTINGS.hwnd

    uia = FakeUia({SETTINGS.hwnd: (menu_btn,)}, steal_on_invoke={1}, on_activate=steal)
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(windows, "describe", lambda hwnd: SETTINGS if hwnd == SETTINGS.hwnd else NOTEPAD)
    monkeypatch.setattr(
        windows,
        "capture_focus",
        lambda _own=frozenset(): windows.FocusState(
            hwnd=current_fg[0], focus_hwnd=1011 if current_fg[0] == NOTEPAD.hwnd else 2021
        ),
    )

    def fake_restore(state: windows.FocusState, _own=frozenset()) -> bool:
        current_fg[0] = state.hwnd
        restored.append(state.hwnd)
        return True

    monkeypatch.setattr(windows, "restore_focus", fake_restore)

    fg_store = background.ForegroundControlStore(tmp_path / "fg.json")
    desk = Desktop(
        FakeGuard(),
        uia,  # type: ignore[arg-type] - test fake
        Policy("click File in Settings"),
        FakeUi(),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=fg_store,
    )
    monkeypatch.setattr(desk, "_verify", lambda *_a: Outcome("ok", "menu opened", effect=EffectStatus.OBSERVED))

    seen = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (menu_btn,), 1)
    outcome = desk.perform(Call("click", {"element": 1, "kind": "left"}), seen, "click File in Settings")
    assert outcome.status == "ok"
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd
    assert desk.last_took_foreground is True
    assert fg_store.is_foreground_only(SETTINGS.exe, menu_btn) is True

    # Audit & History record "took the foreground" in EN and FR.
    audit = Audit(tmp_path / "log")
    audit.begin("click File in Settings", mode="act")
    step = Step(
        1,
        Call("click", {"element": 1, "kind": "left"}),
        outcome,
        10.0,
        20.0,
        ("MenuItem", "File"),
        background=True,
        took_foreground=True,
    )
    audit.step(step)
    audit.result(Result("done", "Done.", [step]), 0.1)
    tasks = history.HistoryStore(tmp_path / "log").load_tasks()
    assert len(tasks) == 1
    assert "took the foreground" in tasks[0].steps[0].describe("en").casefold()
    assert "premier plan" in tasks[0].steps[0].describe("fr").casefold()


def test_background_guard_ignores_other_window_input_but_pauses_on_target_and_stops_on_double_esc() -> None:
    shared = _Shared()
    events: Any = SimpleNamespace(put=lambda _e: None)
    watcher = _Watcher(shared, events, 0xA5, 0)
    # Physical key and click in Notepad (hwnd 101) while Settings (hwnd 202) is background target.
    watcher._on_key(0x41, True)  # 'A'
    mouse_info = MSLLHOOKSTRUCT()
    mouse_info.pt.x, mouse_info.pt.y = 200, 200
    watcher.mouse(0, WM_LBUTTONDOWN, ctypes.addressof(mouse_info))
    since = time.perf_counter() - 1.0

    guard = Guard.__new__(Guard)
    guard._shared = shared
    guard._on_hold = False
    guard._stops_handled = 0
    guard._local_stops = 0
    guard._process = SimpleNamespace(is_alive=lambda: True)
    shared.heartbeat = time.perf_counter()

    # Input in Notepad must NOT raise Interrupted for target Settings.
    guard.check_target_input(SETTINGS.hwnd, since, foreground=NOTEPAD.hwnd, root_at=lambda _p: NOTEPAD.hwnd)

    # Clicking inside Settings DOES pause the task.
    with pytest.raises(Interrupted):
        guard.check_target_input(SETTINGS.hwnd, since, foreground=NOTEPAD.hwnd, root_at=lambda _p: SETTINGS.hwnd)

    # Typing while Settings is foreground DOES pause the task.
    with pytest.raises(Interrupted):
        guard.check_target_input(SETTINGS.hwnd, since, foreground=SETTINGS.hwnd, root_at=lambda _p: NOTEPAD.hwnd)

    # Esc twice stops within 200 ms even inside a background Agent loop and slow UIA call.
    watcher._on_key(0x1B, True)
    watcher._on_key(0x1B, True)
    started = time.perf_counter()
    with pytest.raises(Stopped):
        guard.check_running()
    assert (time.perf_counter() - started) < 0.2


def test_background_policy_safety_outward_blocked_password_and_no_clipboard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Outward SetValue still asks strictly.
    pol = Policy("type hello in Chrome")
    edt = element("Edit", "Message", id=1, hwnd=CHROME.hwnd, patterns=frozenset({"Value"}))
    verdict = pol.write(edt, CHROME, "hello secret not spoken", "replace")
    assert verdict.tier is Tier.ASK_STRICT

    # Password field is still refused before any foreground question is asked.
    pw = element("Edit", "Password", id=2, hwnd=SETTINGS.hwnd, password=True, patterns=frozenset())
    ui = FakeUi(answer=True)
    desk = Desktop(
        FakeGuard(),
        FakeUia({SETTINGS.hwnd: (pw,)}),  # type: ignore[arg-type] - test fake
        Policy("type hunter2"),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    seen_pw = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (pw,), 1)
    res_pw = desk.perform(Call("write", {"element": 2, "text": "hunter2", "mode": "replace"}), seen_pw, "type hunter2")
    assert res_pw.refused is True
    assert ui.questions == []

    # Blocked window refuses press before asking for the foreground.
    bank_edt = element("Edit", "Amount", id=3, hwnd=BANK.hwnd, patterns=frozenset())
    seen_bank = Snapshot(TWO_SCREENS, (NOTEPAD, BANK), BANK, (bank_edt,), 1)
    res_bank = desk.perform(Call("press", {"keys": "enter"}), seen_bank, "press enter")
    assert res_bank.refused is True
    assert ui.questions == []


def test_background_commands_en_fr_config_cli_doctor_and_ui(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None
    # Config setting
    assert Config().background == "off"
    assert Config(background="when-possible").background == "when-possible"
    with pytest.raises(ValidationError):
        Config(background="always")  # type: ignore[arg-type] - negative test for invalid mode
    with pytest.raises(ConfigError):
        cfg.save({"background": "always"}, path=tmp_path / "bad.toml")

    # Spoken commands EN and FR
    wish = background.understand("In the background, fill in the form in the Settings window with my details.")
    assert wish is not None and wish.kind == "run" and "fill in the form" in wish.request
    assert background.understand("background mode") == background.BackgroundWish("mode", on=True)
    assert background.understand("stop background mode") == background.BackgroundWish("mode", on=False)
    assert background.understand("change the desktop background") is None
    assert background.understand("click the background") is None

    fr = language.to_english("En arrière-plan, remplis le formulaire dans Paramètres")
    assert fr is not None
    fr_wish = background.understand(fr.text)
    assert fr_wish is not None and fr_wish.kind == "run"

    # CLI --background
    parsed = parser().parse_args(["do", "--background", "turn on night light"])
    assert parsed.background is True

    # Doctor check
    findings = list(doctor.check_background(Config(background="when-possible")))
    assert any(f.subject == "Background mode" and "when-possible" in f.text for f in findings)

    # Bar display in both themes
    for pal in (DAY, NIGHT):
        bar = Bar(pal)
        bar.set_badge("Background")
        bar.show_display(Display("acting", "Working in Settings in the background", "Clicking Night light", step=2))
        app.processEvents()
        assert "Working in Settings in the background" in bar.title.text()
        assert bar.badge.text() == "Background"
        bar.hide()

    # Settings Look page includes background_combo and saves it
    cfg_path = tmp_path / "config.toml"
    saved_cfgs: list[Config] = []
    win = SettingsWindow(
        DAY, Config(), config_path=cfg_path, marker_path=tmp_path / "setup-done", on_saved=saved_cfgs.append
    )
    win.select_section("look")
    assert win.background_combo.height() >= 24
    win.background_combo.setCurrentText("when-possible")
    win.save_button.click()
    assert saved_cfgs and saved_cfgs[0].background == "when-possible"
    assert cfg.load(cfg_path).background == "when-possible"
    win.close_for_good()


def test_agent_annotates_background_capabilities_and_retries_learned_foreground(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class ScriptedPlanner:
        def __init__(self, *calls: Call) -> None:
            self._calls = itertools.chain(calls, itertools.repeat(calls[-1]))
            self.situations: list[Situation] = []

        def next_action(self, situation: Situation) -> Call:
            self.situations.append(situation)
            return next(self._calls)

    menu_item = element("MenuItem", "Tools", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"Invoke"}))
    plain_btn = element("Button", "Run", id=2, hwnd=SETTINGS.hwnd, patterns=frozenset())
    # MenuItem returns nothing changed in background (owner-drawn), then succeeds in foreground.
    current_fg = [NOTEPAD.hwnd]

    class OwnerDrawnUia(FakeUia):
        def activate(self, el: Element, *, background: bool = False) -> str | None:
            self.activated.append((el.id, background))
            if el.id == 1 and background:
                return "Invoke"  # no state change -> _verify says nothing changed
            return super().activate(el, background=background)

    uia = OwnerDrawnUia({SETTINGS.hwnd: (menu_item, plain_btn)})
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(windows, "describe", lambda hwnd: SETTINGS if hwnd == SETTINGS.hwnd else NOTEPAD)
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=current_fg[0]))
    monkeypatch.setattr(windows, "focus", lambda hwnd: current_fg.__setitem__(0, hwnd) or True)
    monkeypatch.setattr(
        windows, "restore_focus", lambda state, _own=frozenset(): current_fg.__setitem__(0, state.hwnd) or True
    )

    ui = FakeUi(answer=True)
    fg_store = background.ForegroundControlStore(tmp_path / "fg.json")
    desk = Desktop(
        FakeGuard(),
        uia,  # type: ignore[arg-type] - test fake
        Policy("open Tools in Settings"),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=fg_store,
    )
    monkeypatch.setattr(desk, "_pixels", lambda _w: (SETTINGS.rect, None))
    monkeypatch.setattr(
        desk._inputs,
        "click",
        lambda *_a: uia.snapshots[SETTINGS.hwnd].__setitem__(
            0, Element(**{**menu_item.__dict__, "name": "Tools open"})
        ),
    )

    seen_targets: list[str] = []
    planner = ScriptedPlanner(
        Call("click", {"element": 1, "kind": "left"}),
        Call("click", {"element": 1, "kind": "left"}),
        Call("done", {"message": "Opened Tools."}),
    )
    result = Agent(
        planner,  # type: ignore[arg-type] - test fake
        desk,
        FakeGuard(),  # type: ignore[arg-type] - test fake
        background=True,
        on_target=seen_targets.append,
    ).run("open Tools in Settings")
    assert result.end == "done"
    assert background.BACKGROUND_NOTE in planner.situations[0].prompt()
    assert any("[background: Invoke]" in line for line in planner.situations[0].elements)
    assert any("[needs foreground]" in line for line in planner.situations[0].elements)
    assert fg_store.is_foreground_only(SETTINGS.exe, menu_item) is True
    assert any(q.text == background.FOREGROUND_QUESTION for q in ui.questions)
    assert current_fg[0] == NOTEPAD.hwnd
    assert "Settings" in seen_targets


def test_desktop_window_ops_and_third_window_focus_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    moved: list[tuple[int, bool]] = []
    arranged: list[tuple[int, str, bool]] = []
    focused: list[int] = []
    shown_no_act: list[int] = []

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "move_to", lambda hwnd, _m, _l, activate=True: moved.append((hwnd, activate)) or True)
    monkeypatch.setattr(
        windows, "arrange", lambda hwnd, how, _l, activate=True: arranged.append((hwnd, how, activate)) or True
    )
    monkeypatch.setattr(windows, "focus", lambda hwnd: focused.append(hwnd) or True)
    monkeypatch.setattr(windows, "show_no_activate", lambda hwnd: shown_no_act.append(hwnd))
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=NOTEPAD.hwnd))

    desk = Desktop(
        FakeGuard(),
        FakeUia({SETTINGS.hwnd: (), NOTEPAD.hwnd: ()}),  # type: ignore[arg-type] - test fake
        Policy("switch to Settings, move Settings to the left screen, maximize Settings"),
        FakeUi(),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    seen = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), NOTEPAD, (), 0)
    assert desk.perform(Call("switch_window", {"window": 2}), seen, "switch to Settings").status == "ok"
    assert desk.perform(Call("move_window", {"window": 2, "screen": "left"}), seen, "move Settings").status == "ok"
    assert (
        desk.perform(Call("arrange_window", {"window": 2, "how": "maximize"}), seen, "maximize Settings").status == "ok"
    )
    assert focused == []
    assert moved == [(SETTINGS.hwnd, False)]
    assert arranged == [(SETTINGS.hwnd, "maximize", False)]

    # If the user clicked a third window (CHROME) while a background step ran, FocusGuard does not yank focus back.
    restored: list[int] = []
    monkeypatch.setattr(windows, "restore_focus", lambda st, _own=frozenset(): restored.append(st.hwnd) or True)
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=CHROME.hwnd))
    monkeypatch.setattr(windows, "root_at", lambda _pt: CHROME.hwnd)
    fake_guard = SimpleNamespace(last_input_times=lambda: (0.0, 200.0, Point(500, 500)))
    fg_guard = background.FocusGuard()
    assert (
        fg_guard.restore_if_moved(
            windows.FocusState(hwnd=NOTEPAD.hwnd),
            SETTINGS.hwnd,
            100.0,
            guard=fake_guard,
        )
        is False
    )
    assert restored == []


def test_uia_call_stops_within_200ms_on_check_callback() -> None:
    """Even if a UIA call is slow, polling ``Uia.check`` raises ``Stopped`` within 200 ms (CR17 AC3)."""
    fake_uia = Uia.__new__(Uia)
    gate = threading.Event()

    class SlowWorker:
        def __init__(self) -> None:
            import queue

            self.jobs: queue.SimpleQueue[Any] = queue.SimpleQueue()
            self.abandoned = False
            threading.Thread(target=self._run, daemon=True).start()

        def _run(self) -> None:
            job = self.jobs.get()
            if job is None:
                return
            fn, fut = job
            # As the real worker does: a job whose caller gave up (its future was cancelled) is not run.
            if fut.set_running_or_notify_cancel():
                fut.set_result(fn())

    fake_uia._worker = SlowWorker()  # type: ignore[assignment] - minimal worker stand-in
    fake_uia._worker_lock, fake_uia._closed = threading.Lock(), False
    stop_flag = [False]
    fake_uia.check = lambda: (_ for _ in ()).throw(Stopped("stopped")) if stop_flag[0] else None

    def trigger() -> None:
        time.sleep(0.06)
        stop_flag[0] = True

    threading.Thread(target=trigger, daemon=True).start()
    started = time.perf_counter()
    with pytest.raises(Stopped):
        fake_uia._call(lambda: gate.wait(2.0), timeout=2.0)
    elapsed = time.perf_counter() - started
    gate.set()
    assert elapsed < 0.2


def test_session_and_app_wire_background_mode_menu_and_bar(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    guard = FakeGuard()
    sess = Session(Config(), guard)  # type: ignore[arg-type] - test fake
    sess._uia = FakeUia({SETTINGS.hwnd: ()})  # type: ignore[assignment] - test fake
    sess._planner = SimpleNamespace(next_action=lambda _s: Call("done", {"message": "Done."}), check=None)  # type: ignore[assignment] - test fake
    sess._writer = SimpleNamespace(_name="", mail=lambda *_a: None)  # type: ignore[assignment] - test fake
    sess._workflow = SimpleNamespace(run=lambda *_a: None, update_contacts=lambda _c: None)  # type: ignore[assignment] - test fake
    sess.macros = SimpleNamespace(
        store=SimpleNamespace(load=lambda: {}), expects=lambda *_a: False, handle=lambda *_a: None, did=lambda *_a: None
    )  # type: ignore[assignment] - test fake
    sess.audit = Audit(tmp_path / "log")

    # Voice command toggles background mode and updates badge.
    res_on = sess.run_task("background mode", FakeUi())  # type: ignore[arg-type] - test fake
    assert res_on.end == "done" and sess.background is True and sess.badge() == "Background"
    res_off = sess.run_task("stop background mode", FakeUi())  # type: ignore[arg-type] - test fake
    assert res_off.end == "done" and sess.background is False and sess.badge() == ""

    # French per-request command runs in background without leaving session toggle on.
    fr = language.to_english("En arrière-plan, clique sur Enregistrer")
    assert fr is not None
    res_fr = sess.run_task(fr.text, FakeUi())  # type: ignore[arg-type] - test fake
    assert res_fr.end == "done" and sess.background is False

    # App menu has checkable Background mode and _set_background updates badge.
    fake_app = App.__new__(App)
    fake_app.session = sess
    fake_app.config = Config()
    fake_app.guard = guard  # type: ignore[assignment] - test fake
    fake_app.bar = Bar(DAY)
    fake_app.box = SimpleNamespace(isVisible=lambda: False)  # type: ignore[assignment] - minimal stub
    fake_app._running = 0
    fake_app._pending = None
    fake_app._recording = False
    fake_app._language = ""
    fake_app._display = Display("ready", "Ready")
    fake_app._hide_timer = SimpleNamespace(stop=lambda: None, start=lambda _ms: None)  # type: ignore[assignment] - minimal stub
    fake_app._targets = ()
    fake_app._monitor = TWO_SCREENS.main
    fake_app.tray = SimpleNamespace(setToolTip=lambda _t: None, showMessage=lambda *_a: None)  # type: ignore[assignment] - minimal stub

    menu = QMenu()
    fake_app._add_menu_entries(menu)
    bg_action = next(a for a in menu.actions() if a.objectName() == "background")
    assert bg_action.isCheckable() and not bg_action.isChecked()
    fake_app._set_background(True)
    fake_app._word_menu_entries(menu)
    assert bg_action.isChecked() and fake_app.bar.badge.text() == "Background"
    sess.background_app = "Settings"
    assert sess.background_label() == "Working in Settings in the background"
    fake_app.bar.hide()

    # Live config apply updates session.background.
    sess.update_config(Config(background="off"))
    assert sess.background is False
    sess.update_config(Config(background="when-possible"))
    assert sess.background is True


def test_real_windows_focus_capture_smoke() -> None:
    """Real Win32 focus capture reads foreground/cursor cleanly without activating any window."""
    state = windows.capture_focus()
    assert isinstance(state, windows.FocusState)
    assert state.cursor is not None


def test_target_window_interrupted_advances_bg_since_and_resumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A single click in the background target interrupts once, then resumes without wedging subsequent steps."""
    shared = _Shared()
    watcher = _Watcher(shared, SimpleNamespace(put=lambda _e: None), 0xA5, 0)
    mouse_info = MSLLHOOKSTRUCT()
    mouse_info.pt.x, mouse_info.pt.y = 200, 200

    guard = Guard.__new__(Guard)
    guard._shared = shared
    guard._on_hold = False
    guard._stops_handled = 0
    guard._local_stops = 0
    guard._process = SimpleNamespace(is_alive=lambda: True)
    shared.heartbeat = time.perf_counter()
    guard.wait_idle = lambda quiet=0.4, on_wait=None: time.perf_counter()  # type: ignore[method-assign]

    chk = element("CheckBox", "Night light", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"Toggle"}), on=False)
    chk2 = element("CheckBox", "Bluetooth", id=2, hwnd=SETTINGS.hwnd, patterns=frozenset({"Toggle"}), on=False)
    uia = FakeUia({SETTINGS.hwnd: (chk, chk2)})
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=NOTEPAD.hwnd))
    monkeypatch.setattr(windows, "root_at", lambda _pt: SETTINGS.hwnd)

    desk = Desktop(
        guard,
        uia,  # type: ignore[arg-type] - test fake
        Policy("turn on night light and bluetooth in Settings"),
        FakeUi(),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )

    # Simulate one physical click inside Settings before step 1, with no further user input afterwards.
    watcher.mouse(0, WM_LBUTTONDOWN, ctypes.addressof(mouse_info))
    assert shared.last_button > desk._bg_since

    class ScriptedPlanner:
        def __init__(self) -> None:
            self._calls = iter(
                (
                    Call("click", {"element": 1, "kind": "left"}),
                    Call("click", {"element": 2, "kind": "left"}),
                    Call("done", {"message": "Done."}),
                )
            )

        def next_action(self, _situation: Situation, **_kwargs: object) -> Call:
            return next(self._calls, Call("done", {"message": "Done."}))

    # The click in the target is a real takeover (round 3, R12): the task pauses with "You took over" and goes on
    # once the owner says continue. The pause is resumed at once here, as the owner's "continue" would.
    control = TaskControl()
    result = Agent(
        ScriptedPlanner(),
        desk,
        guard,
        background=True,
        control=control,
        on_pause=control.resume,  # type: ignore[arg-type]
    ).run("turn on night light and bluetooth in Settings")
    assert result.end == "done"
    assert result.steps[0].outcome.status == "failed"
    assert "intervened before the operation" in result.steps[0].outcome.text.casefold()
    assert result.steps[1].outcome.status == "ok"
    assert uia.snapshots[SETTINGS.hwnd][1].on is True


def test_windows_move_to_and_arrange_maximize_non_activating(monkeypatch: pytest.MonkeyPatch) -> None:
    """move_to(activate=False) and arrange('maximize', activate=False) never call SW_RESTORE or SW_MAXIMIZE."""
    from openskydive import win32

    show_calls: list[tuple[int, int]] = []
    pos_calls: list[tuple[int, int, int, int, int, int]] = []

    class FakeUser32:
        def IsZoomed(self, _hwnd: int) -> int:
            return 1

        def IsIconic(self, _hwnd: int) -> int:
            return 0

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            show_calls.append((hwnd, cmd))
            return 1

        def SetWindowPos(self, hwnd: int, _after: Any, x: int, y: int, w: int, h: int, flags: int) -> int:
            pos_calls.append((hwnd, x, y, w, h, flags))
            return 1

    monkeypatch.setattr(windows, "user32", FakeUser32())
    monkeypatch.setattr(windows, "_settle", lambda _hwnd: None)
    monkeypatch.setattr(windows, "rect_of", lambda _hwnd: TWO_SCREENS.monitors[0].work)

    ok_move = windows.move_to(SETTINGS.hwnd, TWO_SCREENS.monitors[0], TWO_SCREENS, activate=False)
    assert ok_move is True
    assert all(cmd not in {win32.SW_RESTORE, win32.SW_MAXIMIZE} for _, cmd in show_calls)
    assert any(cmd == win32.SW_SHOWNOACTIVATE for _, cmd in show_calls)
    assert pos_calls and all(flags == (win32.SWP_NOZORDER | win32.SWP_NOACTIVATE) for *_, flags in pos_calls)

    # Now arrange("maximize", activate=False) on an unzoomed window uses SetWindowPos + SWP_NOACTIVATE.
    show_calls.clear()
    pos_calls.clear()

    class UnzoomedUser32(FakeUser32):
        def IsZoomed(self, _hwnd: int) -> int:
            return 0

    monkeypatch.setattr(windows, "user32", UnzoomedUser32())
    monkeypatch.setattr(windows, "rect_of", lambda _hwnd: TWO_SCREENS.main.work)
    ok_max = windows.arrange(SETTINGS.hwnd, "maximize", TWO_SCREENS, activate=False)
    assert ok_max is True
    assert show_calls == []
    assert pos_calls and all(flags == (win32.SWP_NOZORDER | win32.SWP_NOACTIVATE) for *_, flags in pos_calls)


def test_range_value_non_numeric_and_nan_safety(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Non-numeric slider writes fail cleanly without foreground prompt, and Uia.set_range_value rejects NaN."""
    slider = element("Slider", "Brightness", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset({"RangeValue"}))
    combo_range = element(
        "Edit",
        "Level",
        id=2,
        hwnd=SETTINGS.hwnd,
        patterns=frozenset({"Value", "RangeValue"}),
        value="existing",
    )

    class FailingValueUia(FakeUia):
        def set_value(self, _el: Element, _text: str) -> bool:
            return False

    uia = FailingValueUia({SETTINGS.hwnd: (slider, combo_range)})
    ui = FakeUi(answer=True)
    guard = FakeGuard()
    desk = Desktop(
        guard,
        uia,  # type: ignore[arg-type] - test fake
        Policy("set brightness to bright and set level to abc"),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])

    seen = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (slider, combo_range), 2)
    res_slider = desk.perform(
        Call("write", {"element": 1, "text": "bright", "mode": "replace"}), seen, "set brightness"
    )
    assert res_slider.status == "failed"
    assert "not a text field" in res_slider.text
    assert ui.questions == []
    assert guard.waits == []

    # Value+RangeValue element where set_value fails and text is non-numeric must not raise ValueError.
    res_combo = desk.perform(Call("write", {"element": 2, "text": "abc", "mode": "replace"}), seen, "set level")
    assert res_combo.status == "failed"

    # Real Uia.set_range_value rejects NaN and infinity without invoking COM SetValue.
    real_uia = Uia.__new__(Uia)
    called: list[str] = []
    real_uia._call = lambda fn, timeout=1.0: called.append("called") or fn()  # type: ignore[method-assign,assignment]
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(UiaError):
            real_uia.set_range_value(slider, bad)
    assert called == []


def test_background_suffix_phrases_en_fr_and_app_badge_startup(tmp_path: Path) -> None:
    """Suffix commands in EN/FR work, App._after_ready sets initial badge, and Preview/Guide do not show bg label."""
    app = QApplication.instance() or QApplication([])
    assert app is not None

    fr = language.to_english("Clique sur Enregistrer en arrière-plan")
    assert fr is not None
    wish = background.understand(fr.text)
    assert wish == background.BackgroundWish("run", request="click Enregistrer")

    for cmd in (
        "click Save in the background",
        "set brightness to 80 in the background",
        "select Bluetooth in the background",
        "pick dark mode in the background",
        "change night light in the background",
    ):
        parsed = background.understand(cmd)
        assert parsed is not None and parsed.kind == "run"

    assert background.understand("draw a tree in the background") is None
    assert background.understand("change the desktop background") is None
    assert background.understand("click the background") is None

    # App._after_ready initializes the Background badge when config.background == "when-possible".
    guard = FakeGuard()
    sess = Session(Config(background="when-possible"), guard)  # type: ignore[arg-type] - test fake
    fake_app = App.__new__(App)
    fake_app.session = sess
    fake_app.config = sess.config
    fake_app.guard = guard  # type: ignore[assignment] - test fake
    fake_app.bar = Bar(DAY)
    fake_app.box = SimpleNamespace(isVisible=lambda: False)  # type: ignore[assignment] - minimal stub
    fake_app._running = 0
    fake_app._pending = None
    fake_app._recording = False
    fake_app._language = ""
    fake_app._hands_free = False
    fake_app._display = Display("ready", "Ready")
    fake_app._hide_timer = SimpleNamespace(stop=lambda: None, start=lambda _ms: None)  # type: ignore[assignment]
    fake_app._targets = ()
    fake_app._monitor = TWO_SCREENS.main
    fake_app._setup_marker = tmp_path / "setup-done"
    fake_app._setup_marker.write_text("done", encoding="utf-8")
    fake_app._barge_in = None
    fake_app._hands_free_listener = None
    fake_app._mouth = None
    fake_app.tray = SimpleNamespace(setToolTip=lambda _t: None, showMessage=lambda *_a: None)  # type: ignore[assignment]
    fake_app._show = lambda disp, **_kw: fake_app.bar.show_display(disp)  # type: ignore[method-assign]
    fake_app._update_audio_monitoring = lambda: None  # type: ignore[method-assign]
    fake_app._after_ready("hint")
    assert fake_app.bar.badge.text() == "Background"

    # In Preview mode, "in the background, ..." must NOT show "Working in the background".
    sess.set_mode("preview")
    shown_displays: list[Display] = []
    fake_app._show = lambda disp, **_kw: shown_displays.append(disp)  # type: ignore[method-assign]
    fake_app._mark_screen = lambda: None  # type: ignore[method-assign]
    fake_app._earlier = None
    fake_app._earlier_ended = 0.0
    fake_app._open_question = None
    fake_app._pending_listen_window = False
    fake_app._tasks = SimpleNamespace(submit=lambda *_a: None)  # type: ignore[assignment]
    fake_app._request("In the background, click Save")
    assert shown_displays and shown_displays[-1].title != "Working in the background"
    fake_app.bar.hide()


def test_background_occlusion_masks_foreground_window_in_ocr_look_and_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Non-sensitive windows in front of the background target are masked before OCR, look, and history pictures."""
    from PIL import Image

    ocr_masks: list[tuple[Rect, ...]] = []
    look_masks: list[tuple[Rect, ...]] = []

    class FakeOcr:
        def read_region(self, _region: Rect, *, mask: Any = (), hwnd: int = 0, lang: str = "") -> Any:
            ocr_masks.append(tuple(mask))
            return SimpleNamespace(words=(), lines=(), text="")

    class FakeGrounder:
        def describe(self, _region: Rect, _q: str, _text: str, mask: Any = ()) -> str:
            look_masks.append(tuple(mask))
            return "Settings window"

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "rect_of", lambda hwnd: NOTEPAD.rect if hwnd == NOTEPAD.hwnd else SETTINGS.rect)
    monkeypatch.setattr(
        screens,
        "capture",
        lambda region: Image.new("RGB", (max(1, region.width), max(1, region.height)), (255, 255, 255)),
    )

    desk = Desktop(
        FakeGuard(),
        FakeUia({SETTINGS.hwnd: (), NOTEPAD.hwnd: ()}),  # type: ignore[arg-type] - test fake
        Policy("look at Settings"),
        FakeUi(),  # type: ignore[arg-type] - test fake
        [],
        grounder=FakeGrounder(),  # type: ignore[arg-type] - test fake
        ocr=FakeOcr(),  # type: ignore[arg-type] - test fake
        background=True,
        history_pictures=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    seen = desk.observe("look at Settings")
    assert ocr_masks and NOTEPAD.rect in ocr_masks[-1]

    res = desk.perform(Call("look", {"question": "What is shown?"}), seen, "look at Settings")
    assert res.status == "ok"
    assert look_masks and NOTEPAD.rect in look_masks[-1]
    assert len(ocr_masks) >= 2 and NOTEPAD.rect in ocr_masks[-1]

    pic = desk.capture_step_picture(seen)
    assert pic is not None
    # Masked foreground Notepad area inside Settings must be dark-masked, not white (255, 255, 255).
    assert pic.getpixel((10, 10)) != (255, 255, 255)
    # Unoccluded area of Settings outside Notepad remains unmasked.
    assert pic.getpixel((pic.width - 5, pic.height - 5)) == (255, 255, 255)


def test_background_rechecks_after_foreground_handoff_and_unnamed_menuitem_retry_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_do_press/_do_click recheck after foreground handoff, and unnamed MenuItems do not reset retry limit."""
    current_fg = [NOTEPAD.hwnd]
    win_title = ["Settings"]
    btn = element("Button", "Run", id=1, hwnd=SETTINGS.hwnd, patterns=frozenset())
    unnamed_menu = element("MenuItem", "", id=2, hwnd=SETTINGS.hwnd, patterns=frozenset({"Invoke"}))

    class ChangingUia(FakeUia):
        def focused(self) -> Element | None:
            return self.focused_el

    uia = ChangingUia({SETTINGS.hwnd: (btn, unnamed_menu)})
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(
        windows,
        "describe",
        lambda hwnd: (
            window(win_title[0], SETTINGS.exe, hwnd=SETTINGS.hwnd, rect=SETTINGS.rect)
            if hwnd == SETTINGS.hwnd
            else NOTEPAD
        ),
    )
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=current_fg[0]))
    monkeypatch.setattr(windows, "focus", lambda hwnd: current_fg.__setitem__(0, hwnd) or True)
    monkeypatch.setattr(
        windows, "restore_focus", lambda state, _own=frozenset(): current_fg.__setitem__(0, state.hwnd) or True
    )

    ui = FakeUi(answer=True)

    # 1. _do_press: window title changes during _ready() -> fails with NeedsFreshLookError without pressing keys.
    desk = Desktop(
        FakeGuard(),
        uia,  # type: ignore[arg-type] - test fake
        Policy("press enter in Settings"),
        ui,  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    pressed: list[str] = []
    monkeypatch.setattr(desk._inputs, "press", lambda chord, *_a: pressed.append(str(chord)))
    orig_ready = desk._ready
    monkeypatch.setattr(desk, "_ready", lambda w: (win_title.__setitem__(0, "Changed Window"), orig_ready(w))[1])
    seen = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (btn,), 1)
    press_res = desk.perform(Call("press", {"keys": "enter"}), seen, "press enter")
    assert press_res.status == "failed" and "window changed" in press_res.text
    assert pressed == []

    # 2. _do_press: focus changes during _ready() triggering a second approval, and changes again during approval.
    win_title[0] = "Settings"
    ed1 = element("Edit", "First", id=3, hwnd=SETTINGS.hwnd)
    ed2 = element("Edit", "Second", id=4, hwnd=SETTINGS.hwnd)
    focus_seq = iter((ed1, ed2))
    monkeypatch.setattr(uia, "focused", lambda: next(focus_seq, ed2))
    monkeypatch.setattr(desk, "_ready", orig_ready)
    desk._policy = Policy("press delete in Settings")
    monkeypatch.setattr(desk._policy, "press", lambda *_a, **_kw: Verdict(Tier.ASK, "Allow delete?", "risky"))
    press_focus_res = desk.perform(Call("press", {"keys": "delete"}), seen, "press delete")
    assert press_focus_res.status == "failed" and "focus changed" in press_focus_res.text
    assert pressed == []

    # 3. _do_click foreground handoff (right-click): window changes during _ready() -> fails without clicking.
    monkeypatch.setattr(desk, "_ready", lambda w: (win_title.__setitem__(0, "Changed Window"), orig_ready(w))[1])
    win_title[0] = "Settings"
    clicked: list[str] = []
    monkeypatch.setattr(desk._inputs, "click", lambda *_a: clicked.append("click"))
    click_res = desk.perform(Call("click", {"element": 1, "kind": "right"}), seen, "right click Run")
    assert click_res.status == "failed" and "window changed" in click_res.text
    assert clicked == []

    # 4. Unnamed MenuItem failing silently in background does NOT set newly_learned_fg=True.
    monkeypatch.setattr(desk, "_ready", orig_ready)

    class SilentMenuUia(FakeUia):
        def activate(self, el: Element, *, background: bool = False) -> str | None:
            self.activated.append((el.id, background))
            return "Invoke"

    desk_menu = Desktop(
        FakeGuard(),
        SilentMenuUia({SETTINGS.hwnd: (unnamed_menu,)}),  # type: ignore[arg-type] - test fake
        Policy("click menu in Settings"),
        FakeUi(answer=True),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg2.json"),
    )
    seen_menu = Snapshot(TWO_SCREENS, (NOTEPAD, SETTINGS), SETTINGS, (unnamed_menu,), 1)
    res_menu = desk_menu.perform(Call("click", {"element": 2, "kind": "left"}), seen_menu, "click menu")
    assert res_menu.status == "failed"
    assert desk_menu.newly_learned_fg is False


def test_write_note_draft_mail_and_webdesk_handle_foreground_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """write_note, draft_mail, and WebDesk.close_new_tabs handle _ForegroundDeclined and restore focus."""
    from openskydive import apps
    from openskydive.errands import Mail
    from openskydive.pages import ComposeForm
    from openskydive.webdesk import WebDesk

    current_fg = [NOTEPAD.hwnd]
    restored: list[int] = []
    launched: list[str] = []

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, CHROME])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(windows, "describe", lambda hwnd: SETTINGS if hwnd == SETTINGS.hwnd else NOTEPAD)
    monkeypatch.setattr(windows, "describe", lambda hwnd: CHROME if hwnd == CHROME.hwnd else NOTEPAD)
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=current_fg[0]))
    monkeypatch.setattr(windows, "focus", lambda hwnd: current_fg.__setitem__(0, hwnd) or True)
    monkeypatch.setattr(
        windows,
        "restore_focus",
        lambda state, _own=frozenset(): restored.append(state.hwnd) or current_fg.__setitem__(0, state.hwnd) or True,
    )
    monkeypatch.setattr(apps, "launch", lambda app: launched.append(app.name))

    notepad_app = apps.App("Notepad", "notepad.exe")
    # Declining foreground in write_note returns declined and never launches Notepad.
    desk_no = Desktop(
        FakeGuard(),
        FakeUia({}),  # type: ignore[arg-type] - test fake
        Policy("write a note"),
        FakeUi(answer=False),  # type: ignore[arg-type] - test fake
        [notepad_app],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
    )
    declined_note = desk_no.write_note("hello")
    assert declined_note.status == "declined"
    assert launched == []

    # Declining foreground in draft_mail returns declined cleanly.
    declined_mail = desk_no.draft_mail(Mail("Hi", "Body"), "Alice", "")
    assert declined_mail.status == "declined"

    # Accepting foreground in draft_mail restores focus even when _choose_recipient runs.
    subject_el = element("Edit", "Subject", id=1, hwnd=CHROME.hwnd)
    desk_yes = Desktop(
        FakeGuard(),
        FakeUia({CHROME.hwnd: (subject_el,)}),  # type: ignore[arg-type] - test fake
        Policy("draft mail to Alice"),
        FakeUi(answer=True),  # type: ignore[arg-type] - test fake
        [notepad_app],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg2.json"),
    )
    monkeypatch.setattr(
        desk_yes,
        "_open_page",
        lambda _url, _look: (current_fg.__setitem__(0, CHROME.hwnd) or ComposeForm(subject_el, subject_el), CHROME),
    )
    monkeypatch.setattr(desk_yes._inputs, "press", lambda *_a: None)
    monkeypatch.setattr(desk_yes, "_soon", lambda _fn: None)
    mail_res = desk_yes.draft_mail(Mail("Hi", "Body"), "Alice", "")
    assert mail_res.status == "ok"
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    # WebDesk.close_new_tabs handles _ForegroundDeclined without raising and restores focus when accepted.
    class TabUia(FakeUia):
        def tabs(self, _hwnd: int) -> list[Any]:
            return [SimpleNamespace(number=(1, 2), title="Tab", selected=False)]

        def select_tab(self, _hwnd: int, _num: tuple[int, ...]) -> bool:
            return True

    web_no = WebDesk(
        FakeGuard(),
        TabUia({CHROME.hwnd: ()}),  # type: ignore[arg-type] - test fake
        Policy("run macro"),
        FakeUi(answer=False),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg3.json"),
    )
    web_no._own_tabs.add((1, 2))
    web_no.close_new_tabs(frozenset())
    assert web_no._fg_to_restore is None

    restored.clear()
    web_yes = WebDesk(
        FakeGuard(),
        TabUia({CHROME.hwnd: ()}),  # type: ignore[arg-type] - test fake
        Policy("run macro"),
        FakeUi(answer=True),  # type: ignore[arg-type] - test fake
        [],
        background=True,
        learned_foreground=background.ForegroundControlStore(tmp_path / "fg4.json"),
    )
    web_yes._own_tabs.add((1, 2))
    monkeypatch.setattr(web_yes, "_soon", lambda _fn: True)
    monkeypatch.setattr(web_yes._inputs, "press", lambda *_a: None)
    web_yes.close_new_tabs(frozenset())
    assert restored == [NOTEPAD.hwnd]
    assert web_yes._fg_to_restore is None


def test_webdesk_foreground_handoff_for_open_sheet_write_and_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """WebDesk.open_address, read_sheet, sheet_called, write_cell (first edit), and bridge steps ask and restore."""
    from openskydive import apps, webdesk
    from openskydive.browser_bridge import Link, Visit
    from openskydive.pages import Page
    from openskydive.sheets import Cell, SheetRef, Table
    from openskydive.webdesk import StepError, WebDesk

    current_fg = [NOTEPAD.hwnd]
    focus_log: list[tuple[int, int]] = []
    restored: list[int] = []
    opened_urls: list[str] = []

    def fake_focus(hwnd: int) -> bool:
        focus_log.append((hwnd, len(active_ui.questions)))
        current_fg[0] = hwnd
        return True

    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, CHROME])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): current_fg[0])
    monkeypatch.setattr(windows, "visible_instead_of", lambda hwnd, _own=frozenset(): hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "exists", lambda _hwnd: True)
    monkeypatch.setattr(windows, "describe", lambda hwnd: CHROME if hwnd == CHROME.hwnd else NOTEPAD)
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): windows.FocusState(hwnd=current_fg[0]))
    monkeypatch.setattr(windows, "focus", fake_focus)
    monkeypatch.setattr(
        windows,
        "restore_focus",
        lambda state, _own=frozenset(): restored.append(state.hwnd) or current_fg.__setitem__(0, state.hwnd) or True,
    )
    monkeypatch.setattr(
        apps,
        "open_url",
        lambda url: opened_urls.append(url) or active_uia.open_new_tab() or fake_focus(CHROME.hwnd) and None,
    )
    monkeypatch.setattr("openskydive.desktop.time.sleep", lambda _s: None)
    monkeypatch.setattr(webdesk.time, "sleep", lambda _s: None)

    sheet_ref = SheetRef("1234567890abcdefghij", "0")
    sheet_url = sheet_ref.address

    class WebUia(FakeUia):
        def __init__(self) -> None:
            super().__init__({CHROME.hwnd: ()})
            self.tab_selected = False
            self.next_tab = 2
            self.editor_text = ""
            self.current_cell = "A2"
            self.in_bar = False

        def open_new_tab(self) -> None:
            self.next_tab += 1
            self.tab_selected = True

        def tabs(self, _hwnd: int) -> list[Any]:
            selected_first = self.tab_selected and self.next_tab == 2
            tabs = [SimpleNamespace(number=(1, 2), title="Budget - Google Sheets", selected=selected_first)]
            if self.next_tab > 2:
                tabs.append(SimpleNamespace(number=(1, self.next_tab), title="Tab", selected=True))
            return tabs

        def select_tab(self, _hwnd: int, _num: tuple[int, ...]) -> bool:
            self.tab_selected = True
            return True

        def address(self, _hwnd: int) -> str:
            return sheet_url

        def page(self, _hwnd: int) -> Page:
            return Page("Example Page", ())

        def links(self, _hwnd: int) -> tuple[tuple[Element, ...], tuple[Rect, ...]]:
            return (), ()

        def grid(self, _hwnd: int) -> tuple[str, list[tuple[int, int, str, str]]] | None:
            return (
                "Budget - Google Sheets",
                [
                    (0, 0, "", ""),
                    (0, 1, "A", ""),
                    (0, 2, "B", ""),
                    (1, 0, "1", ""),
                    (1, 1, "Name", ""),
                    (1, 2, "Status", ""),
                    (2, 0, "2", ""),
                    (2, 1, "Alice", ""),
                    (2, 2, "", ""),
                ],
            )

        def focused(self) -> Element | None:
            if self.in_bar:
                return Element(
                    1,
                    "Edit",
                    "Address",
                    Rect(0, 0, 100, 30),
                    CHROME.hwnd,
                    value="https://docs.google.com",
                    value_complete=True,
                )
            value = "Alice" if self.current_cell == "A2" else self.editor_text
            return Element(
                2, "Edit", self.current_cell, Rect(0, 0, 100, 30), CHROME.hwnd, value=value, value_complete=True
            )

        def set_value(self, _el: Element, text: str) -> bool:
            if "range=" in text:
                self.current_cell = text.rsplit("range=", 1)[-1]
                self.in_bar = False
            return True

    def make_web(*, answer: bool) -> tuple[WebDesk, FakeUi, WebUia]:
        ui = FakeUi(answer=answer)
        uia = WebUia()
        desk = WebDesk(
            FakeGuard(),
            uia,  # type: ignore[arg-type] - test fake
            Policy("open https://example.com and fill Budget"),
            ui,  # type: ignore[arg-type] - test fake
            [],
            background=True,
            learned_foreground=background.ForegroundControlStore(tmp_path / f"fg_{answer}.json"),
        )
        return desk, ui, uia

    # 1. Declining foreground stops open_address, read_sheet, sheet_called, and write_cell before focus or launch.
    desk_no, ui_no, uia_no = make_web(answer=False)
    active_ui, active_uia = ui_no, uia_no
    with pytest.raises(StepError, match="did not agree") as exc_open:
        desk_no.open_address("https://example.com")
    assert exc_open.value.fatal
    with pytest.raises(StepError, match="did not agree") as exc_sheet:
        desk_no.read_sheet(sheet_ref)
    assert exc_sheet.value.fatal
    with pytest.raises(StepError, match="did not agree") as exc_called:
        desk_no.sheet_called("Budget")
    assert exc_called.value.fatal
    table = Table("Budget", {1: {"A": Cell("Name"), "B": Cell("Status")}, 2: {"A": Cell("Alice"), "B": Cell("")}})
    monkeypatch.setattr(desk_no._policy, "fill_cell", lambda *_a, **_kw: Verdict(Tier.RUN, ""))
    with pytest.raises(StepError, match="did not agree") as exc_write:
        desk_no.write_cell(sheet_ref, table, 2, "B", "Done", column="Status", counted=False)
    assert exc_write.value.fatal
    assert len(ui_no.questions) == 4
    assert all(q.text == background.FOREGROUND_QUESTION for q in ui_no.questions)
    assert opened_urls == []
    assert focus_log == []
    assert current_fg[0] == NOTEPAD.hwnd

    # 2. Accepting foreground asks before focusing Chrome and restores Notepad after each WebDesk flow.
    desk_yes, ui_yes, uia_yes = make_web(answer=True)
    active_ui, active_uia = ui_yes, uia_yes

    def fake_press(keys: Any, _fg: int, _since: float) -> None:
        text = "+".join(keys) if isinstance(keys, tuple) else str(keys)
        if "ctrl+l" in text:
            uia_yes.in_bar = True
        elif "f2" in text:
            uia_yes.in_bar = False
        elif "delete" in text:
            uia_yes.editor_text = ""

    def fake_type(text: str, _fg: int, _since: float) -> None:
        uia_yes.editor_text = text

    monkeypatch.setattr(desk_yes._inputs, "press", fake_press)
    monkeypatch.setattr(desk_yes._inputs, "type_text", fake_type)

    # open_address
    assert desk_yes.open_address("https://example.com") == "Example Page"
    assert len(ui_yes.questions) == 1
    assert focus_log and all(q > 0 for _, q in focus_log)
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    # sheet_called
    restored.clear()
    focus_log.clear()
    q_before = len(ui_yes.questions)
    assert desk_yes.sheet_called("Budget") == sheet_ref
    assert len(ui_yes.questions) == q_before + 1
    assert focus_log == [(CHROME.hwnd, q_before + 1)]
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    # read_sheet (asks once even though close_new_tabs runs in finally)
    restored.clear()
    focus_log.clear()
    q_before = len(ui_yes.questions)
    read_tbl = desk_yes.read_sheet(sheet_ref)
    assert read_tbl.title == "Budget"
    assert len(ui_yes.questions) == q_before + 1
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    # write_cell first edit (ref not in _editors): captures NOTEPAD before _show_editor -> _open_page focuses Chrome
    restored.clear()
    focus_log.clear()
    q_before = len(ui_yes.questions)
    desk_yes.write_cell(sheet_ref, table, 2, "B", "Done", column="Status", counted=False)
    asked_fg = [q for q in ui_yes.questions[q_before:] if q.text == background.FOREGROUND_QUESTION]
    assert len(asked_fg) == 1
    assert focus_log and all(q == len(ui_yes.questions) for _, q in focus_log)
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    # 3. Bridge flows (_open_through, page_values, _click_through) ask before focusing bridge window and restore.
    bridge_pid = 999
    bridge_win = window("OpenSkyDive Browser", "firefox.exe", hwnd=505, pid=bridge_pid, rect=Rect(100, 100, 900, 700))
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [NOTEPAD, bridge_win])
    monkeypatch.setattr(windows, "describe", lambda hwnd: bridge_win if hwnd == bridge_win.hwnd else NOTEPAD)

    class MiniBridge:
        pid = bridge_pid
        alive = True

        def open(self, url: str, _check: Any) -> Visit:
            return Visit("t1", url, 200, "Bridge Title")

        def text(self, _ctx: str) -> str:
            return "Body"

        def title(self, _ctx: str) -> str:
            return "Bridge Title"

        def address(self, _ctx: str) -> str:
            return "https://example.com"

        def links(self, _ctx: str) -> list[Link]:
            return [Link("r1", "Result", "https://example.com/item", main=True)]

        def click(self, ctx: str, _link: Link, _check: Any) -> Visit:
            return Visit(ctx, "https://example.com/item", 200, "Item")

        def close(self, _ctx: str) -> None:
            return None

    bridge_no, ui_bno, uia_bno = make_web(answer=False)
    active_ui, active_uia = ui_bno, uia_bno
    bridge_no.use_bridge(lambda: MiniBridge(), lambda _m: None)  # type: ignore[arg-type, return-value]
    focus_log.clear()
    with pytest.raises(StepError, match="did not agree"):
        bridge_no.open_address("https://example.com")
    assert focus_log == []

    bridge_yes, ui_byes, uia_byes = make_web(answer=True)
    active_ui, active_uia = ui_byes, uia_byes
    bridge_yes.use_bridge(lambda: MiniBridge(), lambda _m: None)  # type: ignore[arg-type, return-value]
    restored.clear()
    focus_log.clear()
    assert bridge_yes.open_address("https://example.com") == "Bridge Title"
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    restored.clear()
    assert bridge_yes.page_values()["page.title"] == "Bridge Title"
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd

    restored.clear()
    assert bridge_yes.click_result() == "Result"
    assert restored == [NOTEPAD.hwnd]
    assert current_fg[0] == NOTEPAD.hwnd
