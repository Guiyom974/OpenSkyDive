"""Hearing and speaking, both on the CPU so that the GPU stays free for the models that see and plan.

Parakeet turns speech into text (25 European languages, recognised by itself). Kokoro speaks. "Stop", "yes" and "no" are
understood here by comparing words, not by a model.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np
import onnx_asr
import onnxruntime as ort
import psutil

from openskydive import approval, language, turns
from openskydive.audio import RATE, AudioError, Loudspeaker, Samples
from openskydive.paths import MODELS_DIR
from openskydive.state import words

log = logging.getLogger(__name__)

# Frames of audio kept before speech or the wake word is heard: 20 frames of 32 ms is about 640 ms of pre-roll, so the
# first quiet syllable is never cut off (R6).
PREROLL_FRAMES = 20


def apply_aliases(text: str, aliases: Mapping[str, str]) -> str:
    """Replace words the speech engine mishears with the words the owner uses (R5).

    Each alias is matched as whole words, case-insensitively and longest first, so ``"claude = Claude"`` fixes
    "open cloud" without touching "cloudy". An empty table returns the text unchanged.
    """
    if not aliases or not text:
        return text
    result = text
    for heard, written in sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True):
        key, value = heard.strip(), written.strip()
        if not key or not value:
            continue

        def written_word(_match: re.Match[str], word: str = value) -> str:
            return word

        result = re.sub(rf"(?<!\w){re.escape(key)}(?!\w)", written_word, result, flags=re.IGNORECASE)
    return result


def calibrate_threshold(room: Sequence[float], speech: Sequence[float], default: float = 0.5) -> float:
    """Pick a speech-probability threshold between a quiet room sample and a speech sample (R6).

    The threshold sits halfway between the room noise high-water mark (95th percentile) and the quietest speech
    (5th percentile). When the two samples overlap (the room was not quiet, or the speaker was not heard) the default
    is kept rather than guessing.
    """
    if not room or not speech:
        return default
    noise_high = float(np.percentile(np.asarray(room, dtype=np.float32), 95))
    speech_low = float(np.percentile(np.asarray(speech, dtype=np.float32), 5))
    if speech_low <= noise_high:
        return default
    threshold = (noise_high + speech_low) / 2.0
    return float(min(0.9, max(0.2, threshold)))


THREADS = 8
# Shorter recordings are a slip of the finger, not speech.
MIN_SECONDS = 0.25
MAX_SPOKEN = 500
# Said when a long text is not read to its end, so that the voice does not seem to break off.
_REST = {"en": "The rest is on the screen.", "fr-fr": "La suite est à l'écran."}

# CR13: streaming VAD, live partial transcripts, early end, and echo-gated barge-in.
VAD_FRAME = 512
VAD_CONTEXT = 64
LIVE_WINDOW_S = 2.0
LIVE_STEP_S = 0.4
SILENCE_END_S = 0.5
RESUME_GRACE_S = 0.3

Reply = Literal["yes", "no", "stop", "other"]

# The words of the language packs (CR10), and those of languages that have no pack yet.
_YES = language.words_for("yes") | frozenset("si sí ja sim tak ano".split())
_NO = (
    language.words_for("no")
    | language.words_for("cancel")
    | frozenset("nein não nie abbrechen cancela cancelar annulla".split())
)
_STOP = language.words_for("stop") | frozenset(
    "stopp para parar detente halt ferma fermati pare abort zatrzymaj".split()
)
_STOP_NON_LATIN = frozenset({"停止", "取消", "止めて", "やめて", "멈춰", "취소", "стоп", "отмена", "توقف", "إلغاء"})
_CANCEL = language.words_for("cancel") | frozenset("abbrechen cancela cancelar annulla anuluj".split())
# Words that may stand next to one of the above without changing it.
_POLITE = frozenset(
    "please do it go ahead now that thanks thank you merci bitte por favor per favore fais le la vas y i said".split()
)

# The language decides how text is pronounced. A few very common words are enough to tell these apart.
_LANGUAGES: dict[str, tuple[str, str, frozenset[str]]] = {
    "fr": (
        "ff_siwis",
        "fr-fr",
        frozenset("le la les des est une un dans pour avec sur pas je vous que qui et du au c'est".split()),
    ),
    "es": ("ef_dora", "es", frozenset("el los las una en con por que está es y del al no para se lo".split())),
    "it": ("if_sara", "it", frozenset("il lo gli una di che è con per non sono del della nel si e la".split())),
    "pt": ("pf_dora", "pt-br", frozenset("o os uma em com por que não é está do da para se e no na".split())),
}
_ENGLISH = frozenset("the is are and a an of to in on it that this was i you for with not has have now what".split())


def understand_reply(text: str) -> Reply:
    """Sort a spoken reply to a question into yes, no, stop or something else.

    Only a reply that consists of nothing but agreement counts as yes: "yes but not the second one" is something else.
    Polite thanks ("ok thanks", "merci") never count as spoken approval (CR56).
    """
    raw_tokens = re.sub(r"[.!?,;:¡¿。！？،]+", " ", text.casefold()).split()
    if raw_tokens and len(raw_tokens) <= 2 and any(tok in _STOP_NON_LATIN for tok in raw_tokens):
        return "stop"
    said = words(re.sub(r"\b(don['’]?t|do not)\b", "dont", text.casefold()))
    if said & _STOP and len(said - _POLITE - _STOP) == 0:
        return "stop"
    if said & _NO and len(said) <= 4:
        return "no"
    if approval.is_polite_non_approval(text):
        return "other"
    if said & _YES and not said - _YES - _POLITE:
        return "yes"
    return "other"


def is_bare_cancel(text: str) -> bool:
    """Return whether ``text`` is a bare cancel phrase (with optional polite words), excluding queue commands."""
    said = words(text.casefold())
    return bool(said & _CANCEL) and len(said - _CANCEL - _POLITE) == 0


def voice_for(text: str, english_voice: str) -> tuple[str, str]:
    """Return the Kokoro voice and language for ``text``."""
    said = re.findall(r"[\w']+", text.casefold())
    scores = {name: sum(w in common for w in said) for name, (_, _, common) in _LANGUAGES.items()}
    best = max(scores, key=lambda name: scores[name])
    if scores[best] > sum(w in _ENGLISH for w in said):
        voice, language, _ = _LANGUAGES[best]
        return voice, language
    return english_voice, "en-gb" if english_voice.startswith("b") else "en-us"


def _options() -> ort.SessionOptions:
    options = ort.SessionOptions()
    options.intra_op_num_threads = THREADS
    options.inter_op_num_threads = 1
    # Spinning threads would keep eight cores busy between requests.
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.log_severity_level = 3
    return options


def _vad_options() -> ort.SessionOptions:
    """Single-threaded ONNX options for tiny 32 ms Silero VAD frames (CR53)."""
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    options.log_severity_level = 3
    return options


class Ears:
    """Turns a recording into text."""

    def __init__(self) -> None:
        """Load the speech detector and the recogniser from the models folder."""
        cpu = ["CPUExecutionProvider"]
        self._lock = threading.Lock()
        self._detector = onnx_asr.load_vad("silero", MODELS_DIR / "vad", providers=cpu)
        self._recogniser = onnx_asr.load_model(
            "nemo-parakeet-tdt-0.6b-v3", MODELS_DIR / "stt", quantization="int8", sess_options=_options(), providers=cpu
        )
        self._recogniser.recognize(np.zeros(RATE, np.float32), sample_rate=RATE)  # the first run is slow

    def understand(self, recording: Samples) -> str:
        """Return what was said in a 16 kHz recording; empty if nobody spoke."""
        if len(recording) < RATE * MIN_SECONDS:
            return ""
        peak = float(np.abs(recording).max())
        if 0 < peak < 0.3:
            # Quiet laptop microphones are below what the detector expects; noise stays noise after this.
            recording = recording * min(0.3 / peak, 10.0)
        with self._lock:
            speech = list(self._detector.segment(recording, sample_rate=RATE))
            if not speech:
                return ""
            # One piece from first to last word: cutting out the pauses would cost words.
            first = max(0, int((speech[0][0] - 0.3) * RATE))
            last = int((speech[-1][1] + 0.3) * RATE)
            return str(self._recogniser.recognize(recording[first:last], sample_rate=RATE)).strip()

    def recognise_window(self, recording: Samples) -> str:
        """Transcribe a short live window directly without logging partial hypotheses (CR13)."""
        if len(recording) < RATE * MIN_SECONDS:
            return ""
        peak = float(np.abs(recording).max())
        if 1e-4 <= peak < 0.3:
            recording = recording * min(0.3 / peak, 10.0)
        with self._lock:
            return str(self._recogniser.recognize(recording, sample_rate=RATE)).strip()


KNOWN_VOICES: tuple[str, ...] = (
    "af_heart",
    "af_bella",
    "af_nicole",
    "af_sarah",
    "af_sky",
    "am_adam",
    "am_michael",
    "bf_emma",
    "bf_isabella",
    "bm_george",
    "bm_lewis",
    "ff_siwis",
)


class Mouth:
    """Speaks in the background, sentence by sentence, and falls silent at once when told to."""

    def __init__(self, voice: str = "af_heart", speed: float = 1.05) -> None:
        """Load the voice model."""
        from kokoro_onnx import Kokoro  # slow to import, and not needed when speech is switched off

        session = ort.InferenceSession(
            str(MODELS_DIR / "tts/kokoro-v1.0.int8.onnx"), _options(), providers=["CPUExecutionProvider"]
        )
        self._model = Kokoro.from_session(session, str(MODELS_DIR / "tts/voices-v1.0.bin"))
        if voice not in self._model.get_voices():
            raise AudioError(f'there is no voice called "{voice}"')
        self._voice, self._speed = voice, speed
        self._voice_lock = threading.Lock()
        self._speaker = Loudspeaker()
        self.on_speaking: Callable[[bool], None] | None = None
        self._begin()

    def _begin(self) -> None:
        """Start the two workers: one makes sentences, the other plays them.

        The next sentence is made while the current one plays, so that there is no silence between them. At most
        two are made ahead (one waits, one is held back), because a hush throws that work away.
        """
        self._queue: queue.SimpleQueue[tuple[int, str] | None] = queue.SimpleQueue()
        self._made: queue.Queue[tuple[int, tuple[Samples, int] | None] | None] = queue.Queue(maxsize=1)
        self._turn_lock = threading.Lock()
        self._turn = 0
        # How many texts of this turn are not over yet, and their words, to recognise their echo.
        self._texts_left = 0
        self._spoken = ""
        self._idle = threading.Event()
        self._idle.set()
        threading.Thread(target=self._make_ahead, name="mouth-maker", daemon=True).start()
        threading.Thread(target=self._work, name="mouth", daemon=True).start()

    def _current_turn(self) -> int:
        lock = getattr(self, "_turn_lock", None)
        if lock is None:
            return self._turn
        with lock:
            return self._turn

    @property
    def speaking(self) -> bool:
        """Return whether speech is queued or playing."""
        return not self._idle.is_set()

    @property
    def spoken(self) -> str:
        """Return the text that is being said, to tell its echo from somebody else's words."""
        with self._turn_lock:
            return self._spoken

    @property
    def turn(self) -> int:
        """Return the number of what is being said, so that :meth:`hush` can mean exactly that."""
        return self._current_turn()

    def available_voices(self) -> tuple[str, ...]:
        """Return all voice IDs supported by the loaded Kokoro model."""
        return tuple(sorted(self._model.get_voices()))

    def set_voice(self, voice: str, speed: float) -> None:
        """Update the English voice ID and speed live without restarting (CR19)."""
        if voice not in self._model.get_voices():
            raise AudioError(f'there is no voice called "{voice}"')
        with self._voice_lock:
            self._voice = voice
            self._speed = speed

    def echo_window(self, seconds: float = 0.4) -> Samples:
        """Return the trailing ``seconds`` of 16 kHz playback audio for echo gating."""
        return self._speaker.echo_window(seconds)

    def played(self, seconds: float) -> Samples:
        """Return the last ``seconds`` of 16 kHz playback, up to now, to take the own voice out of a recording."""
        return self._speaker.played(seconds)

    def make(self, text: str) -> tuple[Samples, int]:
        """Return the sound of ``text`` and its sample rate."""
        with self._voice_lock:
            english_voice, speed = self._voice, self._speed
        voice, language = voice_for(text, english_voice)
        samples, rate = self._model.create(text, voice, speed, language)
        return samples.astype(np.float32), rate

    def say(self, text: str, *, after: bool = False) -> None:
        """Speak ``text`` soon.

        Args:
            text: What to say.
            after: Let what is being said finish first. Meant for news that comes by itself, such as a reminder; an
                answer to something the owner just did takes the place of what was being said.
        """
        parts = sentences(text)
        if after and parts:
            with self._turn_lock:
                # Not idle includes the last words that still sound after everything has left the queue.
                if self.speaking:
                    self._put_locked(parts)
                    return
        self.hush()
        if not parts:
            return
        self._idle.clear()
        if self.on_speaking:
            self.on_speaking(True)
        with self._turn_lock:
            self._put_locked(parts)

    def _put_locked(self, parts: list[str]) -> None:
        """Queue one text for the present turn; the caller holds the turn lock."""
        self._texts_left += 1
        self._spoken = f"{self._spoken} {' '.join(parts)}".strip()
        for sentence in parts:
            self._queue.put((self._turn, sentence))
        self._queue.put((self._turn, ""))

    def hush(self, turn: int | None = None) -> bool:
        """Fall silent now and forget what was left to say.

        Args:
            turn: Do so only while this is still what is being said (see :attr:`turn`), because something else may
                have begun since the caller made up its mind.

        Returns:
            Whether it fell silent; ``False`` only if ``turn`` was over already.
        """
        with self._turn_lock:
            if turn is not None and turn != self._turn:
                return False
            self._turn += 1
            self._texts_left = 0
            self._spoken = ""
        was_busy = not self._idle.is_set()
        self._idle.set()
        if was_busy and self.on_speaking:
            self.on_speaking(False)
        return True

    def wait(self, timeout: float = 30) -> bool:
        """Wait until everything is said."""
        return self._idle.wait(timeout)

    def close(self) -> None:
        """End the background work."""
        self.hush()
        self._queue.put(None)
        close_speaker = getattr(self._speaker, "close", None)
        if callable(close_speaker):
            close_speaker()

    def _make_ahead(self) -> None:
        """Turn queued sentences into sound; ``None`` instead of sound marks the end of what one turn says."""
        while (item := self._queue.get()) is not None:
            turn, sentence = item
            if turn != self._current_turn():
                continue
            if not sentence:
                self._made.put((turn, None))
                continue
            try:
                self._made.put((turn, self.make(sentence)))
            except Exception as exc:  # noqa: BLE001 - onnxruntime raises direct Exception subclasses
                # Everything spoken is also shown as a caption, so silence loses nothing; an ended worker would leave
                # the app mute for good.
                log.warning("cannot speak: %s", type(exc).__name__)
        self._made.put(None)

    def _work(self) -> None:
        """Play what was made, in order, and say when a turn is over."""
        while (made := self._made.get()) is not None:
            turn, sound = made
            if turn != self._current_turn():
                continue
            if sound is None:
                end_turn = getattr(self._speaker, "end_turn", None)
                with self._turn_lock:
                    if turn == self._turn:
                        self._texts_left -= 1
                    if turn != self._turn or self._texts_left:
                        continue  # hushed meanwhile, or another text follows
                if callable(end_turn):
                    end_turn(lambda turn=turn: turn == self._current_turn())
                with self._turn_lock:
                    if turn != self._turn or self._texts_left:
                        continue  # hushed, or another text came while the last words sounded
                    self._spoken = ""
                    self._idle.set()
                if self.on_speaking:
                    self.on_speaking(False)
                continue
            samples, rate = sound
            try:
                self._speaker.play(samples, rate, lambda turn=turn: turn == self._current_turn())  # type: ignore[misc]
            except (AudioError, RuntimeError, ValueError) as exc:
                log.warning("cannot speak: %s", type(exc).__name__)


