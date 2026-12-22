"""End of speech, stop sentences and hands-free sleep (round 3, R13)."""

from __future__ import annotations

import time

import numpy as np
import pytest

from openskydive.config import Config
from openskydive.turns import NORMAL_S, OPEN_S, SHORT_S, stops_task, wait_for
from openskydive.voice import EarlyEndpoint


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("stop", SHORT_S),
        ("Stop!", SHORT_S),
        ("go on", SHORT_S),
        ("scroll down", SHORT_S),
        ("continue", SHORT_S),
        ("arrête", SHORT_S),
        ("vas-y", SHORT_S),
        ("défile vers le bas", SHORT_S),
        ("send a mail to", OPEN_S),
        ("send a mail to the", OPEN_S),
        ("write", OPEN_S),
        ("and", OPEN_S),
        ("my", OPEN_S),
        ("envoie une lettre à", OPEN_S),
        ("ouvre le", OPEN_S),
        ("chapter 12 34", OPEN_S),
        ("send a mail", NORMAL_S),
        ("click save", NORMAL_S),
        ("chapter 12", NORMAL_S),
        ("", NORMAL_S),
    ],
)
def test_wait_for_reads_the_words_heard_so_far(text: str, expected: float) -> None:
    assert wait_for(text) == expected


def test_without_live_words_the_timing_is_todays() -> None:
    assert wait_for("stop", live=False) == NORMAL_S
    assert wait_for("send a mail to", live=False) == NORMAL_S


@pytest.mark.parametrize(
    ("text", "running", "expected"),
    [
        ("stop", True, True),
        ("Stop!", True, True),
        ("stop, that is the wrong window", True, True),
        ("stop wrong window", True, True),
        ("arrête, mauvaise fenêtre", True, True),
        ("stop the music", True, False),
        ("stop the timer", True, False),
        ("stop watching", True, False),
        ("arrête la musique", True, False),
        ("stop the music please", True, False),
        ("stop the music and the timer", True, False),
        ("stop", False, False),
        ("stopwatch", True, False),
        ("please stop", True, False),
    ],
)
def test_only_a_stop_prefix_that_names_nothing_stops_the_task(text: str, running: bool, expected: bool) -> None:
    assert stops_task(text, running=running) is expected


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _frame(amplitude: float = 0.1) -> np.ndarray:
    return np.full(512, amplitude, dtype=np.float32)


def _endpoint(clock: _Clock, **kwargs: float) -> EarlyEndpoint:
    return EarlyEndpoint(clock=clock, **kwargs)  # type: ignore[arg-type]


def test_a_short_command_ends_the_turn_after_three_hundred_ms() -> None:
    clock = _Clock()
    endpoint = _endpoint(clock)
    assert endpoint.feed(_frame(), is_speech=True) is None
    endpoint.update_silence(wait_for("stop"))
    clock.now = 0.29
    assert endpoint.feed(_frame(0.0), is_speech=False) is None
    clock.now = 0.3
    candidate = endpoint.feed(_frame(0.0), is_speech=False)
    assert candidate is not None
    gen, audio = candidate
    assert len(audio) >= 512
    assert not endpoint.ready_to_commit()
    clock.now = 0.6
    assert endpoint.ready_to_commit()
    assert endpoint.accept_early(gen, "stop") == "stop"
    assert endpoint.accept_early(gen, "stop") is None
    assert endpoint.feed(_frame(), is_speech=True) is None  # committed: nothing goes on


def test_an_open_end_keeps_the_turn_uncommitted_at_seven_hundred_ms() -> None:
    clock = _Clock()
    endpoint = _endpoint(clock)
    endpoint.feed(_frame(), is_speech=True)
    endpoint.update_silence(wait_for("send a mail to"))
    clock.now = 0.7
    candidate = endpoint.feed(_frame(0.0), is_speech=False)
    # The words still show an open end: transcription may start, but the turn cannot be committed yet.
    assert candidate is not None and candidate[0] == endpoint.generation
    assert not endpoint.ready_to_commit()
    assert endpoint.accept_early(candidate[0], "send a mail to") is None
    clock.now = 1.19
    assert endpoint.accept_early(candidate[0], "send a mail to") is None, "the turn ended before the words said so"
    clock.now = 1.2
    assert endpoint.accept_early(candidate[0], "send a mail to") == "send a mail to"


def test_any_resumed_speech_before_commitment_invalidates_the_candidate() -> None:
    clock = _Clock()
    endpoint = _endpoint(clock)
    endpoint.feed(_frame(), is_speech=True)
    clock.now = 0.5
    first = endpoint.feed(_frame(0.0), is_speech=False)
    assert first is not None
    clock.now = 0.7  # still inside the old 300 ms grace: speech resumes
    endpoint.feed(_frame(), is_speech=True)
    clock.now = 1.0
    assert endpoint.accept_early(first[0], "wrong") is None
    clock.now = 1.19
    assert endpoint.feed(_frame(0.0), is_speech=False) is None
    clock.now = 1.2
    second = endpoint.feed(_frame(0.0), is_speech=False)
    assert second is not None and second[0] != first[0]


