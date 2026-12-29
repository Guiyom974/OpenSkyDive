"""The request is found among what people say around it, and a request is never cut out of its context."""

from __future__ import annotations

import pytest

from openskydive import asides, wishes


def do(said: str) -> str:
    """Return the action that is found, or nothing."""
    found = wishes.meant(said)
    return found[0].do if found and not found[0].name else ""


@pytest.mark.parametrize(
    ("said", "meant"),
    [
        ("Could you lower the sound a touch? I'm on the phone.", "volume_down"),
        ("could you lower the sound a touch I'm on the phone", "volume_down"),
        ("I'm going for a coffee, lock my computer", "lock"),
        ("I'm going for a coffee lock my computer", "lock"),
        ("arrête la musique, j'ai un appel", "pause"),
        ("je vais déjeuner verrouille l'ordi", "lock"),
        ("turn the wifi off because I need to concentrate on this", "wifi_off"),
        ("my screen's too dark I can hardly read it", "brighter"),
        ("mute the sound, someone's at my desk", "mute"),
        ("on arrive pas à se décider, fais pile ou face", "coin"),
        ("I don't need bluetooth anymore, turn it off", "bluetooth_off"),
        ("the wifi keeps annoying me switch it off please", "wifi_off"),
        ("le bluetooth me sert à rien, coupe-le", "bluetooth_off"),
        ("this monitor is killing me, turn it off", "screen_off"),
        ("attends attends mets sur pause on sonne à la porte", "pause"),
        ("ugh I hate this song skip it", "next"),
        ("oh non pas celle-là, chanson suivante", "next"),
        ("je file au lit éteins l'ordinateur dans une heure", "shut_down"),
        ("they've just closed the cabin doors, put the laptop in flight mode", "airplane"),
        ("pile ou face pour savoir qui fait la vaisselle", "coin"),
        ("finalement annule l'extinction j'ai pas fini", "cancel_shutdown"),
        ("internet marche plus du tout", "no_internet"),
        ("power the pc down", "shut_down"),
        ("nickel merci t'es un chef", "thanks"),
        ("and how are you keeping today", "how_are_you"),
        ("alors ça va toi aujourd'hui", "how_are_you"),
        ("capture seulement la fenêtre qui est devant pas le reste", "screenshot_window"),
    ],
)
def test_the_request_is_found(said: str, meant: str) -> None:
    assert do(said) == meant


@pytest.mark.parametrize(
    "said",
    [
        "I told Paul to mute the sound",
        "I don't know how to turn off the wifi",
        "I can't turn off the wifi",
        "I'm not sure you should turn off the wifi",
        "I'm glad you turned the sound off",
        "it's better not to mute the sound",
        "turn off the wifi when the download is finished",
        "mute the sound if somebody calls",
        "éteins l'écran quand le film est fini",
        "she said turn off the computer",
        "I'm writing an article about dark mode",
        "it's a song called mute the sound",
        "je ne veux pas que tu coupes le son",
        "I never want to lock the computer",
        "because it is late",
        "I'm on the phone",
        "I'm on the phone, write to Anna that I will call back",
        "I need the file about bluetooth, open it",
        "my lamp is too bright, turn it off",
        "I've got a long drive tomorrow, what do truckers do to stay awake",
        "les écouteurs, c'est pas mauvais pour les oreilles des petits",
        "the speakers, are they any good",
        "pause the printer it's chewing up the paper",
        "stop the dishwasher it's leaking",
        "la page est toute blanche relance-la",
        "the printer is jammed again, stop it",
    ],
)
def test_nothing_is_cut_out_of_its_context(said: str) -> None:
    assert do(said) == ""


def test_a_long_story_is_left_alone() -> None:
    assert asides.core("I'm on the phone " * 40 + "mute the sound", wishes.understand) is None


@pytest.mark.parametrize(
    "said",
    ["not now", "none of those", "never mind, thanks", "no, forget it", "I'm good", "pas la peine", "ça ira",
     "non merci", "aucune idée", "I changed my mind"],
)  # fmt: skip
def test_a_refusal_is_no_answer(said: str) -> None:
    assert asides.declines(said)


@pytest.mark.parametrize(
    "said",
    ["no, the other one", "nothing but milk", "later dates", "stop signs", "drop scones", "pas de sucre",
     "the last one", "skip bin bags", "one", "deux"],
)  # fmt: skip
def test_an_answer_with_a_no_in_it_is_no_refusal(said: str) -> None:
    assert not asides.declines(said)


@pytest.mark.parametrize(
    ("said", "answer"),
    [("hold on a second", "Take your time."), ("un instant s'il te plaît", "Prends ton temps."), ("not now", "Okay."),
     ("one", ""), ("a minute steak", ""), ("une baguette", ""), ("donne-moi du lait", "")],
)  # fmt: skip
def test_somebody_who_needs_a_moment_is_told_apart(said: str, answer: str) -> None:
    put_off = asides.put_off(said, french=False)
    assert (put_off[0] if put_off else "") == answer
