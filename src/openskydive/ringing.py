"""Rings for alarms and timers: a sound of Windows, again and again, until somebody answers.

Entry point: :class:`Ringer`. It works on a thread of its own, so that neither a running task nor the interface can
delay it, and it leaves a pause between two rings in which "stop" can be heard. An alarm is to wake somebody, so it
also rings when the sound is off or very low; the volume is put back afterwards, unless it was changed meanwhile.
Nothing is ever read out here: that needs an unlocked computer, a ring does not.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import winsound
from collections.abc import Callable
from pathlib import Path

from openskydive import mixer

log = logging.getLogger(__name__)

# How long something rings if nobody answers, by the kind of item. A reminder is only told, so it is not here.
RINGS_S = {"alarm": 300.0, "timer": 60.0}
SOUNDS = {"alarm": "Alarm01.wav", "timer": "Alarm05.wav"}
# From the beginning of one ring to the next; the sounds of Windows take about five seconds.
PAUSE_S = 9.0
ALARM_PERCENT = 40


def play(kind: str) -> None:
    """Play the sound for ``kind`` once, without waiting for its end."""
    sound = Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "Media" / SOUNDS.get(kind, SOUNDS["timer"])
    if sound.is_file():
        try:
            winsound.PlaySound(str(sound), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            return
        except RuntimeError:
            log.warning("the sound %s cannot be played", sound.name)
    winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)


def silence() -> None:
    """End the sound that is playing."""
    try:
        winsound.PlaySound(None, winsound.SND_PURGE)
    except RuntimeError:
        log.warning("the sound cannot be stopped")


def _make_loud() -> Callable[[], None]:
    """Turn the sound on for an alarm, and return what puts it back."""
    try:
        before = mixer.level()
        if not before.muted and before.percent >= ALARM_PERCENT:
            return lambda: None
        mixer.set_level(max(before.percent, ALARM_PERCENT))
        loud = mixer.set_muted(False)
    except mixer.MixerError as exc:
        log.warning("the volume cannot be changed for an alarm: %s", exc)
        return lambda: None

    def put_back() -> None:
        try:
            if mixer.level() == loud:
                mixer.set_level(before.percent)
                mixer.set_muted(before.muted)
        except mixer.MixerError as exc:
            log.warning("the volume cannot be put back: %s", exc)

    return put_back


class Ringer:
    """Rings for one alarm or timer at a time."""

    def __init__(
        self,
        play: Callable[[str], None] = play,
        silence: Callable[[], None] = silence,
        pause_s: float = PAUSE_S,
    ) -> None:
        """Ring with ``play`` every ``pause_s`` seconds; ``silence`` cuts a sound off."""
        self._play, self._silence, self._pause_s = play, silence, pause_s
        self._over = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def ringing(self) -> bool:
        """Return whether something rings right now."""
        return self._thread is not None and self._thread.is_alive() and not self._over.is_set()

    def start(self, kind: str) -> None:
        """Begin to ring for an "alarm" or a "timer"; one that rings already makes way."""
        self.stop()
        before, self._over = self._thread, threading.Event()
        self._thread = threading.Thread(target=self._ring, args=(kind, self._over, before), name="ringing", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """End the ringing at once; harmless if nothing rings."""
        self._over.set()

    def join(self, timeout: float | None = None) -> None:
        """Wait until the ringing has ended and the volume is put back."""
        if self._thread is not None:
            self._thread.join(timeout)

    def _ring(self, kind: str, over: threading.Event, before: threading.Thread | None) -> None:
        if before is not None:
            before.join(5)  # it puts the volume back first
        put_back = _make_loud() if kind == "alarm" else None
        end = time.monotonic() + RINGS_S.get(kind, RINGS_S["timer"])
        try:
            while not over.is_set() and time.monotonic() < end:
                self._play(kind)
                over.wait(self._pause_s)
        finally:
            self._silence()
            if put_back is not None:
                put_back()
            over.set()