def sentences(text: str) -> list[str]:
    """Split ``text`` for speaking, so that the first words come quickly; addresses and long texts are shortened.

    A long text ends with a whole sentence and a word about the rest: breaking off in the middle sounds like a fault.
    """
    text = re.sub(r"https?://(?:www\.)?([^/\s]+)\S*", r"\1", text)
    text = re.sub(r"[*_`#|<>]+", " ", text.replace("\\n", ". "))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_SPOKEN:
        rest = _REST.get(voice_for(text, "")[1], _REST["en"])
        room = text[: MAX_SPOKEN - len(rest) - 2]
        whole = re.match(r".*[.!?…](?=\s)", room)
        text = f"{whole[0] if whole else room.rsplit(' ', 1)[0] + '.'} {rest}"
    return [s for s in re.split(r"(?<=[.!?…])\s+", text) if re.search(r"\w", s)]


# --- CR13: live words, early endpoint, echo-gated barge-in, and hands-free listening ----------------------------------


class SpeechDetector(Protocol):
    """Frame-by-frame voice activity detector at 16 kHz."""

    def speech_probability(self, frame: Samples) -> float:
        """Return speech probability in ``[0, 1]`` for one 512-sample (32 ms) frame."""


class SileroStream:
    """Streaming 32 ms Silero VAD using the local ONNX model on CPU."""

    def __init__(self, model_path: Path = MODELS_DIR / "vad/silero_vad.onnx") -> None:
        """Load ``silero_vad.onnx`` with recurrent state for 16 kHz mono frames."""
        self._session = ort.InferenceSession(str(model_path), _vad_options(), providers=["CPUExecutionProvider"])
        self._lock = threading.Lock()
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, VAD_CONTEXT), dtype=np.float32)
        self._sr = np.array([RATE], dtype=np.int64)

    def reset(self) -> None:
        """Clear recurrent VAD state between independent audio sessions."""
        with self._lock:
            self._state.fill(0.0)
            self._context.fill(0.0)

    def speech_probability(self, frame: Samples) -> float:
        """Return speech probability in ``[0, 1]`` for one 32 ms (512-sample) 16 kHz frame."""
        chunk = frame.astype(np.float32, copy=False).ravel()
        if len(chunk) < VAD_FRAME:
            chunk = np.pad(chunk, (0, VAD_FRAME - len(chunk)))
        elif len(chunk) > VAD_FRAME:
            chunk = chunk[:VAD_FRAME]
        peak = float(np.abs(chunk).max())
        if 1e-4 <= peak < 0.3:
            chunk = chunk * min(0.3 / peak, 10.0)
        framed = chunk.reshape(1, VAD_FRAME)
        with self._lock:
            combined = np.concatenate((self._context, framed), axis=1)
            out, new_state = self._session.run(
                ["output", "stateN"],
                {"input": combined, "state": self._state, "sr": self._sr},
            )
            self._state = new_state
            self._context = framed[:, -VAD_CONTEXT:].copy()
        return float(out[0, 0])


