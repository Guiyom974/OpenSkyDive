"""Everyday requests on their way through the bar: never merged, refused or kept waiting without need."""

from __future__ import annotations

import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive.agent import Result
from openskydive.config import Config
from openskydive.everyday import Everyday, asks_again
from openskydive.own_lists import OwnLists
from openskydive.quick import understand_setting
from openskydive.reminders import Reminders
from openskydive.steering import Earlier
from pretend_pc import Later, PretendPC
from test_work_request import _idle_app, _requests


class _AtOnce:
    """A pool that works at once, in the same thread."""

    def submit(self, work: Any, *args: Any) -> Future[None]:
        work(*args)
        return Future()


@pytest.fixture
def pc() -> PretendPC:
    return PretendPC()


@pytest.fixture
def bar(pc: PretendPC) -> Any:
    """Return the bar with nothing running, on a pretend computer; ``said`` lists what it says."""
    app, _stops, submitted, shown = _idle_app()
    everyday = Everyday(pc, later=Later())
    session = app.session
    session.everyday = everyday
    session.knows_everyday = lambda *said, meanwhile=False: everyday.knows(said, meanwhile=meanwhile)
    session.meanwhile = lambda said, interface, lang="": everyday.handle(said, None, interface, lambda _s: None,
                                                                         french=lang == "fr")  # fmt: skip
    app._beside = _AtOnce()
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda work: work()))
    app._notify_queue = lambda *_a: None
    app.said, app.submitted, app.displays = [], submitted, shown
    app._say = app.said.append
    return app


def _busy(bar: Any) -> None:
    bar._running = 1
    bar._earlier = Earlier("write a long letter", "write a long letter", "running")


def test_the_sound_changes_while_a_task_runs(bar: Any, pc: PretendPC) -> None:
    _busy(bar)
    bar._request("turn it down")
    assert pc.speakers.percent == 30
    assert bar.said == ["Volume 30 percent."]
    assert _requests(bar.submitted) == []
    assert bar._running == 1


def test_a_question_is_answered_while_a_task_runs_in_french(bar: Any) -> None:
    _busy(bar)
    bar._request("combien font 12 fois 12 ?")
    assert bar.said == ["Ça fait 144."]


@pytest.mark.parametrize(
    "said", ["make it louder", "make it brighter", "no, less than that", "wait, what did you just do"]
)
def test_an_everyday_request_is_no_correction(bar: Any, said: str) -> None:
    bar._earlier = Earlier("turn the volume up", "turn the volume up", "done")
    bar._earlier_ended = time.monotonic()
    bar._request(said)
    (request,) = _requests(bar.submitted)
    assert request.goal == request.said == said


def test_a_correction_still_is_one(bar: Any) -> None:
    bar._earlier = Earlier("write a letter to Anna", "write a letter to Anna", "done")
    bar._earlier_ended = time.monotonic()
    bar._request("no, to Paul")
    (request,) = _requests(bar.submitted)
    assert "write a letter to Anna" in request.goal


@pytest.mark.parametrize("said", ["Pause", "Mute"])
def test_a_word_that_says_everything_is_a_whole_request(bar: Any, said: str) -> None:
    bar._request(said)
    assert len(_requests(bar.submitted)) == 1


def test_open_alone_still_needs_a_name(bar: Any) -> None:
    bar._request("open")
    assert _requests(bar.submitted) == []


def test_the_last_answer_is_said_again(bar: Any) -> None:
    bar._last_answer = "Volume 30 percent."
    bar._request("sorry, what did you say?")
    assert bar.said == ["Volume 30 percent."]
    assert _requests(bar.submitted) == []


@pytest.mark.parametrize(
    "said",
    ["say that again", "Can you repeat that, please?", "répète s'il te plaît", "t'as dit quoi ?", "j'ai pas compris",
     "qu'est-ce que t'as dit", "What was that again?", "I didn't catch that"],
)  # fmt: skip
def test_ways_to_ask_again(said: str) -> None:
    assert asks_again(said)


@pytest.mark.parametrize(
    "said", ["repeat this song", "say hello to Anna", "répète la chanson", "what did you do", "again"]
)
def test_other_words_do_not_ask_again(said: str) -> None:
    assert not asks_again(said)


