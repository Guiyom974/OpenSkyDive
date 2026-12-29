"""The decision model may only choose among everyday actions, and fixed rules have the last word."""

from __future__ import annotations

from typing import Any, get_args

import pytest

from openskydive import judging
from openskydive.decider import Choice, Decider, DeciderError
from openskydive.everyday import MEANWHILE
from openskydive.wishes import Do


class Judge:
    """Answers what the test wants; ``asked`` counts the questions."""

    def __init__(self, option: str, probability: float = 0.9, sure: float = 0.9, named: float = 0.1) -> None:
        self.option, self.p, self.sure, self.named = option, probability, sure, named
        self.asked: list[str] = []

    def choose(self, _state: Any, instructions: str, options: dict[str, str]) -> Choice:
        self.asked.append(instructions)
        assert self.option in options
        return Choice(self.option, self.p, self.p)

    def probability(self, _state: Any, instructions: str, _yes: str, _no: str) -> float:
        self.asked.append(instructions)
        return self.named if "Which music" in instructions else self.sure


def read(said: str, option: str, **kwargs: float) -> str:
    wish = judging.read(said, Judge(option, **kwargs))
    return wish.do if wish else ""


def test_every_meaning_is_an_action() -> None:
    assert set(judging.MEANINGS) <= set(get_args(Do))
    assert judging.OTHER not in judging.MEANINGS
    assert {"sum", "more", "less"}.isdisjoint(judging.MEANINGS)
    assert set(get_args(Do)) >= MEANWHILE


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("nap time, computer", "sleep"),
        ("why's my laptop moving like a snail today", "load"),
        ("planque toutes les fenêtres que je voie mon bureau", "show_desktop"),
        ("popping out for a coffee, lock it up so nobody snoops", "lock"),
        ("Netflix keeps buffering, our connection is crawling", "no_internet"),
        ("share my internet so my phone can hop on it", "hotspot"),
        ("alright I'm back, carry on with the music", "play"),
        ("no no no I haven't saved, don't shut down", "cancel_shutdown"),
    ],
)
def test_an_unusual_wording_is_understood(said: str, do: str) -> None:
    assert read(said, do) == do


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("once this download's finished kill the wifi would you", "wifi_off"),
        ("quand la mise à jour sera finie tu éteindras le PC", "shut_down"),
        ("in an hour and a half put the computer to sleep", "sleep"),
        ("demain matin à sept heures tu rallumes le wifi", "wifi_on"),
        ("the telly in the lounge is blaring, bring it down a bit", "volume_down"),
        ("la box, faudrait la redémarrer", "restart"),
        ("brighten up the third photo it's all muddy", "brighter"),
        ("la photo est trop sombre, éclaircis-la un peu", "brighter"),
        ("lock the top row of the table", "lock"),
        ("restart Outlook for me, it's frozen again", "restart"),
        ("no no don't lock it, I'm still sitting here", "lock"),
        ("coupe pas le micro hein", "mic_off"),
        ("baisse pas le son, laisse comme ça", "volume_down"),
        ("he said restart the computer", "restart"),
        ("write to the landlord that the wifi is off", "wifi_off"),
        ("is it true that laptops get slow after five years", "load"),
        ("coupe le micro de tout le monde dans la réunion", "mic_off"),
    ],
)
def test_the_rules_overrule_the_model(said: str, do: str) -> None:
    assert read(said, do, probability=0.99, sure=0.99) == ""


def test_doubt_leaves_it_to_the_planner() -> None:
    assert read("nap time, computer", "sleep", probability=0.55) == ""
    assert read("nap time, computer", "sleep", sure=0.4) == ""
    assert read("nap time, computer", "other") == ""


def test_music_with_a_name_needs_the_planner() -> None:
    assert read("put on some Mozart", "play", named=0.9) == ""
    assert read("get going with the music", "play", named=0.1) == "play"


