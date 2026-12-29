"""CR12: Preview, Guide, the scope and the pointer ring, tested with fakes only.

The desktop in these tests is the real :class:`openskydive.desktop.Desktop`, but its windows, screens, UI Automation and
mouse and keyboard are stand-ins that fail the test at once if anything would be sent, invoked or changed. Nothing here
reaches the real desktop, the real screen or the network.
"""

from __future__ import annotations

import importlib.util
import inspect
import itertools
import json
import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import LEFT, MAIN, TWO_SCREENS, element, window
from openskydive import apps, doctor, files, inputs, language, modes, scope, theme
from openskydive import desktop as desktop_module
from openskydive import webdesk as webdesk_module
from openskydive.agent import Agent, Result
from openskydive.audit import Audit
from openskydive.cli import ConsoleInterface, parser
from openskydive.config import SPEED_PROFILES, Config
from openskydive.desktop import Desktop, EffectStatus, NeedsFreshLookError, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.guard import GuardDead, Stopped
from openskydive.modes import Marker, Planned, Preview, Target, refind, replay
from openskydive.planner import Situation
from openskydive.policy import Policy
from openskydive.recent import Recent
from openskydive.scope import Scope
from openskydive.session import Session, _Recorded
from openskydive.state import Snapshot
from openskydive.tools import Call, Choices
from openskydive.uia import UiaError
from openskydive.waiver import Waiver
from openskydive.webdesk import StepError, WebDesk

INSTALLED = [
    apps.App("Paint", r"C:\Windows\System32\mspaint.exe"),
    apps.App("Excel", r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE"),
]
NOTEPAD = window("notes.txt - Notepad", "notepad.exe", hwnd=100, rect=Rect(100, 100, 900, 700))
EXCEL = window("Budget.xlsx - Excel", "EXCEL.EXE", hwnd=10, rect=Rect(100, 100, 1200, 900))
CHROME = window("News - Google Chrome", "chrome.exe", hwnd=12, rect=Rect(200, 150, 1500, 1000))
ON_LEFT = window("todo.txt - Notepad", "notepad.exe", hwnd=11, rect=Rect(-1800, 100, -900, 800))
BANK = window("Accounts - Online banking - Google Chrome", "chrome.exe", hwnd=13, rect=Rect(300, 200, 1400, 900))
SAVE = element("Button", "Save", id=1, rect=Rect(120, 120, 220, 150))
NAME = element("Edit", "File name", id=2, rect=Rect(300, 120, 600, 150), focused=True)
DELETE = element("Button", "Delete", id=3, rect=Rect(700, 120, 800, 150))
EXCEL_ONLY = Scope("program", "excel.exe", "Excel")
LEFT_ONLY = Scope("screen", LEFT.device, "the left screen")
DONE = Outcome("ok", "done", effect=EffectStatus.OBSERVED)


def click(number: int) -> Call:
    return Call("click", {"element": number, "kind": "left"})


def write(number: int, text: str) -> Call:
    return Call("write", {"element": number, "text": text, "mode": "replace"})


def done(message: str = "Done.") -> Call:
    return Call("done", {"message": message})


# --- checking across screens (a live report: a step on the second screen went on being repeated) -------------------


class _CapturingDecider:
    """Records what the finish check is shown."""

    def __init__(self) -> None:
        self.windows: list[str] = []

    def finished(self, goal: str, history: list[str], windows: list[str], elements: list[str]) -> float:
        self.windows = windows
        return 0.5


def test_the_finish_check_sees_a_window_on_another_screen() -> None:
    from openskydive.agent import Agent
    from openskydive.state import Snapshot

    many = [window(f"Window {i} - Notes", "notepad.exe", hwnd=200 + i, rect=Rect(100, 100, 900, 700)) for i in range(8)]
    seen = Snapshot(TWO_SCREENS, (*many, ON_LEFT), None, (), 0, (), ())
    decider = _CapturingDecider()
    agent = Agent.__new__(Agent)
    agent._decider = decider
    agent._background = False
    agent._hidden = None
    agent._finished("open the todo", [], seen)
    assert any("todo" in line.casefold() for line in decider.windows)


class _GrounderOnLeft:
    """Finds a spot only on the left screen, as a target opened there."""

    def __init__(self) -> None:
        self.regions: list[Rect] = []

    def find(self, region: Rect, what: str, mask: object) -> Point | None:
        self.regions.append(region)
        return Point(-1000, 500) if region == LEFT.rect else None


def test_sight_checks_look_at_every_screen() -> None:
    from openskydive.desktop import Desktop

    desk = Desktop.__new__(Desktop)
    desk._scope = None
    grounder = _GrounderOnLeft()
    desk._grounder = grounder
    desk._sensitive_rects = lambda _seen: ()
    seen = Snapshot(TWO_SCREENS, (ON_LEFT,), None, (), 0, (), ())
    assert desk.spot_by_sight("the todo window", seen) == Point(-1000, 500)
    assert MAIN.rect in grounder.regions and LEFT.rect in grounder.regions


# --- fakes ------------------------------------------------------------------------------------------------------------


class ScriptedPlanner:
    """Returns the given calls one after another, then the last one forever."""

    def __init__(self, *calls: Call) -> None:
        self.calls = itertools.chain(calls, itertools.repeat(calls[-1]))
        self.situations: list[Situation] = []

    def next_action(self, situation: Situation) -> Call:
        self.situations.append(situation)
        return next(self.calls)

    def answer(self, question: str) -> str:
        return f"answer to {question}"


class Calm:
    """A guard whose user never touches anything; with ``stop_after`` it stops the task after so many checks."""

    def __init__(self, stop_after: int | None = None) -> None:
        self.checks = 0
        self.stop_after = stop_after

    def check_running(self) -> None:
        self.checks += 1
        if self.stop_after is not None and self.checks > self.stop_after:
            raise Stopped("stopped by the user")

    def check(self, _since: float) -> None:
        self.check_running()

    def wait_idle(self, quiet: float = 0.4, on_wait=None) -> float:
        return time.perf_counter()

    def clear_stop(self, _before=None) -> None: ...


class Board:
    """The interface: notes marks, pointer rings and questions, and answers every question the same way."""

    def __init__(self, answer: bool = True, events: list | None = None, hold_for: float = 0.0) -> None:
        self.asked: list[Question] = []
        self.marks: list[tuple[Rect, str, str, float]] = []
        self.mark_times: list[float] = []
        self.cleared = 0
        self.pointed: list[tuple[Point, float]] = []
        self.answer = answer
        self.events = [] if events is None else events
        self.hold_for = hold_for
        self.on_mark = lambda _count: None

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self.answer

    def highlight(self, *_args: object) -> None: ...

    def waiting(self, why: str = "") -> None: ...

    def resumed(self) -> None: ...

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        self.marks.append((rect, style, label, seconds))
        self.mark_times.append(time.monotonic())
        self.on_mark(len(self.marks))

    def clear_annotations(self) -> None:
        self.cleared += 1

    def show_numbers(self, _rects: object) -> None: ...

    def point(self, at: Point, hold: float) -> float:
        self.pointed.append((at, hold))
        self.events.append(("point", at))
        return self.hold_for


class NoInput:
    """Mouse and keyboard that fail the test at once if anything would be sent."""

    def release_kept(self) -> bool:
        return True

    def __getattr__(self, name: str):
        raise AssertionError(f"input would have been sent: {name}")


class SendInputFails:
    """Stands in for user32 in the input module: any call fails the test, SendInput above all."""

    def __getattr__(self, name: str):
        raise AssertionError(f"user32.{name} was called")


class ReadOnlyUia:
    """UI Automation that reads a prepared window and fails the test on any pattern call (Invoke, Value, Toggle...)."""

    def __init__(self, elements=(), focused=None) -> None:
        self.elements = tuple(elements)
        self.focused_now = focused
        # What a control reads as now, by its number, when it differs from the snapshot; ``None`` means it is gone.
        self.changed: dict[int, object] = {}

    def snapshot(self, _hwnd: int, _popups: object, _goal: str, beyond: bool = True):
        return self.elements, len(self.elements)

    def focused(self):
        return self.focused_now

    def live(self, found):
        now = self.changed.get(found.id, found)
        if now is None:
            raise UiaError("the control is no longer available")
        return now

    def at_point(self, _point: Point, _hwnd: int) -> None:
        return None

    def hits(self, _found, _point: Point) -> bool:
        return True

    def __getattr__(self, name: str):
        raise AssertionError(f"a UI Automation pattern was used: {name}")


class ActingUia(ReadOnlyUia):
    """UI Automation that notes the one pattern call that carrying out a click on a button needs."""

    def __init__(self, elements, events: list) -> None:
        super().__init__(elements)
        self.events = events

    def activate(self, found) -> bool:
        self.events.append(("activate", found.name))
        return True


class Windows:
    """Window functions over a fixed desktop that fail the test on any change (focus, move, arrange, close)."""

    def __init__(self, listed, front: int) -> None:
        self.listed = list(listed)
        self.front = front

    def list_windows(self, _own=frozenset()):
        return list(self.listed)

    def foreground(self, _own=frozenset()) -> int:
        return self.front

    def popups_of(self, _window, _own=frozenset()) -> list[int]:
        return []

    def rect_of(self, hwnd: int) -> Rect:
        return next(w.rect for w in self.listed if w.hwnd == hwnd)

    def windows_is_asking(self, _own=frozenset()) -> bool:
        return False

    def __getattr__(self, name: str):
        raise AssertionError(f"a window would have been changed: {name}")


class Screens:
    """Screens that report the test layout; reading the real screen would fail the test."""

    def read_layout(self):
        return TWO_SCREENS

    def __getattr__(self, name: str):
        raise AssertionError(f"the real screen would have been read: {name}")


class FixedGrounder:
    """A vision model that always points at the same spot."""

    def __init__(self, point: Point) -> None:
        self.point = point

    def find(self, _region: Rect, _what: str, _mask: object = ()) -> Point:
        return self.point


def _refuse(what: str):
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(f"Windows would have been asked to {what}")

    return refuse


def fake_world(monkeypatch: pytest.MonkeyPatch, listed, front: int) -> Windows:
    """Put stand-ins for windows, screens, starting programs and SendInput in place, all of which can only read."""
    world = Windows(listed, front)
    monkeypatch.setattr(desktop_module, "windows", world)
    monkeypatch.setattr(desktop_module, "screens", Screens())
    monkeypatch.setattr(
        desktop_module,
        "win32",
        SimpleNamespace(
            window_text=lambda hwnd: f"window {hwnd}",
            wake_accessibility=lambda _hwnd: False,
            capture_blocked=lambda _hwnd: False,
        ),
    )
    monkeypatch.setattr(desktop_module.apps, "launch", _refuse("start a program"))
    monkeypatch.setattr(desktop_module.apps, "open_url", _refuse("open an address"))
    monkeypatch.setattr(inputs, "user32", SendInputFails())
    return world


def still_desktop(
    monkeypatch: pytest.MonkeyPatch,
    elements=(SAVE, NAME),
    listed=(NOTEPAD,),
    front: int = NOTEPAD.hwnd,
    said: str = "",
    ui: Board | None = None,
    grounder=None,
    limit: Scope | None = None,
    focused=None,
    kind: type[Desktop] = Desktop,
) -> tuple[Desktop, ReadOnlyUia, Windows]:
    """Build a real desktop over stand-ins that can only read: any input, pattern call or window change fails."""
    world = fake_world(monkeypatch, listed, front)
    uia = ReadOnlyUia(elements, focused)
    # arg-type: the stand-ins implement only the parts of the guard, accessibility and interface that are reached.
    desk = kind(Calm(), uia, Policy(said), ui or Board(), INSTALLED, grounder, scope=limit)  # type: ignore[arg-type]
    # assignment: mouse and keyboard are replaced before anything could be sent.
    desk._inputs = NoInput()  # type: ignore[assignment]
    return desk, uia, world


def acting_desktop(
    monkeypatch: pytest.MonkeyPatch, said: str, ui: Board, events: list, elements=(SAVE, NAME, DELETE), speed=None
) -> Desktop:
    """Build a real desktop that may carry out a click through UI Automation, noting it instead of sending input."""
    fake_world(monkeypatch, (NOTEPAD,), NOTEPAD.hwnd)
    uia = ActingUia(elements, events)
    # arg-type: as above, only the parts that are reached.
    desk = Desktop(Calm(), uia, Policy(said), ui, INSTALLED, speed=speed)  # type: ignore[arg-type]
    # assignment and method-assign: no real input, window or screen is touched; the click goes through ``activate``.
    desk._inputs = NoInput()  # type: ignore[assignment]
    desk._ready = lambda _window: 0.0  # type: ignore[method-assign]
    desk._pixels = lambda _window: None  # type: ignore[method-assign]
    desk._require_same_window = lambda _window: None  # type: ignore[method-assign]
    desk._verify = lambda *_args: Outcome("ok", "the window changed", effect=EffectStatus.OBSERVED)  # type: ignore[method-assign]
    return desk


def seen_with(*elements, active=NOTEPAD, others=()) -> Snapshot:
    return Snapshot(TWO_SCREENS, (active, *others), active, tuple(elements), len(elements))


# --- the spoken commands ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "kind", "mode", "part"),
    [
        ("Show me first how you would rename these files", "preview", "act", "rename these files"),
        ("show me first: open Paint", "preview", "act", "open Paint"),
        ("Show me how you'd turn on dark mode", "preview", "act", "turn on dark mode"),
        ("Where do I turn on dark mode?", "guide", "act", "turn on dark mode"),
        ("Guide me through adding a printer", "guide", "act", "adding a printer"),
        ("show me how to add a printer", "guide", "act", "add a printer"),
        ("preview mode", "mode", "preview", ""),
        ("switch to guide mode please", "mode", "guide", ""),
        ("back to act mode", "mode", "act", ""),
        ("stop guiding", "mode", "act", ""),
        ("go ahead", "go ahead", "act", ""),
        ("OK, do it", "go ahead", "act", ""),
        ("yes", "yes", "act", ""),
        ("no", "no", "act", ""),
        ("never mind", "drop", "act", ""),
        ("I'm stuck", "stuck", "act", ""),
        ("I can't find it", "stuck", "act", ""),
    ],
)
def test_the_mode_commands_are_understood(said: str, kind: str, mode: str, part: str) -> None:
    wish = modes.understand(said)
    assert wish is not None
    assert (wish.kind, wish.mode, wish.request) == (kind, mode, part)


