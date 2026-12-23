"""CR13: live words, early transcription, barge-in with echo gating, request queue, and hands-free listening."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMenu

from conftest import work_request
from openskydive import approval, doctor, language, theme
from openskydive.agent import Result
from openskydive.audio import RATE, Loudspeaker, Microphone, Samples
from openskydive.config import Config, ConfigError, load
from openskydive.desktop import Question
from openskydive.hud import Bar, Display
from openskydive.session import (
    MAX_QUEUED,
    QueuedRequest,
    RequestQueue,
    strip_next_prefix,
    understand_queue,
)
from openskydive.steering import Earlier, correction
from openskydive.voice import (
    LIVE_STEP_S,
    LIVE_WINDOW_S,
    VAD_FRAME,
    BargeInDetector,
    EarlyEndpoint,
    HandsFreeListener,
    LiveTranscriber,
    SileroStream,
    is_bare_cancel,
    live_words_enabled,
    match_wake_word,
    merge_live_words,
    understand_hands_free,
)
from openskydive.waiver import Waiver


class FakeClock:
    """Deterministic clock for testing timing windows without sleeping."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FakeVad:
    """Programmable frame-by-frame VAD stand-in."""

    def __init__(self, probs: list[float] | None = None, default: float = 0.0) -> None:
        self.probs = list(probs or [])
        self.default = default
        self.calls = 0

    def speech_probability(self, frame: Samples) -> float:
        self.calls += 1
        if self.probs:
            return self.probs.pop(0)
        return self.default


def _speech_like(seconds: float, freq: float = 220.0, amp: float = 0.25) -> Samples:
    """Generate a modulated tone whose 10 ms RMS envelope varies like speech."""
    t = np.arange(int(RATE * seconds), dtype=np.float32) / RATE
    envelope = 0.5 + 0.5 * np.sin(2 * np.pi * 4.5 * t)
    return (amp * envelope * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _other_speech_like(seconds: float, amp: float = 0.35) -> Samples:
    """Generate an uncorrelated signal representing a different speaker."""
    t = np.arange(int(RATE * seconds), dtype=np.float32) / RATE
    envelope = 0.5 + 0.5 * np.cos(2 * np.pi * 7.3 * t + 1.1)
    return (amp * envelope * np.sin(2 * np.pi * 370.0 * t + 0.7)).astype(np.float32)


# --- 1. Config and defaults -----------------------------------------------------------------------------------------


def test_cr13_settings_defaults_and_validation(tmp_path) -> None:
    cfg = Config()
    assert cfg.hands_free is False
    assert cfg.live_words == "auto"
    assert cfg.barge_in is True
    assert cfg.wake_word == "openskydive"
    assert cfg.listen_window_s == 8.0

    path = tmp_path / "config.toml"
    path.write_text(
        'live_words = "off"\nbarge_in = false\nhands_free = true\nwake_word = "Computer"\nlisten_window_s = 12.5\n',
        encoding="utf-8",
    )
    loaded = load(path)
    assert loaded.live_words == "off"
    assert loaded.barge_in is False
    assert loaded.hands_free is True
    assert loaded.wake_word == "computer"
    assert loaded.listen_window_s == 12.5

    for bad in ('live_words = "always"\n', 'wake_word = "   "\n', "listen_window_s = -1\n", "listen_window_s = 999\n"):
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(ConfigError):
            load(path)


# --- 2. Request queue and correction vs new request ----------------------------------------------------------------


def test_request_queue_is_fifo_with_limit_of_three() -> None:
    q = RequestQueue()
    assert len(q) == 0 and not q
    assert q.summary() == ""

    assert q.add(QueuedRequest("open the budget file", "open the budget file"))
    assert q.summary() == "Next: open the budget file"
    assert q.add(QueuedRequest("scroll down", "scroll down"))
    assert q.summary() == "Next: open the budget file (+1 more)"
    assert q.add(QueuedRequest("close tab", "close tab"))
    assert len(q) == MAX_QUEUED == 3
    assert q.summary() == "Next: open the budget file (+2 more)"

    # 4th request is refused when full.
    assert not q.add(QueuedRequest("fourth", "fourth"))
    assert len(q) == 3

    assert q.cancel_next() == QueuedRequest("open the budget file", "open the budget file")
    assert q.pop() == QueuedRequest("scroll down", "scroll down")
    assert q.clear() == 1
    assert len(q) == 0 and q.pop() is None and q.cancel_next() is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Cancel the next one", "cancel_next"),
        ("cancel next", "cancel_next"),
        ("drop the next one", "cancel_next"),
        ("skip the next one", "cancel_next"),
        ("remove the next request", "cancel_next"),
        ("clear the queue", "clear"),
        ("cancel all queued", "clear"),
        ("cancel that", None),
        ("open the next tab", None),
    ],
)
def test_queue_commands_are_recognised(text: str, expected: str | None) -> None:
    assert understand_queue(text) == expected


def test_next_prefix_is_stripped_without_breaking_next_tab() -> None:
    assert strip_next_prefix("Next: open the budget file") == "open the budget file"
    assert strip_next_prefix("next, scroll down") == "scroll down"
    assert strip_next_prefix("next tab") == "next tab"


