"""The microphone's single owner and its overflow report (round 3, R14)."""

from __future__ import annotations

import threading

import numpy as np

from openskydive import audio
from openskydive.audio import AudioError, Samples
from openskydive.audio_control import AudioController, AudioState


class _Mic:
    """A microphone that records opens and closes instead of touching PortAudio."""

    def __init__(self, *, fails: bool = False) -> None:
        self.events: list[str] = []
        self._fails = fails

    def start_listening(self, _sink: object) -> None:
        if self._fails:
            raise AudioError("the microphone is busy")
        self.events.append("MIC_OPENED")

    def stop_listening(self) -> None:
        self.events.append("MIC_CLOSED")


def _controller(mic: object | None) -> tuple[AudioController, list[Samples]]:
    frames: list[Samples] = []
    return AudioController(mic, frames.append), frames


def test_monitoring_opens_the_sink_once_and_closes_it_once() -> None:
    mic = _Mic()
    control, _frames = _controller(mic)
    control.arm_monitoring()
    control.arm_monitoring()
    assert mic.events == ["MIC_OPENED"] and control.monitoring
    assert control.state is AudioState.MONITORING
    control.release_monitoring()
    control.release_monitoring()
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED"]
    assert not control.monitoring and control.state is AudioState.IDLE


def test_a_talk_closes_the_sink_refuses_sleep_and_restores_monitoring() -> None:
    mic = _Mic()
    control, _frames = _controller(mic)
    control.arm_monitoring()
    control.talking(True)
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED"], "frames flowed under a recording"
    assert control.state is AudioState.TALKING and not control.monitoring
    assert control.sleep() is False, "sleep closed the stream under a recording"
    control.talking(False)
    assert control.state is AudioState.MONITORING and control.monitoring
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED", "MIC_OPENED"]


def test_sleep_closes_the_stream_and_frames_do_not_start_until_a_wake() -> None:
    mic = _Mic()
    control, _frames = _controller(mic)
    control.arm_monitoring()
    assert control.sleep() is True
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED"] and control.state is AudioState.SLEEPING
    control.arm_monitoring()
    assert not control.monitoring, "frames started again without a wake"
    assert control.wake() is True
    assert control.monitoring and control.state is AudioState.MONITORING
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED", "MIC_OPENED"]


def test_sleep_is_refused_while_the_mouth_speaks() -> None:
    mic = _Mic()
    control, _frames = _controller(mic)
    control.arm_monitoring()
    control.speaking(True)
    assert control.state is AudioState.SPEAKING
    assert control.sleep() is False
    assert control.monitoring, "the echo window lost its stream while speaking"
    control.speaking(False)
    assert control.state is AudioState.MONITORING
    assert control.sleep() is True


def test_shutdown_closes_once_and_every_later_call_is_a_no_op() -> None:
    mic = _Mic()
    control, _frames = _controller(mic)
    control.arm_monitoring()
    control.shutdown()
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED"] and control.state is AudioState.CLOSED
    control.arm_monitoring()
    control.talking(True)
    control.shutdown()
    assert mic.events == ["MIC_OPENED", "MIC_CLOSED"], "the closed controller touched the microphone again"
    assert control.wake() is False and control.sleep() is False


def test_a_microphone_that_cannot_open_leaves_monitoring_off() -> None:
    control, _frames = _controller(_Mic(fails=True))
    control.arm_monitoring()
    assert not control.monitoring and control.state is AudioState.MONITORING
    control.release_monitoring()
    assert control.state is AudioState.IDLE


def test_taking_over_another_microphone_closes_the_previous_one() -> None:
    first, second = _Mic(), _Mic()
    control, _frames = _controller(first)
    control.arm_monitoring()
    control.set_microphone(second)
    assert first.events == ["MIC_OPENED", "MIC_CLOSED"]
    assert control.state is AudioState.IDLE and not control.monitoring
    control.arm_monitoring()
    assert second.events == ["MIC_OPENED"]


def _bare_microphone() -> audio.Microphone:
    """A Microphone with its own state only: no PortAudio stream is opened (round 3, R14)."""
    mic = object.__new__(audio.Microphone)
    mic._lock = threading.Lock()
    mic._blocks = []
    mic._length = 0
    mic._recording = True
    mic._overflowed = False
    mic._on_block = None
    mic._frame_tail = np.zeros(0, np.float32)
    mic.level = 0.0
    return mic


def test_the_capture_buffer_reports_a_cut_off_at_sixty_seconds() -> None:
    mic = _bare_microphone()
    mic._length = audio.RATE * audio.MAX_SECONDS
    mic._collect(np.zeros((512, 1), np.float32), 512, None, None)
    assert mic.overflowed is True
    assert mic._length == audio.RATE * audio.MAX_SECONDS, "the buffer grew past its limit"
    # The next utterance starts with a fresh buffer: start() clears the flag before recording again.
    mic._recording = False
    mic._overflowed = False
    mic._blocks, mic._length = [], 0
    assert mic.overflowed is False
