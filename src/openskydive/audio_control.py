"""One owner for the microphone stream's lifecycle (round 3, R14).

Monitoring (hands-free and the echo window while the mouth speaks) and push-to-talk recording both used the same
PortAudio stream, each opening and stopping it wherever they happened to run: sleep could close the stream underneath
a recording, and two paths could start or stop it twice. This module puts every open/close decision behind one
controller with a small state machine, so exactly one path opens the frame sink and exactly one path closes it:

- ``IDLE``: no frame sink; nothing needs the microphone.
- ``MONITORING``: 32 ms frames flow to the sink.
- ``TALKING``: push-to-talk recording owns the stream; the sink is stopped and sleeping is refused.
- ``SPEAKING``: the mouth is speaking; sleeping is refused so the echo window stays watched.
- ``SLEEPING``: closed until a wake; frames do not start by themselves.
- ``CLOSED``: shut down; every later call is a no-op.

The App still decides *when* monitoring is wanted, when sleep is due and when a talk begins; the controller guarantees
the pairing of opens and closes. The utterance buffer and its 60 s overflow stay in
:class:`openskydive.audio.Microphone`, reported by ``Microphone.overflowed``.
"""

from __future__ import annotations

import threading
import types
import weakref
from collections.abc import Callable
from enum import StrEnum

from openskydive.audio import AudioError, Samples


def _sink_ref(sink: Callable[[Samples], None]) -> Callable[[], Callable[[Samples], None] | None]:
    """Keep the sink without a strong back-reference (round 3, R14).

    A controller stored on its owner and holding the owner's bound method would keep the owner alive until the
    cycle collector runs, which buried test applications until a later native crash; a weak reference frees them
    at once. Callables that cannot be weakly referenced (a test list append) are kept plainly.
    """
    if isinstance(sink, types.MethodType):
        return weakref.WeakMethod(sink)
    # Any other callable (a function, a test lists append) is kept plainly: it never points back at an owner.
    holder = sink
    return lambda: holder


class AudioState(StrEnum):
    """What the microphone is doing now."""

    IDLE = "idle"
    MONITORING = "monitoring"
    TALKING = "talking"
    SPEAKING = "speaking"
    SLEEPING = "sleeping"
    CLOSED = "closed"


class AudioController:
    """Own the pairing of the microphone's frame-sink opens and closes (round 3, R14).

    Every method is safe from any thread; the PortAudio callback itself only enqueues frames through the sink the
    controller opened. A microphone that failed to open (``None``) makes every call a no-op.
    """

    def __init__(
        self,
        microphone: object | None,
        sink: Callable[[Samples], None],
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Attach ``sink`` as the only frame destination and remember the microphone."""
        self._mic = microphone
        self._sink = _sink_ref(sink)
        self._clock = clock
        self._lock = threading.RLock()
        self._state = AudioState.IDLE
        self._open = False
        self._want = False
        self._speaking = False

    @property
    def microphone(self) -> object | None:
        """The microphone this controller owns."""
        return self._mic

    @property
    def state(self) -> AudioState:
        """The current state of the microphone's stream (round 3, R14)."""
        with self._lock:
            return self._state

    @property
    def monitoring(self) -> bool:
        """Whether 32 ms frames are flowing to the sink right now."""
        with self._lock:
            return self._open

    def set_microphone(self, microphone: object | None) -> None:
        """Take ownership of the microphone the App just constructed."""
        with self._lock:
            if microphone is not self._mic:
                self._close()
                self._mic = microphone
                self._want = False
                self._state = AudioState.IDLE if self._state is not AudioState.CLOSED else AudioState.CLOSED

    def arm_monitoring(self) -> None:
        """Ask for frame streaming (hands-free or the echo window); opens the sink once."""
        with self._lock:
            if self._state is AudioState.CLOSED or self._mic is None:
                return
            self._want = True
            if self._state in {AudioState.TALKING, AudioState.SLEEPING}:
                return
            self._open_sink()
            if self._state is not AudioState.SPEAKING:
                self._state = AudioState.MONITORING

    def release_monitoring(self) -> None:
        """Drop the wish for frames and close the sink; a talk or sleep keeps its own state (round 3, R14)."""
        with self._lock:
            self._want = False
            if self._state in {AudioState.CLOSED, AudioState.SLEEPING}:
                return
            self._close_sink()
            if self._state is AudioState.MONITORING:
                self._state = AudioState.IDLE

    def talking(self, active: bool) -> None:
        """Mark the push-to-talk recording that begins or ends (round 3, R14)."""
        with self._lock:
            if self._state is AudioState.CLOSED:
                return
            if active:
                self._close_sink()  # recording owns the stream; no frames flow under it (round 3, R14)
                self._state = AudioState.TALKING
            elif self._state is AudioState.TALKING:
                self._state = AudioState.IDLE
                if self._want and not self._speaking:
                    self._open_sink()
                    self._state = AudioState.MONITORING

    def speaking(self, active: bool) -> None:
        """Mark the mouth starting or stopping speaking (round 3, R14)."""
        with self._lock:
            if self._state is AudioState.CLOSED:
                return
            self._speaking = active
            if active and self._want and self._state not in {AudioState.TALKING, AudioState.SLEEPING}:
                self._open_sink()
                self._state = AudioState.SPEAKING
            elif not active and self._state is AudioState.SPEAKING:
                self._state = AudioState.MONITORING if self._want else AudioState.IDLE
                if not self._want:
                    self._close_sink()

    def sleep(self) -> bool:
        """Close the sink and sleep; refused while recording or speaking (round 3, R14)."""
        with self._lock:
            if self._state in {AudioState.CLOSED, AudioState.TALKING, AudioState.SPEAKING, AudioState.SLEEPING}:
                return False
            self._close_sink()
            self._state = AudioState.SLEEPING
            return True

    def wake(self) -> bool:
        """Leave sleep; the stream reopens only if monitoring is still wanted."""
        with self._lock:
            if self._state is not AudioState.SLEEPING:
                return False
            if self._want and not self._speaking:
                self._open_sink()
                self._state = AudioState.MONITORING
            else:
                self._state = AudioState.IDLE
            return True

    def shutdown(self) -> None:
        """Close the sink once; every later call is a no-op (round 3, R14)."""
        with self._lock:
            if self._state is AudioState.CLOSED:
                return
            self._close_sink()
            self._want = False
            self._speaking = False
            self._state = AudioState.CLOSED

    def _open_sink(self) -> None:
        """Open the frame sink exactly once; an AudioError leaves the state unchanged."""
        if self._open or self._mic is None:
            return
        start = getattr(self._mic, "start_listening", None)
        sink = self._sink()
        if start is None or sink is None:
            return
        try:
            start(sink)
        except AudioError:
            return
        self._open = True

    def _close_sink(self) -> None:
        """Close the frame sink only when this controller opened it."""
        if not self._open:
            return
        stop = getattr(self._mic, "stop_listening", None)
        if stop is not None:
            stop()
        self._open = False

    def _close(self) -> None:
        self._close_sink()