def test_numbers_come_from_the_words_and_not_from_the_model() -> None:
    wish = judging.read("let's have the sound sit around sixty five", Judge("volume_set"))
    assert wish is not None
    assert wish.number == 65
    assert read("let's have the sound sit where it was", "volume_set") == ""


def test_a_jump_needs_a_direction() -> None:
    wish = judging.read("wait what did she say, go back like ten seconds", Judge("seek"))
    assert wish is not None
    assert wish.seconds == -10
    assert read("ten seconds of that again somehow", "seek") == ""


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("the writing on this page is tiny, blow it up", "text_size"),
        ("je veux voir la fenêtre en entier sur l'écran", "screenshot"),
        ("remets-moi ce que j'avais sous les yeux juste avant", "last_screenshot"),
    ],
)
def test_the_window_in_front_is_for_the_planner(said: str, do: str) -> None:
    assert read(said, do) == ""


def test_a_narrow_choice_counts_when_it_is_surely_all_they_want() -> None:
    # Two actions that are alike share the first answer between them; the second question then settles it.
    said = "nap time, computer"
    assert read(said, "sleep", probability=0.55, sure=0.97) == "sleep"
    assert read(said, "sleep", probability=0.55, sure=0.8) == ""
    assert read(said, "sleep", probability=0.35, sure=0.97) == ""


def test_nothing_is_certain_that_the_model_said() -> None:
    wish = judging.read("nap time, computer", Judge("sleep"))
    assert wish is not None
    assert not wish.sure


def test_a_time_that_would_be_forgotten_is_left_to_the_planner() -> None:
    assert read("give my ears a rest for 45 minutes", "mute") == ""
    assert read("coupe mon micro deux secondes", "mic_off") == "mic_off"


def test_the_model_is_not_asked_about_a_long_story() -> None:
    judge = Judge("mute")
    assert judging.read("and then " * 40, judge) is None
    assert judging.read("is it true that sound travels faster in water", judge) is None
    assert judge.asked == []


def test_a_silent_model_changes_nothing() -> None:
    class Broken(Judge):
        def choose(self, _state: Any, instructions: str, options: dict[str, str]) -> Choice:
            raise DeciderError("no answer")

    assert judging.read("nap time, computer", Broken("sleep")) is None


def test_the_decision_client_can_judge() -> None:
    judge: judging.Judge = Decider(None)  # type: ignore[arg-type]
    assert callable(judge.choose)


def test_a_surprising_action_has_to_be_all_but_certain() -> None:
    said, judge = "erase the old stuff I copied", Judge("clipboard_clear", probability=0.95, sure=0.9)
    assert judging.read(said, judge) is not None
    assert judging.read(said, judge, surprising=True) is None
    assert judging.read(said, Judge("clipboard_clear", probability=0.95, sure=0.99), surprising=True) is not None


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("supprimer l'objet trois", "clipboard_clear"),
        ("erase my old songs list", "clipboard_clear"),
        ("get rid of all the old stuff", "bin_empty"),
        ("vide tout ça", "bin_empty"),
    ],
)
def test_what_cannot_be_taken_back_needs_its_own_word(said: str, do: str) -> None:
    assert read(said, do, probability=1.0, sure=1.0) == ""


@pytest.mark.parametrize(
    ("said", "do"),
    [("forget whatever I copied", "clipboard_clear"), ("the bin's overflowing, deal with it", "bin_empty")],
)
def test_with_its_word_it_is_done(said: str, do: str) -> None:
    assert read(said, do) == do


@pytest.mark.parametrize(
    ("said", "do"),
    [
        ("did I kill the wifi", "wifi_off"),
        ("has the machine been put to sleep", "sleep"),
        ("I already silenced the speakers", "mute"),
        ("why did everything go quiet", "volume_down"),
        ("est-ce que j'ai bien fermé la session", "lock"),
    ],
)
def test_the_model_cannot_turn_a_question_into_an_order(said: str, do: str) -> None:
    assert judging.speaks_against(said, do)  # type: ignore[arg-type]