def test_correction_vs_new_request_in_app() -> None:
    from openskydive.app import App

    app = object.__new__(App)
    stops: list[int] = []
    submitted: list[tuple[object, ...]] = []
    shown: list[Display] = []
    queue_shown: list[str] = []

    app.config = Config()
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False,
        macros=None,
        guiding=False,
        is_mode_command=lambda _t: False,
        drop_preview=lambda _ui: False,
        queue=RequestQueue(),
    )
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1), stops=0)  # type: ignore[assignment]
    app._tasks = SimpleNamespace(submit=lambda *args, **_kwargs: submitted.append(args))  # type: ignore[assignment]
    app._display = Display("acting", "Open Notepad", "Working", step=1)
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._update_queue = lambda: queue_shown.append(app.session.queue.summary())  # type: ignore[method-assign]
    app._notify_queue = lambda _title, _detail="": None  # type: ignore[method-assign]
    app._set_hands_free = lambda _on: None  # type: ignore[method-assign]
    app._running = 1
    app._keep_queue_on_stop = 0
    app._open_question = None
    app._earlier = Earlier("open Notepad", "open Notepad", "running")
    app._earlier_ended = 0.0
    app._language = ""
    app._pending = None

    # Non-correction request during a running task is queued, does not stop the running task.
    app._request("Next: open the budget file")
    assert stops == []
    assert len(submitted) == 0
    assert [q.text for q in app.session.queue.items] == ["open the budget file"]
    assert queue_shown[-1] == "Next: open the budget file"

    # A second queued request is added too.
    app._request("scroll down")
    assert len(app.session.queue) == 2

    # "Cancel the next one" removes only the oldest queued request.
    app._request("Cancel the next one")
    assert stops == []
    assert [q.text for q in app.session.queue.items] == ["scroll down"]

    # A correction is NEVER queued: it interrupts the current task while keeping the queue intact.
    app._request("no, open Paint instead")
    assert stops == [1]
    assert app._keep_queue_on_stop == 1
    assert app._running == 2
    assert len(submitted) == 1
    assert "open Paint instead" in submitted[0][1].goal
    assert [q.text for q in app.session.queue.items] == ["scroll down"]


def test_queued_request_runs_after_task_ends_and_esc_twice_clears_queue() -> None:
    from openskydive.app import App

    app = object.__new__(App)
    submitted: list[tuple[object, ...]] = []
    spoken: list[str] = []
    shown: list[Display] = []
    queue_shown: list[str] = []

    app.config = Config()
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False,
        macros=None,
        guiding=False,
        is_mode_command=lambda _t: False,
        drop_preview=lambda _ui: False,
        queue=RequestQueue(),
    )
    app.guard = SimpleNamespace(request_stop=lambda: None, stops=0)  # type: ignore[assignment]
    app._tasks = SimpleNamespace(submit=lambda *args, **_kwargs: submitted.append(args))  # type: ignore[assignment]
    app._display = Display("acting", "Task 1", "Working", step=1)
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._say = lambda text: spoken.append(text)  # type: ignore[method-assign]
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._update_badge = lambda: None  # type: ignore[method-assign]
    app._update_queue = lambda: queue_shown.append(app.session.queue.summary())  # type: ignore[method-assign]
    app._clear_overlays = lambda: None  # type: ignore[method-assign]
    app.border = SimpleNamespace(hide=lambda: None)  # type: ignore[assignment]
    app.bar = SimpleNamespace(hide=lambda: None)  # type: ignore[assignment]
    app._mouth = None
    app._ready = True
    app._pending = None
    app._running = 1
    app._keep_queue_on_stop = 0
    app._open_question = None
    app._earlier = Earlier("task 1", "task 1", "running")
    app._earlier_ended = 0.0
    app._language = ""
    app._unheard = []
    app._hands_free = False
    app._start_listen_window = lambda: None  # type: ignore[method-assign]

    app.session.queue.add(QueuedRequest("open Paint", "open Paint"))
    app._finished(work_request("task 1"), Result("done", "Done."))
    # Queued task starts immediately with _running staying 1 and queue now empty.
    assert app._running == 1
    assert len(app.session.queue) == 0
    assert len(submitted) == 1 and submitted[0][1].goal == "open Paint"
    assert queue_shown[-1] == ""

    # Stop (Esc twice) clears any remaining queue items unless it was a correction stop.
    app.session.queue.add(QueuedRequest("open Excel", "open Excel"))
    app._keep_queue_on_stop = 1
    app._stopped()
    assert len(app.session.queue) == 1  # kept on correction

    app._stopped()
    assert len(app.session.queue) == 0  # cleared by Esc twice


def test_stop_cancel_and_pending_answers_are_never_queued() -> None:
    from openskydive.app import App

    app = object.__new__(App)
    stops: list[int] = []
    settled: list[approval.Resolution] = []
    app.config = Config()
    app.session = SimpleNamespace(queue=RequestQueue())  # type: ignore[assignment]
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1))  # type: ignore[assignment]
    app._running = 1
    app._pending = SimpleNamespace(
        shown=time.perf_counter() - 2.0,
        question=Question("Delete?", "cannot undo", False),
        settle=lambda ans: settled.append(ans),
    )  # type: ignore[assignment]
    app._say = lambda _t: None  # type: ignore[method-assign]
    app._heard("yes", pressed=time.perf_counter() - 1.0)
    assert settled == [approval.Resolution.APPROVED]
    assert len(app.session.queue) == 0

    app._pending = None
    app._heard("stop")
    assert stops == [1]
    assert len(app.session.queue) == 0


def test_french_queue_and_hands_free_commands() -> None:
    t1 = language.to_english("Annule la suivante")
    assert t1 is not None and understand_queue(t1.text) == "cancel_next"

    t2 = language.to_english("Vide la file")
    assert t2 is not None and understand_queue(t2.text) == "clear"

    t3 = language.to_english("Active le mode mains libres")
    assert t3 is not None and understand_hands_free(t3.text) == "on"

    t4 = language.to_english("Désactive le mode mains libres")
    assert t4 is not None and understand_hands_free(t4.text) == "off"

    t5 = language.to_english("non, n'envoie pas")
    assert t5 is not None
    steered = correction(t5.text, Earlier("envoie le mail", "envoie le mail send", "running"))
    assert steered is not None


# --- 3. Live words and battery policy -------------------------------------------------------------------------------


def test_live_words_battery_policy() -> None:
    assert live_words_enabled("on", battery=lambda: SimpleNamespace(power_plugged=False)) is True
    assert live_words_enabled("off", battery=lambda: SimpleNamespace(power_plugged=True)) is False
    assert live_words_enabled("auto", battery=lambda: SimpleNamespace(power_plugged=True)) is True
    assert live_words_enabled("auto", battery=lambda: SimpleNamespace(power_plugged=False)) is False
    assert live_words_enabled("auto", battery=lambda: None) is True