@pytest.mark.parametrize("said", ["open Paint", "preview", "go to the guide website", "show me the numbers", ""])
def test_other_requests_are_no_mode_commands(said: str) -> None:
    assert modes.understand(said) is None


@pytest.mark.parametrize(
    ("said", "kind", "words"),
    [
        ("Only work in Excel", "program", "excel"),
        ("please just use the calculator app", "program", "calculator"),
        ("stay in this window", "program", "this"),
        ("Stay on this screen", "screen", "this"),
        ("only on the left screen", "screen", "left"),
        ("only use the laptop screen", "screen", "laptop"),
        ("You may use everything again", "everything", ""),
        ("lift the limit", "everything", ""),
    ],
)
def test_the_scope_commands_are_understood(said: str, kind: str, words: str) -> None:
    assert scope.understand(said) == scope.Wish(kind, words)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "said", ["open Excel", "only in Excel, add up column B and put the total in cell B20", "use the left arrow"]
)
def test_a_whole_request_is_no_scope_command(said: str) -> None:
    assert scope.understand(said) is None


@pytest.mark.parametrize(
    ("french", "english", "kind"),
    [
        ("Montre-moi d'abord comment ouvrir Paint", "show me first how you would open Paint", "preview"),
        ("Guide-moi pour ajouter une imprimante", "guide me through ajouter une imprimante", "guide"),
        ("Où est-ce que j'active le mode sombre ?", "where do i active le mode sombre", "guide"),
        ("Passe en mode aperçu", "preview mode", "mode"),
        ("mode guide", "guide mode", "mode"),
        ("Quitte le mode guide", "act mode", "mode"),
        ("Oui, vas-y", "go ahead", "go ahead"),
        ("Je suis bloqué", "i'm stuck", "stuck"),
    ],
)
def test_the_mode_commands_work_in_french(french: str, english: str, kind: str) -> None:
    translated = language.to_english(french)
    assert translated is not None and translated.code == "fr"
    assert translated.text == english
    wish = modes.understand(translated.text)
    assert wish is not None and wish.kind == kind


@pytest.mark.parametrize(
    ("french", "english"),
    [
        ("Travaille seulement dans Excel", "only work in Excel"),
        ("Reste sur cet écran", "stay on this screen"),
        ("Travaille uniquement sur l'écran de gauche", "only work on the left screen"),
        ("Tu peux tout utiliser", "you may use everything"),
    ],
)
def test_the_scope_commands_work_in_french(french: str, english: str) -> None:
    translated = language.to_english(french)
    assert translated is not None and translated.text == english
    assert scope.understand(translated.text) is not None


def test_the_fixed_answers_come_back_in_french() -> None:
    for text in (modes.PREVIEW_READY, modes.DROPPED, modes.NO_PREVIEW, *modes.MODE_SAID.values(), scope.LIFTED):
        assert language.reply(text, "fr") != text


# --- Preview: nothing is sent -----------------------------------------------------------------------------------------


def test_preview_sends_no_input_and_marks_every_step_on_its_target(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, said="save it as report 2026", ui=ui)
    planner = ScriptedPlanner(
        write(2, "report 2026"),
        click(1),
        Call("press", {"keys": "enter"}),
        Call("open_app", {"name": "paint"}),
        done("then: draw the chart in Paint"),
    )
    marker = Marker(desk, ui, "preview", Calm())
    told: list[str] = []
    result = Agent(planner, marker, Calm(), on_plan=told.append, mode="preview").run("save it as report 2026")
    assert result.end == "done"
    assert [p.text for p in marker.planned] == [
        'Type "report 2026" in "File name"',
        'Click "Save"',
        "Press Enter",
        "Open paint",
    ]
    assert ui.marks[0][:3] == (NAME.rect, "box", '1: "report 2026"')
    assert ui.marks[1][:3] == (SAVE.rect, "circle", "2")
    # Enter goes to the field that has the keyboard, so that is where the mark goes.
    assert ui.marks[2][:3] == (NAME.rect, "box", "3: Press Enter")
    assert len(ui.marks) == 3, "opening an app has nothing to mark on this screen"
    assert {mark[3] for mark in ui.marks} == {modes.PREVIEW_MARK_S}
    assert ui.asked == [] and ui.pointed == []
    assert told[0] == 'Showing step 1: Type "report 2026" in "File name"'
    assert modes.then_part(result.message) == "draw the chart in Paint"
    assert {step.mode for step in result.steps} == {"preview"}
    assert modes.PREVIEW_NOTE in planner.situations[0].prompt()


ALL_KINDS = [
    click(1),
    Call("click", {"element": 1, "kind": "double"}),
    write(2, "hello"),
    Call("press", {"keys": "ctrl+s"}),
    Call("scroll", {"direction": "down"}),
    Call("click_by_sight", {"what": "the green circle"}),
    Call("open_app", {"name": "paint"}),
    Call("open_url", {"url": "example.com"}),
    Call("switch_window", {"window": 2}),
    Call("move_window", {"window": 2, "screen": "left"}),
    Call("arrange_window", {"window": 2, "how": "close"}),
    Call("drag", {"start": "100,100", "end": "500,500"}),
    Call("sketch", {"what": "a house"}),
    Call("draw", {"shapes": "circle 500,500 100"}),
]


@pytest.mark.parametrize("mode", ["preview", "guide"])
@pytest.mark.parametrize("call", ALL_KINDS, ids=lambda call: f"{call.tool}-{call.args.get('kind', '')}")
def test_no_action_sends_input_in_preview_or_guide(monkeypatch: pytest.MonkeyPatch, mode: str, call: Call) -> None:
    """Every action the planner knows, shown on a desktop whose input, patterns and windows fail on any use."""
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, listed=(NOTEPAD, EXCEL), ui=ui, grounder=FixedGrounder(Point(400, 400)))
    # method-assign: the person uses the control at once, so Guide does not wait.
    glances = itertools.chain([("before",)], itertools.repeat(("after",)))
    desk.glance = lambda *_args: next(glances)  # type: ignore[method-assign]
    marker = Marker(desk, ui, mode, Calm())  # type: ignore[arg-type]
    outcome = marker.perform(call, desk.observe(""), "")
    assert outcome.status == "ok", outcome.text
    assert ui.asked == [] and ui.pointed == []
    assert [p.call for p in marker.planned] == [call]


def test_remembering_is_shown_in_a_preview_and_never_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    # assignment: a memory that fails the test if anything were saved.
    desk._memory = SimpleNamespace(add=_refuse("save a note"))  # type: ignore[assignment]
    note = Call("remember", {"note": "I like dark mode"})
    assert Marker(desk, ui, "preview", Calm()).perform(note, desk.observe(""), "").text == modes.PREVIEWED
    assert Marker(desk, ui, "guide", Calm()).perform(note, desk.observe(""), "").text == modes.GUIDE_SAVES_NOTHING


