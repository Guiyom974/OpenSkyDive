"""The sound of alarms and timers: it repeats, ends by itself, stops at once, and puts the volume back.

Nothing is played: the sound, the volume and the waiting are stand-ins.
"""

from __future__ import annotations

import threading

import pytest

from openskydive import ringing
from openskydive.mixer import Level, MixerError


class Speakers:
    """A stand-in for the loudspeakers of the PC."""

    def __init__(self, percent: int, muted: bool = False) -> None:
        self.now = Level(percent, muted)

    def level(self) -> Level:
        return self.now

    def set_level(self, percent: int) -> Level:
        self.now = Level(percent, self.now.muted)
        return self.now

    def set_muted(self, muted: bool) -> Level:
        self.now = Level(self.now.percent, muted)
        return self.now


@pytest.fixture
def speakers(monkeypatch: pytest.MonkeyPatch) -> Speakers:
    fake = Speakers(10, muted=True)
    for name in ("level", "set_level", "set_muted"):
        monkeypatch.setattr(ringing.mixer, name, getattr(fake, name))
    return fake


def _ringer(played: list[str], enough: int = 3) -> tuple[ringing.Ringer, threading.Event]:
    """A ringer without pauses that reports when it has rung ``enough`` times."""
    rang = threading.Event()

    def play(kind: str) -> None:
        played.append(kind)
        if len(played) >= enough:
            rang.set()

    return ringing.Ringer(play=play, silence=lambda: played.append("silence"), pause_s=0.001), rang


def test_an_alarm_rings_again_and_again_until_it_is_stopped(speakers: Speakers) -> None:
    played: list[str] = []
    ringer, rang = _ringer(played)
    ringer.start("alarm")
    assert rang.wait(5) and ringer.ringing
    ringer.stop()
    ringer.join(5)
    assert not ringer.ringing
    assert played[:3] == ["alarm"] * 3 and played[-1] == "silence"


def test_it_ends_by_itself(speakers: Speakers, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ringing.RINGS_S, "timer", 0.02)
    played: list[str] = []
    ringer, _ = _ringer(played)
    ringer.start("timer")
    ringer.join(5)
    assert not ringer.ringing and "timer" in played


def test_an_alarm_is_heard_with_the_sound_off_and_puts_it_back(speakers: Speakers) -> None:
    played: list[str] = []
    ringer, rang = _ringer(played)
    ringer.start("alarm")
    assert rang.wait(5)
    assert speakers.now == Level(ringing.ALARM_PERCENT, False)
    ringer.stop()
    ringer.join(5)
    assert speakers.now == Level(10, True)


def test_a_volume_changed_meanwhile_is_left_alone(speakers: Speakers) -> None:
    played: list[str] = []
    ringer, rang = _ringer(played)
    ringer.start("alarm")
    assert rang.wait(5)
    speakers.now = Level(70, False)
    ringer.stop()
    ringer.join(5)
    assert speakers.now == Level(70, False)


def test_a_loud_enough_volume_and_a_timer_change_nothing(speakers: Speakers) -> None:
    played: list[str] = []
    ringer, rang = _ringer(played)
    ringer.start("timer")
    assert rang.wait(5) and speakers.now == Level(10, True)
    ringer.stop()
    speakers.now = Level(60, False)
    played.clear()
    rang.clear()
    ringer.start("alarm")
    assert rang.wait(5) and speakers.now == Level(60, False)
    ringer.stop()


def test_it_rings_without_a_volume_to_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_speakers() -> Level:
        raise MixerError("no device")

    monkeypatch.setattr(ringing.mixer, "level", no_speakers)
    played: list[str] = []
    ringer, rang = _ringer(played)
    ringer.start("alarm")
    assert rang.wait(5)
    ringer.stop()


def test_stopping_what_does_not_ring_is_harmless() -> None:
    played: list[str] = []
    ringer, _ = _ringer(played)
    ringer.stop()
    assert played == [] and not ringer.ringing


def test_the_sound_is_one_of_windows_or_the_plain_beep(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(ringing.winsound, "PlaySound", lambda *args: calls.append(args))
    monkeypatch.setattr(ringing.winsound, "MessageBeep", lambda *args: calls.append(("beep",)))
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    ringing.play("alarm")
    assert calls == [("beep",)]
    (tmp_path / "Media").mkdir()
    (tmp_path / "Media" / "Alarm01.wav").write_bytes(b"")
    ringing.play("alarm")
    assert calls[1][0] == str(tmp_path / "Media" / "Alarm01.wav")