def live_words_enabled(setting: str, battery: Callable[[], Any] | None = None) -> bool:
    """Return whether live partial transcription should run under ``setting`` (``auto``, ``on``, or ``off``)."""
    if setting == "on":
        return True
    if setting == "off":
        return False
    probe = battery or psutil.sensors_battery
    try:
        info = probe()
    except (OSError, RuntimeError):
        return True
    return info is None or info.power_plugged is not False


def _word_key(word: str) -> str:
    return re.sub(r"^\W+|\W+$", "", word.casefold())


def merge_live_words(previous: list[str], window: list[str]) -> list[str]:
    """Join ``previous`` hypothesis words with a new overlapping 2 s ``window`` without repeating or losing words."""
    if not window:
        return list(previous)
    if not previous:
        return list(window)
    prev_keys = [_word_key(w) for w in previous]
    win_keys = [_word_key(w) for w in window]
    max_overlap = min(len(prev_keys), len(win_keys))
    for k in range(max_overlap, 0, -1):
        if prev_keys[-k:] == win_keys[:k]:
            return [*previous[:-k], *window]
    # Fallback for slight boundary re-recognition inside the overlap: align on a 2-word or 1-word anchor.
    tail_start = max(0, len(previous) - max(len(window) + 3, 6))
    for span in (2, 1):
        if len(win_keys) < span:
            continue
        for wi in range(min(4, len(win_keys) - span + 1)):
            anchor = win_keys[wi : wi + span]
            if not any(anchor) or (span == 1 and len(anchor[0]) < 2):
                continue
            for pi in range(len(prev_keys) - span, tail_start - 1, -1):
                if prev_keys[pi : pi + span] == anchor:
                    return [*previous[:pi], *window[wi:]]
    return [*previous, *window]


