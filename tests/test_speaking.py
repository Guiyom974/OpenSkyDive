"""Tests that what OpenSkyDive says is heard to its end: the last word, a lost loudspeaker, news that comes meanwhile.

No sound device and no model is used; the output stream and the voice are stand-ins that keep a record.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
import sounddevice as sd

from openskydive import audio, voice
from openskydive.audio import AHEAD_S, MAX_REOPEN, RATE, AudioError, Loudspeaker, Samples
from openskydive.config import Config

# --- the loudspeaker -------------------------------------------------------------------------------------------------


class Stream:
    """An output stream that keeps what was written; as in PortAudio, closing it loses what has not sounded yet."""

    opened: list[Stream] = []
    # How many blocks a stream takes before the device goes away; one entry per stream, then it never does.
    lost_after: list[int] = []

    def __init__(self, **options: Any) -> None:
        self.options = options
        self.written: list[Samples] = []
        self.calls: list[str] = []
        self.left = Stream.lost_after.pop(0) if Stream.lost_after else -1
        Stream.opened.append(self)

    def start(self) -> None:
        self.calls.append("start")

    def write(self, data: Samples) -> None:
        if self.left == len(self.written):
            raise sd.PortAudioError("device unavailable")
        self.written.append(data[:, 0].copy())

    def stop(self) -> None:
        self.calls.append("stop")

    def abort(self) -> None:
        self.calls.append("abort")

    def close(self) -> None:
        self.calls.append("close")

    @property
    def sound(self) -> Samples:
        return np.concatenate(self.written) if self.written else np.zeros(0, np.float32)


@pytest.fixture
def speaker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Loudspeaker]:
    """A loudspeaker on made-up streams."""
    Stream.opened, Stream.lost_after = [], []
    library = SimpleNamespace(refresh=lambda: None, users=[], lock=threading.RLock())
    monkeypatch.setattr(audio, "_shared_library", lambda: library)
    monkeypatch.setattr(audio, "_wasapi_device", lambda _kind, _name="": 0)
    monkeypatch.setattr(audio.sd, "OutputStream", Stream)
    made = Loudspeaker()
    yield made
    made.close()


def _ramp(seconds: float) -> Samples:
    """Return a sound in which every sample tells where it belongs."""
    return np.linspace(0.1, 0.9, int(seconds * RATE), dtype=np.float32)


def test_the_last_word_sounds_before_the_stream_is_closed(speaker: Loudspeaker) -> None:
    sound = _ramp(0.5)
    assert speaker.play(sound, RATE)
    stream = Stream.opened[0]
    assert "close" not in stream.calls, "the next sentence goes to the same stream"
    speaker.end_turn()
    assert np.array_equal(stream.sound[: len(sound)], sound)
    behind = stream.sound[len(sound) :]
    assert len(behind) >= AHEAD_S * RATE and not behind.any(), "nothing pushes the last word out of the buffer"
    assert stream.calls.index("stop") < stream.calls.index("close"), "closing first throws the last word away"


def test_the_stream_holds_enough_for_a_busy_moment(speaker: Loudspeaker) -> None:
    speaker.play(_ramp(0.1), RATE)
    assert Stream.opened[0].options["latency"] == AHEAD_S >= 0.1


def test_the_end_is_dropped_at_once_when_nobody_wants_it(speaker: Loudspeaker) -> None:
    speaker.play(_ramp(0.2), RATE)
    blocks = len(Stream.opened[0].written)
    speaker.end_turn(lambda: False)
    assert len(Stream.opened[0].written) == blocks and "stop" not in Stream.opened[0].calls
    speaker.end_turn()  # nothing is open any more, and that is fine


def test_a_sentence_goes_on_when_the_loudspeaker_comes_back(speaker: Loudspeaker) -> None:
    Stream.lost_after = [20]  # 0.4 s
    sound = _ramp(1.0)
    assert speaker.play(sound, RATE)
    first, second = Stream.opened
    assert first.calls[-1] == "close" or "abort" in first.calls
    # The lost stream still held its last 0.15 s, so these are played again, and nothing is left out.
    begins = int(np.argmax(sound == second.sound[0]))
    assert begins == len(first.sound) - round(AHEAD_S * RATE / 320) * 320
    assert np.array_equal(second.sound, sound[begins:])


def test_a_loudspeaker_that_keeps_going_away_is_given_up(speaker: Loudspeaker) -> None:
    Stream.lost_after = [1] * 20
    with pytest.raises(AudioError):
        speaker.play(_ramp(1.0), RATE)
    assert len(Stream.opened) == MAX_REOPEN + 1 and not speaker.is_playing


def test_what_was_played_is_known_with_its_pauses(speaker: Loudspeaker, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(audio.time, "perf_counter", lambda: now[0])
    assert not speaker.played(1.0).any(), "nothing was played yet"
    sound = _ramp(0.5)
    speaker.play(sound, RATE)
    assert np.array_equal(speaker.played(0.5), sound)
    assert np.array_equal(speaker.played(1.0)[: RATE // 2], np.zeros(RATE // 2, np.float32))
    now[0] += 1.0  # nothing is sent for a while, and the microphone goes on listening
    late = speaker.played(2.0)
    quiet = int((1.0 - AHEAD_S - 0.05) * RATE)
    assert not late[-quiet + 1 :].any() and np.array_equal(late[: len(late) - quiet][-len(sound) :], sound)
    speaker.play(sound, RATE)
    both = speaker.played(2.0)
    assert np.array_equal(both[-len(sound) :], sound) and not both[-len(sound) - quiet + 1 : -len(sound)].any()


# --- the voice -------------------------------------------------------------------------------------------------------


class Stage:
    """A mouth with a made-up model and loudspeaker; every sentence waits until the test lets it end."""

    def __init__(self) -> None:
        self.said: list[str] = []
        self.speaking: list[bool] = []
        self.started = threading.Semaphore(0)
        self.go_on = threading.Semaphore(0)
        # Set while the last words sound; the test decides for how long.
        self.ending, self.ended = threading.Event(), threading.Event()
        self.ended.set()
        self.mouth = voice.Mouth.__new__(voice.Mouth)
        self.mouth.make = self._make  # type: ignore[method-assign] - stands in for the model
        self.mouth._speaker = SimpleNamespace(play=self._play, end_turn=self._end)  # type: ignore[assignment] - no device
        self.mouth.on_speaking = self.speaking.append
        self.mouth._begin()

    def _make(self, text: str) -> tuple[Any, int]:
        if text == "Broken.":
            raise Broken("the model failed")
        return text, RATE

    def _play(self, text: Any, _rate: int, wanted: Any) -> bool:
        self.said.append(text)
        self.started.release()
        while wanted():
            if self.go_on.acquire(timeout=0.005):
                return True
        self.said[-1] += " (cut)"
        return False

    def _end(self, wanted: Any) -> None:
        self.ending.set()
        while wanted() and not self.ended.wait(0.005):
            pass

    def let(self, sentences: int) -> None:
        """Let this many sentences play to their end."""
        for _ in range(sentences):
            self.go_on.release()


class Broken(Exception):
    """Like the errors of onnxruntime: an ``Exception`` of its own kind."""


@pytest.fixture
def stage() -> Iterator[Stage]:
    """A mouth that ends with the test."""
    made = Stage()
    yield made
    made.ended.set()
    made.mouth.close()


def test_news_waits_for_the_answer_that_is_being_said(stage: Stage) -> None:
    stage.mouth.say("One. Two.")
    assert stage.started.acquire(timeout=5)
    turn = stage.mouth.turn
    stage.mouth.say("News.", after=True)
    assert stage.mouth.turn == turn and stage.mouth.spoken == "One. Two. News."
    stage.let(3)
    assert stage.mouth.wait(5)
    assert stage.said == ["One.", "Two.", "News."]


def test_news_waits_even_while_the_last_word_sounds(stage: Stage) -> None:
    stage.ended.clear()
    stage.mouth.say("One.")
    stage.let(1)
    assert stage.ending.wait(5) and stage.mouth.speaking
    stage.mouth.say("News.", after=True)
    stage.ended.set()
    stage.let(1)
    assert stage.mouth.wait(5)
    assert stage.said == ["One.", "News."], "the last word was cut off"
    assert stage.speaking[0] is True and True not in stage.speaking[1:], "it never stopped speaking in between"


def test_news_is_said_at_once_when_nothing_is_being_said(stage: Stage) -> None:
    stage.let(2)
    stage.mouth.say("News.", after=True)
    assert stage.mouth.wait(5) and stage.said == ["News."]
    stage.mouth.say("", after=True)
    assert stage.mouth.wait(5) and stage.said == ["News."]


def test_an_answer_to_the_owner_takes_the_place_of_the_last_one(stage: Stage) -> None:
    stage.mouth.say("One. Two.")
    assert stage.started.acquire(timeout=5)
    stage.mouth.say("New.")
    assert stage.mouth.spoken == "New."
    _until(lambda: stage.said[0] == "One. (cut)")
    stage.let(1)
    assert stage.mouth.wait(5)
    assert stage.said == ["One. (cut)", "New."]


def test_a_late_wish_for_silence_does_not_hit_the_next_text(stage: Stage) -> None:
    stage.mouth.say("One.")
    assert stage.started.acquire(timeout=5)
    old = stage.mouth.turn
    stage.mouth.say("New.")
    assert stage.mouth.hush(old) is False and stage.mouth.speaking
    _until(lambda: stage.said[0] == "One. (cut)")
    stage.let(1)
    assert stage.mouth.wait(5) and stage.said[-1] == "New."
    stage.mouth.say("More.")
    assert stage.mouth.hush(stage.mouth.turn) is True and not stage.mouth.speaking
    assert stage.mouth.spoken == ""


def test_an_error_of_the_model_does_not_leave_the_app_mute(stage: Stage) -> None:
    stage.let(3)
    stage.mouth.say("One. Broken. Two.")
    assert stage.mouth.wait(5)
    stage.mouth.say("New.")
    assert stage.mouth.wait(5) and stage.said == ["One.", "Two.", "New."]


@pytest.mark.parametrize(
    ("sentence", "rest"),
    [
        ("The report has many pages and this is one of them.", "The rest is on the screen."),
        ("Le rapport est très long et voici une des pages.", "La suite est à l'écran."),
    ],
)
def test_a_long_text_ends_with_a_whole_sentence(sentence: str, rest: str) -> None:
    parts = voice.sentences(" ".join([sentence] * 30))
    assert parts[-1] == rest and set(parts[:-1]) == {sentence}
    assert 300 < sum(map(len, parts)) <= voice.MAX_SPOKEN


def test_a_long_text_without_sentences_ends_with_a_whole_word() -> None:
    parts = voice.sentences("word " * 300)
    assert parts[-1] == "The rest is on the screen." and parts[0].endswith(" word.")
    assert voice.sentences("Short. Text.") == ["Short.", "Text."]


# --- the app ---------------------------------------------------------------------------------------------------------


class FakeMouth:
    """Keeps what is said and how; ``speaking`` is up to the test."""

    def __init__(self) -> None:
        self.speaking = False
        self.said: list[tuple[str, bool]] = []

    def say(self, text: str, *, after: bool = False) -> None:
        self.said.append((text, after))
        self.speaking = True


def _app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, FakeMouth, list[str]]:
    """An App without windows or models, with what speaking and news use."""
    from openskydive import schedule
    from openskydive.app import App
    from openskydive.reminders import Reminders

    monkeypatch.setattr(schedule, "is_locked", lambda: False)
    app = object.__new__(App)
    app.config = Config()
    mouth = FakeMouth()
    app._mouth = mouth  # type: ignore[assignment] - stand-in
    app._running, app._pending, app._recording, app._closing = 0, None, False, False
    app._agents = SimpleNamespace(host=SimpleNamespace(working=False))  # type: ignore[assignment] - stand-in
    app._language, app._unheard, app._told_meanwhile = "", [], False
    app._alert = None
    app._reminders = Reminders(tmp_path / "reminders.json")
    app._reminders_started = True
    app._reminders_since = dt.datetime.now().astimezone()
    shown: list[str] = []
    app._show = lambda display, **_kw: shown.append(display.title)  # type: ignore[method-assign]
    return app, mouth, shown


def test_news_leaves_the_answer_on_the_bar_until_it_was_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app, mouth, shown = _app(monkeypatch, tmp_path)
    app._say("A long answer.")
    app._news("The download is done.")
    app._tell_what_waits()
    assert mouth.said == [("A long answer.", False)] and shown == []
    mouth.speaking = False
    app._tell_what_waits()
    assert mouth.said[1:] == [("The download is done.", False)] and shown == ["The download is done."]
    mouth.speaking = False
    app._tell_what_waits()
    assert len(mouth.said) == 2, "it is told once"


@pytest.mark.parametrize("busy", ["speaking", "talk key", "hands-free", "task", "question"])
def test_a_reminder_waits_and_is_not_lost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, busy: str) -> None:
    app, mouth, shown = _app(monkeypatch, tmp_path)
    past = dt.datetime.now().astimezone() - dt.timedelta(minutes=2)
    app._reminders.handle("Remind me in 1 minute to stretch", past)
    listener = SimpleNamespace(capturing=busy == "hands-free")
    app._hands_free_listener = listener  # type: ignore[assignment] - stand-in
    mouth.speaking = busy == "speaking"
    app._recording = busy == "talk key"
    app._running = int(busy == "task")
    app._pending = object() if busy == "question" else None  # type: ignore[assignment] - only whether there is one
    app._tell_what_waits()
    assert mouth.said == [] and shown == []
    mouth.speaking = app._recording = listener.capturing = False
    app._running, app._pending = 0, None
    app._tell_what_waits()
    assert mouth.said == [("Reminder: stretch", False)] and shown == ["Reminder: stretch"]


def test_missed_reminders_are_read_before_what_is_due_now(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app, mouth, _shown = _app(monkeypatch, tmp_path)
    now = dt.datetime.now().astimezone()
    app._reminders_started = False
    app._reminders_since = now - dt.timedelta(minutes=5)
    app._reminders.handle("Remind me in 1 minute to water the plants", now - dt.timedelta(minutes=30))
    app._reminders.handle("Remind me in 1 minute to stretch", now - dt.timedelta(minutes=2))
    app._tell_what_waits()
    assert len(mouth.said) == 1 and "water the plants" in mouth.said[0][0]
    mouth.speaking = False
    app._tell_what_waits()
    assert mouth.said[1] == ("Reminder: stretch", False)


@pytest.mark.parametrize(
    ("told", "speaking", "after"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_a_result_waits_only_for_what_was_said_during_its_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, told: bool, speaking: bool, after: bool
) -> None:
    app, mouth, _ = _app(monkeypatch, tmp_path)
    app._told_meanwhile, mouth.speaking = told, speaking
    app._say_about_task("Done.")
    assert mouth.said == [("Done.", after)]


@pytest.mark.parametrize("off", ["speech switched off", "talk key held"])
def test_a_result_is_not_said_when_nothing_may_be_said(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, off: str
) -> None:
    app, mouth, _ = _app(monkeypatch, tmp_path)
    app._told_meanwhile, mouth.speaking = True, True
    app.config = Config(speak=off != "speech switched off")
    app._recording = off == "talk key held"
    app._say_about_task("Done.")
    assert mouth.said == []


def test_what_is_said_during_a_task_is_remembered_until_the_next_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, _mouth, _ = _app(monkeypatch, tmp_path)
    app.guard = SimpleNamespace(stops=0)  # type: ignore[assignment] - stand-in
    app._tasks = SimpleNamespace(submit=lambda *_args: None)  # type: ignore[assignment] - nothing is carried out
    app._say("I am working on it.")
    assert app._told_meanwhile
    app._submit_work("open Notepad", "open Notepad", "open Notepad", "")
    assert not app._told_meanwhile


def _until(true: Any, timeout: float = 5.0) -> None:
    """Wait until ``true()`` holds, for things that another thread does a moment later."""
    deadline = time.monotonic() + timeout
    while not true():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.002)


def test_speaking_ends_only_after_everything_was_said(stage: Stage) -> None:
    stage.mouth.say("One.")
    assert stage.started.acquire(timeout=5)
    stage.mouth.say("News.", after=True)
    stage.let(1)
    assert stage.started.acquire(timeout=5)
    assert stage.speaking == [True] and stage.mouth.speaking
    stage.let(1)
    _until(lambda: stage.speaking == [True, False])
    assert not stage.mouth.speaking and stage.mouth.spoken == ""