def test_merge_live_words_joins_overlapping_windows() -> None:
    assert merge_live_words(["open", "notepad", "and"], ["notepad", "and", "write", "hello"]) == [
        "open",
        "notepad",
        "and",
        "write",
        "hello",
    ]
    assert merge_live_words(["open", "note", "pad", "and"], ["notepad", "and", "write"]) == [
        "open",
        "note",
        "pad",
        "and",
        "write",
    ]
    # Empty trailing window preserves earlier words.
    assert merge_live_words(["open", "notepad"], []) == ["open", "notepad"]


def test_live_transcriber_windows_timing_and_no_partial_logging(caplog) -> None:
    clock = FakeClock()
    seen_lengths: list[int] = []

    def fake_recognise(samples: Samples) -> str:
        seen_lengths.append(len(samples))
        if len(samples) <= RATE:
            return "open note"
        if len(samples) < int(2.0 * RATE):
            return "open notepad and write"
        return "and write hello world"

    live = LiveTranscriber(fake_recognise, clock=clock)
    assert LIVE_WINDOW_S == 2.0 and LIVE_STEP_S == 0.4

    with caplog.at_level(logging.DEBUG):
        # 0.8 s buffered -> runs full slice up to 2 s.
        assert live.step(np.zeros(int(0.8 * RATE), np.float32)) == "open note"
        # Before 400 ms elapsed -> skipped.
        clock.advance(0.2)
        assert live.step(np.zeros(int(1.0 * RATE), np.float32)) is None
        # At +400 ms -> runs again and refines earlier hypothesis.
        clock.advance(0.25)
        assert live.step(np.zeros(int(1.8 * RATE), np.float32)) == "open notepad and write"
        # Beyond 2.0 s -> only passes trailing 2.0 s window, merges with prior words.
        clock.advance(0.45)
        merged = live.step(np.zeros(int(2.6 * RATE), np.float32))
        assert merged == "open notepad and write hello world"
        assert seen_lengths[-1] == int(2.0 * RATE)

    # Privacy: partial hypotheses must never appear in logs.
    assert "open note" not in caplog.text
    assert "hello world" not in caplog.text


# --- 4. Early end and discard on resumed speech ---------------------------------------------------------------------


def test_early_endpoint_starts_on_500ms_silence_and_discards_if_speech_resumes_within_300ms() -> None:
    clock = FakeClock()
    ep = EarlyEndpoint(silence_s=0.5, grace_s=0.3, clock=clock)
    frame = np.ones(VAD_FRAME, np.float32) * 0.1

    # Speech starts.
    assert ep.feed(frame, is_speech=True) is None
    clock.advance(0.4)
    assert ep.feed(frame, is_speech=True) is None

    # Silence for 400 ms: not yet 500 ms.
    clock.advance(0.4)
    assert ep.feed(frame, is_speech=False) is None

    # Silence reaches 500 ms -> early pass triggered with generation 1.
    clock.advance(0.12)
    early = ep.feed(frame, is_speech=False)
    assert early is not None
    gen1, buf1 = early
    assert len(buf1) > 0

    # Speech resumes 150 ms later (within 300 ms!) -> early result MUST be discarded.
    clock.advance(0.15)
    assert ep.feed(frame, is_speech=True) is None
    assert ep.accept_early(gen1, "open") is None

    # Next pause: 500 ms silence -> triggers generation 2, then 300 ms passes quietly -> accepted!
    clock.advance(0.55)
    early2 = ep.feed(frame, is_speech=False)
    assert early2 is not None
    gen2, _ = early2
    assert gen2 > gen1
    clock.advance(0.32)
    assert ep.accept_early(gen2, "open notepad") == "open notepad"


def test_push_to_talk_release_early_pass_discarded_on_quick_repress() -> None:
    clock = FakeClock()
    ep = EarlyEndpoint(silence_s=0.5, grace_s=0.3, clock=clock)
    frame = np.ones(VAD_FRAME, np.float32) * 0.1
    ep.feed(frame, is_speech=True)
    gen, _ = ep.release()
    clock.advance(0.15)
    ep.repress()
    assert ep.accept_early(gen, "partial") is None


# --- 5. Barge-in and echo gating (<= 150 ms) ------------------------------------------------------------------------


def test_barge_in_stops_playback_within_150ms_with_headphones() -> None:
    clock = FakeClock()
    vad = FakeVad(default=0.85)
    detector = BargeInDetector(vad, clock=clock)
    speech = _other_speech_like(0.2)
    silence_echo = np.zeros(int(0.4 * RATE), np.float32)

    started = clock()
    triggered_at = None
    for i in range(0, len(speech) - VAD_FRAME + 1, VAD_FRAME):
        clock.advance(VAD_FRAME / RATE)
        if detector.feed(speech[i : i + VAD_FRAME], silence_echo):
            triggered_at = clock()
            break
    assert triggered_at is not None
    assert (triggered_at - started) * 1000 <= 150.0


def test_barge_in_ignores_own_playback_echo() -> None:
    clock = FakeClock()
    vad = FakeVad(default=0.9)
    detector = BargeInDetector(vad, clock=clock)
    playback = _speech_like(0.8, amp=0.6)
    # Simulated room echo: delayed by 48 ms (768 samples) and attenuated by 0.35x.
    delay = 768
    echo_mic = np.concatenate([np.zeros(delay, np.float32), playback[:-delay] * 0.35])

    triggered = False
    for i in range(int(0.2 * RATE), len(echo_mic) - VAD_FRAME + 1, VAD_FRAME):
        clock.advance(VAD_FRAME / RATE)
        echo_ref = playback[max(0, i - int(0.4 * RATE)) : i]
        if detector.feed(echo_mic[i : i + VAD_FRAME], echo_ref):
            triggered = True
            break
    assert not triggered