def test_release_starts_the_final_pass_and_repress_invalidates_it() -> None:
    clock = _Clock()
    endpoint = _endpoint(clock)
    endpoint.feed(_frame(), is_speech=True)
    gen, audio = endpoint.release()
    assert len(audio) == 512 and endpoint.ready_to_commit() is False
    clock.now = 0.3
    assert endpoint.ready_to_commit()
    endpoint.repress()
    assert endpoint.accept_early(gen, "x") is None


def test_an_overflowed_utterance_is_never_committed() -> None:
    clock = _Clock()
    endpoint = _endpoint(clock, max_s=0.5)
    for step in range(20):
        clock.now = step * 0.032
        endpoint.feed(_frame(), is_speech=True)
    assert endpoint.overflowed
    clock.now = 5.0
    assert endpoint.feed(_frame(0.0), is_speech=False) is None
    assert not endpoint.ready_to_commit()
    assert endpoint.accept_early(endpoint.generation, "x") is None


def test_update_silence_refuses_anything_outside_the_table() -> None:
    endpoint = _endpoint(_Clock())
    for bad in (0.2, 0.0, 1.3):
        with pytest.raises(ValueError):
            endpoint.update_silence(bad)


def test_a_stop_sentence_stops_the_task_and_runs_nothing_else() -> None:
    from test_work_request import _idle_app, _requests

    app, stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only")
    (request,) = _requests(submitted)
    app._request("stop, that is the wrong window")
    assert stops == [1]
    assert _requests(submitted) == [request], "something else was submitted or corrected"
    assert request.control.latest_change() is None


def test_a_stop_that_names_what_to_stop_is_an_ordinary_request() -> None:
    from test_work_request import _idle_app

    app, stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only")
    app._request("stop the music")
    assert stops == [], "a named stop was mistaken for a task stop"
    assert len(submitted) > 1 or len(app.session.queue) > 0, "a named stop was swallowed instead of handled"


def test_stop_without_a_running_task_stays_a_request() -> None:
    from test_work_request import _idle_app

    app, stops, submitted, _shown = _idle_app()
    app._request("stop, wrong window")
    assert stops == []
    assert len(submitted) == 1


class _Mic:
    def __init__(self) -> None:
        self.listening = False
        self.starts = 0
        self.stops = 0

    def start_listening(self, _callback: object) -> None:
        self.listening = True
        self.starts += 1

    def stop_listening(self) -> None:
        self.listening = False
        self.stops += 1


def _hands_free_app(sleep_min: int):
    """A ready idle app with hands-free on and a fake microphone stream, as the real toggle leaves them."""
    from test_work_request import _idle_app

    app, stops, submitted, shown = _idle_app()
    app.config = Config(hands_free_sleep_min=sleep_min)
    mic = _Mic()
    app._microphone = mic
    app._mouth = None
    app._barge_in = None
    app._hands_free_listener = None
    app._recording = False
    app._monitoring = False
    app._hands_free = True
    app._hf_asleep = False
    app._hf_last_activity = time.monotonic()
    app._update_audio_monitoring()
    assert mic.listening, "hands-free did not open the microphone stream"
    return app, mic, stops, submitted, shown


def test_hands_free_sleeps_by_closing_the_microphone_and_wakes_on_a_request() -> None:
    app, mic, _stops, _submitted, shown = _hands_free_app(sleep_min=1)
    app._hf_last_activity = time.monotonic() - 61
    app._on_audio_frame(np.zeros(512, np.float32))
    assert app._hf_asleep and not mic.listening, "asleep must close the audio stream, not only ignore it"
    assert shown[-1].mode == "waiting" and shown[-1].title == "Asleep"
    assert "talk key" in shown[-1].detail
    # Nothing is started again while asleep.
    app._on_audio_frame(np.zeros(512, np.float32))
    assert not mic.listening
    # A request (typing or the talk key) wakes hands-free and opens the stream again.
    app._request("write to Anna, draft only")
    assert not app._hf_asleep and mic.listening


def test_a_running_task_keeps_hands_free_awake() -> None:
    app, mic, _stops, _submitted, _shown = _hands_free_app(sleep_min=1)
    app._running = 1
    app._hf_last_activity = time.monotonic() - 3600
    app._on_audio_frame(np.zeros(512, np.float32))
    assert not app._hf_asleep and mic.listening


def test_go_to_sleep_sleeps_at_once_when_hands_free_is_on() -> None:
    app, mic, _stops, _submitted, shown = _hands_free_app(sleep_min=10)
    app._request("go to sleep")
    assert app._hf_asleep and not mic.listening
    assert shown[-1].title == "Asleep"