def test_a_preview_keeps_its_marks_and_lists_only_what_this_screen_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    marker = Marker(desk, ui, "preview", Calm())
    seen = desk.observe("")
    assert marker.perform(Call("clear_annotations", {}), seen, "").text == modes.PREVIEWED
    assert ui.cleared == 0
    assert marker.perform(click(1), seen, "").text == modes.PREVIEWED
    assert marker.perform(Call("click", {"element": 1, "kind": "left"}, "again"), seen, "").text == modes.ALREADY_SHOWN
    assert marker.perform(Call("open_app", {"name": "paint"}), seen, "").text == modes.PREVIEWED
    # The next step would need Paint's window, which a preview cannot show: it becomes "then: ...".
    assert marker.perform(click(2), seen, "").text == modes.NEEDS_NEW_WINDOW
    assert len(marker.planned) == 2


def test_the_agent_stops_a_preview_that_keeps_choosing_the_same_step() -> None:
    hands = SimpleNamespace(
        observe=lambda _goal: seen_with(SAVE),
        perform=lambda call, seen, goal: Outcome("ok", modes.PREVIEWED, effect=EffectStatus.OBSERVED),
        is_app=lambda _name: False,
    )
    result = Agent(ScriptedPlanner(click(1)), hands, Calm(), mode="preview").run("save it")
    assert result.end == "done"
    assert len(result.steps) == 2
    assert result.steps[1].outcome.text == modes.ALREADY_SHOWN


def test_the_marker_is_only_for_preview_and_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, _ = still_desktop(monkeypatch)
    with pytest.raises(ValueError, match="preview and guide"):
        Marker(desk, Board(), "act", Calm())


# --- Guide: the person clicks -----------------------------------------------------------------------------------------


OK_BUTTON = element("Button", "OK", id=4, rect=Rect(400, 400, 480, 430))


def test_guide_points_and_the_next_pointer_comes_within_two_seconds_of_the_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = Board()
    desk, uia, _ = still_desktop(monkeypatch, ui=ui)
    clicked: list[float] = []

    def person(count: int) -> None:
        # The person uses the control a moment after it is pointed at: a dialog with OK opens, then it closes.
        def use() -> None:
            if count == 1:
                uia.elements = (SAVE, NAME, OK_BUTTON)
                uia.focused_now = OK_BUTTON
            else:
                uia.elements = (SAVE, NAME)
                uia.focused_now = NAME
            clicked.append(time.monotonic())

        threading.Timer(0.15, use).start()

    ui.on_mark = person
    told: list[str] = []
    planner = ScriptedPlanner(click(1), click(4), done("The file is saved."))
    marker = Marker(desk, ui, "guide", Calm())
    result = Agent(planner, marker, Calm(), on_plan=told.append, mode="guide").run("save the file")
    assert (result.end, result.message) == ("done", "The file is saved.")
    assert [mark[:3] for mark in ui.marks] == [
        (SAVE.rect, "arrow", 'Click "Save"'),
        (OK_BUTTON.rect, "arrow", 'Click "OK"'),
    ]
    assert ui.mark_times[1] - clicked[0] < 2.0
    assert told[:2] == ['Your turn: Click "Save"', 'Your turn: Click "OK"']
    assert modes.GUIDE_NOTE in planner.situations[0].prompt()
    assert ui.asked == [] and ui.pointed == []
    assert ui.cleared >= 2, "each pointer goes once it was used"


def test_guide_waits_until_typing_has_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    # Letters arrive every 0.2 s for a second, then nothing changes.
    started = time.monotonic()
    desk.glance = lambda *_args: (min(5, int((time.monotonic() - started) / 0.2)),)  # type: ignore[method-assign]
    outcome = Marker(desk, ui, "guide", Calm()).perform(write(2, "hello"), desk.observe(""), "")
    assert outcome.text == modes.GUIDE_DID
    assert time.monotonic() - started >= 1.0 + modes.SETTLE_TYPING_S * 0.9


