"""Whole everyday requests through the session: done at once, in the right order, or left to the planner."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openskydive.agent import Result
from openskydive.decider import Choice, Decider
from openskydive.desktop import EffectStatus, Outcome
from openskydive.everyday import Everyday
from openskydive.finder import Finder, LearnedNames
from openskydive.opening import Opener
from openskydive.places import Place
from openskydive.session import Session
from pretend_pc import Later, PretendPC, Screen
from test_route_contract import _session

SPOTIFY = Place("Spotify", "app", "Spotify")
NOTEPAD = Place("Notepad", "app", "Notepad", also=("bloc-notes",))
HERON = Place("Blue Heron", "shortcut", r"C:\D\Blue Heron.lnk", on_desktop=True)


class Desk:
    """Records what would be opened."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.worked = True

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        self.opened.append(place.name)
        if not self.worked:
            return Outcome("failed", "Windows refused", effect=EffectStatus.NOT_DISPATCHED)
        return Outcome("ok", f"{place.name} opened", effect=EffectStatus.VERIFIED)

    def observe(self, *_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(active=None, elements=())


@pytest.fixture
def desk() -> Desk:
    return Desk()


@pytest.fixture
def pc() -> PretendPC:
    return PretendPC()


@pytest.fixture
def session(desk: Desk, pc: PretendPC, tmp_path: Any) -> Any:
    """Return the real session on a pretend computer; the planner only writes down what it is given."""
    made: Any = _session(None, None, None)
    made.hands = lambda _kind, _policy, _interface: desk
    finder = Finder(lambda: [SPOTIFY, NOTEPAD, HERON], list, learned=LearnedNames(tmp_path / "names.json"))
    made._opener = Opener(finder)
    made.everyday = Everyday(pc, later=Later(), is_app=made._opener.app_called)
    made.jobs = SimpleNamespace(handle=lambda *_a: None, knows_report=lambda _r: False)
    made.planned = []

    def carry_out(goal: str, _said: str, *_args: Any, already: Any = (), **_kwargs: Any) -> Result:
        made.planned.append((goal, tuple(already)))
        return Result("done", "planned")

    made._carry_out = carry_out
    made.schedules = SimpleNamespace(load=list, items=list)
    made._schedule = lambda _goal: None
    return made


@pytest.mark.parametrize(
    ("said", "command"),
    [
        ("Put this on the left", "put this window on the left"),
        ("Reviens à la fenêtre d'avant", "go to the previous window"),
        ("It's stuck, load it again", "refresh the page"),
        ("oups, remets l'onglet", "reopen the closed tab"),
    ],
)
def test_what_is_about_the_window_in_front_gets_a_plain_command(session: Any, said: str, command: str) -> None:
    assert ask(session, said).end == "done"
    assert session.planned == [(command, ())]


def test_the_window_first_and_then_the_sound(session: Any, pc: PretendPC) -> None:
    result = ask(session, "close this window and mute the sound")
    assert session.planned == [("close this window", ())]
    assert pc.level().muted
    assert result.end == "done"


def test_french_that_only_the_word_table_knows_is_answered_in_french(session: Any) -> None:
    session._carry_out = lambda *_args, **_kwargs: Result("done", "Done.")
    assert ask(session, "Mets ça de côté").message == "C'est fait."


def ask(session: Any, goal: str, **kwargs: Any) -> Result:
    result = session.run_task(goal, kwargs.pop("interface", None), **kwargs)
    assert isinstance(result, Result)
    return result


def test_the_volume_is_set_without_the_planner(session: Session, pc: PretendPC) -> None:
    result = ask(session, "could you set the volume to 30, I'm on the phone")
    assert (result.end, result.message, pc.speakers.percent) == ("done", "Volume 30 percent.", 30)
    assert session.planned == []  # type: ignore[attr-defined]


def test_french_words_are_used_as_they_were_said(session: Any, pc: PretendPC) -> None:
    result = ask(session, "turn the sound down", shown="baisse le son", lang="fr")
    assert result.message == "Volume à 30 pour cent."
    assert pc.speakers.percent == 30


def test_opening_and_setting_in_one_request(session: Any, desk: Desk, pc: PretendPC) -> None:
    seen: list[int] = []
    result = ask(session, "open Spotify and set the volume to 25", on_step=lambda step: seen.append(step.number))
    assert result.end == "done"
    assert desk.opened == ["Spotify"]
    assert pc.speakers.percent == 25
    assert [step.number for step in result.steps] == seen == [1, 2]
    assert result.message == "Spotify is open. Volume 25 percent."


def test_the_verb_counts_for_the_next_name_too(session: Any, desk: Desk) -> None:
    ask(session, "open Spotify, Notepad and Blue Heron")
    assert desk.opened == ["Spotify", "Notepad", "Blue Heron"]


def test_french_parts(session: Any, desk: Desk, pc: PretendPC) -> None:
    result = ask(session, "ouvre Spotify et mets le volume à 25", shown="ouvre Spotify et mets le volume à 25")
    assert desk.opened == ["Spotify"]
    assert pc.speakers.percent == 25
    assert result.message == "Spotify est ouvert. Volume à 25 pour cent."


@pytest.mark.parametrize(
    "said",
    [
        "open Spotify and write to Anna that I am late",
        "mute the sound and send the report to Paul",
        "open Spotify and look for some jazz",
        "write mute the sound and open Notepad",
    ],
)
def test_a_part_for_the_planner_leaves_everything_to_the_planner(session: Any, desk: Desk, said: str) -> None:
    ask(session, said)
    assert session.planned == [(said, ())]
    assert desk.opened == []


def test_what_failed_in_the_middle_is_told(session: Any, desk: Desk, pc: PretendPC) -> None:
    desk.worked = False
    result = ask(session, "open Spotify and mute the sound")
    assert result.end == "fail"
    assert not pc.speakers.muted


def test_music_without_a_player_goes_to_the_planner(session: Any, pc: PretendPC) -> None:
    pc.song = None
    ask(session, "play some music")
    assert session.planned == [("play some music", ())]


def test_what_is_done_already_is_told_to_the_planner(session: Any, desk: Desk, pc: PretendPC) -> None:
    pc.song = None
    ask(session, "open Notepad and play some music")
    assert desk.opened == ["Notepad"]
    ((goal, already),) = session.planned
    assert goal == "open Notepad and play some music"
    assert already == ("Already done (do not repeat): open Notepad",)


def test_undo_is_about_the_last_request(session: Any, pc: PretendPC) -> None:
    ask(session, "mute the sound")
    ask(session, "undo that")
    assert not pc.speakers.muted
    ask(session, "mute the sound")
    ask(session, "write a letter to Anna")
    ask(session, "undo that")
    assert pc.speakers.muted
    assert session.planned[-1] == ("undo that", ())


def test_what_the_planner_did_can_be_asked(session: Any) -> None:
    ask(session, "write a letter to Anna")
    assert "write a letter to Anna" in ask(session, "what did you just do?").message


def test_a_routine_with_an_everyday_name_goes_first(session: Any, pc: PretendPC) -> None:
    session.routines = SimpleNamespace(load=lambda: {"good morning": ["open Spotify"]})
    session._routine = lambda *_a: Result("done", "the routine")
    assert ask(session, "good morning").message == "the routine"


@pytest.mark.parametrize("origin", ["mcp:other", "remote:phone"])
def test_only_the_owner_has_everyday_requests(session: Any, pc: PretendPC, origin: str) -> None:
    ask(session, "shut down the computer", origin=origin)
    assert pc.shutting is None
    ask(session, "mute the sound", origin=origin)
    assert not pc.speakers.muted


def test_a_limit_to_one_program_holds(session: Any, pc: PretendPC) -> None:
    session.scope = SimpleNamespace(kind="app", key="excel.exe", badge=lambda: "Excel")
    ask(session, "show me the desktop")
    assert session.planned == [("show me the desktop", ())]
    assert "minimize all" not in " ".join(pc.did)
    ask(session, "mute the sound")
    assert pc.speakers.muted


def test_other_modes_do_nothing_for_real(session: Any, pc: PretendPC) -> None:
    session.mode = "preview"
    session._shown = lambda *_a: Result("done", "a preview")
    assert ask(session, "mute the sound").message == "a preview"
    assert not pc.speakers.muted


def test_small_things_are_done_while_a_task_runs(session: Any, pc: PretendPC) -> None:
    result = session.meanwhile(("turn it down",), None)
    assert (result.end, pc.speakers.percent) == ("done", 30)
    assert session.meanwhile(("what's 12 times 12",), None).message.endswith("144.")


@pytest.mark.parametrize(
    "said",
    ["shut down the computer", "take a screenshot", "show me the desktop", "open Spotify", "write to Anna", "lock"],
)
def test_what_would_disturb_a_task_waits(session: Any, pc: PretendPC, said: str) -> None:
    assert session.meanwhile((said,), None) is None
    assert pc.did == []


def test_a_talk_leaves_no_step_for_a_routine(session: Any) -> None:
    assert ask(session, "thank you").steps == []
    assert ask(session, "mute the sound").steps[0].call.args == {"do": "mute"}


def test_shutting_down_needs_a_yes(session: Any, pc: PretendPC) -> None:
    no = Screen(yes=False)
    ask(session, "I'm done for the day, turn the computer off", interface=no)
    assert pc.shutting is None
    assert len(no.asked) == 1


class _Model(Decider):
    """Stands in for the decision model; the session trusts only the real class, so it is patched in."""


def _with_model(session: Any, monkeypatch: pytest.MonkeyPatch, do: str) -> None:
    decider = Decider(None)  # type: ignore[arg-type]
    monkeypatch.setattr(Decider, "choose", lambda *_a, **_k: Choice(do, 0.9, 0.8))
    monkeypatch.setattr(Decider, "probability", lambda *_a, **_k: 0.9)
    session._decider = decider


def test_unusual_words_are_understood_by_the_model(
    session: Any, pc: PretendPC, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_model(session, monkeypatch, "volume_down")
    result = ask(session, "give my poor ears some rest from this racket")
    assert (result.end, pc.speakers.percent) == ("done", 30)
    assert session.planned == []


def test_the_model_cannot_shut_down_without_a_yes(session: Any, pc: PretendPC, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_model(session, monkeypatch, "shut_down")
    no = Screen(yes=False)
    ask(session, "that's me for the night, kill the machine", interface=no)
    assert pc.shutting is None
    assert len(no.asked) == 1


def test_a_french_wording_gets_a_french_answer(session: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_model(session, monkeypatch, "lock")
    assert ask(session, "je file au distributeur, personne doit fouiner sur mon poste").message == "Verrouillé."


def test_another_model_is_not_trusted_with_it(session: Any, pc: PretendPC, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_model(session, monkeypatch, "mute")
    session._decider = _Model(None)  # type: ignore[arg-type]
    ask(session, "give my poor ears some rest from this racket")
    assert not pc.speakers.muted
    assert len(session.planned) == 1
