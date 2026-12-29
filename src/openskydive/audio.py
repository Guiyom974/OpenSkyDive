"""Microphone and loudspeaker.

The microphone stream is opened ahead of time but only started while the talk key is held: opening takes about 100 ms,
which would cut off the first word, starting takes 3 ms. A stream that is not started delivers no sound, so nothing is
ever recorded outside of that. Recordings stay in memory and are dropped after transcription.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any, Final

import comtypes
import numpy as np
import numpy.typing as npt
import sounddevice as sd

log = logging.getLogger(__name__)

Samples = npt.NDArray[np.float32]

RATE: Final = 16000
MAX_SECONDS = 60
# People let go of the key while still finishing the last syllable.
TAIL_S = 0.15


class AudioError(RuntimeError):
    """No usable microphone or loudspeaker; the message can be shown to the user."""


class AudioDevice(comtypes.IUnknown):
    """The one method needed of Windows' ``IMMDevice``; the others only keep their places."""

    _iid_ = comtypes.GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "Activate",
            [
                ctypes.POINTER(comtypes.GUID),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.POINTER(comtypes.IUnknown)),
            ],
        ),
        comtypes.STDMETHOD(comtypes.HRESULT, "OpenPropertyStore"),
        comtypes.STDMETHOD(comtypes.HRESULT, "GetId", [ctypes.POINTER(ctypes.c_wchar_p)]),
    ]


class _Meter(comtypes.IUnknown):
    """The one method needed of Windows' ``IAudioMeterInformation``; the others only keep their places."""

    _iid_ = comtypes.GUID("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")
    _methods_ = [
        comtypes.STDMETHOD(comtypes.HRESULT, "GetPeakValue", [ctypes.POINTER(ctypes.c_float)]),
        comtypes.STDMETHOD(comtypes.HRESULT, "GetMeteringChannelCount", [ctypes.POINTER(ctypes.c_uint)]),
        comtypes.STDMETHOD(comtypes.HRESULT, "GetChannelsPeakValues", [ctypes.c_uint, ctypes.POINTER(ctypes.c_float)]),
        comtypes.STDMETHOD(comtypes.HRESULT, "QueryHardwareSupport", [ctypes.POINTER(ctypes.c_uint)]),
    ]


class AudioDevices(comtypes.IUnknown):
    """The one method needed of Windows' ``IMMDeviceEnumerator``."""

    _iid_ = comtypes.GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        comtypes.STDMETHOD(comtypes.HRESULT, "EnumAudioEndpoints"),
        comtypes.STDMETHOD(
            comtypes.HRESULT,
            "GetDefaultAudioEndpoint",
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.POINTER(AudioDevice))],
        ),
    ]


def default_devices(role: int = 0) -> tuple[str, str]:
    """Return Windows' identifiers of the default loudspeaker and microphone; empty where there is none.

    ``role`` is ``0`` for console (default audio) or ``2`` for communications.
    """
    comtypes.CoInitialize()
    found = []
    devices: Any = comtypes.CoCreateInstance(comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), AudioDevices)
    for flow in (0, 1):  # 0 plays, 1 records
        device: Any = ctypes.POINTER(AudioDevice)()
        name = ctypes.c_wchar_p()
        try:
            devices.GetDefaultAudioEndpoint(flow, role, ctypes.byref(device))
            device.GetId(ctypes.byref(name))
            found.append(name.value or "")
        except comtypes.COMError:
            found.append("")
    return found[0], found[1]


