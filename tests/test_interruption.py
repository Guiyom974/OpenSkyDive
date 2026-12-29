"""Tests for telling somebody who talks over OpenSkyDive from its own voice and from noise.

No microphone, loudspeaker or model is used: sounds are made up, and the recogniser is a stand-in that returns prepared
words. How the parts do with real voices in made-up rooms is measured by ``evals/eval_interruption.py``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from openskydive import interrupt
from openskydive.audio import RATE, Samples
from openskydive.config import Config
from openskydive.echo import find_delay, remove_echo
from openskydive.interrupt import InterruptionJudge, foreign_words, said_again, says_enough, wants_something
from openskydive.voice import VAD_FRAME

FISH = "I coloured the fish yellow and the water blue. The outline had two gaps, so I closed them first."


def _voice(seconds: float, seed: int, syllables: float = 4.0) -> Samples:
    """Return noise that swells and fades like syllables, which no other seed resembles."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    noise = np.convolve(rng.standard_normal(n), np.ones(4) / 4, "same")
    swell = np.clip(np.sin(2 * np.pi * syllables * np.arange(n) / RATE + rng.uniform(0, 6)), 0, 1)
    return np.asarray(0.2 * noise * swell, np.float32)


def _room(seconds: float, seed: int = 0) -> Samples:
    """Return a made-up room: the direct sound and an echo that fades."""
    n = int(seconds * RATE)
    tail = np.random.default_rng(seed).standard_normal(n) * np.exp(-6.9 * np.arange(n) / n) * 0.1
    tail[0] = 1.0
    return np.asarray(tail, np.float32)


def _heard(played: Samples, delay_s: float, room_s: float = 0.2, drive: float = 0.0) -> Samples:
    """Return what a microphone hears of ``played``: later, quieter, echoing and, with ``drive``, distorted."""
    sound = np.tanh(drive * played) / drive if drive else played
    wet = np.convolve(sound, _room(room_s))[: len(played)] * 0.5
    lag = int(delay_s * RATE)
    return np.concatenate([np.zeros(lag, np.float32), wet])[: len(played)].astype(np.float32)


def _db(sound: Samples) -> float:
    return float(10 * np.log10(np.mean(np.square(sound)) + 1e-12))


# --- taking the own voice out ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("delay_s", [0.02, 0.18, 0.45])
def test_the_delay_of_the_loudspeaker_is_found(delay_s: float) -> None:
    played = _voice(4.0, seed=1)
    heard = _heard(played, delay_s)[-int(2.5 * RATE) :]
    begins = len(played) - len(heard) - int(delay_s * RATE)
    assert abs(find_delay(heard, played) - begins) <= 2


@pytest.mark.parametrize("delay_s", [0.02, 0.18, 0.45])
def test_the_own_voice_goes_and_another_one_stays(delay_s: float) -> None:
    played, other = _voice(4.0, seed=1), _voice(4.0, seed=2, syllables=3.1) * 0.5
    heard = _heard(played, delay_s)
    piece = int(2.5 * RATE)
    own_only = remove_echo(heard[-piece:], played)
    assert _db(own_only) < _db(heard[-piece:]) - 20, "the own voice is still there"
    # Somebody begins to talk in the last second; before that only the own voice is heard.
    talk = np.concatenate([np.zeros(len(other) - RATE, np.float32), other[-RATE:]])
    both = remove_echo((heard + talk)[-piece:], played)
    assert np.corrcoef(both[-RATE:], talk[-RATE:])[0, 1] > 0.9, "the other voice was damaged"
    assert abs(_db(both[-RATE:]) - _db(talk[-RATE:])) < 2


