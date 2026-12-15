"""Understanding short replies, choosing a voice, and (with models) hearing what the app itself says."""

from __future__ import annotations

import time

import numpy as np
import pytest

from openskydive.voice import sentences, understand_reply, voice_for


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        ("Yes.", "yes"), ("yes please", "yes"), ("Okay, go ahead.", "yes"), ("Oui, vas-y", "yes"), ("Ja bitte", "yes"),
        ("No.", "no"), ("No thanks", "no"), ("Nein", "no"), ("don't do it", "no"), ("Cancel that", "no"),
        ("Stop!", "stop"), ("please stop", "stop"), ("Arrête", "stop"),
        # Anything with more in it must never count as yes.
        ("yes but not that one", "other"), ("yes delete all the others too", "other"), ("", "other"),
        ("do not", "no"), ("not yes", "other"), ("stop the music in spotify", "other"), ("know", "other"),
        ("yesterday", "other"),
    ],
)  # fmt: skip
def test_replies(text: str, reply: str) -> None:
    assert understand_reply(text) == reply


@pytest.mark.parametrize(
    ("text", "language"),
    [
        ("The calculator is open on the left screen.", "en-us"),
        ("La calculatrice est ouverte sur l'écran de gauche.", "fr-fr"),
        ("La calculadora está en la pantalla del portátil.", "es"),
        ("Done.", "en-us"),
    ],
)
def test_language_of_speech(text: str, language: str) -> None:
    assert voice_for(text, "af_heart")[1] == language


def test_sentences_are_fit_for_speaking() -> None:
    assert sentences("Done. See https://www.example.com/a/b?c=1 for more!") == ["Done.", "See example.com for more!"]
    assert sentences("`**`") == []
    assert len(" ".join(sentences("word " * 1000))) <= 501


@pytest.mark.models
def test_speech_round_trip() -> None:
    from openskydive.voice import Ears, Mouth

    ears, mouth = Ears(), Mouth()
    for text, expected in (
        ("Open Notepad on the left screen and write hello.", "notepad on the left screen"),
        ("Ouvre la calculatrice sur l'écran de gauche.", "ouvre la calculatrice"),
        ("Stop.", "stop"),
    ):
        samples, rate = mouth.make(text)
        low = np.interp(np.arange(0, len(samples) * 16000 / rate) * rate / 16000, np.arange(len(samples)), samples)
        quiet = np.zeros(8000)
        recording = (np.concatenate([quiet, low, quiet]) * 0.05).astype(np.float32)  # as quiet as a laptop microphone
        started = time.perf_counter()
        heard = ears.understand(recording)
        assert expected in heard.casefold()
        assert time.perf_counter() - started < 1.0
    noise = np.random.default_rng(1).normal(0, 0.002, 32000).astype(np.float32)
    assert ears.understand(noise) == ""
    assert ears.understand(np.zeros(100, np.float32)) == ""
    mouth.close()