class MediaProbe:
    """Tell whether sound is playing on the default loudspeaker, so hands-free listening can wait (R6).

    Reads the peak level of the default playback device through the Windows MMDevice API. Any trouble (no audio
    device, COM not answering) counts as "not playing", so listening never breaks because of the probe.
    """

    def __init__(self, threshold: float = 0.004) -> None:
        self._threshold = threshold
        self._meter: Any = None
        self._broken = False
        self._lock = threading.Lock()

    def _open(self) -> Any:
        if self._meter is not None:
            return self._meter
        comtypes.CoInitialize()
        devices: Any = comtypes.CoCreateInstance(comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), AudioDevices)
        device: Any = ctypes.POINTER(AudioDevice)()
        devices.GetDefaultAudioEndpoint(0, 0, ctypes.byref(device))
        meter: Any = ctypes.POINTER(comtypes.IUnknown)()
        device.Activate(ctypes.byref(_Meter._iid_), 0x17, None, ctypes.byref(meter))
        self._meter = meter.QueryInterface(_Meter)
        return self._meter

    def peak(self) -> float:
        """Return the current peak level of the default loudspeaker (0..1), or 0 when it cannot be read."""
        if self._broken:
            return 0.0
        with self._lock:
            try:
                value = ctypes.c_float()
                self._open().GetPeakValue(ctypes.byref(value))
                return float(value.value)
            except Exception:  # noqa: BLE001 - a missing audio device or COM trouble must never stop listening
                self._broken = True
                return 0.0

    def playing(self) -> bool:
        """Return whether something is clearly playing on the default loudspeaker."""
        return self.peak() > self._threshold