def test_barge_in_triggers_within_150ms_during_double_talk() -> None:
    clock = FakeClock()
    vad = FakeVad(default=0.9)
    detector = BargeInDetector(vad, clock=clock)
    playback = _speech_like(0.8, amp=0.4)
    delay = 512
    echo_part = np.concatenate([np.zeros(delay, np.float32), playback[:-delay] * 0.25])
    # User starts speaking over playback at t = 0.3 s.
    onset = int(0.3 * RATE)
    user = np.concatenate([np.zeros(onset, np.float32), _other_speech_like(0.5, amp=0.5)])
    mic = echo_part[: len(user)] + user

    triggered_at = None
    for i in range(int(0.15 * RATE), len(mic) - VAD_FRAME + 1, VAD_FRAME):
        clock.advance(VAD_FRAME / RATE)
        echo_ref = playback[max(0, i - int(0.4 * RATE)) : i]
        if detector.feed(mic[i : i + VAD_FRAME], echo_ref):
            triggered_at = clock()
            break
    assert triggered_at is not None
    assert (triggered_at - 100.0 - 0.3) * 1000 <= 150.0


def test_loudspeaker_echo_window_and_fast_stop(monkeypatch) -> None:
    writes: list[int] = []

    class FakeStream:
        def __init__(self, **_kw) -> None:
            self.aborted = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def write(self, data) -> None:
            writes.append(len(data))

        def abort(self) -> None:
            self.aborted = True

    monkeypatch.setattr("openskydive.audio._shared_library", lambda: SimpleNamespace(refresh=lambda: None))
    monkeypatch.setattr("openskydive.audio._wasapi_device", lambda _k: 0)
    monkeypatch.setattr("openskydive.audio.sd.OutputStream", FakeStream)

    speaker = Loudspeaker()
    tone = _speech_like(0.5, amp=0.4)
    # Cancel after 3 chunks (~60 ms).
    calls = 0

    def wanted() -> bool:
        nonlocal calls
        calls += 1
        return calls <= 3

    assert speaker.play(tone, RATE, wanted) is False
    assert len(writes) == 3
    assert float(np.abs(speaker.echo_window(0.2)).max()) > 0.0
    assert speaker.is_playing is False


# --- 6. Hands-free mode, wake word, safety, and UI ------------------------------------------------------------------


def test_when_hands_free_is_off_no_audio_is_processed_without_talk_key() -> None:
    from openskydive.app import App

    app = object.__new__(App)
    started_listening: list[bool] = []
    processed: list[str] = []
    app.config = Config(hands_free=False)
    app._hands_free = False
    app._ready = True
    app._recording = False
    app._mouth = None
    app._microphone = SimpleNamespace(
        start_listening=lambda _cb: started_listening.append(True),
        stop_listening=lambda: None,
    )  # type: ignore[assignment]
    app._hands_free_listener = SimpleNamespace(
        feed=lambda _frame: processed.append("audio"),
        open_window=lambda _s: processed.append("window"),
    )  # type: ignore[assignment]
    app.bar = SimpleNamespace(set_hands_free=lambda *_a, **_kw: None)  # type: ignore[assignment]
    app._update_audio_monitoring()
    app._on_audio_frame(np.ones(VAD_FRAME, np.float32))
    app._start_listen_window()

    assert started_listening == []
    assert processed == []


@pytest.mark.parametrize(
    ("transcript", "wake_word", "matched", "remainder"),
    [
        ("OpenSkyDive", "openskydive", True, ""),
        ("Open Sky Dive, open Notepad", "openskydive", True, "open Notepad"),
        ("Hey OpenSkyDive scroll down", "openskydive", True, "scroll down"),
        ("Salut OpenSkyDive, ouvre Paint", "openskydive", True, "ouvre Paint"),
        ("Computer, what time is it?", "computer", True, "what time is it?"),
        ("I watched a video about skydiving today", "openskydive", False, ""),
        ("Open the sky view window", "openskydive", False, ""),
        ("", "openskydive", False, ""),
    ],
)
def test_wake_word_matching(transcript: str, wake_word: str, matched: bool, remainder: str) -> None:
    assert match_wake_word(transcript, wake_word) == (matched, remainder)


def test_hands_free_listener_vad_gates_noise_and_supports_listening_window() -> None:
    clock = FakeClock()
    vad = FakeVad(default=0.0)
    stt_calls: list[int] = []
    heard: list[tuple[str, float]] = []

    def fake_stt(samples: Samples) -> str:
        stt_calls.append(len(samples))
        return "OpenSkyDive, open Notepad" if len(stt_calls) == 1 else "scroll down"

    listener = HandsFreeListener(
        vad=vad,
        recognise=fake_stt,
        on_request=lambda text, started: heard.append((text, started)),
        wake_word="openskydive",
        clock=clock,
    )

    noise = np.zeros(VAD_FRAME, np.float32)
    # 10 silent/noisy frames -> VAD says no speech -> STT is never called!
    for _ in range(10):
        clock.advance(0.032)
        listener.feed(noise)
    assert stt_calls == []

    # Speech triggers VAD, then 500 ms silence -> wake word matches with remainder!
    vad.default = 0.9
    for _ in range(10):
        clock.advance(0.032)
        listener.feed(_speech_like(VAD_FRAME / RATE))
    vad.default = 0.0
    for _ in range(26):
        clock.advance(0.032)
        listener.feed(noise)
    assert len(heard) == 1 and heard[0][0] == "open Notepad"

    # Listening window allows follow-up without repeating the wake word.
    listener.open_window(8.0)
    vad.default = 0.9
    for _ in range(8):
        clock.advance(0.032)
        listener.feed(_speech_like(VAD_FRAME / RATE))
    vad.default = 0.0
    for _ in range(26):
        clock.advance(0.032)
        listener.feed(noise)
    assert len(heard) == 2 and heard[1][0] == "scroll down"


def test_strict_questions_cannot_be_approved_by_hands_free_speech() -> None:
    shown = 100.0
    now = 102.0
    # Strict question: spoken yes is NEVER accepted.
    assert approval.speech_counts(shown, 101.0, now, strict=True, hands_free=True) is False
    assert approval.speech_counts(shown, 101.0, now, strict=True, hands_free=False) is False
    # Normal question on push-to-talk: speech must begin AFTER question appeared and after arm delay.
    assert approval.speech_counts(shown, 99.5, now, strict=False, hands_free=False) is False
    assert approval.speech_counts(shown, 100.5, now, strict=False, hands_free=False) is True
    # With an open hands-free microphone a spoken yes never approves: anyone in the room could say it (R7).
    assert approval.speech_counts(shown, 101.0, now, strict=False, hands_free=True) is False


