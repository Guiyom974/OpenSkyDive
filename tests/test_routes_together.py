"""The direct ways beside the rest: macro mode, saved routines, open questions, "undo that" and "stop".

What is carried out without the planner must not take words that belong to something else, and must count everywhere
the planner's work counts.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from openskydive.agent import Result, Step
from openskydive.app import App, OpenQuestion
from openskydive.desktop import EffectStatus, Outcome
from openskydive.everyday import Everyday
from openskydive.finder import Finder
from openskydive.guard import Stopped
from openskydive.macro_maker import Maker
from openskydive.macro_mode import MacroMode
from openskydive.macros import MacroStore, make
from openskydive.opening import Opener
from openskydive.own_lists import OwnLists
from openskydive.reminders import Reminders
from openskydive.tools import Call
from openskydive.webrequests import WebRequests
from openskydive.wishes import meant
from pretend_pc import PretendPC
from test_everyday_app import _busy, bar  # noqa: F401 - bar is a fixture
from test_everyday_requests import SPOTIFY, Desk, ask, desk, session  # noqa: F401 - fixtures
from test_reminders import _app
from test_work_request import _requests


@pytest.fixture
def pc() -> PretendPC:
    return PretendPC()


class _Drafts(Maker):
    """Writes down what it was asked to draft or to change."""

    def __init__(self) -> None:
        super().__init__(httpx.Client())
        self.drafted: list[str] = []

    def draft(self, text: str, name: str, table: Any = None) -> Any:
        self.drafted.append(text)
        return make({"name": name or "evening", "description": "", "inputs": [],
                     "steps": [{"do": "request", "text": "open Spotify"}]})  # fmt: skip


@pytest.fixture
def macros(session: Any, tmp_path: Any) -> MacroMode:  # noqa: F811
    """Put the real macro mode into the session."""
    session.macros = MacroMode(MacroStore(tmp_path / "macros"), _Drafts())
    return session.macros


# --- macro mode ------------------------------------------------------------------------------------------------------


def test_a_description_goes_to_macro_mode_word_for_word(session: Any, macros: MacroMode, desk: Desk, pc: Any) -> None:  # noqa: F811
    ask(session, "macro mode")
    assert macros.state == "describing"
    said = "open Spotify and set the volume to 30"
    ask(session, said)
    assert macros._maker.drafted == [said]  # type: ignore[attr-defined]
    assert desk.opened == [] and pc.speakers.percent == 40


def test_save_it_saves_the_macro_and_not_the_file_in_front(session: Any, macros: MacroMode) -> None:  # noqa: F811
    ask(session, "create a macro called evening that opens Spotify")
    assert macros.state == "reviewing"
    assert "Saved" in ask(session, "save it").message
    assert session.planned == [] and list(macros.store.load()) == ["evening"]


def test_everything_done_while_recording_is_a_step(session: Any, macros: MacroMode) -> None:  # noqa: F811
    ask(session, "record a macro called evening")
    assert macros.recording
    for said in ("open Notepad", "close this tab", "volume 20", "open Spotify and mute the sound", "write hello"):
        assert ask(session, said).end == "done"
    assert [item.request for item in macros._recorded] == [
        "open Notepad", "close this tab", "volume 20", "open Spotify and mute the sound", "write hello",
    ]  # fmt: skip
    assert "This is what I recorded" in ask(session, "stop recording").message


def test_the_words_of_a_recording_are_not_everyday_requests(session: Any, macros: MacroMode, pc: Any) -> None:  # noqa: F811
    ask(session, "record a macro called evening")
    ask(session, "volume 20")
    ask(session, "volume 60")
    ask(session, "forget the last step")
    assert [item.request for item in macros._recorded] == ["volume 20"]
    assert pc.speakers.percent == 60, "only the recording forgets it"


def test_a_step_of_a_macro_is_carried_out_like_a_request(session: Any, macros: MacroMode, pc: Any) -> None:  # noqa: F811
    asked: list[str] = []
    session.agent = lambda *_a, **_k: SimpleNamespace(run=lambda request: asked.append(request) or Result("done", "ok"))
    session.macro_tools = lambda: None
    macros.store.save(make({"name": "evening", "description": "", "inputs": [], "steps": [
        {"do": "request", "text": "set the volume to 15"}, {"do": "request", "text": "write hello"},
    ]}))  # fmt: skip
    assert ask(session, "run the evening macro").end == "done"
    assert pc.speakers.percent == 15 and asked == ["write hello"]


def test_what_a_sheet_says_is_never_an_everyday_request(session: Any, macros: MacroMode, pc: Any) -> None:  # noqa: F811
    """A cell with "mute the sound" in it is no word of the owner's: such a step stays with the planner's rules."""
    asked: list[str] = []
    session.agent = lambda *_a, **_k: SimpleNamespace(run=lambda request: asked.append(request) or Result("done", "ok"))
    session.macro_tools = lambda: None
    macros.store.save(make({"name": "evening", "description": "",
                            "inputs": [{"name": "text", "description": "what", "default": "mute the sound"}],
                            "steps": [{"do": "request", "text": "{text}"}]}))  # fmt: skip
    ask(session, "run the evening macro")
    assert asked == ["mute the sound"] and not pc.speakers.muted


# --- routines --------------------------------------------------------------------------------------------------------


def _routines(session: Any, **saved: list[str]) -> None:  # noqa: F811
    session.routines = SimpleNamespace(load=lambda: dict(saved))


def test_a_routine_does_each_part_as_if_it_was_said(session: Any, desk: Desk, pc: Any) -> None:  # noqa: F811
    _routines(session, morning=["set the volume to 20", "open Spotify", "write hello", "lock the computer"])
    seen: list[str] = []
    result = ask(session, "morning", on_step=lambda step: seen.append(step.call.tool))
    assert result.end == "done"
    assert pc.speakers.percent == 20 and desk.opened == ["Spotify"] and pc.did == ["lock"]
    assert [goal for goal, _ in session.planned] == ["write hello"]
    assert len(seen) == 3


def test_one_part_of_a_routine_may_have_several(session: Any, pc: Any) -> None:  # noqa: F811
    _routines(session, **{"good night": ["mute the sound and lock the computer"]})
    assert ask(session, "good night").end == "done"
    assert pc.speakers.muted and pc.did == ["lock"] and session.planned == []


def test_a_part_that_fails_ends_the_routine(session: Any, desk: Desk, pc: Any) -> None:  # noqa: F811
    _routines(session, morning=["open Spotify", "set the volume to 20"])
    desk.worked = False
    result = ask(session, "morning")
    assert result.end == "fail" and "I left out the rest of the routine." in result.message
    assert pc.speakers.percent == 40


# --- words that belong to something else -----------------------------------------------------------------------------


@pytest.mark.parametrize("said", ["je suis bloqué", "bloqué", "je suis bloquée", "ça bloque", "bloque", "c'est bloqué"])
def test_somebody_who_is_stuck_is_not_locked_out(said: str) -> None:
    assert not any(wish.do == "lock" for wish in meant(said) or ())


@pytest.mark.parametrize("said", ["bloque l'ordinateur", "bloque le pc", "bloque l'écran", "bloque la session"])
def test_locking_with_the_same_word(said: str) -> None:
    (wish,) = meant(said) or ()
    assert wish.do == "lock"


# --- an open question ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "said"),
    [
        ("remind me to call Anna", "shut down in an hour"),
        ("remind me to call Anna", "stop the music in 20 minutes"),
        ("remind me to call Anna", "every Monday at 9 run the price checker macro"),
        ("rappelle-moi d'appeler Anna", "éteins l'ordinateur dans une heure"),
        ("set a timer", "pause the music for 10 minutes"),
        ("remind me at 5 pm", "turn the volume down"),
    ],
)
def test_a_whole_request_ends_the_question(tmp_path: Any, monkeypatch: Any, question: str, said: str) -> None:
    app, *_ = _app(tmp_path, monkeypatch)
    app._knows_everyday = lambda shown, _text: meant(shown) is not None
    answer = app._remind_command(question, question)
    assert answer is not None and answer.endswith("?")
    assert app._remind_command(said, said) is None
    assert app._reminders.load() == [] and app._reminder_asked is None


@pytest.mark.parametrize(
    ("question", "said"),
    [
        ("remind me to call Anna", "at 5"), ("remind me to call Anna", "tomorrow at half past nine please"),
        ("remind me to call Anna", "in ten minutes"), ("remind me to call Anna", "every Monday at 9"),
        ("wake me up", "7"), ("wake me up tomorrow", "at 7 maybe"), ("set a timer", "for about ten minutes"),
        ("rappelle-moi d'appeler Anna", "demain à 9 h"), ("remind me at 5 pm", "to call the bank"),
        ("remind me to call Anna", "make it 5 pm"),
    ],
)  # fmt: skip
def test_a_bare_time_answers_the_question(tmp_path: Any, monkeypatch: Any, question: str, said: str) -> None:
    app, *_ = _app(tmp_path, monkeypatch)
    app._knows_everyday = lambda shown, _text: meant(shown) is not None
    answer = app._remind_command(question, question)
    assert answer is not None and answer.endswith("?")
    done = app._remind_command(said, said)
    assert done is not None and not done.endswith("?")
    assert len(app._reminders.load()) == 1


def test_which_alarm_is_answered_and_nothing_else_is(tmp_path: Any, monkeypatch: Any) -> None:
    app, *_ = _app(tmp_path, monkeypatch)
    app._knows_everyday = lambda shown, _text: meant(shown) is not None
    now = dt.datetime.now().astimezone()
    app._reminders.handle("wake me up at 7 am", now)
    app._reminders.handle("wake me up at 8 am", now)
    assert (app._remind_command("cancel the alarm", "cancel the alarm") or "").endswith("?")
    assert app._remind_command("open the 7 files", "open the 7 files") is None
    assert len(app._reminders.load()) == 2
    assert (app._remind_command("cancel the alarm", "cancel the alarm") or "").endswith("?")
    assert "7 am" in (app._remind_command("the 7 am one", "the 7 am one") or "")
    assert len(app._reminders.load()) == 1


def _asks_which(bar: Any) -> None:  # noqa: F811
    from openskydive.steering import Earlier

    before = Earlier("open the budget", "open the budget", "ask")
    bar._open_question = OpenQuestion(before, "Which one: Budget 2025, Budget 2026 or Mute?", time.monotonic())


@pytest.mark.parametrize("said", ["turn the volume down", "what's 12 times 12"])
def test_an_everyday_request_is_no_answer(bar: Any, said: str) -> None:  # noqa: F811
    _asks_which(bar)
    bar._request(said)
    (request,) = _requests(bar.submitted)
    assert request.goal == said and bar._open_question is None


@pytest.mark.parametrize("said", ["the 2026 one", "Mute"])
def test_a_choice_still_answers(bar: Any, said: str) -> None:  # noqa: F811
    _asks_which(bar)
    bar._request(said)
    (request,) = _requests(bar.submitted)
    assert request.goal.startswith("open the budget. (You asked:")


# --- "stop" ----------------------------------------------------------------------------------------------------------


def test_stop_ends_the_wait_for_a_song() -> None:
    waited: list[float] = []

    def check() -> None:
        if len(waited) >= 2:
            raise Stopped

    web = WebRequests(lambda _name: "", lambda: None, sleep=waited.append, check=check)
    hands = SimpleNamespace(open_search=lambda *_a, **_k: Outcome("ok", "opened", effect=EffectStatus.VERIFIED))
    found = web.wants("play some jazz on YouTube")
    assert found is not None
    result = web.play(found[0], hands, lambda _step: None, lambda _done: Result("done", "clicked"))
    assert result.end == "stopped" and len(waited) == 2


def test_stop_silences_an_alarm_however_it_is_said(tmp_path: Any, monkeypatch: Any) -> None:
    app, *_ = _app(tmp_path, monkeypatch)
    app._ringer.ringing = True
    lookout = SimpleNamespace(stop=lambda: 0)
    app.session = SimpleNamespace(queue=None, macros=None, lookout=lookout, drop_preview=lambda _bar: False)
    app._mouth, app._pending, app._agents, app._keep_queue_on_stop, app._ready = None, None, None, 1, False
    app._clear_overlays = lambda: None
    App._stopped(app)
    assert not app._ringer.ringing


# --- what is kept of a request ---------------------------------------------------------------------------------------


class _Log:
    """The part of the history that takes confirmations."""

    def __init__(self) -> None:
        self.asked: list[tuple[bool, str]] = []

    def begin(self, *_a: Any, **_k: Any) -> None: ...
    def step(self, *_a: Any) -> None: ...
    def result(self, *_a: Any) -> None: ...

    def confirmation(self, strict: bool, approved: bool, waived: bool = False, question: str = "") -> None:
        assert not waived
        self.asked.append((approved, question))


class _Owner:
    """Answers every question in the same way."""

    def __init__(self, says: bool) -> None:
        self.says = says

    def confirm(self, _question: Any) -> bool:
        return self.says

    def __getattr__(self, _name: str) -> Any:
        return lambda *_a, **_k: None


@pytest.mark.parametrize("says", [True, False])
@pytest.mark.parametrize(
    "said", ["restart the computer", "empty the recycle bin", "volume 20 and restart the computer"]
)
def test_the_answer_to_a_strict_question_is_in_the_history(session: Any, said: str, says: bool) -> None:  # noqa: F811
    session.audit = _Log()
    ask(session, said, interface=_Owner(says))
    assert [approved for approved, _ in session.audit.asked] == [says]


@pytest.mark.parametrize("said", ["volume 80 and close this tab", "close this tab"])
def test_undo_after_a_window_command_is_about_the_window(session: Any, pc: Any, said: str) -> None:  # noqa: F811
    ask(session, "volume 80")
    ask(session, said)
    ask(session, "undo that")
    assert pc.speakers.percent == 80
    assert session.planned[-1][0] == "undo that"


def test_a_little_more_after_scrolling_scrolls(session: Any, pc: Any) -> None:  # noqa: F811
    ask(session, "turn the volume up")
    before = pc.speakers.percent
    ask(session, "scroll down")
    ask(session, "a little more")
    assert pc.speakers.percent == before and session.planned[-1][0] == "a little more"


def test_what_did_you_do_tells_of_the_window(session: Any) -> None:  # noqa: F811
    session._carry_out = lambda *_a, **_k: Result(
        "done", "Closed the tab.", [Step(1, Call("press", {}), Outcome("ok", ""), 0, 0)]
    )
    ask(session, "volume 80")
    ask(session, "close this tab")
    assert "Closed the tab." in ask(session, "what did you just do").message


# --- the bar never waits ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("said", ["mute Discord", "turn the TV down", "turn down the heating"])
def test_the_bar_does_not_look_for_new_programs(session: Any, said: str) -> None:  # noqa: F811
    looked: list[int] = []

    def refresh() -> bool:
        looked.append(threading.get_ident())
        return False

    opener = Opener(Finder(lambda: [SPOTIFY], list, refresh=refresh))
    session.everyday = Everyday(PretendPC(), is_app=opener.app_called, app_seen=opener.app_seen)
    session.knows_everyday(said)
    assert looked == []


def test_what_cannot_be_done_beside_a_task_waits_for_its_turn(bar: Any) -> None:  # noqa: F811
    _busy(bar)
    kept: list[str] = []
    bar.session.queue = SimpleNamespace(add=lambda item: kept.append(item.text) or True)
    bar._update_queue = lambda: None
    bar.session.meanwhile = lambda *_a, **_k: None
    bar._request("turn it down")
    assert kept == ["turn it down"], "nothing that was said is lost"


@pytest.mark.parametrize(
    "said",
    ["remind me to stretch at 5 pm", "wake me up at 7", "set a timer for ten minutes", "add milk to my shopping list"],
)
def test_the_words_of_a_macro_set_no_alarm(bar: Any, tmp_path: Any, said: str) -> None:  # noqa: F811
    bar._lists, bar._reminders = OwnLists(tmp_path / "lists.json"), Reminders(tmp_path / "reminders.json")
    bar.session.macros = SimpleNamespace(listening=True, expects=lambda *_a: True)
    bar._request(said)

    assert [request.goal for request in _requests(bar.submitted)] == [said]
    assert bar._reminders.load() == [] and bar._lists.names() == []


def test_an_alarm_that_rings_can_be_answered_while_a_macro_is_described(bar: Any, tmp_path: Any) -> None:  # noqa: F811
    bar._reminders = Reminders(tmp_path / "reminders.json")
    now = dt.datetime.now().astimezone()
    bar._reminders.handle("set a timer for 5 minutes", now)
    (alert,) = bar._reminders.due(now + dt.timedelta(minutes=6))
    bar._alert = (alert, time.monotonic())
    bar.session.macros = SimpleNamespace(listening=True, expects=lambda *_a: True)
    bar._request("done")

    assert _requests(bar.submitted) == [] and bar._reminders.load() == []
