"""Hearing and speaking, both on the CPU so that the GPU stays free for the models that see and plan.

Parakeet turns speech into text (25 European languages, recognised by itself). Kokoro speaks. "Stop", "yes" and "no" are
understood here by comparing words, not by a model.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from typing import Literal

import numpy as np
import onnx_asr
import onnxruntime as ort

from openskydive import language
from openskydive.audio import RATE, AudioError, Loudspeaker, Samples
from openskydive.paths import MODELS_DIR
from openskydive.state import words

log = logging.getLogger(__name__)

THREADS = 8
# Shorter recordings are a slip of the finger, not speech.
MIN_SECONDS = 0.25
MAX_SPOKEN = 500

Reply = Literal["yes", "no", "stop", "other"]

# The words of the language packs (CR10), and those of languages that have no pack yet.
_YES = language.words_for("yes") | frozenset("si sí ja sim tak ano".split())
_NO = (
    language.words_for("no")
    | language.words_for("cancel")
    | frozenset("nein não nie abbrechen cancela annulla".split())
)
_STOP = language.words_for("stop") | frozenset("stopp para parar ferma fermati".split())
# Words that may stand next to one of the above without changing it.
_POLITE = frozenset("please do it go ahead now that thanks thank you merci bitte fais le la vas y i said".split())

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
    """
    said = words(re.sub(r"\b(don['’]?t|do not)\b", "dont", text.casefold()))
    if said & _STOP and len(said - _POLITE - _STOP) == 0:
        return "stop"
    if said & _NO and len(said) <= 4:
        return "no"
    if said & _YES and not said - _YES - _POLITE:
        return "yes"
    return "other"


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


class Ears:
    """Turns a recording into text."""

    def __init__(self) -> None:
        """Load the speech detector and the recogniser from the models folder."""
        cpu = ["CPUExecutionProvider"]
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
        speech = list(self._detector.segment(recording, sample_rate=RATE))
        if not speech:
            return ""
        # One piece from first to last word: cutting out the pauses would cost words.
        first = max(0, int((speech[0][0] - 0.3) * RATE))
        last = int((speech[-1][1] + 0.3) * RATE)
        return str(self._recogniser.recognize(recording[first:last], sample_rate=RATE)).strip()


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
        self._speaker = Loudspeaker()
        self._queue: queue.SimpleQueue[tuple[int, str] | None] = queue.SimpleQueue()
        self._turn = 0
        self._idle = threading.Event()
        self._idle.set()
        threading.Thread(target=self._work, name="mouth", daemon=True).start()

    def make(self, text: str) -> tuple[Samples, int]:
        """Return the sound of ``text`` and its sample rate."""
        voice, language = voice_for(text, self._voice)
        samples, rate = self._model.create(text, voice, self._speed, language)
        return samples.astype(np.float32), rate

    def say(self, text: str) -> None:
        """Speak ``text`` soon, instead of anything still being said."""
        self.hush()
        self._idle.clear()
        for sentence in sentences(text):
            self._queue.put((self._turn, sentence))
        self._queue.put((self._turn, ""))

    def hush(self) -> None:
        """Fall silent now and forget what was left to say."""
        self._turn += 1

    def wait(self, timeout: float = 30) -> bool:
        """Wait until everything is said."""
        return self._idle.wait(timeout)

    def close(self) -> None:
        """End the background work."""
        self.hush()
        self._queue.put(None)

    def _work(self) -> None:
        while (item := self._queue.get()) is not None:
            turn, sentence = item
            if turn != self._turn:
                continue
            if not sentence:
                self._idle.set()
                continue
            try:
                samples, rate = self.make(sentence)
                self._speaker.play(samples, rate, lambda turn=turn: turn == self._turn)  # type: ignore[misc]
            except (AudioError, RuntimeError, ValueError) as exc:
                # Everything spoken is also shown as a caption, so silence loses nothing.
                log.warning("cannot speak: %s", type(exc).__name__)


def sentences(text: str) -> list[str]:
    """Split ``text`` for speaking, so that the first words come quickly; addresses and long texts are shortened."""
    text = re.sub(r"https?://(?:www\.)?([^/\s]+)\S*", r"\1", text)
    text = re.sub(r"[*_`#|<>]+", " ", text.replace("\\n", ". "))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_SPOKEN:
        text = text[:MAX_SPOKEN].rsplit(" ", 1)[0] + "."
    return [s for s in re.split(r"(?<=[.!?…])\s+", text) if re.search(r"\w", s)]