def test_bar_shows_partial_live_words_queue_and_lit_microphone_in_both_themes() -> None:
    QApplication.instance() or QApplication([])
    for name, palette in (("dark", theme.NIGHT), ("light", theme.DAY)):
        assert theme.contrast(palette.quiet, palette.strap) >= 4.5, name
        assert theme.contrast(palette.active, palette.face) >= 3.0, name
        bar = Bar(palette)
        bar.set_hands_free(True)
        bar.set_queue("Next: open the budget file")
        bar.show_display(Display("listening", "open notepad and", "Let go when you are done.", partial=True))
        assert bar.mic_pill.isVisibleTo(bar)
        assert bar.queued.isVisibleTo(bar)
        assert bar.queued.text() == "Next: open the budget file"
        assert palette.quiet in bar.title.styleSheet()
        bar.set_hands_free(False)
        bar.set_queue("")
        assert not bar.mic_pill.isVisibleTo(bar)
        assert not bar.queued.isVisibleTo(bar)
        bar.close()


def test_menu_offers_hands_free_toggle_and_doctor_reports_voice_settings() -> None:
    from openskydive.app import App

    QApplication.instance() or QApplication([])
    app = object.__new__(App)
    app.config = Config()
    app._hands_free = False
    app.session = SimpleNamespace(mode="act", scope=None, waiver=Waiver())  # type: ignore[assignment]
    menu = QMenu()
    app._add_menu_entries(menu)
    hf = next(a for a in menu.actions() if a.objectName() == "hands_free")
    assert hf.isCheckable() and not hf.isChecked()

    findings = list(doctor.check_voice(Config()))
    assert findings and all(f.level in {"ok", "note"} for f in findings)


# --- 7. Review fixes: post-wake capture, timing, confirmation, concurrency, and queue/cancel rules ------------------


def test_hands_free_keeps_post_wake_words_when_speech_continues_past_wake_window() -> None:
    clock = FakeClock()
    vad = FakeVad(default=0.9)
    stt_inputs: list[int] = []
    partials: list[str] = []
    heard: list[tuple[str, float]] = []

    def fake_stt(samples: Samples) -> str:
        stt_inputs.append(len(samples))
        if len(samples) <= int(1.9 * RATE):
            return "OpenSkyDive, open the"
        return "OpenSkyDive, open the budget file"

    listener = HandsFreeListener(
        vad=vad,
        recognise=fake_stt,
        on_request=lambda text, started: heard.append((text, started)),
        on_partial=lambda text: partials.append(text),
        wake_word="openskydive",
        clock=clock,
    )

    # Speak continuously for ~2.1 s without a 500 ms pause -> wake window hits 1.8 s mid-utterance.
    for _ in range(66):
        clock.advance(0.032)
        listener.feed(_speech_like(VAD_FRAME / RATE))
    # Then pause 500 ms + 300 ms grace.
    vad.default = 0.0
    noise = np.zeros(VAD_FRAME, np.float32)
    for _ in range(28):
        clock.advance(0.032)
        listener.feed(noise)

    assert len(stt_inputs) >= 2
    # Final capture buffer retains the full post-wake speech instead of discarding before audio[-VAD_FRAME:].
    assert stt_inputs[-1] > stt_inputs[0]
    assert partials and partials[0] == "open the"
    assert [text for text, _ in heard] == ["open the budget file"]


def test_cancelling_typebox_in_idle_hands_free_mode_keeps_bar_and_mic_visible() -> None:
    from openskydive.app import App

    QApplication.instance() or QApplication([])
    app = object.__new__(App)
    app.config = Config(hands_free=True)
    app.bar = Bar(theme.NIGHT)
    app.guard = SimpleNamespace(hold=lambda _on: None)  # type: ignore[assignment]
    app._hands_free = True
    app._hands_free_listener = SimpleNamespace(in_window=False)  # type: ignore[assignment]
    app._running = 0
    app._pending = None
    app._recording = False
    app._last_window = 0
    app._monitor = None
    app._targets = ()
    app._hide_timer = QTimer(singleShot=True)
    app._display = Display("ready", "Ready")
    app.box = SimpleNamespace(isVisible=lambda: False)  # type: ignore[assignment]
    app._working_monitor = lambda: app.bar.screen().geometry() and __import__("conftest").MAIN  # type: ignore[method-assign]
    app._keep_clear = lambda: None  # type: ignore[method-assign]

    app.bar.set_hands_free(True)
    app.bar.show_display(Display("ready", "Hands-free ready"))
    app.bar.hide()
    assert not app.bar.isVisible()

    app._back_to_work()
    assert app.bar.isVisible()
    assert app.bar.mic_pill.isVisibleTo(app.bar)
    app.bar.close()