def test_a_broken_answer_leaves_the_task_alone(bar: Any) -> None:
    def broken(*_a: Any, **_k: Any) -> Result:
        raise RuntimeError("boom")

    _busy(bar)
    bar.session.meanwhile = broken
    bar._request("turn it down")
    assert bar._running == 1
    assert "Something went wrong" in bar.said[0]
    assert "boom" not in bar.said[0]


@pytest.mark.parametrize("said", ["use dark mode", "switch to dark mode", "use light mode", "switch to light mode"])
def test_dark_mode_is_about_the_computer(said: str) -> None:
    assert understand_setting(said, Config()) is None


def test_the_theme_is_about_the_bar() -> None:
    command = understand_setting("use the dark theme", Config())
    assert command is not None
    assert command.changes == {"theme": "dark"}


# --- "undo that" is about the last thing, whoever did it --------------------------------------------------------------


@pytest.fixture
def own(bar: Any, tmp_path: Path) -> Any:
    """Return the bar with lists and reminders of its own."""
    bar._lists = OwnLists(tmp_path / "lists.json")
    bar._reminders = Reminders(tmp_path / "reminders.json")
    return bar


def _do(bar: Any, said: str) -> str:
    """Carry out ``said`` as a task does and return the answer."""
    result = bar.session.everyday.handle((said,), None, None, lambda _step: None)
    return result.message if result is not None else ""


def test_undo_after_a_timer_does_not_open_the_microphone(own: Any, pc: PretendPC) -> None:
    _do(own, "mute my microphone")
    own._request("set a timer for ten minutes")

    assert _do(own, "undo that") == "Okay, I took that back."
    assert pc.microphone.muted
    assert own._reminders.load() == []


def test_undo_after_a_list_was_emptied_brings_it_back(own: Any, pc: PretendPC) -> None:
    own._request("add milk and eggs to my shopping list")
    _do(own, "set the volume to 80")
    own._request("clear my shopping list")

    assert _do(own, "undo that") == "Okay, I took that back."
    assert pc.speakers.percent == 80
    assert own._lists.items("shopping") == ["milk", "eggs"]


def test_undo_after_a_cancelled_alarm_sets_it_again(own: Any) -> None:
    own._request("wake me up at 7")
    (alarm,) = own._reminders.load()
    own._request("cancel my alarm")

    assert own._reminders.load() == []
    _do(own, "undo that")
    assert own._reminders.load() == [alarm]


def test_a_question_about_a_list_leaves_what_undo_is_about(own: Any, pc: PretendPC) -> None:
    before = pc.speakers.percent
    _do(own, "set the volume to 80")
    own._request("what's on my shopping list")

    _do(own, "undo that")
    assert pc.speakers.percent == before


def test_undo_says_so_if_the_list_was_changed_since(own: Any) -> None:
    own._request("add milk to my shopping list")
    own._lists.handle("add eggs to my shopping list")

    assert _do(own, "undo that") == "I cannot take that back."
    assert own._lists.items("shopping") == ["milk", "eggs"]


def test_a_bit_more_after_a_list_changes_no_volume(own: Any, pc: PretendPC) -> None:
    _do(own, "turn it up")
    percent = pc.speakers.percent
    own._request("add milk to my shopping list")

    assert _do(own, "a bit more") == ""
    assert pc.speakers.percent == percent


def test_what_did_you_just_do_tells_of_the_list(own: Any) -> None:
    own._request("add milk to my shopping list")
    assert "Added to your shopping list: milk." in _do(own, "what did you just do")


@pytest.mark.parametrize(
    ("said", "answer"), [("never mind", "Okay."), ("not now", "Okay."), ("plus tard", "D'accord.")]
)
def test_a_refusal_ends_the_question_for_how_long(own: Any, said: str, answer: str) -> None:
    own._request("set a timer")
    own._request(said)

    assert own.said[-1] == answer
    assert _requests(own.submitted) == [] and own._reminders.load() == []
    own._request("ten minutes")
    assert own._reminders.load() == [], "the question is over"


def test_an_alarm_is_set_although_a_list_waits_for_an_answer(own: Any) -> None:
    own._request("add something to my shopping list")
    own._request("set a timer for ten minutes")

    assert [item.kind for item in own._reminders.load()] == ["timer"]
    assert own._lists.items("shopping") == []