class LiveTranscriber:
    """Runs recognition on overlapping 2 s windows every 400 ms while speech is recorded."""

    def __init__(
        self,
        recognise: Callable[[Samples], str],
        window_s: float = LIVE_WINDOW_S,
        step_s: float = LIVE_STEP_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._recognise = recognise
        self._window_s, self._step_s, self._clock = window_s, step_s, clock
        self._last_run = 0.0
        self._words: list[str] = []

    def reset(self) -> None:
        """Clear partial hypothesis state for a new utterance."""
        self._last_run = 0.0
        self._words = []

    def seed(self, text: str) -> None:
        """Seed initial hypothesis words from an already-transcribed prefix."""
        self._words = text.split() if text else []
        self._last_run = self._clock()

    def due(self, length: int) -> bool:
        """Return whether :meth:`step` would run on ``length`` samples now, so a caller need not join them before."""
        if length < int(RATE * MIN_SECONDS):
            return False
        return not self._last_run or self._clock() - self._last_run >= self._step_s

    def step(self, recording: Samples, *, force: bool = False) -> str | None:
        """Return an updated hypothesis if ``step_s`` elapsed (or ``force`` is true) and enough audio exists."""
        if len(recording) < int(RATE * MIN_SECONDS) or not (force or self.due(len(recording))):
            return None
        self._last_run = self._clock()
        win_samples = int(self._window_s * RATE)
        if len(recording) <= win_samples:
            text = self._recognise(recording).strip()
            self._words = text.split() if text else []
        else:
            text = self._recognise(recording[-win_samples:]).strip()
            win_words = text.split() if text else []
            self._words = merge_live_words(self._words, win_words)
        return " ".join(self._words)


class EarlyEndpoint:
    """Buffer an utterance and distinguish speculative recognition from commitment."""

    def __init__(
        self,
        silence_s: float = SILENCE_END_S,
        grace_s: float = RESUME_GRACE_S,
        max_s: float = 30.0,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        """Create an endpoint using an injected monotonic or audio-frame clock."""
        if silence_s <= 0 or grace_s < 0 or max_s <= 0:
            raise ValueError("invalid endpoint timing")

        self._silence_s = silence_s
        self._grace_s = grace_s
        self._max_samples = int(max_s * RATE)
        self._clock = clock
        self._gen = 0
        self._preroll: deque[Samples] = deque(maxlen=PREROLL_FRAMES)
        self._buf: Samples = np.empty(0, dtype=np.float32)
        self.reset()

    @property
    def speaking(self) -> bool:
        """Return whether an utterance has begun."""
        return self._speaking

    @property
    def started_at(self) -> float:
        """Return the beginning of the utterance."""
        return self._started_at

    @property
    def generation(self) -> int:
        """Return the current generation."""
        return self._gen

    @property
    def overflowed(self) -> bool:
        """Return whether this utterance exceeded its complete capture budget."""
        return self._overflowed

    @property
    def length(self) -> int:
        """Return how many samples :meth:`audio` would return."""
        return self._length

    def reset(self) -> None:
        """Invalidate all candidates and discard buffered audio."""
        self._gen += 1
        # Replace backing array so any slice already handed to a background recogniser remains immutable (CR53).
        self._buf = np.empty(0, dtype=np.float32)
        self._preroll.clear()
        self._length = 0
        self._speaking = False
        self._started_at = 0.0
        self._last_speech_at = 0.0
        self._early_at: float | None = None
        self._required_silence = self._silence_s
        self._released = False
        self._overflowed = False
        self._committed = False

    def update_silence(self, seconds: float) -> None:
        """Apply the latest endpoint advice before committing a candidate."""
        if not 0.3 <= seconds <= 1.2:
            raise ValueError("silence must be between 0.3 and 1.2 seconds")
        self._required_silence = seconds

    def _append(self, frame: Samples) -> None:
        if self._overflowed:
            return
        n = len(frame)
        if self._length + n >= self._max_samples:
            self._overflowed = True
            self._early_at = None
            self._gen += 1
            self._buf = np.empty(0, dtype=np.float32)
            self._length = 0
            return

        need = self._length + n
        if need > len(self._buf):
            # Geometric growth gives O(1) amortized append and O(1) zero-copy audio() slicing (CR53).
            cap = min(self._max_samples, max(need, len(self._buf) * 2, RATE * 4))
            grown = np.empty(cap, dtype=np.float32)
            if self._length:
                grown[: self._length] = self._buf[: self._length]
            self._buf = grown
        self._buf[self._length : need] = frame
        self._length = need

    def seed(
        self,
        frames: Sequence[Samples],
        *,
        started_at: float | None = None,
        last_speech_at: float | None = None,
    ) -> None:
        """Seed a complete capture that began in wake-word detection."""
        self.reset()
        if not frames:
            return

        now = self._clock()
        self._speaking = True
        self._started_at = now if started_at is None else started_at
        self._last_speech_at = now if last_speech_at is None else last_speech_at

        for frame in frames:
            self._append(frame)
            if self._overflowed:
                break

    def audio(self) -> Samples:
        """Return an immutable audio slice suitable for recognition in O(1) time (CR53)."""
        return self._buf[: self._length] if self._length else np.zeros(0, np.float32)

    def tail(self, samples: int) -> Samples:
        """Return at most the trailing ``samples`` of buffered speech in O(1) time (CR53)."""
        if not self._length or samples <= 0:
            return np.zeros(0, np.float32)
        start = max(0, self._length - samples)
        return self._buf[start : self._length]

    def feed(self, frame: Samples, *, is_speech: bool) -> tuple[int, Samples] | None:
        """Process one audio frame and optionally request speculative transcription."""
        now = self._clock()
        if self._committed or self._overflowed:
            return None

        if not self._speaking:
            if not is_speech:
                self._preroll.append(frame.copy())
                return None

            self._speaking = True
            self._started_at = now
            self._last_speech_at = now
            for buffered in self._preroll:
                self._append(buffered)
            self._preroll.clear()

        self._append(frame)
        if self._overflowed:
            return None

        if is_speech:
            if self._early_at is not None:
                self._gen += 1
                self._early_at = None
            self._released = False
            self._last_speech_at = now
            return None

        speculative_silence = min(self._required_silence, self._silence_s)
        if self._early_at is None and now - self._last_speech_at >= speculative_silence:
            self._early_at = now
            self._gen += 1
            return self._gen, self.audio()

        return None

    def release(self) -> tuple[int, Samples]:
        """Begin a speculative push-to-talk release pass."""
        self._gen += 1
        self._released = True
        self._early_at = self._clock()
        return self._gen, self.audio()

    def repress(self) -> None:
        """Invalidate a previous push-to-talk interpretation."""
        self._gen += 1
        self._early_at = None
        self._released = False
        self._committed = False

    def ready_to_commit(self) -> bool:
        """Return whether silence, grace and capture completeness permit commitment."""
        if self._early_at is None or self._overflowed or self._committed:
            return False

        deadline = self._early_at + self._grace_s
        if not self._released:
            deadline = max(deadline, self._last_speech_at + self._required_silence)

        return self._clock() >= deadline

    def accept_early(self, generation: int, text: str) -> str | None:
        """Consume a current candidate at most once after the commitment deadline."""
        if generation != self._gen or not self.ready_to_commit():
            return None

        self._committed = True
        return text


def _rms_envelope(samples: Samples, frame_len: int = 160) -> Samples:
    """Return 10 ms RMS energy envelope of ``samples``."""
    usable = (len(samples) // frame_len) * frame_len
    if usable <= 0:
        return np.zeros(0, np.float32)
    blocks = samples[:usable].reshape(-1, frame_len)
    return np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12).astype(np.float32)


class BargeInDetector:
    """Detects user speech while Kokoro speaks by comparing loudness patterns with the playback.

    The app no longer uses it: in made-up rooms it took OpenSkyDive's own voice for the owner's in about half of all
    answers (see :mod:`openskydive.interrupt`, which took its place). It stays as the yardstick for that comparison.
    """

    def __init__(
        self,
        vad: SpeechDetector,
        *,
        threshold: float = 0.55,
        min_frames: int = 1,
        corr_cutoff: float = 0.78,
        residual_cutoff: float = 0.40,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._vad = vad
        self._threshold = threshold
        self._min_frames = min_frames
        self._corr_cutoff = corr_cutoff
        self._residual_cutoff = residual_cutoff
        self._clock = clock
        self._lock = threading.RLock()
        self._mic_frames: deque[Samples] = deque(maxlen=3)
        self._streak = 0
        self._non_echo_streak = 0
        self._echo_gain: float | None = None

    def reset(self) -> None:
        """Reset speech streak, recent mic frames, and calibrated echo gain."""
        with self._lock:
            self._mic_frames.clear()
            self._streak = 0
            self._non_echo_streak = 0
            self._echo_gain = None

    def feed(self, mic_frame: Samples, echo_ref: Samples) -> bool:
        """Return ``True`` when non-echo user speech is detected on ``mic_frame``."""
        prob = self._vad.speech_probability(mic_frame)
        with self._lock:
            self._mic_frames.append(mic_frame.astype(np.float32, copy=False).ravel())
            if prob < self._threshold:
                if prob < 0.42:
                    self._mic_frames.clear()
                    self._streak = 0
                    self._non_echo_streak = 0
                    return False
                self._streak += 1
                if self._streak < max(2, self._min_frames):
                    return False
            else:
                self._streak += 1
                if self._streak < self._min_frames:
                    return False
            mic_buf = np.concatenate(list(self._mic_frames))
            if len(echo_ref) < len(mic_buf):
                return True
            echo_rms = float(np.sqrt(np.mean(echo_ref * echo_ref)))
            if echo_rms < 1e-3:
                return True
            m_env = _rms_envelope(mic_buf)
            p_env = _rms_envelope(echo_ref)
            if len(m_env) == 0 or len(p_env) < len(m_env):
                return True
            m_norm2 = float(np.dot(m_env, m_env))
            m_norm = float(np.sqrt(m_norm2)) + 1e-12
            max_alpha = min(1.2, self._echo_gain * 1.8) if self._echo_gain is not None else 1.2
            # Vectorize lag correlation and windowed norms in C via np.correlate + cumulative sum (CR53).
            m_len = len(m_env)
            dots = np.correlate(p_env.astype(np.float64), m_env.astype(np.float64), mode="valid")
            p_sq = p_env.astype(np.float64) ** 2
            csum = np.empty(len(p_sq) + 1, dtype=np.float64)
            csum[0] = 0.0
            np.cumsum(p_sq, out=csum[1:])
            p_norm2s = csum[m_len:] - csum[:-m_len]
            valid = p_norm2s >= 1e-10
            if np.any(valid):
                safe_p2 = np.where(valid, p_norm2s, 1.0)
                alphas = np.maximum(0.0, dots / safe_p2)
                coses = dots / (m_norm * (np.sqrt(safe_p2) + 1e-12))
                res2 = np.maximum(0.0, m_norm2 - 2.0 * alphas * dots + (alphas * alphas) * safe_p2)
                sym_res = np.sqrt(res2) / m_norm
                hits = np.flatnonzero(
                    valid & (coses >= self._corr_cutoff) & (sym_res < self._residual_cutoff) & (alphas <= max_alpha)
                )
                if hits.size > 0:
                    first = int(hits[0])
                    self._non_echo_streak = 0
                    if float(sym_res[first]) < 0.28 and float(alphas[first]) <= 1.0:
                        a0 = float(alphas[first])
                        self._echo_gain = a0 if self._echo_gain is None else 0.7 * self._echo_gain + 0.3 * a0
                    return False
            self._non_echo_streak += 1
            return self._non_echo_streak >= 2


_GREETING = r"(?:(?:hey|hi|ok|okay|hello|bonjour|salut|dis)\s+)?"
_OPENSKYDIVE_VARIANTS = (r"openskydive", r"open\s+skydive", r"open\s+sky\s+dive", r"open\s+sky-dive")

_HANDS_FREE_ON = re.compile(
    r"(?:(?:turn\s+on|start|enable|switch\s+to|enter|use)\s+)?hands[- ]free(?:\s+(?:mode|listening))?"
    r"|hands[- ]free\s+on"
)
_HANDS_FREE_OFF = re.compile(
    r"(?:stop|turn\s+off|disable|leave|exit|end)\s+hands[- ]free(?:\s+(?:mode|listening))?"
    r"|hands[- ]free\s+off|(?:back\s+to\s+|switch\s+to\s+)?push[- ]to[- ]talk(?:\s+mode)?"
)


def understand_hands_free(text: str) -> Literal["on", "off"] | None:
    """Recognise spoken commands that switch hands-free listening on or off."""
    cleaned = " ".join(re.sub(r"[.!?,;]+", " ", text.casefold()).split())
    if not cleaned:
        return None
    if _HANDS_FREE_OFF.fullmatch(cleaned):
        return "off"
    if _HANDS_FREE_ON.fullmatch(cleaned):
        return "on"
    return None


def match_wake_word(transcript: str, wake_word: str = "openskydive") -> tuple[bool, str]:
    """Return ``(matched, remainder)`` if ``transcript`` begins with ``wake_word``."""
    cleaned = transcript.strip()
    if not cleaned:
        return False, ""
    target = " ".join(wake_word.split()).casefold()
    if not target:
        return False, ""
    core = "(?:" + "|".join(_OPENSKYDIVE_VARIANTS) + ")" if target == "openskydive" else re.escape(target)
    pattern = re.compile(rf"^\s*{_GREETING}{core}\b[,.:;!?\s-]*(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
    found = pattern.match(cleaned)
    if not found:
        return False, ""
    return True, found["rest"].strip()


class HandsFreeListener:
    """VAD-gated wake-word listener with an optional post-answer listening window and early endpointing."""

    def __init__(
        self,
        vad: SpeechDetector,
        recognise: Callable[[Samples], str],
        on_request: Callable[[str, float], None],
        *,
        wake_word: str = "openskydive",
        on_partial: Callable[[str], None] | None = None,
        on_listening: Callable[[bool], None] | None = None,
        live_words: bool = True,
        vad_threshold: float = 0.5,
        capture_timeout_s: float = 8.0,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._vad = vad
        self._recognise = recognise
        self._on_request = on_request
        self._wake_word = wake_word
        self._on_partial = on_partial
        self._on_listening = on_listening
        self._live_words = live_words
        self._vad_threshold = vad_threshold
        self._capture_timeout_s = capture_timeout_s
        self._clock = clock
        self._lock = threading.RLock()
        self._reset_gen = 0
        self._frame_time = 0.0
        self._mode: Literal["wake", "capture", "window"] = "wake"
        self._window_until = 0.0
        self._endpoint = EarlyEndpoint(clock=lambda: self._frame_time)
        self._live = LiveTranscriber(recognise, clock=lambda: self._frame_time)
        self._pending_early: tuple[int, str] | None = None
        self._capture_started_at = 0.0
        self._capture_idle_s = 0.0
        self._wake_started_at = 0.0
        self._wake_frames: list[Samples] = []
        self._wake_preroll: deque[Samples] = deque(maxlen=PREROLL_FRAMES)
        self._wake_active = False
        self._wake_last_speech = 0.0

    @property
    def in_window(self) -> bool:
        """Return whether the post-answer listening window is currently open."""
        with self._lock:
            return self._mode == "window" and self._clock() <= self._window_until

    @property
    def capturing(self) -> bool:
        """Return whether utterance capture is currently active."""
        with self._lock:
            return self._mode == "capture"

    def set_options(self, wake_word: str, live_words: bool) -> None:
        """Update wake word and live-words mode live (CR19)."""
        with self._lock:
            self._wake_word = wake_word
            self._live_words = live_words

    def _reset_locked(self) -> None:
        self._reset_gen += 1
        self._mode = "wake"
        self._window_until = 0.0
        self._endpoint.reset()
        self._live.reset()
        self._pending_early = None
        self._capture_started_at = 0.0
        self._capture_idle_s = 0.0
        self._wake_frames.clear()
        self._wake_preroll.clear()
        self._wake_active = False
        self._wake_started_at = 0.0
        self._wake_last_speech = 0.0

    def reset(self) -> None:
        """Return to wake-word waiting and drop buffered audio."""
        with self._lock:
            self._reset_locked()

    def open_window(self, seconds: float) -> None:
        """Open a direct listening window for ``seconds`` after an answer (no wake word required)."""
        with self._lock:
            self._reset_locked()
            if seconds > 0:
                self._mode = "window"
                self._window_until = self._clock() + seconds

    def start_capture(self) -> None:
        """Enter utterance capture immediately (for example right after barge-in)."""
        with self._lock:
            self._reset_locked()
            self._mode = "capture"
        if self._on_listening:
            self._on_listening(True)

    def feed(self, frame: Samples) -> None:
        """Process one 32 ms (512-sample) 16 kHz microphone frame."""
        is_speech = self._vad.speech_probability(frame) >= self._vad_threshold
        notify_listening: bool | None = None
        partial_text: str | None = None
        request: tuple[str, float] | None = None

        with self._lock:
            self._frame_time += len(frame) / RATE
            now = self._clock()
            if self._mode == "window":
                if now > self._window_until:
                    self._mode = "wake"
                    notify_listening = False
                elif is_speech:
                    self._mode = "capture"
                    self._capture_started_at = now
                    self._capture_idle_s = 0.0
                    notify_listening = True
            if self._mode == "wake":
                notify_listening, partial_text, request = self._feed_wake_locked(
                    frame, is_speech, now, notify_listening
                )
            elif self._mode == "capture":
                notify_listening, partial_text, request = self._feed_capture_locked(
                    frame, is_speech, now, notify_listening
                )

        if notify_listening is not None and self._on_listening:
            self._on_listening(notify_listening)
        if partial_text and self._on_partial:
            self._on_partial(partial_text)
        if request is not None:
            self._on_request(request[0], request[1])

    def _run_recognise_unlocked(self, samples: Samples, expected_gen: int, expected_mode: str) -> str | None:
        """Run CPU recognition outside ``self._lock`` and discard if state was reset meanwhile."""
        self._lock.release()
        try:
            text = self._recognise(samples).strip()
        finally:
            self._lock.acquire()
        if self._reset_gen != expected_gen or self._mode != expected_mode:
            return None
        return text

    def _feed_wake_locked(
        self,
        frame: Samples,
        is_speech: bool,
        now: float,
        notify_listening: bool | None,
    ) -> tuple[bool | None, str | None, tuple[str, float] | None]:
        if not self._wake_active:
            if not is_speech:
                self._wake_preroll.append(frame.copy())
                return notify_listening, None, None
            self._wake_active = True
            self._wake_started_at = now
            self._wake_last_speech = self._frame_time
            self._wake_frames = list(self._wake_preroll)
            self._wake_preroll.clear()
        self._wake_frames.append(frame.copy())
        if is_speech:
            self._wake_last_speech = self._frame_time
        silence = self._frame_time - self._wake_last_speech
        buffered_s = sum(len(f) for f in self._wake_frames) / RATE
        if silence < SILENCE_END_S and buffered_s < 1.8:
            return notify_listening, None, None

        audio = np.concatenate(self._wake_frames)
        wake_frames = list(self._wake_frames)
        started = self._wake_started_at
        last_speech_frame = self._wake_last_speech
        wake_word = self._wake_word
        text = self._run_recognise_unlocked(audio, self._reset_gen, "wake")
        if text is None:
            return notify_listening, None, None

        matched, remainder = match_wake_word(text, wake_word)
        if matched:
            self._wake_active = False
            self._wake_frames.clear()
            if silence >= SILENCE_END_S:
                if remainder:
                    return notify_listening, None, (remainder, started)
                # User said just the wake word: stay in capture mode for their request.
                self._reset_locked()
                self._mode = "capture"
                return True, None, None
            # Still speaking after wake word: seed endpoint with all wake frames so post-wake words are kept.
            self._mode = "capture"
            self._capture_started_at = started
            self._capture_idle_s = 0.0
            self._endpoint.seed(wake_frames, started_at=last_speech_frame, last_speech_at=last_speech_frame)
            self._live.seed(text)
            self._endpoint.update_silence(turns.wait_for(remainder or text))
            return True, remainder or None, None
        if silence >= SILENCE_END_S:
            self._wake_active = False
            self._wake_frames.clear()
        else:
            # Keep trailing 1 s so a long non-wake phrase does not grow unbounded.
            keep_frames = max(1, RATE // VAD_FRAME)
            self._wake_frames = self._wake_frames[-keep_frames:]
        return notify_listening, None, None

    def _feed_capture_locked(
        self,
        frame: Samples,
        is_speech: bool,
        now: float,
        notify_listening: bool | None,
    ) -> tuple[bool | None, str | None, tuple[str, float] | None]:
        if not self._endpoint.speaking:
            if is_speech:
                self._capture_started_at = now
                self._capture_idle_s = 0.0
            else:
                self._capture_idle_s += len(frame) / RATE
                if self._capture_idle_s >= self._capture_timeout_s:
                    self._reset_locked()
                    return False, None, None

        early = self._endpoint.feed(frame, is_speech=is_speech)
        if self._endpoint.overflowed:
            # Continuous noise past MAX_SECONDS fills the capture buffer; leave capture cleanly instead of hanging.
            self._reset_locked()
            return False, None, None
        if self._pending_early is not None:
            gen, text = self._pending_early
            committed = self._endpoint.accept_early(gen, text)
            if committed is not None:
                started = self._capture_started_at or now
                self._reset_locked()
                if committed:
                    _, remainder = match_wake_word(committed, self._wake_word)
                    return False, None, (remainder or committed, started)
                return False, None, None
            if is_speech:
                self._pending_early = None
        if early is not None:
            gen, buf = early
            early_text = self._run_recognise_unlocked(buf, self._reset_gen, "capture")
            if early_text is not None:
                self._pending_early = (gen, early_text)
            return notify_listening, None, None
        # Frames come 31 times a second and live words run 2.5 times: joining all audio so far waits until it is needed.
        if self._live_words and self._endpoint.speaking and self._on_partial and self._live.due(self._endpoint.length):
            buf = self._endpoint.audio()
            gen = self._reset_gen
            self._lock.release()
            try:
                partial = self._live.step(buf)
            finally:
                self._lock.acquire()
            if self._reset_gen == gen and self._mode == "capture" and partial:
                _, remainder = match_wake_word(partial, self._wake_word)
                # Work out how much silence ends the turn again from the words heard so far (round 3, R13).
                self._endpoint.update_silence(turns.wait_for(remainder or partial))
                return notify_listening, remainder or partial, None
        return notify_listening, None, None