def test_hands_free_uses_perf_counter_and_allows_bare_yes_no_on_non_strict_confirm() -> None:
    from openskydive.app import CONFIRM_S, App

    assert EarlyEndpoint()._clock is time.perf_counter
    assert HandsFreeListener(FakeVad(), lambda _s: "", lambda _t, _s: None)._clock is time.perf_counter

    QApplication.instance() or QApplication([])
    app = object.__new__(App)
    opened: list[float] = []
    resets: list[int] = []
    pill_states: list[bool] = []
    app.config = Config(hands_free=True)
    app._hands_free = True
    app._hands_free_listener = SimpleNamespace(  # type: ignore[assignment]
        open_window=lambda secs: opened.append(secs),
        reset=lambda: resets.append(1),
    )
    app.bar = SimpleNamespace(  # type: ignore[assignment]
        arm=lambda _r: None,
        show_display=lambda *_a, **_kw: None,
        set_hands_free=lambda _on, window=False: pill_states.append(window),
    )
    app.guard = SimpleNamespace(  # type: ignore[assignment]
        set_prompt_open=lambda _o: None, request_stop=lambda: None, stops=0
    )
    app._hide_timer = QTimer(singleShot=True)
    app._pending = None
    app._display = Display("ready", "Hands-free ready")
    app._targets = ()
    app._working_monitor = lambda: __import__("conftest").MAIN  # type: ignore[method-assign]
    app._keep_clear = lambda: None  # type: ignore[method-assign]
    app._show = lambda *_a, **_kw: None  # type: ignore[method-assign]
    app._say = lambda _t: None  # type: ignore[method-assign]

    class ImmediateRelay:
        now = SimpleNamespace(emit=lambda fn: fn())

    app._relay = ImmediateRelay()  # type: ignore[assignment]

    def answer_yes() -> None:
        while app._pending is None:
            time.sleep(0.005)
        time.sleep(approval.ARM_S + 0.05)
        app._heard("yes", pressed=time.perf_counter() - 0.02, hands_free=True)
        assert app._pending is not None, "hands-free speech must not approve a question (R7)"
        # The bar's Yes does.
        app._pending.settle(approval.Resolution.APPROVED)

    # Non-strict question opens the listening window; a spoken yes is not counted, a click on Yes is.
    t = threading.Thread(target=answer_yes)
    t.start()
    assert app.confirm(Question("Continue?", "checking", strict=False)) is True
    t.join()
    assert opened == [CONFIRM_S]
    assert pill_states == [True, False]
    assert len(resets) == 1

    # Strict question must NOT open a direct listening window and still rejects hands-free "yes".
    opened.clear()
    resets.clear()

    def answer_strict() -> None:
        while app._pending is None:
            time.sleep(0.005)
        time.sleep(approval.ARM_S + 0.05)
        app._heard("yes", pressed=time.perf_counter() - 0.02, hands_free=True)
        assert app._pending is not None
        app._pending.settle(approval.Resolution.DECLINED)

    t2 = threading.Thread(target=answer_strict)
    t2.start()
    assert app.confirm(Question("Send?", "sends email", strict=True)) is False
    t2.join()
    assert opened == []
    assert len(resets) == 1


def test_hands_free_slow_stt_does_not_defeat_300ms_resume_discard() -> None:
    vad = FakeVad(default=0.9)
    heard: list[tuple[str, float]] = []
    calls = 0

    def slow_stt(_samples: Samples) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            time.sleep(0.32)
            return "open"
        return "open notepad"

    listener = HandsFreeListener(
        vad=vad,
        recognise=slow_stt,
        on_request=lambda text, started: heard.append((text, started)),
        live_words=False,
    )
    listener.start_capture()
    speech = _speech_like(VAD_FRAME / RATE)
    noise = np.zeros(VAD_FRAME, np.float32)

    for _ in range(5):
        listener.feed(speech)
    # 500 ms silence triggers early STT (takes 320 ms wall clock).
    vad.default = 0.0
    for _ in range(16):
        listener.feed(noise)
    assert calls == 1

    # User immediately resumes speaking within 300 ms of audio -> "open" MUST be discarded!
    vad.default = 0.9
    for _ in range(5):
        listener.feed(speech)
    assert heard == []

    # Finish speaking: 500 ms silence + 300 ms quiet grace -> commits "open notepad".
    vad.default = 0.0
    for _ in range(28):
        listener.feed(noise)
    assert [text for text, _ in heard] == ["open notepad"]


def test_live_transcriber_force_skips_jitter_drop_and_timer_is_precise() -> None:
    from openskydive.app import App

    clock = FakeClock()
    live = LiveTranscriber(lambda s: f"words {len(s)}", clock=clock)
    buf = np.zeros(int(0.8 * RATE), np.float32)
    assert live.step(buf) == f"words {len(buf)}"
    clock.advance(0.398)
    # Direct polling still gates < 400 ms, while timer-driven force=True does not skip the tick.
    assert live.step(buf) is None
    assert live.step(buf, force=True) == f"words {len(buf)}"

    QApplication.instance() or QApplication([])
    timer = QTimer(interval=400)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    assert timer.timerType() == Qt.TimerType.PreciseTimer
    # Ensure App.__init__ configures _live_timer with PreciseTimer (inspected via source contract).
    import inspect

    assert "PreciseTimer" in inspect.getsource(App.__init__)


def test_hands_free_window_expiry_and_capture_timeout_and_post_tts_window() -> None:
    from openskydive.app import App

    clock = FakeClock()
    vad = FakeVad(default=0.0)
    listening_events: list[bool] = []
    listener = HandsFreeListener(
        vad=vad,
        recognise=lambda _s: "",
        on_request=lambda _t, _s: None,
        on_listening=listening_events.append,
        capture_timeout_s=1.0,
        clock=clock,
    )

    # Window expiry notifies on_listening(False) instead of leaving Bar stuck on "Listening".
    listener.open_window(2.0)
    assert listener.in_window is True
    clock.advance(2.5)
    noise = np.zeros(VAD_FRAME, np.float32)
    listener.feed(noise)
    assert listener.in_window is False
    assert listening_events == [False]

    # Capture idle timeout returns to wake mode and notifies on_listening(False).
    listening_events.clear()
    listener.start_capture()
    for _ in range(35):
        clock.advance(0.032)
        listener.feed(noise)
    assert listener.capturing is False
    assert listening_events == [True, False]

    # App._hf_listening(False) reverts "Listening" bar back to "Hands-free ready".
    QApplication.instance() or QApplication([])
    app = object.__new__(App)
    app.config = Config(hands_free=True, listen_window_s=8.0)
    app._hands_free = True
    app._pending = None
    app._running = 0
    app._recording = False
    app._ready = True
    app._monitoring = False
    app._barge_in = None
    app._microphone = SimpleNamespace(start_listening=lambda _cb: None, stop_listening=lambda: None)  # type: ignore[assignment]
    app._hands_free_listener = listener  # type: ignore[assignment]
    app.bar = Bar(theme.NIGHT)
    app.box = SimpleNamespace(isVisible=lambda: False)  # type: ignore[assignment]
    app._hide_timer = QTimer(singleShot=True)
    app._display = Display("ready", "Listening", "Listening for your next request.")
    app._monitor = __import__("conftest").MAIN
    app._targets = ()
    app._keep_clear = lambda: None  # type: ignore[method-assign]
    app._working_monitor = lambda: __import__("conftest").MAIN  # type: ignore[method-assign]
    app._hf_listening(False)
    assert app._display.title == "Hands-free ready"
    assert not app._hands_free_listener.in_window

    # _finished waits until Mouth finishes speaking before opening listen_window_s.
    opened: list[float] = []
    app._hands_free_listener = SimpleNamespace(  # type: ignore[assignment]
        in_window=False,
        capturing=False,
        open_window=lambda secs: opened.append(secs),
    )
    mouth_state = SimpleNamespace(speaking=True)
    app._mouth = mouth_state  # type: ignore[assignment]
    app._say = lambda _t: None  # type: ignore[method-assign]
    app.border = SimpleNamespace(hide=lambda: None)  # type: ignore[assignment]
    app._update_badge = lambda: None  # type: ignore[method-assign]
    app._earlier = Earlier("x", "x", "running")
    app._earlier_ended = 0.0
    app._unheard = []
    app._language = ""
    app._running = 1
    app._pending_listen_window = False
    app.session = SimpleNamespace(queue=RequestQueue())  # type: ignore[assignment]
    app.guard = SimpleNamespace(stops=0)  # type: ignore[assignment]
    app._finished(work_request("x"), Result("done", "Done."))
    assert opened == []
    assert app._pending_listen_window is True

    mouth_state.speaking = False
    app._update_audio_monitoring()
    assert opened == [8.0]
    assert app._pending_listen_window is False
    app.bar.close()