def test_what_a_distorting_loudspeaker_leaves_behind_is_weakened(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import echo

    played = _voice(4.0, seed=3)
    heard = _heard(played, 0.2, room_s=0.6, drive=5.0)[-int(2.5 * RATE) :]
    both_steps = _db(remove_echo(heard, played))
    monkeypatch.setattr(echo, "_weaken_leftovers", lambda rest, _own: rest)
    assert both_steps < _db(remove_echo(heard, played)) - 2, "the second step took nothing away"


def test_there_is_nothing_to_take_out_of_a_short_piece_or_after_silence() -> None:
    heard = _voice(2.5, seed=4)
    assert remove_echo(heard[: RATE // 4], _voice(4.0, seed=5)) is not None
    assert np.array_equal(remove_echo(heard[: RATE // 4], _voice(4.0, seed=5)), heard[: RATE // 4])
    assert np.array_equal(remove_echo(heard, np.zeros(4 * RATE, np.float32)), heard), "nothing was played"
    assert np.array_equal(remove_echo(heard, _voice(1.0, seed=5)), heard), "too little is known of what was played"
    quiet = remove_echo(np.zeros(int(2.5 * RATE), np.float32), _voice(4.0, seed=5))
    assert np.isfinite(quiet).all() and not quiet.any()


# --- whose words they are --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("heard", "foreign"),
    [
        ("I coloured the fish yellow", []),
        ("color the fishes", []),  # its own words, heard badly
        ("Mm-hmm. Uh.", []),  # breathing and coughs
        ("Thank you.", ["you"]),  # what the recogniser makes of a faint noise
        ("the water stop blue", ["stop"]),
        ("open notepad please", ["open", "notepad", "please"]),
        ("", []),
    ],
)
def test_only_words_that_are_not_its_own_count(heard: str, foreign: list[str]) -> None:
    assert foreign_words(heard, FISH) == foreign


def test_a_short_word_is_only_its_own_when_it_is_the_same() -> None:
    saying = "Two of the links on that page are broken. I wrote them down in a note."
    assert foreign_words("No, not that one, the other one.", saying) == ["no", "one", "other", "one"]


def test_a_contraction_is_one_word_and_accents_do_not_matter() -> None:
    assert foreign_words("It's hard", "The total is 1,284 euros.") == ["it", "hard"]
    assert foreign_words("J'écoute", "Je suis prêt.") == ["ecoute"]
    assert foreign_words("arrete", "Arrête le minuteur.") == []


def test_numbers_that_are_written_as_digits_are_its_own_when_spoken() -> None:
    assert foreign_words("two hundred eighty four euros", "The total is 1,284 €.") == []
    assert foreign_words("twenty windows", "I closed the windows.") == ["twenty"]


@pytest.mark.parametrize("words", ["stop", "Stop talking", "arrête", "be quiet", "cancel that"])
def test_a_word_that_ends_speech_is_enough(words: str) -> None:
    assert says_enough(words, FISH)


@pytest.mark.parametrize(
    ("words", "spoken"),
    [
        ("stop", "Press the stop button to end the recording."),  # it says the word itself
        ("wait", FISH),  # heard in an echo once, so it needs a second look
        ("no", FISH),
        ("it's hard", FISH),
    ],
)
def test_other_words_are_not_enough_on_their_own(words: str, spoken: str) -> None:
    assert not says_enough(words, spoken)


@pytest.mark.parametrize(
    ("before", "now", "same"),
    [
        (["open"], ["open", "notepad"], True),
        (["notpad"], ["notepad"], True),  # heard badly once
        (["what", "is"], ["what", "is", "that"], True),  # two small words in the same order
        (["what"], ["what", "else"], False),  # one small word is not enough
        (["it", "fine"], ["it", "hard"], False),
        (["not", "sure"], ["no"], False),  # alike, but not the same
        (["think"], ["things"], False),
        (["you", "not", "it"], ["it", "not", "you"], False),  # the same words in another order
        ([], ["open"], False),
        (["open"], [], False),
    ],
)
def test_words_must_come_up_again_in_the_same_order(before: list[str], now: list[str], same: bool) -> None:
    assert said_again(before, now) is same


def test_a_request_needs_a_word_of_weight_that_is_not_its_own() -> None:
    saying = "I found nine files. The newest one is in your Pictures folder."
    assert not wants_something("Well this one is in your picture", saying)
    assert not wants_something("Yeah.", saying) and not wants_something("", saying)
    assert wants_something("open the newest file in notepad", saying)
    assert wants_something("no, not that", saying), "somebody else's words, small as they are"


# --- the decision ----------------------------------------------------------------------------------------------------


class Vad:
    """Calls everything speech that is loud enough."""

    def speech_probability(self, frame: Samples) -> float:
        return 0.9 if float(np.abs(frame).max()) > 0.01 else 0.0


class Ear:
    """Returns prepared words, one text per look, and counts the looks."""

    def __init__(self, *texts: str) -> None:
        self.texts, self.looks = list(texts), 0

    def __call__(self, _sound: Samples) -> str:
        self.looks += 1
        return self.texts.pop(0) if self.texts else ""


def _run(judge: InterruptionJudge, mic: Samples, played: Samples, spoken: str = FISH) -> float | None:
    """Feed ``mic`` as frames and return after how many seconds the judge was sure."""
    full = np.concatenate([np.zeros(4 * RATE, np.float32), played])
    for start in range(0, len(mic) - VAD_FRAME + 1, VAD_FRAME):
        end = 4 * RATE + start + VAD_FRAME

        def back(seconds: float, end: int = end) -> Samples:
            return full[end - int(seconds * RATE) : end]

        if judge.feed(mic[start : start + VAD_FRAME], back, spoken):
            return (start + VAD_FRAME) / RATE
    return None


def test_the_own_voice_alone_is_not_even_turned_into_words() -> None:
    played = _voice(6.0, seed=6)
    ear = Ear("stop", "stop")
    assert _run(InterruptionJudge(Vad(), ear), _heard(played, 0.15), played) is None
    assert ear.looks == 0, "nothing was left of it, so there was nothing to recognise"


def test_somebody_who_says_the_same_twice_is_heard() -> None:
    played = _voice(6.0, seed=7)
    mic = _heard(played, 0.15)
    mic[2 * RATE : 4 * RATE] += _voice(2.0, seed=8, syllables=3.1) * 0.8
    judge = InterruptionJudge(Vad(), Ear("open", "open notepad"))
    when = _run(judge, mic, played)
    assert when is not None and 2.0 < when < 3.3
    assert len(judge.heard) == int(interrupt.WORDS_S * RATE) and _db(judge.heard) > -40


@pytest.mark.parametrize(("empty", "noticed"), [(1, True), (2, True), (3, False)])
def test_looks_that_share_sound_are_compared_even_if_some_between_found_nothing(empty: int, noticed: bool) -> None:
    played = np.zeros(6 * RATE, np.float32)
    ear = Ear("skip that", *[""] * empty, "skip that and go on")
    assert (_run(InterruptionJudge(Vad(), ear), _voice(6.0, seed=15), played) is not None) is noticed


def test_one_look_is_enough_for_stop() -> None:
    played = _voice(6.0, seed=9)
    mic = _heard(played, 0.15)
    mic[2 * RATE : 3 * RATE] += _voice(1.0, seed=10, syllables=3.1) * 0.8
    ear = Ear("stop")
    assert _run(InterruptionJudge(Vad(), ear), mic, played) is not None and ear.looks == 1


def test_an_echo_that_is_heard_differently_every_time_is_nobody() -> None:
    played = _voice(6.0, seed=11)
    mic = _heard(played, 0.15)
    mic[RATE:] += _voice(5.0, seed=12, syllables=3.1) * 0.8
    ear = Ear("it's fine", "it's hard", "yeah", "are we sure", "all right", "mm-hmm", "it's twenty", "right", "fish")
    assert _run(InterruptionJudge(Vad(), ear), mic, played) is None
    assert ear.looks >= 8


def test_clicks_and_silence_are_not_turned_into_words() -> None:
    played = np.zeros(6 * RATE, np.float32)
    mic = np.zeros(6 * RATE, np.float32)
    mic[::RATE] = 0.5  # one click a second is no speech
    ear = Ear("stop")
    assert _run(InterruptionJudge(Vad(), ear), mic, played) is None and ear.looks == 0


def test_a_reset_forgets_what_was_heard_before() -> None:
    played, mic = np.zeros(8 * RATE, np.float32), _voice(8.0, seed=13)
    judge = InterruptionJudge(Vad(), Ear("open notepad"))
    assert _run(judge, mic[: int(1.3 * RATE)], played) is None
    judge.reset()
    judge._recognise = Ear("notepad", "")
    assert _run(judge, mic[: int(1.3 * RATE)], played) is None, "the word came up again, but in another speech"


def test_a_reset_from_another_thread_never_disturbs_a_look() -> None:
    judge = InterruptionJudge(Vad(), lambda _sound: "")
    done = threading.Event()

    def reset() -> None:
        while not done.is_set():
            judge.reset()

    other = threading.Thread(target=reset)
    other.start()
    try:
        assert _run(judge, _voice(3.0, seed=14), np.zeros(3 * RATE, np.float32)) is None
    finally:
        done.set()
        other.join(5)


# --- in the app ------------------------------------------------------------------------------------------------------


class Voice:
    """A mouth that says one text and notes when it is silenced."""

    def __init__(self, spoken: str = FISH, turn: int = 7) -> None:
        self.spoken, self.turn, self.speaking = spoken, turn, True
        self.hushed: list[int | None] = []

    def played(self, seconds: float) -> Samples:
        return np.zeros(int(seconds * RATE), np.float32)

    def hush(self, turn: int | None = None) -> bool:
        self.hushed.append(turn)
        return turn in (None, self.turn)


class Judge:
    """Is sure at once; keeps what it was given."""

    def __init__(self, sure: bool = True, on_feed: Callable[[], None] = lambda: None) -> None:
        self.sure, self.on_feed = sure, on_feed
        self.heard = np.arange(3 * VAD_FRAME, dtype=np.float32)
        self.resets, self.spoken = 0, ""

    def feed(self, _frame: Samples, played: Callable[[float], Samples], spoken: str) -> bool:
        assert len(played(0.5)) == RATE // 2
        self.spoken = spoken
        self.on_feed()
        return self.sure

    def reset(self) -> None:
        self.resets += 1


class Listener:
    """Notes what a hands-free listener is given."""

    def __init__(self) -> None:
        self.captures, self.frames = 0, []  # type: tuple[int, list[Samples]]

    def start_capture(self) -> None:
        self.captures += 1

    def feed(self, frame: Samples) -> None:
        self.frames.append(frame)


def _app(mouth: Voice, judge: Judge, *, hands_free: bool = False, barge_in: bool = True) -> Any:
    from openskydive.app import App

    app = object.__new__(App)
    app.config = Config(barge_in=barge_in)
    app._ready, app._recording, app._hands_free, app._hf_asleep = True, False, hands_free, False
    app._mouth, app._barge_in = mouth, judge  # type: ignore[assignment] - stand-ins
    app._hands_free_listener = Listener() if hands_free else None  # type: ignore[assignment] - stand-in
    app._pending = app._open_question = None
    app._pending_listen_window = True
    return app


FRAME = np.zeros(VAD_FRAME, np.float32)


def test_the_app_falls_silent_only_for_what_was_being_said() -> None:
    mouth = Voice()
    app = _app(mouth, judge := Judge())
    app._on_audio_frame(FRAME)
    assert mouth.hushed == [7] and judge.spoken == FISH
    assert app._pending_listen_window is False

    # While the words were worked out, another text began. It has not been talked over and is said to its end.
    late = Voice()
    app = _app(late, Judge(on_feed=lambda: setattr(late, "turn", 8)), hands_free=True)
    app._on_audio_frame(FRAME)
    assert late.hushed == [7] and app._hands_free_listener.captures == 0


def test_nothing_is_judged_when_the_setting_is_off_or_nobody_is_sure() -> None:
    for judge, barge_in in ((Judge(), False), (Judge(sure=False), True)):
        mouth = Voice()
        _app(mouth, judge, barge_in=barge_in)._on_audio_frame(FRAME)
        assert mouth.hushed == []


def test_each_text_is_compared_afresh() -> None:
    mouth = Voice()
    app = _app(mouth, judge := Judge(sure=False))
    for turn in (7, 7, 8, 8, 9):
        mouth.turn = turn
        app._on_audio_frame(FRAME)
    assert judge.resets == 3


def test_hands_free_hears_the_words_that_stopped_the_voice() -> None:
    app = _app(Voice(), judge := Judge(), hands_free=True)
    app._on_audio_frame(FRAME)
    assert app._hands_free_listener.captures == 1
    assert np.array_equal(np.concatenate(app._hands_free_listener.frames), judge.heard)
    assert {len(f) for f in app._hands_free_listener.frames} == {VAD_FRAME}


@pytest.mark.parametrize(
    ("text", "question", "taken"),
    [
        ("the fish yellow and the water", None, False),  # an echo must not become a request
        ("so the water and the fish", None, False),
        ("open notepad", None, True),
        ("the water", "The fish or the water?", True),  # an answer may repeat the question
    ],
)
def test_an_echo_never_becomes_a_request(text: str, question: str | None, taken: bool) -> None:
    app = _app(Voice(), Judge(), hands_free=True)
    app._open_question = question  # type: ignore[assignment] - only whether there is one matters here
    app._on_audio_frame(FRAME)
    requests: list[str] = []
    app._request = lambda t, **_kw: requests.append(t)  # type: ignore[method-assign]
    app._running = 0
    app.session = SimpleNamespace(macros=None)  # type: ignore[assignment] - nothing else is read
    app._heard(text, time.perf_counter(), hands_free=True)
    assert requests == ([text] if taken else [])


def test_what_is_said_later_or_with_the_talk_key_is_always_a_request() -> None:
    app = _app(Voice(), Judge(), hands_free=True)
    app._on_audio_frame(FRAME)
    requests: list[str] = []
    app._request = lambda t, **_kw: requests.append(t)  # type: ignore[method-assign]
    app._running = 0
    app.session = SimpleNamespace(macros=None)  # type: ignore[assignment] - nothing else is read
    app._heard("the water", time.perf_counter() + 5, hands_free=True)
    app._heard("the fish", time.perf_counter())
    assert requests == ["the water", "the fish"]