def test_guide_notices_a_button_that_changes_without_taking_the_keyboard(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ribbon button such as Bold rarely takes the keyboard; its own state tells that the person clicked it."""
    bold = element("Button", "Bold", id=5, rect=Rect(240, 120, 270, 150), on=False)
    ui = Board()
    desk, uia, _ = still_desktop(monkeypatch, elements=(bold, NAME), ui=ui, focused=NAME)

    def person(_count: int) -> None:
        threading.Timer(
            0.1, lambda: uia.changed.update({5: element("Button", "Bold", id=5, rect=bold.rect, on=True)})
        ).start()

    ui.on_mark = person
    outcome = Marker(desk, ui, "guide", Calm(), wait_s=3.0).perform(click(5), desk.observe(""), "")
    assert outcome.text == modes.GUIDE_DID


def test_guide_notices_a_control_that_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, uia, _ = still_desktop(monkeypatch, ui=ui, focused=NAME)
    ui.on_mark = lambda _count: threading.Timer(0.1, lambda: uia.changed.update({1: None})).start()
    outcome = Marker(desk, ui, "guide", Calm(), wait_s=3.0).perform(click(1), desk.observe(""), "")
    assert outcome.text == modes.GUIDE_DID
    assert desk.glance(SAVE)[-1] == "gone"


def test_guide_notices_scrolling_by_a_coarse_picture_of_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui, focused=NAME)
    page = {"top": 255}

    def capture(region: Rect):
        # A white page whose upper half turns dark once the person scrolls.
        picture = Image.new("L", (region.width, region.height), 255)
        picture.paste(page["top"], (0, 0, region.width, region.height // 2))
        return picture

    monkeypatch.setattr(desktop_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS, capture=capture))
    still = desk.glance(None, True)
    assert desk.glance(None, True) == still, "a still window gives the same picture"
    ui.on_mark = lambda _count: threading.Timer(0.1, lambda: page.update(top=20)).start()
    outcome = Marker(desk, ui, "guide", Calm(), wait_s=3.0).perform(
        Call("scroll", {"direction": "down"}), desk.observe(""), ""
    )
    assert outcome.text == modes.GUIDE_DID


def test_a_caret_does_not_count_as_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    desk, _, _ = still_desktop(monkeypatch, focused=NAME)
    blink = {"on": False}

    def capture(region: Rect):
        picture = Image.new("L", (region.width, region.height), 255)
        if blink["on"]:
            picture.paste(0, (400, 300, 402, 320))  # a caret, two pixels wide
        return picture

    monkeypatch.setattr(desktop_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS, capture=capture))
    off = desk.glance(None, True)
    blink["on"] = True
    assert desk.glance(None, True) == off


def test_guide_does_not_fail_when_the_window_cannot_be_pictured(monkeypatch: pytest.MonkeyPatch) -> None:
    """While Windows shows its secure desktop (UAC), no picture can be taken; that counts as a change, not an error."""
    from mss.exception import ScreenShotError

    desk, _, _ = still_desktop(monkeypatch, focused=NAME)

    def capture(_region: Rect):
        raise ScreenShotError("BitBlt failed")

    monkeypatch.setattr(desktop_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS, capture=capture))
    assert desk.glance(None, True)[-1] == b""


def test_im_stuck_points_again_from_the_screen_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, uia, _ = still_desktop(monkeypatch, ui=ui)
    stuck = threading.Event()

    def person(count: int) -> None:
        if count == 1:
            threading.Timer(0.1, stuck.set).start()
        else:

            def use() -> None:
                uia.focused_now = SAVE

            threading.Timer(0.1, use).start()

    ui.on_mark = person
    planner = ScriptedPlanner(click(1), click(1), done("Saved."))
    result = Agent(planner, Marker(desk, ui, "guide", Calm(), stuck), Calm(), mode="guide").run("save the file")
    assert result.end == "done"
    assert [mark[0] for mark in ui.marks] == [SAVE.rect, SAVE.rect]
    assert "stuck" in planner.situations[1].history[-1]


def test_guide_gives_up_when_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    marker = Marker(desk, ui, "guide", Calm(), wait_s=0.3)
    result = Agent(ScriptedPlanner(click(1)), marker, Calm(), mode="guide").run("save the file")
    assert (result.end, result.message) == ("fail", modes.GUIDE_IDLE)
    assert ui.cleared >= 1


def test_a_stop_ends_guide_while_it_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    marker = Marker(desk, ui, "guide", Calm(stop_after=3))
    result = Agent(ScriptedPlanner(click(1)), marker, Calm(), mode="guide").run("save the file")
    assert result.end == "stopped"
    assert ui.cleared >= 1


def test_guide_and_preview_answer_nothing_without_showing_it() -> None:
    """In Preview and Guide a question is meant to be shown on the screen; the router is not asked."""
    asked: list[str] = []
    decider = SimpleNamespace(route=lambda goal, titles: asked.append(goal), finished=lambda *a: asked.append("done"))
    hands = SimpleNamespace(
        observe=lambda _goal: seen_with(SAVE),
        perform=lambda call, seen, goal: Outcome("ok", modes.GUIDE_DID, effect=EffectStatus.OBSERVED),
        is_app=lambda _name: False,
    )
    planner = ScriptedPlanner(click(1), done("Here."))
    # arg-type: the stand-in decider would fail the test if it were asked anything.
    result = Agent(planner, hands, Calm(), decider, mode="guide").run("where do I save")  # type: ignore[arg-type]
    assert result.end == "done" and asked == []


# --- replaying a preview ----------------------------------------------------------------------------------------------


def planned(number: int, call: Call, element_=None, window_=NOTEPAD, text: str = "") -> Planned:
    target = Target(element_.type, element_.name, element_.rect) if element_ else None
    return Planned(number, call, text or f"step {number}", window_, target)


def test_a_control_is_found_again_by_name_and_place_after_the_window_moved() -> None:
    moved = window("notes.txt - Notepad", "notepad.exe", hwnd=100, rect=Rect(300, 300, 1100, 900))
    again = element("Button", "Save", id=7, rect=Rect(320, 320, 420, 350))
    assert refind(planned(1, click(1), SAVE), seen_with(again, active=moved)) == click(7)


def test_among_controls_of_the_same_name_the_nearest_to_where_it_was_is_taken() -> None:
    first = element("Button", "OK", id=1, rect=Rect(120, 120, 200, 150))
    second = element("Button", "OK", id=2, rect=Rect(700, 600, 780, 630))
    now_first = element("Button", "OK", id=5, rect=Rect(700, 600, 780, 630))
    now_second = element("Button", "OK", id=6, rect=Rect(125, 122, 205, 152))
    assert refind(planned(1, click(1), first), seen_with(now_first, now_second)) == click(6)
    assert refind(planned(1, click(2), second), seen_with(now_first, now_second)) == click(5)
    far = element("Button", "OK", id=8, rect=Rect(1500, 1000, 1580, 1030))
    assert refind(planned(1, click(1), first), seen_with(far, element("Button", "OK", id=9))) is not None
    assert refind(planned(1, click(1), first), seen_with(far, far)) is None


def test_a_step_whose_control_or_window_is_gone_cannot_be_found_again() -> None:
    assert refind(planned(1, click(1), SAVE), seen_with(NAME)) is None
    assert refind(planned(1, click(1), SAVE), seen_with(SAVE, active=EXCEL)) is None
    switch = Call("switch_window", {"window": 2})
    assert refind(planned(1, switch, window_=EXCEL), seen_with(SAVE, others=(EXCEL,))) == switch
    assert refind(planned(1, switch, window_=EXCEL), seen_with(SAVE, others=(CHROME,))) is None
    opening = Call("open_app", {"name": "paint"})
    assert refind(planned(1, opening, window_=None), seen_with(active=EXCEL)) == opening


class Replayer:
    """A desktop for :func:`replay` that shows a prepared screen per step and notes what it is asked to do."""

    def __init__(self, *screens: Snapshot, outcome: Outcome = DONE) -> None:
        self.screens = itertools.chain(screens, itertools.repeat(screens[-1]))
        self.performed: list[Call] = []
        self.outcome = outcome

    def observe(self, _goal: str) -> Snapshot:
        return next(self.screens)

    def perform(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        self.performed.append(call)
        return self.outcome


def preview_of(*steps: Planned, then: str = "") -> Preview:
    return Preview("save it", "save it", steps, then, time.monotonic())


def test_replay_stops_at_the_step_whose_target_is_gone_and_says_which() -> None:
    steps = (planned(1, write(2, "report"), NAME, text='Type "report" in "File name"'),
             planned(2, click(1), SAVE, text='Click "Save"'))  # fmt: skip
    desk = Replayer(seen_with(SAVE, NAME), seen_with(NAME))
    told: list[str] = []
    halt = replay(preview_of(*steps), desk, lambda *args: None, told.append, lambda: None)
    assert halt == modes.Halt(2, 'Step 2 (Click "Save") is not on the screen any more, so I stopped there.')
    assert desk.performed == [write(2, "report")]
    assert told == ['Step 1 of 2: Type "report" in "File name"']


def test_replay_stops_when_a_step_is_declined_or_fails() -> None:
    step = planned(1, click(1), SAVE, text='Click "Save"')
    declined = Replayer(
        seen_with(SAVE), outcome=Outcome("declined", "the user said no", effect=EffectStatus.NOT_DISPATCHED)
    )
    assert replay(preview_of(step), declined, lambda *a: None, lambda t: None, lambda: None) == modes.Halt(
        1, "Okay, I left it."
    )
    failed = Replayer(
        seen_with(SAVE), outcome=Outcome("failed", "it is greyed out", effect=EffectStatus.NOT_DISPATCHED)
    )
    halt = replay(preview_of(step), failed, lambda *a: None, lambda t: None, lambda: None)
    assert halt is not None and "greyed out" in halt.message


def test_replay_checks_for_a_stop_before_every_step() -> None:
    def stopped() -> None:
        raise Stopped("stopped by the user")

    desk = Replayer(seen_with(SAVE))
    with pytest.raises(Stopped):
        replay(preview_of(planned(1, click(1), SAVE)), desk, lambda *a: None, lambda t: None, stopped)
    assert desk.performed == []


def test_go_ahead_asks_the_same_question_as_a_normal_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agreeing to a preview is no yes to a step that asks: the desktop judges it again and asks again."""
    normal = Board(answer=False)
    desk, _, _ = still_desktop(monkeypatch, elements=(SAVE, DELETE), said="tidy up", ui=normal)
    assert desk.perform(click(3), desk.observe(""), "tidy up").status == "declined"
    later = Board(answer=False)
    desk, _, _ = still_desktop(monkeypatch, elements=(SAVE, DELETE), said="tidy up", ui=later)
    step = planned(1, click(3), DELETE, text='Click "Delete"')
    halt = replay(preview_of(step), desk, lambda *a: None, lambda t: None, lambda: None)
    assert halt == modes.Halt(1, "Okay, I left it.")
    assert [q.text for q in later.asked] == [q.text for q in normal.asked]
    assert len(later.asked) == 1


def test_go_ahead_carries_the_steps_out_with_the_pointer_before_each_click(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    ui = Board(events=events)
    desk = acting_desktop(monkeypatch, "save it", ui, events)
    halt = replay(preview_of(planned(1, click(1), SAVE)), desk, lambda *a: None, lambda t: None, lambda: None)
    assert halt is None
    assert events == [("point", SAVE.rect.center), ("activate", "Save")]
    assert ui.pointed == [(SAVE.rect.center, SPEED_PROFILES["balanced"].pointer_hold)]


# --- the pointer ring -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("speed", "hold"), [("deliberate", 0.4), ("balanced", 0.25), ("fast", 0.12)])
def test_the_pointer_rests_as_long_as_the_action_speed_says(
    monkeypatch: pytest.MonkeyPatch, speed: str, hold: float
) -> None:
    assert SPEED_PROFILES[speed].pointer_hold == hold
    events: list = []
    ui = Board(events=events)
    desk = acting_desktop(monkeypatch, "save it", ui, events, speed=SPEED_PROFILES[speed])
    assert desk.perform(click(1), desk.observe(""), "save it").status == "ok"
    assert ui.pointed == [(SAVE.rect.center, hold)]


def test_the_click_waits_while_the_ring_rests_and_a_stop_then_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    ui = Board(events=events, hold_for=0.3)
    desk = acting_desktop(monkeypatch, "save it", ui, events)
    started = time.perf_counter()
    assert desk.perform(click(1), desk.observe(""), "save it").status == "ok"
    assert time.perf_counter() - started >= 0.29
    events.clear()
    desk = acting_desktop(monkeypatch, "save it", ui, events)
    # assignment: a guard whose user presses the stop keys while the ring rests.
    desk._guard = Calm(stop_after=2)  # type: ignore[assignment]
    with pytest.raises(Stopped):
        desk.perform(click(1), desk.observe(""), "save it")
    assert ("activate", "Save") not in events


def test_the_ring_rests_once_on_a_spot_it_has_just_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, ui=ui)
    desk._point_at(Point(500, 500))
    desk._point_at(Point(510, 495))
    desk._point_at(Point(900, 500))
    assert [at for at, _ in ui.pointed] == [Point(500, 500), Point(900, 500)]


def test_a_click_by_sight_shows_the_ring_before_the_click(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    ui = Board(events=events)
    desk = acting_desktop(monkeypatch, "click the green circle", ui, events)
    spot = Point(400, 400)
    # assignment and method-assign: the vision model, the screen pictures and the hands are stand-ins.
    desk._grounder = FixedGrounder(spot)  # type: ignore[assignment]
    monkeypatch.setattr(
        desktop_module,
        "screens",
        SimpleNamespace(
            read_layout=lambda: TWO_SCREENS,
            marked_crop=lambda *_a, **_k: "crop",
            changed_fraction=lambda _a, _b: 0.0,
            capture=lambda _region: "picture",
        ),
    )
    desk._visible_region = lambda _seen: Rect(0, 0, 900, 700)  # type: ignore[method-assign]
    desk._require_hit = lambda _point, _window: None  # type: ignore[method-assign]
    desk._inputs = SimpleNamespace(click=lambda point, kind, layout, since: events.append(("click", point)))  # type: ignore[assignment]
    seen = desk.observe("")
    assert desk.perform(Call("click_by_sight", {"what": "the green circle"}), seen, "").status == "ok"
    assert events == [("point", spot), ("click", spot)]


def test_every_interface_can_show_the_ring_and_marks_that_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The desktop calls ``point`` before every click and Preview marks with ``seconds``; an interface without them
    would end a task with an error. The live evaluation's interface is checked too, as the type checker skips it."""
    from openskydive.app import App

    evals = Path(__file__).resolve().parents[1] / "evals" / "live_tasks.py"
    spec = importlib.util.spec_from_file_location("live_tasks_for_modes", evals)
    assert spec is not None and spec.loader is not None
    live_tasks = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, live_tasks)
    spec.loader.exec_module(live_tasks)
    for kind in (App, ConsoleInterface, live_tasks.Answering, Board):
        inspect.signature(kind.point).bind(None, Point(1, 2), 0.25)
        inspect.signature(kind.annotate).bind(None, Rect(0, 0, 9, 9), "box", "1", modes.PREVIEW_MARK_S)
    assert ConsoleInterface(assume_no=True).point(Point(1, 2), 0.25) == 0.0
    recorded = _Recorded(Board(), SimpleNamespace(confirmation=lambda *a, **k: None))  # type: ignore[arg-type]
    assert recorded.point(Point(1, 2), 0.25) == 0.0


def test_the_app_glides_the_ring_and_waits_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import app as app_module
    from openskydive.app import App

    app = object.__new__(App)
    glided: list[tuple[Point, str, float]] = []
    # assignment: the interface thread is this one, and the ring is a stand-in.
    app._relay = SimpleNamespace(now=SimpleNamespace(emit=lambda run: run()))  # type: ignore[assignment]
    app.pointer = SimpleNamespace(  # type: ignore[assignment]
        glide_to=lambda at, monitor, hold: glided.append((at, monitor.device, hold)) or hold + 0.18
    )
    monkeypatch.setattr(app_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS))
    assert app.point(Point(500, 400), 0.25) == pytest.approx(0.43)
    assert glided == [(Point(500, 400), MAIN.device, 0.25)]
    assert app.point(Point(5000, 5000), 0.25) == 0.0, "no ring and no wait where no screen is"


def test_the_app_keeps_preview_marks_as_long_as_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import app as app_module
    from openskydive.app import App
    from openskydive.hud import ANNOTATION_TTL_MS

    app = object.__new__(App)
    added: list[int] = []
    # assignment: the interface thread is this one, and the overlay is a stand-in.
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda run: run()))  # type: ignore[assignment]
    overlay = SimpleNamespace(add_annotation=lambda rect, style, label, monitor, ms: added.append(ms))
    app._overlay_on = lambda _monitor: overlay  # type: ignore[method-assign]
    monkeypatch.setattr(app_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS))
    app.annotate(SAVE.rect, "circle", "1", modes.PREVIEW_MARK_S)
    app.annotate(SAVE.rect, "circle", "1")
    assert added == [round(modes.PREVIEW_MARK_S * 1000), ANNOTATION_TTL_MS]


def qt_app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(["test", "-platform", "offscreen"])