def test_concurrent_reset_during_feed_and_stale_hands_free_request_guard() -> None:
    from openskydive.app import App

    vad = FakeVad(default=0.9)
    barge = BargeInDetector(vad)
    heard: list[str] = []
    in_stt = threading.Event()
    proceed_stt = threading.Event()

    def slow_stt(_samples: Samples) -> str:
        in_stt.set()
        proceed_stt.wait(2.0)
        return "OpenSkyDive, open Notepad"

    listener = HandsFreeListener(vad=vad, recognise=slow_stt, on_request=lambda t, _s: heard.append(t))
    speech = _speech_like(VAD_FRAME / RATE)
    echo = _speech_like(0.4, amp=0.4)
    errors: list[Exception] = []

    def barge_feeder() -> None:
        try:
            for _ in range(80):
                barge.feed(speech, echo)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def barge_resetter() -> None:
        try:
            for _ in range(80):
                barge.reset()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1, t2 = threading.Thread(target=barge_feeder), threading.Thread(target=barge_resetter)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []

    # Reset during in-flight STT discards the stale transcript instead of firing on_request.
    def feed_until_stt() -> None:
        for _ in range(60):
            listener.feed(speech)

    tf = threading.Thread(target=feed_until_stt)
    tf.start()
    assert in_stt.wait(2.0)
    listener.reset()
    proceed_stt.set()
    tf.join()
    assert heard == []

    # App._heard ignores queued hands_free=True results once hands-free has been switched off.
    app = object.__new__(App)
    app._hands_free = False
    requests: list[str] = []
    app._request = lambda text: requests.append(text)  # type: ignore[method-assign]
    app._heard("open Notepad", time.perf_counter(), hands_free=True)
    assert requests == []


def test_next_prefix_queues_instead_of_steering_and_preserves_active_language() -> None:
    from openskydive.app import App

    app = object.__new__(App)
    stops: list[int] = []
    submitted: list[tuple[object, ...]] = []
    app.config = Config()
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False,
        macros=None,
        guiding=False,
        is_mode_command=lambda _t: False,
        queue=RequestQueue(),
    )
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1), stops=0)  # type: ignore[assignment]
    app._tasks = SimpleNamespace(submit=lambda *args, **_kwargs: submitted.append(args))  # type: ignore[assignment]
    app._show = lambda *_a, **_kw: None  # type: ignore[method-assign]
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._update_queue = lambda: None  # type: ignore[method-assign]
    app._notify_queue = lambda *_a, **_kw: None  # type: ignore[method-assign]
    app._set_hands_free = lambda _on: None  # type: ignore[method-assign]
    app._running = 1
    app._keep_queue_on_stop = 0
    app._open_question = None
    app._earlier = Earlier("ouvre bloc-notes", "ouvre bloc-notes", "running")
    app._earlier_ended = 0.0
    app._language = "fr"
    app._pending = None
    app._pending_listen_window = False

    app._request("Next: also open Paint")
    assert stops == []
    assert submitted == []
    assert app._running == 1
    assert app._language == "fr"
    assert [item.text for item in app.session.queue.items] == ["also open Paint"]

    app._request("Cancel the next one")
    app._request("hands-free off")
    assert app._language == "fr"


def test_multiword_bare_cancel_stops_running_task_and_never_queues() -> None:
    from openskydive.app import App

    assert is_bare_cancel("please cancel")
    assert is_bare_cancel("cancel it")
    assert is_bare_cancel("annule")
    assert not is_bare_cancel("cancel the next one")

    app = object.__new__(App)
    stops: list[int] = []
    app.config = Config()
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False,
        macros=None,
        guiding=False,
        is_mode_command=lambda _t: False,
        queue=RequestQueue(),
    )
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1), stops=0)  # type: ignore[assignment]
    app._update_queue = lambda: None  # type: ignore[method-assign]
    app._show = lambda *_a, **_kw: None  # type: ignore[method-assign]
    app._running = 1
    app._pending = None
    app._hands_free = True
    app._earlier = Earlier("open Notepad", "open Notepad", "running")
    app._earlier_ended = 0.0
    app._open_question = None
    app._language = ""

    for phrase in ("please cancel", "cancel it", "cancel that", "annule"):
        app._heard(phrase)
    assert len(stops) == 4
    assert len(app.session.queue) == 0

    app.session.queue.add(QueuedRequest("scroll down", "scroll down"))
    app._heard("Cancel the next one")
    assert len(stops) == 4
    assert len(app.session.queue) == 0