class _Library:
    """PortAudio reads the list of devices only when it starts, so it is restarted after a headset was plugged in."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.devices = default_devices()
        self.users: list[Callable[[], None] | weakref.WeakMethod[Callable[[], None]]] = []

    def refresh(self) -> None:
        """Restart PortAudio if the default devices changed; every open stream is closed first."""
        with self.lock:
            now = default_devices()
            if now == self.devices:
                return
            alive: list[Callable[[], None] | weakref.WeakMethod[Callable[[], None]]] = []
            for entry in list(self.users):
                if isinstance(entry, weakref.WeakMethod):
                    close = entry()
                    if close is None:
                        continue
                    alive.append(entry)
                    close()
                else:
                    alive.append(entry)
                    entry()
            self.users[:] = alive
            sd._terminate()
            sd._initialize()
            self.devices = now
            log.info("audio devices changed")


_library: _Library | None = None
_library_lock = threading.Lock()


def _shared_library() -> _Library:
    global _library  # noqa: PLW0603 - PortAudio itself is one per process
    with _library_lock:  # two threads may construct the first microphone at once (round 3, R14)
        _library = _library or _Library()
    return _library


def _wasapi_device(kind: str, name: str = "") -> int:
    """Find a device of Windows' own audio system, the one with the lowest delay.

    Args:
        kind: ``input`` or ``output``.
        name: Part of the wanted device's name; empty for the Windows default.

    Raises:
        AudioError: if there is none.
    """
    api = next((a for a in sd.query_hostapis() if "WASAPI" in a["name"]), None)
    if api is None:
        raise AudioError("Windows audio is not available")
    if name:
        for number in api["devices"]:
            info = sd.query_devices(number)
            if info[f"max_{kind}_channels"] > 0 and name.casefold() in info["name"].casefold():
                return int(number)
        raise AudioError(f'no {kind} device is called "{name}"')
    if api[f"default_{kind}_device"] < 0:
        raise AudioError("there is no microphone" if kind == "input" else "there is no loudspeaker")
    return int(api[f"default_{kind}_device"])


def list_microphones() -> list[str]:
    """Return the distinct WASAPI microphone names available on this machine."""
    try:
        api = next((a for a in sd.query_hostapis() if "WASAPI" in a["name"]), None)
        if api is None:
            return []
        names: list[str] = []
        seen: set[str] = set()
        for number in api["devices"]:
            info = sd.query_devices(number)
            if info["max_input_channels"] > 0:
                name = str(info["name"]).strip()
                if name and name.casefold() not in seen:
                    seen.add(name.casefold())
                    names.append(name)
        return names
    except sd.PortAudioError:
        return []


class Microphone:
    """Records between :meth:`start` and :meth:`stop`, and can stream 32 ms frames when listening is active."""

    def __init__(self, name: str = "") -> None:
        """Choose the microphone whose name contains ``name``, or the Windows default."""
        self._name = name
        self._stream: sd.InputStream | None = None
        self._lock = threading.Lock()
        self._blocks: list[Samples] = []
        self._length = 0
        self._recording = False
        self._overflowed = False
        # When the talk key came up; ``None`` while it is held, or when nobody said.
        self._released_at: float | None = None
        self._on_block: Callable[[Samples], None] | None = None
        self._frame_tail: Samples = np.zeros(0, np.float32)
        # Loudness of the latest block, 0 to 1, for the meter in the bar.
        self.level = 0.0
        self._library = _shared_library()
        self._library.users.append(self.close)

    @property
    def overflowed(self) -> bool:
        """Whether the last recording reached the 60 s buffer limit and was cut off (round 3, R14)."""
        with self._lock:
            return self._overflowed

    @property
    def closed(self) -> bool:
        """Whether the PortAudio stream is not open right now (round 3, R14)."""
        return self._stream is None

    def close_owned(self, owner: str) -> None:
        """Release the device on behalf of an audio owner such as the monitor or shutdown (round 3, R14)."""
        log.debug("audio: %s closes the microphone", owner)
        self.close()

    def prepare(self) -> None:
        """Open the stream without starting it.

        Raises:
            AudioError: if there is no microphone or Windows denies access to it.
        """
        with self._library.lock:
            self._library.refresh()
            if self._stream is not None:
                return
            try:
                self._stream = sd.InputStream(
                    device=_wasapi_device("input", self._name),
                    samplerate=RATE,
                    channels=1,
                    dtype="float32",
                    latency="low",
                    extra_settings=sd.WasapiSettings(auto_convert=True),
                    callback=self._collect,
                )
            except sd.PortAudioError as exc:
                log.warning("microphone: %s", exc)
                raise AudioError(
                    "I cannot use the microphone. Check Settings > Privacy & security > Microphone"
                ) from exc

    def _collect(self, block: Samples, _frames: int, _time: Any, _status: Any) -> None:
        mono = block[:, 0].copy()
        self.level = min(1.0, float(np.abs(mono).max()) * 3)
        cb: Callable[[Samples], None] | None = None
        frames: list[Samples] = []
        with self._lock:
            if self._recording:
                if self._length < RATE * MAX_SECONDS:
                    self._blocks.append(mono)
                    self._length += len(mono)
                else:
                    # The utterance hit the buffer limit: keep the first 60 s and report the cut (round 3, R14).
                    self._overflowed = True
            cb = self._on_block
            if cb is not None:
                buf = np.concatenate((self._frame_tail, mono)) if len(self._frame_tail) else mono
                step = 512
                pos = 0
                while pos + step <= len(buf):
                    frames.append(buf[pos : pos + step])
                    pos += step
                self._frame_tail = buf[pos:].copy()
        if cb is not None:
            for frame in frames:
                cb(frame)

    def _start_stream(self) -> None:
        """Ensure the underlying PortAudio stream is started, retrying once if the device changed."""
        for attempt in (1, 2):
            self.prepare()
            assert self._stream is not None  # noqa: S101 - prepare() raised otherwise
            try:
                if not self._stream.active:
                    self._stream.start()
                return
            except sd.PortAudioError as exc:
                # The device went away after the stream was opened, for example a headset that was switched off.
                self.close()
                if attempt == 2:
                    raise AudioError("the microphone stopped working") from exc

    def start(self, on_block: Callable[[Samples], None] | None = None) -> None:
        """Begin recording into the utterance buffer, optionally also delivering 32 ms frames to ``on_block``.

        Raises:
            AudioError: if the microphone cannot be used.
        """
        with self._lock:
            self._blocks, self._length = [], 0
            self._overflowed = False  # every utterance starts with a fresh buffer (round 3, R14)
            self._released_at = None
            self._recording = True
            if on_block is not None:
                self._on_block = on_block
                self._frame_tail = np.zeros(0, np.float32)
        self._start_stream()

    def snapshot(self, last: int | None = None) -> Samples:
        """Return a copy of the audio buffered so far during an active recording (or only the last ``last`` samples)."""
        if last is not None and last <= 0:
            return np.zeros(0, np.float32)
        with self._lock:
            if not self._blocks:
                return np.zeros(0, np.float32)
            if last is None or self._length <= last:
                return np.concatenate(self._blocks)
            picked: list[Samples] = []
            needed = last
            for block in reversed(self._blocks):
                if len(block) >= needed:
                    picked.append(block[-needed:])
                    break
                picked.append(block)
                needed -= len(block)
            picked.reverse()
            return np.concatenate(picked) if len(picked) > 1 else picked[0].copy()

    def start_listening(self, on_block: Callable[[Samples], None]) -> None:
        """Stream 32 ms frames to ``on_block`` without buffering an utterance (for barge-in or hands-free)."""
        with self._lock:
            self._on_block = on_block
            self._frame_tail = np.zeros(0, np.float32)
        self._start_stream()

    def stop_listening(self) -> None:
        """Stop streaming frames; stops the device stream too unless push-to-talk is currently recording."""
        with self._lock:
            self._on_block = None
            self._frame_tail = np.zeros(0, np.float32)
            should_stop = not self._recording
        if should_stop and self._stream is not None:
            try:
                self._stream.stop()
            except sd.PortAudioError as exc:
                log.warning("microphone: %s", exc)
                self.close()
            self.level = 0.0

    def release(self) -> None:
        """Note that the talk key came up: the tail that :meth:`stop` still records counts from now."""
        with self._lock:
            self._released_at = time.perf_counter()

    def stop(self) -> Samples:
        """End the recording and return it as 16 kHz mono.

        The recording goes on for a short tail, because people let go of the key while still speaking. Whatever the
        caller did since :meth:`release`, such as a first recognition, was recorded too and counts towards it.
        """
        with self._lock:
            released_at = self._released_at
        passed = 0.0 if released_at is None else time.perf_counter() - released_at
        time.sleep(max(0.0, TAIL_S - passed))
        with self._lock:
            self._recording = False
            self._released_at = None
            blocks, self._blocks, self._length = self._blocks, [], 0
            should_stop = self._on_block is None
        if should_stop and self._stream is not None:
            try:
                self._stream.stop()
            except sd.PortAudioError as exc:
                log.warning("microphone: %s", exc)
                self.close()
        if should_stop:
            self.level = 0.0
        return np.concatenate(blocks) if blocks else np.zeros(0, np.float32)

    def close(self) -> None:
        """Release the device, even under a recording (round 3, R14)."""
        with self._lock:
            if self._recording:
                log.debug("audio: close() interrupts a recording")
            self._recording = False
            self._on_block = None
            self._blocks, self._length = [], 0
            self._frame_tail = np.zeros(0, np.float32)
        with self._library.lock:
            if self._stream is not None:
                self._stream.close(ignore_errors=True)
                self._stream = None


def _resample_to_16k(samples: Samples, rate: int) -> Samples:
    """Resample ``samples`` from ``rate`` to 16 kHz for echo comparison."""
    if rate == RATE or len(samples) == 0:
        return samples.astype(np.float32, copy=False)
    target_len = max(1, round(len(samples) * RATE / rate))
    x_new = np.linspace(0.0, len(samples) - 1, target_len, dtype=np.float32)
    x_old = np.arange(len(samples), dtype=np.float32)
    return np.interp(x_new, x_old, samples).astype(np.float32)


# Sound handed to Windows ahead of time. Its own default of 10 ms leaves a gap whenever the program is busy for a
# moment; falling silent does not wait for it, because the stream is then thrown away with what it holds.
AHEAD_S = 0.15
# How often a loudspeaker that goes away in the middle of a sentence is opened again.
MAX_REOPEN = 3


class Loudspeaker:
    """Plays one piece of sound at a time, can be cut off within 20 ms, and keeps a short echo reference."""

    def __init__(self) -> None:
        """Nothing is opened until something is played."""
        self._library = _shared_library()
        self._lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._stream: sd.OutputStream | None = None
        self._stream_rate = 0
        self._stream_device = -1
        # Enough to take the own voice out of what the microphone heard (see openskydive.interrupt).
        self._max_echo = int(4.5 * RATE)
        self._echo_buf: Samples = np.zeros(self._max_echo, np.float32)
        self._echo_pos = 0
        self._echo_len = 0
        self._echo_at = 0.0
        self._playing = False
        if hasattr(self._library, "users"):
            self._library.users.append(weakref.WeakMethod(self.close))

    @property
    def is_playing(self) -> bool:
        """Return whether audio is currently being written to the loudspeaker."""
        return self._playing

    def echo_window(self, seconds: float = 0.4) -> Samples:
        """Return the trailing ``seconds`` of 16 kHz playback audio for echo comparison."""
        keep = max(1, min(self._max_echo, int(seconds * RATE)))
        with self._lock:
            if self._echo_len == 0 or time.perf_counter() - self._echo_at > max(seconds, 0.5):
                return np.zeros(0, np.float32)
            take = min(keep, self._echo_len)
            start = (self._echo_pos - take) % self._max_echo
            if start + take <= self._max_echo:
                return self._echo_buf[start : start + take].copy()
            first = self._max_echo - start
            out = np.empty(take, np.float32)
            out[:first] = self._echo_buf[start:]
            out[first:] = self._echo_buf[: take - first]
            return out

    def played(self, seconds: float) -> Samples:
        """Return the last ``seconds`` that were sent to the loudspeaker, with silence for the time since then."""
        with self._lock:
            pause = self._pause_locked()
        keep = max(0, int(seconds * RATE) - pause)
        sound = np.zeros(int(seconds * RATE), np.float32)
        with self._lock:
            take = min(keep, self._echo_len)
            if take:
                sound[keep - take : keep] = self._echo_buf[np.arange(self._echo_pos - take, self._echo_pos)]
        return sound

    def _pause_locked(self) -> int:
        """Return for how many samples nothing was sent although the loudspeaker had played out what it held."""
        if not self._echo_at:
            return 0
        return int(max(0.0, time.perf_counter() - self._echo_at - AHEAD_S - 0.05) * RATE)

    def _write_echo(self, chunk: Samples) -> None:
        """Append ``chunk`` into the fixed-size ring buffer without allocating per block (CR54)."""
        n = len(chunk)
        if n == 0:
            return
        max_echo = self._max_echo
        if self._echo_len and (pause := min(self._pause_locked(), max_echo)):
            # The microphone went on hearing while nothing was sent, so the silence belongs in between.
            self._echo_buf[np.arange(self._echo_pos, self._echo_pos + pause) % max_echo] = 0.0
            self._echo_pos = (self._echo_pos + pause) % max_echo
            self._echo_len = min(max_echo, self._echo_len + pause)
        if n >= max_echo:
            self._echo_buf[:] = chunk[-max_echo:]
            self._echo_pos = 0
            self._echo_len = max_echo
        else:
            end = self._echo_pos + n
            if end <= max_echo:
                self._echo_buf[self._echo_pos : end] = chunk
            else:
                first = max_echo - self._echo_pos
                self._echo_buf[self._echo_pos :] = chunk[:first]
                self._echo_buf[: n - first] = chunk[first:]
            self._echo_pos = end % max_echo
            self._echo_len = min(max_echo, self._echo_len + n)
        self._echo_at = time.perf_counter()

    def _ensure_stream(self, rate: int) -> sd.OutputStream:
        """Reuse an open WASAPI output stream across consecutive sentences of a turn (CR54).

        Always acquires ``_library.lock`` before ``_stream_lock`` when refreshing PortAudio so
        ``_Library.refresh()`` calling ``self.close()`` can never self-deadlock or invert lock order.
        """
        with self._stream_lock:
            if self._stream is not None and self._stream_rate == rate:
                return self._stream
        lib_lock = getattr(self._library, "lock", None)
        cm = lib_lock if lib_lock is not None else contextlib.nullcontext()
        with cm:
            self._library.refresh()
            with self._stream_lock:
                if self._stream is not None and self._stream_rate == rate:
                    return self._stream
                self._close_stream_locked()
                device = _wasapi_device("output")
                stream = sd.OutputStream(
                    device=device,
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    latency=AHEAD_S,
                    extra_settings=sd.WasapiSettings(auto_convert=True),
                )
                if hasattr(stream, "start"):
                    stream.start()
                elif hasattr(stream, "__enter__"):
                    stream.__enter__()
                self._stream = stream
                self._stream_rate = rate
                self._stream_device = device
                return stream

    def _close_stream_locked(self, *, abort: bool = False) -> None:
        stream, self._stream = self._stream, None
        self._stream_rate = 0
        self._stream_device = -1
        if stream is not None:
            try:
                if abort and hasattr(stream, "abort"):
                    try:
                        stream.abort(ignore_errors=True)
                    except TypeError:
                        stream.abort()
                if hasattr(stream, "close"):
                    try:
                        stream.close(ignore_errors=True)
                    except TypeError:
                        stream.close()
                elif hasattr(stream, "__exit__"):
                    stream.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - best-effort audio teardown
                log.debug("audio output stream close ignored: %s", exc)

    def end_turn(self, wanted: Callable[[], bool] = lambda: True) -> None:
        """Let the last words sound, then close the output stream of a finished turn (CR54).

        Closing a PortAudio stream throws away what has not sounded yet, which was the end of every answer. So
        silence is sent behind the last word until that word is out; the stream then holds nothing that matters.

        Args:
            wanted: Asked every 20 ms; once it says no, the rest is dropped at once.
        """
        with self._stream_lock:
            stream, rate = self._stream, self._stream_rate
        if stream is None:
            return
        step = max(1, rate // 50)
        silence = np.zeros((step, 1), np.float32)
        try:
            for _ in range(round((AHEAD_S + 0.1) * rate / step)):
                if not wanted():
                    self.close()
                    return
                with self._stream_lock:
                    replaced = self._stream is not stream
                    if replaced:
                        return
                    stream.write(silence)
                with self._lock:
                    self._write_echo(np.zeros(RATE // 50, np.float32))
            with self._stream_lock:
                replaced = self._stream is not stream
                if not replaced and hasattr(stream, "stop"):
                    stream.stop()  # waits for what is still to sound, unlike close()
        except sd.PortAudioError as exc:
            log.debug("the end of the speech may be missing: %s", exc)
        with self._stream_lock:
            if self._stream is stream:
                self._close_stream_locked()

    def close(self) -> None:
        """Immediately abort and close any active output stream."""
        with self._stream_lock:
            self._close_stream_locked(abort=True)

    def play(self, samples: Samples, rate: int, wanted: Callable[[], bool] = lambda: True) -> bool:
        """Play ``samples`` and wait until they are over.

        Opening the microphone of a headset, or plugging one in, can take the loudspeaker away in the middle of a
        sentence; it is then opened again and the sentence goes on where it was.

        Args:
            samples: Mono sound.
            rate: Samples per second.
            wanted: Asked every 20 ms; once it says no, the sound ends at once.

        Returns:
            Whether everything was played.

        Raises:
            AudioError: if there is no loudspeaker, or it keeps going away.
        """
        echo_full = _resample_to_16k(samples, rate)
        self._playing = True
        try:
            # 20 ms blocks so barge-in and hush() stop playback well within 150 ms.
            step = max(1, rate // 50)
            start = reopened = 0
            stream = self._ensure_stream(rate)
            while start < len(samples):
                if not wanted():
                    self.close()
                    return False
                chunk = samples[start : start + step]
                e_start = round(start * RATE / rate)
                e_end = round((start + len(chunk)) * RATE / rate)
                e_chunk = echo_full[e_start:e_end]
                with self._lock:
                    self._write_echo(e_chunk)
                try:
                    with self._stream_lock:
                        lost = self._stream is not stream
                        if not lost:
                            stream.write(chunk.reshape(-1, 1))
                except sd.PortAudioError:
                    if reopened >= MAX_REOPEN:
                        raise
                    self.close()
                    lost = True
                if not lost:
                    start += step
                    continue
                if reopened >= MAX_REOPEN:
                    raise AudioError("the loudspeaker keeps going away")
                reopened += 1
                if not wanted():
                    return False
                log.info("the loudspeaker went away while speaking; opening it again")
                stream = self._ensure_stream(rate)
                # What the lost stream still held was not heard.
                start = max(0, start - round(AHEAD_S * rate / step) * step)
        except sd.PortAudioError as exc:
            self.close()
            raise AudioError("I cannot use the loudspeaker") from exc
        finally:
            self._playing = False
        return True