@pytest.mark.parametrize("kind", ["PointerRing", "ScreenBorder", "AnnotationOverlay", "Outline", "Bar"])
def test_the_ring_the_frame_and_the_marks_stay_out_of_every_screenshot(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Capture exclusion: each window drawn over other apps asks Windows to leave it out of screen captures, so neither
    the models nor the checks before a click (which compare pictures) ever see the pointer ring."""
    from PySide6.QtGui import QShowEvent

    from openskydive import hud

    qt_app()
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(hud, "user32", SimpleNamespace(SetWindowDisplayAffinity=lambda h, a: calls.append((h, a))))
    shown = getattr(hud, kind)(theme.NIGHT)
    shown.showEvent(QShowEvent())
    assert calls == [(int(shown.winId()), 0x11)]  # WDA_EXCLUDEFROMCAPTURE


@pytest.mark.parametrize("kind", ["PointerRing", "ScreenBorder"])
def test_the_ring_and_the_frame_let_clicks_through_and_never_take_the_keyboard(kind: str) -> None:
    from PySide6.QtCore import Qt

    from openskydive import hud

    qt_app()
    flags = getattr(hud, kind)(theme.DAY).windowFlags()
    for flag in (
        Qt.WindowType.WindowTransparentForInput,
        Qt.WindowType.WindowDoesNotAcceptFocus,
        Qt.WindowType.WindowStaysOnTopHint,
    ):
        assert flags & flag


def test_the_ring_glides_onto_the_target_and_says_how_long_to_wait() -> None:
    from openskydive.hud import PointerRing

    qt_app()
    ring = PointerRing(theme.NIGHT)
    ring.still = False
    at = Point(300, 200)
    total = ring.glide_to(at, MAIN, 0.25)
    assert total == pytest.approx(theme.POINTER_GLIDE_S + 0.25)
    assert ring.isVisible()
    centre = ring.geometry().center()
    assert abs(centre.x() - at.x) <= 1 and abs(centre.y() - at.y) <= 1
    assert ring._linger.interval() == round((total + theme.POINTER_LINGER_S) * 1000)
    assert not ring.grab().isNull()
    ring.still = True
    assert ring.glide_to(Point(600, 300), MAIN, 0.25) == pytest.approx(0.25), "no motion when animations are off"
    ring.hide()


def test_the_frame_marks_the_screen_in_use() -> None:
    from openskydive.hud import ScreenBorder, _screen_of

    qt_app()
    border = ScreenBorder(theme.DAY)
    border.mark(MAIN)
    assert border.isVisible() and border.geometry() == _screen_of(MAIN).geometry()
    assert border.device == MAIN.device
    assert not border.grab().isNull()
    border.hide()


@pytest.mark.live
def test_the_ring_is_not_in_a_real_screenshot() -> None:
    """Live: show the ring in the middle of the main screen and capture that spot; it must look as it did without it.

    Shows a window on the real desktop and reads the real screen, so it only runs with ``-m live``.
    """
    from PySide6.QtWidgets import QApplication

    from openskydive import screens as real_screens
    from openskydive.hud import PointerRing

    qt = QApplication.instance() or QApplication([])
    layout = real_screens.read_layout()
    at = layout.main.rect.center
    region = layout.main.rect.around(at, 160, 160)
    before = real_screens.capture(region)
    ring = PointerRing(theme.NIGHT)
    ring.still = True
    ring.glide_to(at, layout.main, 1.0)
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        qt.processEvents()
    during = real_screens.capture(region)
    ring.hide()
    assert real_screens.changed_fraction(before, during) < 0.01


def test_the_ring_shows_on_light_and_dark_content() -> None:
    for palette in (theme.DAY, theme.NIGHT):
        assert theme.contrast(theme.HALO, "#000000") >= 3.0
        assert max(theme.contrast(palette.active, "#FFFFFF"), theme.contrast(theme.NIGHT.face, "#FFFFFF")) >= 3.0
        assert theme.contrast(palette.ink, palette.face) >= 4.5, "the badge on the bar"


def test_the_bar_shows_the_mode_and_the_scope() -> None:
    from openskydive.hud import Bar, Display

    qt_app()
    bar = Bar(theme.DAY)
    bar.set_badge("Preview · Only Excel")
    bar.show_display(Display("ready", "Here is what I would do. Say go ahead, or no.", '1. Click "Save"'))
    assert bar.badge.isVisible() and bar.badge.text() == "Preview · Only Excel"
    assert bar.accessibleName().startswith("Preview · Only Excel. ")
    bar.set_badge("")
    bar.show_display(Display("ready", "Ready"))
    assert not bar.badge.isVisible()
    bar.hide()


def test_the_scope_box_offers_every_program_and_screen_and_works_by_keyboard() -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDialog, QRadioButton

    from openskydive.panels import ScopeDialog

    qt = qt_app()
    offered = scope.choices([EXCEL, CHROME], TWO_SCREENS)
    # A name with "&" must not turn the next letter into a keyboard shortcut.
    offered.insert(2, Scope("program", "rd.exe", "R&D"))
    dialog = ScopeDialog(theme.NIGHT, offered, EXCEL_ONLY)
    dialog.show()
    dialog.activateWindow()
    qt.processEvents()
    choices = dialog.findChildren(QRadioButton)
    assert [c.text() for c in choices] == [
        "Everywhere", "Excel", "Google Chrome", "R&&D", "The left screen", "The main screen",
    ]  # fmt: skip
    assert all(c.height() >= 24 for c in choices), "each choice is a target of at least 24 px"
    assert dialog.chosen() == EXCEL_ONLY
    assert dialog.focusWidget() is choices[1]
    # The choices are one stop for Tab, the chosen one; the arrow keys move between them.
    assert choices[1].focusPolicy().value & Qt.FocusPolicy.TabFocus.value
    QTest.keyClick(choices[1], Qt.Key.Key_Down)
    assert dialog.chosen() == offered[1]
    choices[4].setChecked(True)
    assert dialog.chosen() == LEFT_ONLY
    choices[0].setChecked(True)
    assert dialog.chosen() is None
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert dialog.result() == QDialog.DialogCode.Rejected


# --- the scope --------------------------------------------------------------------------------------------------------


def test_a_program_scope_lists_only_its_windows_and_masks_the_others_in_front(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, _ = still_desktop(monkeypatch, listed=(CHROME, EXCEL, ON_LEFT), front=EXCEL.hwnd, limit=EXCEL_ONLY)
    seen = desk.observe("")
    assert seen.windows == (EXCEL,) and seen.active == EXCEL
    assert seen.covered == (CHROME.rect,)
    assert CHROME.rect in desk._sensitive_rects(seen)
    assert all("Chrome" not in line for line in seen.window_lines())


def test_with_the_front_window_outside_the_scope_nothing_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, _ = still_desktop(monkeypatch, listed=(CHROME, EXCEL), front=CHROME.hwnd, limit=EXCEL_ONLY)
    seen = desk.observe("")
    assert seen.windows == (EXCEL,) and seen.active is None and seen.elements == ()
    with pytest.raises(NeedsFreshLookError, match="no window of Excel"):
        desk._visible_region(seen)


def test_a_screen_scope_lists_only_the_windows_on_that_screen_and_crops_pictures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    across = window("Wide - Notepad", "notepad.exe", hwnd=30, rect=Rect(-1500, 100, 300, 800))
    desk, _, _ = still_desktop(monkeypatch, listed=(EXCEL, across, ON_LEFT), front=across.hwnd, limit=LEFT_ONLY)
    seen = desk.observe("")
    assert seen.windows == (across, ON_LEFT)
    assert desk._visible_region(seen) == Rect(-1500, 100, 0, 800)


def test_actions_outside_the_scope_are_refused_with_the_scope_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, _ = still_desktop(monkeypatch, listed=(EXCEL, CHROME), front=EXCEL.hwnd, limit=EXCEL_ONLY)
    stale = seen_with(SAVE, active=EXCEL, others=(CHROME,))
    sentence = "I am limited to Excel; say 'you may use everything' to lift it"
    for call in (Call("switch_window", {"window": 2}), Call("open_app", {"name": "paint"}),
                 Call("open_url", {"url": "https://example.com"})):  # fmt: skip
        outcome = desk.perform(call, stale, "")
        assert (outcome.status, outcome.refused, outcome.limit) == ("failed", True, sentence)
    assert desk._outside(Call("open_app", {"name": "excel"}), stale) is None, "starting Excel stays inside"
    assert desk._outside(click(1), stale) is None


def test_on_a_screen_scope_controls_and_moves_off_that_screen_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    across = window("Wide - Notepad", "notepad.exe", hwnd=30, rect=Rect(-1500, 100, 300, 800))
    desk, _, _ = still_desktop(monkeypatch, listed=(across,), front=across.hwnd, limit=LEFT_ONLY)
    on_left = element("Button", "Open", id=1, rect=Rect(-1400, 120, -1300, 150))
    on_main = element("Button", "Save", id=2, rect=Rect(100, 120, 200, 150))
    seen = seen_with(on_left, on_main, active=across)
    assert desk._outside(click(1), seen) is None
    assert desk._outside(click(2), seen) is not None
    assert desk._outside(Call("move_window", {"window": 1, "screen": "main"}), seen) is not None
    assert desk._outside(Call("move_window", {"window": 1, "screen": "left"}), seen) is None
    assert desk._outside(Call("open_app", {"name": "paint"}), seen) is None, "a new window is moved onto the screen"


def test_the_blocked_windows_check_comes_before_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    chrome_only = Scope("program", "chrome.exe", "Google Chrome")
    desk, _, _ = still_desktop(monkeypatch, listed=(BANK,), front=BANK.hwnd, limit=chrome_only)
    outcome = desk.perform(click(1), seen_with(SAVE, active=BANK), "")
    assert outcome.refused and outcome.limit == ""
    assert "bank" in outcome.text.casefold()


def test_the_scope_never_widens_what_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside the scope, a step that asks still asks."""
    ui = Board(answer=False)
    desk, _, _ = still_desktop(
        monkeypatch, elements=(DELETE,), listed=(EXCEL,), front=EXCEL.hwnd, ui=ui, limit=EXCEL_ONLY
    )
    assert desk.perform(click(3), desk.observe(""), "").status == "declined"
    assert len(ui.asked) == 1


def test_an_action_outside_the_scope_ends_the_task_with_the_sentence() -> None:
    limited = Outcome(
        "failed", "not allowed: ...", refused=True, limit=EXCEL_ONLY.refusal(), effect=EffectStatus.NOT_DISPATCHED
    )
    performed: list[Call] = []

    def perform(call: Call, _seen, _goal) -> Outcome:
        performed.append(call)
        return limited

    hands = SimpleNamespace(observe=lambda _goal: seen_with(SAVE), perform=perform, is_app=lambda _n: False)
    result = Agent(ScriptedPlanner(click(1), click(1)), hands, Calm()).run("open the mail")
    assert (result.end, result.message) == ("fail", "I am limited to Excel; say 'you may use everything' to lift it.")
    assert len(performed) == 1
    quick = Agent(ScriptedPlanner(done()), hands, Calm()).run("open paint")
    assert quick.end == "fail" or performed[-1].tool != "open_app"


def test_pages_and_mails_do_not_open_under_a_scope_to_another_program(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, _ = still_desktop(monkeypatch, listed=(EXCEL,), front=EXCEL.hwnd, limit=EXCEL_ONLY, kind=WebDesk)
    assert desk._opening_refused() is not None
    assert desk._opening_refused("excel.exe") is None
    with pytest.raises(StepError, match="limited to Excel"):
        desk.open_address("https://example.com")  # type: ignore[attr-defined]
    screen_desk, _, _ = still_desktop(monkeypatch, listed=(ON_LEFT,), front=ON_LEFT.hwnd, limit=LEFT_ONLY)
    assert screen_desk._opening_refused() is None


def test_preview_and_guide_marks_keep_to_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, listed=(EXCEL, CHROME), front=EXCEL.hwnd, ui=ui, limit=EXCEL_ONLY)
    stale = seen_with(SAVE, active=EXCEL, others=(CHROME,))
    outcome = Marker(desk, ui, "preview", Calm()).perform(Call("switch_window", {"window": 2}), stale, "")
    assert outcome.limit == EXCEL_ONLY.refusal()
    assert ui.marks == []


def test_a_scope_is_made_from_what_the_user_names() -> None:
    listed = [CHROME, EXCEL, window("Downloads", "explorer.exe", hwnd=40)]
    assert scope.for_program("excel", listed, INSTALLED) == EXCEL_ONLY
    assert scope.for_program("the google chrome", listed, INSTALLED) == Scope("program", "chrome.exe", "Google Chrome")
    assert scope.for_program("file explorer", listed, INSTALLED) == Scope("program", "explorer.exe", "File Explorer")
    assert scope.for_program("this", listed, INSTALLED, front=CHROME) == Scope("program", "chrome.exe", "Google Chrome")
    assert scope.for_program("paint", listed, INSTALLED) == Scope("program", "mspaint.exe", "Paint")
    assert scope.for_program("photoshop", listed, INSTALLED) is None
    assert scope.for_screen("left", TWO_SCREENS, None) == LEFT_ONLY
    assert scope.for_screen("this", TWO_SCREENS, ON_LEFT.rect) == LEFT_ONLY
    assert scope.for_screen("this", TWO_SCREENS, None) == Scope("screen", MAIN.device, "the main screen")
    assert scope.for_screen("purple", TWO_SCREENS, None) is None


def test_the_menu_offers_each_program_once_then_the_screens() -> None:
    offered = scope.choices([CHROME, EXCEL, BANK, ON_LEFT, NOTEPAD], TWO_SCREENS)
    assert [s.name for s in offered] == ["Excel", "Google Chrome", "Notepad", "the left screen", "the main screen"]


def test_what_the_scope_says() -> None:
    assert EXCEL_ONLY.refusal() == "I am limited to Excel; say 'you may use everything' to lift it"
    assert EXCEL_ONLY.badge() == "Only Excel"
    assert EXCEL_ONLY.told() == "I only work in Excel now. Say 'you may use everything' to lift it."
    assert LEFT_ONLY.told() == "I only work on the left screen now. Say 'you may use everything' to lift it."


# --- the session: commands, previews and "go ahead" -------------------------------------------------------------------


class Noting:
    """A step log that keeps what it is told in memory."""

    def __init__(self) -> None:
        self.steps: list = []
        self.results: list = []

    def step(self, step) -> None:
        self.steps.append(step)

    def result(self, result, _seconds: float) -> None:
        self.results.append(result)

    def confirmation(self, *_args: object, **_kwargs: object) -> None: ...


def bare_session(planner: ScriptedPlanner, make_desk) -> Session:
    """Build a session without models or files; ``make_desk(policy, interface)`` makes the hands of each request."""
    session = object.__new__(Session)
    session.config = Config()
    # assignment: stand-ins for the guard, the step log and the stores, none of which touches the owner's data.
    session.guard = Calm()  # type: ignore[assignment]
    session.audit = Noting()  # type: ignore[assignment]
    session.waiver = Waiver()
    session.recent = Recent()
    session.memory = SimpleNamespace(prompt_text=lambda: "")  # type: ignore[assignment]
    session.routines = SimpleNamespace(load=lambda: {"good night": ["minimize everything"]})  # type: ignore[assignment]
    session.macros = None
    session._planner = planner  # type: ignore[assignment]
    session._decider = None
    session._installed = INSTALLED
    session.stuck = threading.Event()
    session.hands = lambda kind, policy, interface: make_desk(policy, interface)  # type: ignore[method-assign]
    return session


def test_a_spoken_preview_waits_and_go_ahead_carries_it_out(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    ui = Board(events=events)
    made: list[str] = []

    def make_desk(policy: Policy, interface) -> Desktop:
        made.append("still" if not made else "acting")
        if len(made) == 1:
            desk, _, _ = still_desktop(monkeypatch, ui=interface)
            return desk
        return acting_desktop(monkeypatch, "save the file", interface, events)

    planner = ScriptedPlanner(click(1), done("Saved."))
    session = bare_session(planner, make_desk)
    result = session.run_task("Show me first how you would save the file", ui)
    assert (result.end, result.message, result.stays) == ("done", modes.PREVIEW_READY, True)
    assert result.detail == '1. Click "Save"'
    assert session.preview is not None and session.preview.goal == "save the file"
    assert events == [], "nothing was carried out yet"
    assert session.is_mode_command("go ahead") and session.answers_preview("yes")
    result = session.run_task("go ahead", ui)
    assert (result.end, result.message) == ("done", "Done: 1 step.")
    assert events == [("point", SAVE.rect.center), ("activate", "Save")]
    assert session.preview is None and ui.cleared >= 1
    assert [s.call for s in session.audit.steps] == [click(1), click(1)]  # type: ignore[attr-defined]


def test_no_drops_the_preview_and_its_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()

    def make_desk(policy: Policy, interface) -> Desktop:
        return still_desktop(monkeypatch, ui=interface)[0]

    session = bare_session(ScriptedPlanner(click(1), done()), make_desk)
    session.run_task("show me first how you would save the file", ui)
    cleared = ui.cleared
    result = session.run_task("No", ui)
    assert (result.end, result.message) == ("done", modes.DROPPED)
    assert session.preview is None and ui.cleared > cleared
    assert not session.answers_preview("no") and not session.is_mode_command("no")


def test_another_request_leaves_the_preview_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()

    def make_desk(policy: Policy, interface) -> Desktop:
        return still_desktop(monkeypatch, ui=interface)[0]

    session = bare_session(ScriptedPlanner(click(1), done()), make_desk)
    # method-assign: the windows and screens that a scope is made from.
    session._desktop_now = lambda: ([EXCEL, CHROME], EXCEL, TWO_SCREENS)  # type: ignore[method-assign]
    session.run_task("show me first how you would save the file", ui)
    result = session.run_task("only work in Excel", ui)
    assert result.message == EXCEL_ONLY.told()
    assert session.preview is None


def test_go_ahead_after_the_screen_changed_stops_at_the_missing_step(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desks = iter(
        [
            still_desktop(monkeypatch, ui=ui)[0],
            still_desktop(monkeypatch, elements=(NAME,), ui=ui)[0],
        ]
    )
    session = bare_session(ScriptedPlanner(click(1), done()), lambda policy, interface: next(desks))
    session.run_task("show me first how you would save the file", ui)
    result = session.run_task("go ahead", ui)
    assert (result.end, result.message) == (
        "fail",
        'Step 1 (Click "Save") is not on the screen any more, so I stopped there.',
    )


def test_an_old_preview_is_not_carried_out(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    session = bare_session(ScriptedPlanner(click(1), done()), lambda p, i: still_desktop(monkeypatch, ui=i)[0])
    session.run_task("show me first how you would save the file", ui)
    assert session.preview is not None
    session.preview = Preview("save", "save", session.preview.steps, "", time.monotonic() - modes.PREVIEW_KEEP_S - 1)
    assert session.run_task("go ahead", ui).message == modes.PREVIEW_OLD


def test_then_steps_are_planned_live_after_the_recorded_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list = []
    ui = Board(events=events)
    desks = iter([still_desktop(monkeypatch, ui=ui)[0], acting_desktop(monkeypatch, "save", ui, events)])
    planner = ScriptedPlanner(click(1), done("then: name the file in the dialog that opens"), done("Saved."))
    session = bare_session(planner, lambda policy, interface: next(desks))
    result = session.run_task("show me first how you would save the file", ui)
    assert "Then: name the file in the dialog that opens (planned once it is on the screen)" in result.detail
    result = session.run_task("go ahead", ui)
    assert (result.end, result.message) == ("done", "Saved.")
    assert any('click Button "Save"' in line for line in planner.situations[-1].history)
    assert modes.PREVIEW_NOTE not in planner.situations[-1].prompt(), "the rest is carried out, not shown"


def test_go_ahead_with_nothing_waiting_says_so() -> None:
    session = bare_session(ScriptedPlanner(done()), lambda p, i: None)
    assert session.run_task("go ahead", Board()).message == modes.NO_PREVIEW
    # A bare yes or no with nothing waiting stays an ordinary request.
    assert session._mode_command("yes", Board(), None, lambda t: None) is None
    assert session._mode_command("I'm stuck", Board(), None, lambda t: None) is None


def test_the_mode_lasts_for_the_session_and_shows_on_the_bar(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    session = bare_session(ScriptedPlanner(click(1), done()), lambda p, i: still_desktop(monkeypatch, ui=i)[0])
    assert session.badge() == ""
    assert session.run_task("preview mode", ui).message == modes.MODE_SAID["preview"]
    assert session.mode == "preview" and session.badge() == "Preview"
    result = session.run_task("save the file", ui)
    assert result.message == modes.PREVIEW_READY and session.preview is not None
    session.set_scope(EXCEL_ONLY)
    assert session.badge() == "Preview · Only Excel"
    assert session.run_task("act mode", ui).message == modes.MODE_SAID["act"]
    assert session.mode == "act"


def test_macros_and_routines_run_only_in_act_mode() -> None:
    session = bare_session(ScriptedPlanner(done()), lambda p, i: None)
    session.set_mode("guide")
    result = session.run_task("good night", Board())
    assert (result.end, result.message) == ("fail", "Macros and routines run only in Act mode. Say act mode first.")


def test_an_answer_or_a_correction_of_a_preview_is_previewed_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A one-off "show me first" that asks "which file?" must not carry out the request once the user answers."""
    ui = Board()
    planner = ScriptedPlanner(Call("ask", {"question": "Which file?"}), click(1), done())
    session = bare_session(planner, lambda policy, interface: still_desktop(monkeypatch, ui=interface)[0])
    asked = session.run_task("show me first how you would save the file", ui)
    assert (asked.end, asked.message) == ("ask", "Which file?")
    answer = 'save the file. (You asked: "Which file?" The user answered: "the report")'
    result = session.run_task(answer, ui, said="save the file the report")
    assert result.message == modes.PREVIEW_READY and session.preview is not None
    assert modes.PREVIEW_NOTE in planner.situations[-1].prompt()
    assert session.mode == "act", "the mode itself did not change"


def test_the_guide_cases_point_only_at_controls_that_are_on_their_screen() -> None:
    """The cases of ``evals/eval_guide.py``, ten in Windows Settings and Paint, must be answerable at all."""
    data = json.loads((Path(__file__).resolve().parents[1] / "evals" / "guide_cases.json").read_text("utf-8"))
    assert len(data["cases"]) == 10
    for case in data["cases"]:
        numbers = {int(line[1 : line.index("]")]) for line in case["elements"]}
        for tool, args in case["accept"]:
            assert tool in {"click", "write", "press"}, case["id"]
            assert "element" not in args or args["element"] in numbers, case["id"]


def test_the_scope_is_set_and_lifted_by_voice() -> None:
    session = bare_session(ScriptedPlanner(done()), lambda p, i: None)
    # method-assign: the windows and screens that a scope is made from.
    session._desktop_now = lambda: ([EXCEL, CHROME, ON_LEFT], ON_LEFT, TWO_SCREENS)  # type: ignore[method-assign]
    assert session.run_task("Only work in Excel", Board()).message == EXCEL_ONLY.told()
    assert session.scope == EXCEL_ONLY and session.badge() == "Only Excel"
    assert session.run_task("stay on this screen", Board()).message == LEFT_ONLY.told()
    assert session.scope == LEFT_ONLY
    assert session.run_task("you may use everything", Board()).message == scope.LIFTED
    assert session.scope is None
    assert session.run_task("you may use everything", Board()).message == scope.NOTHING_TO_LIFT
    failed = session.run_task("only work in photoshop", Board())
    assert (failed.end, session.scope) == ("fail", None)
    assert session.limit_to("excel").message == EXCEL_ONLY.told()


def test_every_desktop_of_the_session_keeps_to_the_scope() -> None:
    session = object.__new__(Session)
    session.config = Config()
    # assignment: only what making the hands reads.
    session.guard, session.audit, session.waiver = Calm(), Noting(), Waiver()  # type: ignore[assignment]
    session._uia, session._installed, session._grounder, session._decider = ReadOnlyUia(), [], None, None  # type: ignore[assignment]
    session.memory, session._composer, session.recent = None, None, Recent()  # type: ignore[assignment]
    session.set_scope(EXCEL_ONLY)
    assert Session.hands(session, Desktop, Policy(""), Board())._scope == EXCEL_ONLY  # type: ignore[arg-type]
    assert Session.hands(session, WebDesk, Policy(""), Board())._scope == EXCEL_ONLY  # type: ignore[arg-type]


# --- the app, the command line, the doctor, the settings and the step log ---------------------------------------------


def bare_app():
    from openskydive.app import App
    from openskydive.hud import Display

    app = object.__new__(App)
    stops: list[int] = []
    # assignment: stand-ins for the parts of the app that _request reads.
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1), stops=0)  # type: ignore[assignment]
    app._tasks = SimpleNamespace(submit=lambda *args: None)  # type: ignore[assignment]
    app._display = Display("acting", "Guide me through saving", 'Your turn: Click "Save"')
    shown: list = []
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._running, app._open_question, app._earlier, app._earlier_ended = 0, None, None, 0.0
    return app, stops, shown


def test_im_stuck_during_guide_plans_again_and_does_not_stop_it() -> None:
    app, stops, shown = bare_app()
    stuck = threading.Event()
    app.session = SimpleNamespace(macro_running=False, macros=None, guiding=True, stuck=stuck)  # type: ignore[assignment]
    app._running = 1
    app._request("I'm stuck")
    assert stuck.is_set() and stops == []
    assert shown[-1].detail == "Looking again"


def test_go_ahead_is_never_taken_as_the_answer_to_an_earlier_question() -> None:
    from openskydive.app import OpenQuestion
    from openskydive.steering import Earlier

    app, _, _ = bare_app()
    submitted: list = []
    app._tasks = SimpleNamespace(submit=lambda *args: submitted.append(args))  # type: ignore[assignment]
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False, macros=None, guiding=False, is_mode_command=lambda text: text == "go ahead"
    )
    before = Earlier("save the file", "save the file", "stopped")
    app._open_question = OpenQuestion(before, "Which folder?", time.monotonic())
    app._request("go ahead")
    assert (submitted[0][1].goal, submitted[0][1].said) == ("go ahead", "go ahead")


def test_the_menu_offers_the_mode_and_the_scope() -> None:
    from PySide6.QtWidgets import QMenu

    from openskydive.app import App

    qt_app()
    app = object.__new__(App)
    app.config = Config()
    app.session = SimpleNamespace(mode="guide", scope=EXCEL_ONLY, waiver=Waiver())  # type: ignore[assignment]
    menu = QMenu()
    app._add_menu_entries(menu)
    texts = [entry.text() for entry in menu.actions() if entry.text()]
    assert texts[:2] == ["Mode: Guide", "Scope: only Excel…"]
    mode_menu = next(entry.menu() for entry in menu.actions() if entry.objectName() == "mode")
    assert [(e.text(), e.isChecked()) for e in mode_menu.actions()] == [("Act", False), ("Preview", False),
                                                                        ("Guide", True)]  # fmt: skip


def test_the_command_line_can_preview_and_limit() -> None:
    args = parser().parse_args(["do", "--preview", "--only", "excel", "save the file"])
    assert (args.preview, args.only, args.goal) == (True, "excel", ["save the file"])
    plain = parser().parse_args(["do", "save the file"])
    assert (plain.preview, plain.only) == (False, "")


def test_the_doctor_checks_that_windows_can_hide_the_ring_from_screenshots() -> None:
    assert next(doctor.check_capture(26300)).level == "ok"
    assert next(doctor.check_capture(doctor.CAPTURE_EXCLUSION_BUILD)).level == "ok"
    old = next(doctor.check_capture(18363))
    assert old.level == "problem" and "pointer ring" in old.text


def test_the_step_log_tells_shown_steps_from_done_ones(tmp_path: Path) -> None:
    from openskydive.agent import Step

    log = Audit(tmp_path)
    log.step(Step(1, click(1), Outcome("ok", modes.PREVIEWED, effect=EffectStatus.OBSERVED), 1.0, 2.0, mode="preview"))
    log.step(Step(2, click(1), Outcome("ok", "done", effect=EffectStatus.OBSERVED), 1.0, 2.0))
    lines = [json.loads(line) for path in tmp_path.glob("*.jsonl") for line in path.read_text("utf-8").splitlines()]
    assert [line.get("mode") for line in lines] == ["preview", None]


def test_the_planner_hears_the_mode_after_the_goal() -> None:
    situation = Situation("save it", [], ["main"], [], [], Choices(), note=modes.GUIDE_NOTE)
    prompt = situation.prompt()
    assert prompt.index("Goal: save it") < prompt.index(modes.GUIDE_NOTE) < prompt.index("Done so far")
    assert modes.GUIDE_NOTE not in Situation("save it", [], ["main"], [], [], Choices()).prompt()


def test_instructions_read_as_a_person_would_do_them() -> None:
    seen = seen_with(SAVE, NAME, others=(EXCEL,))
    assert modes.instruction(Call("click", {"element": 1, "kind": "right"}), seen) == 'Right-click "Save"'
    assert modes.instruction(Call("press", {"keys": "ctrl+shift+s"}), seen) == "Press Ctrl+Shift+S"
    assert modes.instruction(Call("arrange_window", {"window": 2, "how": "left half"}), seen) == (
        'Snap "Budget.xlsx - Excel" to the left half'
    )
    unnamed = element("Button", "", id=9)
    assert modes.instruction(click(9), seen_with(unnamed)) == "Click the highlighted control"


# --- review fixes (CR12) ----------------------------------------------------------------------------------------------


def test_guide_points_again_when_a_lasting_action_is_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    desk, uia, _ = still_desktop(monkeypatch, elements=(SAVE, NAME), ui=ui)
    calls: list[Call] = []

    class RecordingMarker(Marker):
        def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
            calls.append(call)
            return super().perform(call, seen, goal)

    def after_mark(count: int) -> None:
        # User clicks into the field (changing focus so Guide moves on), then confirms; planner repeats write.
        uia.focused_now = NAME if count == 1 else SAVE

    ui.on_mark = after_mark
    marker = RecordingMarker(desk, ui, "guide", Calm(), wait_s=1.0)
    planner = ScriptedPlanner(write(2, "hello"), write(2, "hello"), done("Typed."))
    result = Agent(planner, marker, Calm(), mode="guide").run("write hello")
    assert result.end == "done"
    assert len(calls) == 2 and len(ui.marks) == 2


def test_open_file_keeps_to_the_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = tmp_path / "Documents"
    docs.mkdir()
    pdf = docs / "report.pdf"
    xlsx = docs / "budget.xlsx"
    pdf.write_bytes(b"x")
    xlsx.write_bytes(b"x")

    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(Path(path).name), raising=False)
    monkeypatch.setattr(files, "opener_of", lambda path: "msedge.exe" if path.suffix == ".pdf" else "excel.exe")

    session = object.__new__(Session)
    session.config = Config()
    session.guard = Calm()  # type: ignore[assignment]
    session.audit = Noting()  # type: ignore[assignment]
    session.waiver = Waiver()
    session.recent = Recent()
    session._folders = lambda: [docs]  # type: ignore[method-assign]
    session._finished = deque()
    session.file_index = files.FileIndex(lambda: [docs])
    session.set_scope(EXCEL_ONLY)

    refused = session.run_task("open report.pdf", Board())
    assert refused.end == "fail" and refused.message == f"{EXCEL_ONLY.refusal()}."
    assert opened == []

    allowed = session.run_task("open budget.xlsx", Board())
    assert allowed.end == "done" and opened == ["budget.xlsx"]

    # Under a screen scope, an opened window is moved onto the scoped screen.
    moved: list[tuple[int, str]] = []
    new_win = window("report.pdf - Edge", "msedge.exe", hwnd=99, rect=Rect(100, 100, 900, 700))
    world = fake_world(monkeypatch, [EXCEL], EXCEL.hwnd)
    world.focus = lambda _hwnd: True  # type: ignore[method-assign]
    world.describe = lambda hwnd: next(w for w in world.listed if w.hwnd == hwnd)  # type: ignore[method-assign]

    def move_to(hwnd: int, monitor, _layout) -> bool:
        moved.append((hwnd, monitor.device))
        return True

    world.move_to = move_to  # type: ignore[method-assign]
    monkeypatch.setattr(os, "startfile", lambda path: world.listed.append(new_win), raising=False)
    session.hands = lambda kind, policy, interface: kind(  # type: ignore[method-assign]
        Calm(), ReadOnlyUia(), policy, interface, INSTALLED, scope=session.scope
    )
    session.set_scope(LEFT_ONLY)
    on_screen = session.run_task("open report.pdf", Board())
    assert on_screen.end == "done"
    assert moved == [(new_win.hwnd, LEFT.device)]


def test_workflow_read_handles_scope_hiding_the_front_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive.workflow import Workflow

    desk, _, _ = still_desktop(monkeypatch, listed=(CHROME, EXCEL), front=CHROME.hwnd, limit=EXCEL_ONLY)
    assert desk.front_identity() == ("", "")
    outcome, page = desk.read_front()
    assert page is None and outcome.limit == EXCEL_ONLY.refusal()

    # Even if a Desk implementation raises NeedsFreshLookError, Workflow._work catches it cleanly.
    class FakeWriter:
        def split(self, _goal: str, _macros: object):
            from openskydive.errands import Errand

            return [Errand("read", {"site": "front", "about": ""})]

    class FakeHelper:
        name = "local"
        place = "this computer"

        def new_task(self) -> None: ...

        def problem(self) -> str:
            return ""

    class RaisingDesk:
        def read_front(self):
            raise NeedsFreshLookError("no window is active; switch to one first")

    wf = Workflow(FakeWriter(), Calm(), {}, {"local": FakeHelper()})  # type: ignore[arg-type]
    result = wf.run(
        "read the page and summarize it",
        "read the page and summarize it",
        RaisingDesk(),  # type: ignore[arg-type]
        lambda _g, _n: Result("done", "ok"),
        lambda _s: None,
        lambda _s: None,
    )
    assert result is not None and result.end == "fail" and "no window is active" in result.message.casefold()


def test_french_scope_phrases_with_articles_and_this_window() -> None:
    calc_en = window("Calculator", "calc.exe", hwnd=50)
    calc_fr = window("Calculatrice", "calc.exe", hwnd=51)
    translated = language.to_english("Travaille seulement dans la calculatrice")
    assert translated is not None
    wish = scope.understand(translated.text)
    assert wish is not None and wish.kind == "program"
    assert scope.for_program(wish.words, [calc_en], []) == Scope("program", "calc.exe", "Calculator")
    assert scope.for_program("la calculatrice", [calc_fr], []) == Scope("program", "calc.exe", "Calculatrice")

    here_tr = language.to_english("Reste seulement dans cette fenêtre")
    assert here_tr is not None and here_tr.text == "only work in this"
    here_wish = scope.understand(here_tr.text)
    assert here_wish is not None
    assert scope.for_program(here_wish.words, [CHROME], [], front=CHROME) == Scope(
        "program", "chrome.exe", "Google Chrome"
    )


def test_french_polite_rejection_drops_a_waiting_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    wish = modes.understand("Non, merci")
    assert wish is not None and wish.kind == "no"
    translated = language.to_english("Non, merci")
    assert translated is not None and translated.text == "no"

    ui = Board()
    session = bare_session(ScriptedPlanner(click(1), done()), lambda _p, i: still_desktop(monkeypatch, ui=i)[0])
    session.run_task("show me first how you would save the file", ui)
    assert session.answers_preview("Non, merci")
    result = session.run_task("Non, merci", ui)
    assert (result.end, result.message) == ("done", modes.DROPPED) and session.preview is None


def test_webdesk_all_tabs_and_sheet_called_respect_scope_and_sensitive_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desk, uia, world = still_desktop(
        monkeypatch, listed=(EXCEL, CHROME, BANK), front=EXCEL.hwnd, limit=EXCEL_ONLY, kind=WebDesk
    )
    monkeypatch.setattr(webdesk_module, "windows", world)
    monkeypatch.setattr(webdesk_module, "screens", Screens())
    focused: list[int] = []
    world.focus = lambda hwnd: focused.append(hwnd) or True  # type: ignore[method-assign]
    uia.tabs = lambda _hwnd: [SimpleNamespace(title="Sales - Google Sheets", number=(1,), selected=True)]  # type: ignore[method-assign]
    uia.select_tab = lambda _hwnd, _num: True  # type: ignore[method-assign]
    uia.address = lambda _hwnd: "https://docs.google.com/spreadsheets/d/abc123/edit"  # type: ignore[method-assign]

    assert isinstance(desk, WebDesk)
    assert desk.open_tabs() == frozenset()
    assert desk.sheet_called("Sales") is None
    assert focused == []

    # Under a Chrome scope, ordinary Chrome tabs are seen, while sensitive windows (BANK) are skipped.
    chrome_desk, chrome_uia, chrome_world = still_desktop(
        monkeypatch,
        listed=(CHROME, BANK),
        front=CHROME.hwnd,
        limit=Scope("program", "chrome.exe", "Google Chrome"),
        kind=WebDesk,
    )
    monkeypatch.setattr(webdesk_module, "windows", chrome_world)
    monkeypatch.setattr(webdesk_module, "screens", Screens())
    seen_tabs: list[int] = []
    chrome_uia.tabs = lambda hwnd: (  # type: ignore[method-assign]
        seen_tabs.append(hwnd) or [SimpleNamespace(title="Sales - Google Sheets", number=(1,), selected=True)]
    )
    assert isinstance(chrome_desk, WebDesk)
    chrome_desk.open_tabs()
    assert seen_tabs == [CHROME.hwnd]


def test_drag_and_annotate_refuse_elements_outside_a_screen_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    across = window("Wide - Notepad", "notepad.exe", hwnd=30, rect=Rect(-1500, 100, 300, 800))
    on_left = element("Button", "Open", id=1, rect=Rect(-1400, 120, -1300, 150))
    on_main = element("Button", "Save", id=2, rect=Rect(100, 120, 200, 150))
    desk, _, _ = still_desktop(
        monkeypatch, elements=(on_left, on_main), listed=(across,), front=across.hwnd, limit=LEFT_ONLY
    )
    seen = seen_with(on_left, on_main, active=across)

    drag_out = desk.perform(Call("drag", {"start": "Open", "end": "Save"}), seen, "")
    assert (drag_out.status, drag_out.refused, drag_out.limit) == ("failed", True, LEFT_ONLY.refusal())

    annotate_out = desk.perform(Call("annotate", {"target": "Save", "style": "box", "label": "here"}), seen, "")
    assert (annotate_out.status, annotate_out.refused, annotate_out.limit) == ("failed", True, LEFT_ONLY.refusal())

    annotate_in = desk.perform(Call("annotate", {"target": "Open", "style": "box", "label": "here"}), seen, "")
    assert annotate_in.status == "ok"


def test_webdesk_bridge_window_moves_into_screen_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge_win = window("OpenSkyDive Browser", "firefox.exe", hwnd=77, pid=777, rect=Rect(100, 100, 900, 700))
    desk, _, world = still_desktop(
        monkeypatch, listed=(bridge_win,), front=bridge_win.hwnd, limit=LEFT_ONLY, kind=WebDesk
    )
    monkeypatch.setattr(webdesk_module, "windows", world)
    monkeypatch.setattr(webdesk_module, "screens", Screens())
    moved: list[tuple[int, str]] = []
    world.focus = lambda _hwnd: True  # type: ignore[method-assign]
    world.describe = lambda hwnd: next(w for w in world.listed if w.hwnd == hwnd)  # type: ignore[method-assign]
    world.move_to = lambda hwnd, monitor, _layout: moved.append((hwnd, monitor.device)) or True  # type: ignore[method-assign]

    fake_bridge = SimpleNamespace(
        pid=777,
        alive=True,
        open=lambda _url, _check: SimpleNamespace(
            context="tab-1", url="https://example.com", status=200, title="Example"
        ),
        text=lambda _ctx: "Hello",
    )
    assert isinstance(desk, WebDesk)
    title = desk._open_through(fake_bridge, "https://example.com")  # type: ignore[arg-type]
    assert title == "Example"
    assert moved == [(bridge_win.hwnd, LEFT.device)]


def test_screen_scope_masks_overlapping_out_of_scope_windows_when_nothing_is_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Majority on MAIN so out of LEFT_ONLY scope, but extends onto LEFT (-200..0).
    straddling = window("Notes", "notepad.exe", hwnd=40, rect=Rect(-200, 100, 1200, 800))
    desk, _, _ = still_desktop(monkeypatch, listed=(straddling,), front=straddling.hwnd, limit=LEFT_ONLY)
    seen = desk.observe("")
    assert seen.active is None and seen.windows == ()
    assert straddling.rect in seen.covered
    assert straddling.rect in desk._sensitive_rects(seen)


def test_preview_and_guide_refuse_press_and_write_on_password_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    pw = element("Edit", "Password", id=4, rect=Rect(300, 200, 500, 230), focused=True, password=True)
    ui = Board()
    desk, _, _ = still_desktop(monkeypatch, elements=(pw,), ui=ui, focused=pw)
    seen = desk.observe("")

    press_out = Marker(desk, ui, "preview", Calm()).perform(Call("press", {"keys": "enter"}), seen, "")
    assert press_out.refused and ui.marks == []

    write_out = Marker(desk, ui, "guide", Calm()).perform(write(4, "secret"), seen, "")
    assert write_out.refused and ui.marks == []


def test_the_scope_menu_entry_escapes_ampersands() -> None:
    from PySide6.QtWidgets import QMenu

    from openskydive.app import App

    qt_app()
    app = object.__new__(App)
    app.config = Config()
    rd = Scope("program", "rd.exe", "R&D")
    app.session = SimpleNamespace(mode="act", scope=rd, waiver=Waiver())  # type: ignore[assignment]
    menu = QMenu()
    app._add_menu_entries(menu)
    texts = [entry.text() for entry in menu.actions() if entry.text()]
    assert "Scope: only R&&D…" in texts


def test_screen_scoped_open_file_catches_stopped_and_guard_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = tmp_path / "Documents"
    docs.mkdir()
    pdf = docs / "report.pdf"
    pdf.write_bytes(b"x")

    fake_world(monkeypatch, [EXCEL], EXCEL.hwnd)
    monkeypatch.setattr(os, "startfile", lambda _path: None, raising=False)

    def make_session(guard: object) -> Session:
        session = object.__new__(Session)
        session.config = Config()
        session.guard = guard  # type: ignore[assignment]
        session.audit = Noting()  # type: ignore[assignment]
        session.waiver = Waiver()
        session.recent = Recent()
        session._folders = lambda: [docs]  # type: ignore[method-assign]
        session.file_index = files.FileIndex(lambda: [docs])
        session.hands = lambda kind, policy, interface: kind(  # type: ignore[method-assign]
            guard, ReadOnlyUia(), policy, interface, INSTALLED, scope=session.scope
        )
        session.set_scope(LEFT_ONLY)
        return session

    stopped = make_session(Calm(stop_after=1)).run_task("open report.pdf", Board())
    assert (stopped.end, stopped.message) == ("stopped", "Stopped.")

    class DeadGuard(Calm):
        def check_running(self) -> None:
            self.checks += 1
            if self.checks > 1:
                raise GuardDead("the input guard stopped working")

    dead = make_session(DeadGuard()).run_task("open report.pdf", Board())
    assert dead.end == "fail" and dead.message == "I had to stop: the input guard stopped working."