def test_silero_stream_missing_file_is_caught_by_app_load(monkeypatch, tmp_path) -> None:
    from openskydive.app import App

    app = object.__new__(App)
    emitted: list[object] = []
    app.config = Config()
    app.session = SimpleNamespace(start=lambda: None, engine=SimpleNamespace(off=False))  # type: ignore[assignment]
    app._hands_free = False
    app._ready = False
    app._ears = None
    app._mouth = None
    app._microphone = None
    app._barge_in = None
    app._hands_free_listener = None
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda fn: emitted.append(fn)))  # type: ignore[assignment]

    monkeypatch.setattr("openskydive.app.Ears", lambda: SimpleNamespace(recognise_window=lambda _s: ""))
    monkeypatch.setattr(
        "openskydive.app.Microphone",
        lambda _m: SimpleNamespace(prepare=lambda: None),
    )
    monkeypatch.setattr(
        "openskydive.app.SileroStream",
        lambda: SileroStream(tmp_path / "missing_silero_vad.onnx"),
    )

    app._load()
    assert app._ready is True
    assert app._barge_in is None
    assert app._hands_free_listener is None
    assert len(emitted) == 1


def test_barge_in_pipeline_stops_loudspeaker_within_150ms(monkeypatch) -> None:
    lib = SimpleNamespace(refresh=lambda: None, users=[], lock=threading.RLock())
    monkeypatch.setattr("openskydive.audio._shared_library", lambda: lib)
    monkeypatch.setattr("openskydive.audio._wasapi_device", lambda _k, _n="": 0)

    class LoopbackVad:
        def speech_probability(self, frame: Samples) -> float:
            return 0.9 if float(np.abs(frame).max()) >= 1e-3 else 0.0

    clock = FakeClock()
    detector = BargeInDetector(LoopbackVad(), clock=clock)
    playback = _speech_like(1.0, amp=0.4)
    delay_samples = int(0.032 * RATE)  # 32 ms acoustic loopback delay
    onset_samples = int(0.300 * RATE)  # user starts speaking at 300 ms
    user_speech = np.concatenate([np.zeros(onset_samples, np.float32), _other_speech_like(0.7, amp=0.5)])

    speaker = Loudspeaker()
    mic = Microphone()
    mic._recording = False
    stopped = False
    stop_sample = 0
    written_samples = 0
    aborted = False

    def on_frame(frame: Samples) -> None:
        nonlocal stopped, stop_sample
        if not stopped and detector.feed(frame, speaker.echo_window(0.4)):
            stopped = True
            stop_sample = written_samples

    mic._on_block = on_frame

    class LoopbackFakeStream:
        def __init__(self, **_kw) -> None:
            self.aborted = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def write(self, data) -> None:
            nonlocal written_samples
            chunk = data[:, 0]
            start = written_samples
            end = start + len(chunk)
            written_samples = end
            clock.advance(len(chunk) / RATE)
            # Feed delayed attenuated playback echo + user speech through Microphone._collect.
            echo_slice = np.zeros(len(chunk), dtype=np.float32)
            src_start = start - delay_samples
            src_end = end - delay_samples
            if src_end > 0:
                valid_from = max(0, src_start)
                dst_offset = valid_from - src_start
                echo_slice[dst_offset:] = playback[valid_from:src_end] * 0.25
            mic_block = echo_slice + user_speech[start:end]
            mic._collect(mic_block.reshape(-1, 1), len(chunk), None, None)

        def abort(self) -> None:
            nonlocal aborted
            aborted = True
            self.aborted = True

    monkeypatch.setattr("openskydive.audio.sd.OutputStream", LoopbackFakeStream)

    assert speaker.play(playback, RATE, wanted=lambda: not stopped) is False
    assert aborted is True
    assert stop_sample >= onset_samples  # pure echo before onset did NOT trigger
    stop_delay_ms = (stop_sample - onset_samples) * 1000.0 / RATE
    assert stop_delay_ms <= 150.0


def test_hands_free_listener_one_hour_endurance_zero_false_starts() -> None:
    clock = FakeClock(start=0.0)
    vad = FakeVad(default=0.0)
    heard: list[str] = []
    near_misses = [
        "I watched a documentary about skydiving over the desert.",
        "Open the sky view panel in the simulator.",
        "Let us dive into how streaming voice detection works.",
        "Hello everyone, welcome back to the podcast.",
        "Okay, stop for a second and think about latency.",
    ]
    stt_calls = 0

    def podcast_stt(_samples: Samples) -> str:
        nonlocal stt_calls
        stt_calls += 1
        return near_misses[(stt_calls - 1) % len(near_misses)]

    listener = HandsFreeListener(
        vad=vad,
        recognise=podcast_stt,
        on_request=lambda text, _s: heard.append(text),
        wake_word="openskydive",
        clock=clock,
    )
    silence = np.zeros(VAD_FRAME, np.float32)
    speech = _speech_like(VAD_FRAME / RATE, amp=0.2)

    # Simulate 3600 s (112,500 x 32 ms frames): alternating 30 s noise and 30 s continuous speech.
    total_frames = int(3600.0 * RATE / VAD_FRAME)
    block_frames = int(30.0 * RATE / VAD_FRAME)
    for idx in range(total_frames):
        clock.advance(VAD_FRAME / RATE)
        in_speech = (idx // block_frames) % 2 == 1
        vad.default = 0.85 if in_speech else 0.0
        listener.feed(speech if in_speech else silence)
        assert len(listener._wake_frames) <= int(2.0 * RATE / VAD_FRAME) + 2

    assert stt_calls > 500
    assert heard == []

    # Verify wake word still triggers cleanly after 1 hour.
    listener._recognise = lambda _s: "OpenSkyDive, open Notepad"
    vad.default = 0.9
    for _ in range(12):
        clock.advance(VAD_FRAME / RATE)
        listener.feed(speech)
    vad.default = 0.0
    for _ in range(20):
        clock.advance(VAD_FRAME / RATE)
        listener.feed(silence)
    assert heard == ["open Notepad"]
