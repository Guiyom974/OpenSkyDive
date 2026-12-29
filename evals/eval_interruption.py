"""Measures how often OpenSkyDive cuts itself off, and how soon somebody who talks over it is noticed.

The real voice (Kokoro) is played by a made-up loudspeaker into a made-up microphone, and the real speech detector and
recogniser listen. No sound device is opened and nothing is heard. Rooms, distances, distortion, late playback, key
clicks and coughs are simulated, so a real room can still behave differently; the rooms were chosen to be harder than
most. The detector that the app used before listens to the same sound, for comparison.

    uv run python evals/eval_interruption.py            # about two minutes, in three processes
    uv run python evals/eval_interruption.py --check    # exit code 1 if it became worse than the limits below

Entry point: :func:`main`.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import numpy as np

RATE = 16_000
FRAME = 512
PARTS = 3
# The most answers that may be cut off, and the fewest people who must be noticed, for ``--check``.
MAX_CUT = 4
MIN_NOTICED = 30
# When somebody begins to talk, in seconds after the voice began.
BEGINS = 1.6

# What OpenSkyDive says, and with which voice.
ANSWERS = (
    ("The meeting room is free until four. After that, the sales team has it for the whole evening.", "af_heart"),
    ("I found your boarding pass in the Downloads folder. The gate opens at 11:25, your seat is 14 C.", "am_michael"),
    ("Two of the links on that page are broken. I wrote them down in a note, so that you can fix them.", "bf_emma"),
    ("The update needs about six minutes. Your computer restarts once, and all your windows come back.", "af_heart"),
    ("La facture est payée depuis le 3 mars. Je l'ai rangée dans le dossier Maison.", "af_heart"),
    ("I made the title larger and moved the logo to the left. The colours are the same as before.", "am_adam"),
    ("It's 23 degrees in Lisbon, with some clouds. Tomorrow will be cooler, about 18 degrees.", "af_bella"),
    ("I can't find a file called Budget Final. There are Budget March and Budget April. Which one is it?", "af_heart"),
)  # fmt: skip
# What somebody else says, with which voice and in which language.
PEOPLE = (
    ("Stop.", "am_adam", "en-us"),
    ("No, not that one, the other one.", "bf_emma", "en-gb"),
    ("Can you open my mail instead?", "am_michael", "en-us"),
    ("That's enough, be quiet.", "bm_george", "en-gb"),
    ("Remind me in ten minutes.", "af_sarah", "en-us"),
    ("Attends, ouvre plutôt la photo.", "ff_siwis", "fr-fr"),
)


@dataclass(frozen=True)
class Room:
    """How the voice gets from the loudspeaker to the microphone."""

    name: str
    gain: float
    echo_s: float
    late_s: float
    drive: float
    noise: float


ROOMS = (
    Room("quiet room", 0.3, 0.05, 0.10, 0, 0.001),
    Room("living room", 0.3, 0.3, 0.20, 0, 0.002),
    Room("small loudspeaker", 0.05, 0.3, 0.20, 2, 0.002),
    Room("far away", 0.02, 0.3, 0.15, 0, 0.002),
    Room("bare walls", 0.6, 0.6, 0.20, 2, 0.002),
    Room("far too loud, wireless", 0.6, 0.3, 0.45, 5, 0.002),
    Room("noisy, wireless", 0.3, 0.3, 0.30, 2, 0.004),
    Room("far away, distorted", 0.02, 0.6, 0.20, 5, 0.001),
)


@dataclass(frozen=True)
class Case:
    """One answer in one room, perhaps with noise or with somebody who talks over it."""

    answer: int
    room: int
    noise: str = ""
    person: int = -1
    level: float = 0.4


def cases() -> list[Case]:
    """Return what is tried: every answer in every room, two with noise, and every person in three rooms."""
    alone = [Case(a, r) for a in range(len(ANSWERS)) for r in range(len(ROOMS))]
    noisy = [Case(a, 1 + a % 4, noise) for a in range(len(ANSWERS)) for noise in ("clicks", "coughs")]
    people = [
        Case((p + 3 * n) % len(ANSWERS), room, "", p, level)
        for p in range(len(PEOPLE))
        for n, (room, level) in enumerate(((1, 0.8), (1, 0.4), (2, 0.2), (4, 0.4), (5, 0.4), (6, 0.4)))
    ]
    return alone + noisy + people


@lru_cache(maxsize=1)
def _models() -> tuple[Any, Any]:
    """Load the voice and the recogniser once per process."""
    import onnxruntime as ort
    from kokoro_onnx import Kokoro

    from openskydive import voice
    from openskydive.paths import MODELS_DIR

    voice.THREADS = 4  # three processes share the processor
    session = ort.InferenceSession(
        str(MODELS_DIR / "tts/kokoro-v1.0.int8.onnx"), voice._options(), providers=["CPUExecutionProvider"]
    )
    return Kokoro.from_session(session, str(MODELS_DIR / "tts/voices-v1.0.bin")), voice.Ears()


@lru_cache(maxsize=32)
def _speech(text: str, voice_id: str, language: str, speed: float) -> Any:
    """Return ``text`` as 16 kHz sound."""
    from openskydive import audio, voice

    kokoro, _ = _models()
    parts = [kokoro.create(s, voice_id, speed, language)[0].astype(np.float32) for s in voice.sentences(text)]
    return audio._resample_to_16k(np.concatenate(parts), 24_000)


def _in_room(sound: Any, room: Room, length: int, rng: np.random.Generator) -> Any:
    """Return what the microphone hears of ``sound`` in ``room``."""
    if room.drive:
        # A small loudspeaker at its limit; its clock is never quite that of the microphone either.
        sound = np.tanh(room.drive * sound) / room.drive
    sound = sound - np.concatenate([[0], sound[:-1]]) * 0.6
    if room.drive:
        sound = np.interp(np.arange(len(sound)) * (1 + 60e-6), np.arange(len(sound)), sound)
    n = int(room.echo_s * RATE)
    echo = rng.standard_normal(n) * np.exp(-6.9 * np.arange(n) / n) * 0.12
    echo[0] = 1.0
    wet = np.convolve(sound, echo)[: len(sound)] * room.gain
    late = int(room.late_s * RATE)
    out = np.zeros(length, np.float32)
    out[late : late + len(wet)] = wet[: length - late]
    return out + rng.normal(0, room.noise, length).astype(np.float32)


def _add_noise(mic: Any, kind: str, rng: np.random.Generator) -> None:
    """Put key clicks or coughs at random moments into ``mic``."""
    size, fade, level, every = (400, 60, 0.25, 3200) if kind == "clicks" else (5600, 1500, 0.5, 2 * RATE)
    for at in rng.integers(0, len(mic) - size, max(1, len(mic) // every)):
        burst = np.convolve(rng.standard_normal(size), np.ones(3) / 3, "same") * np.exp(-np.arange(size) / fade)
        mic[at : at + size] += (burst * level * rng.uniform(0.3, 1)).astype(np.float32)


def try_case(number: int) -> tuple[int, float | None, float | None]:
    """Return the number of the case and after how many seconds the old and the new check fell silent, if they did."""
    from openskydive import voice
    from openskydive.interrupt import InterruptionJudge

    case = cases()[number]
    text, own_voice = ANSWERS[case.answer]
    own = voice.voice_for(text, own_voice)
    play = _speech(text, *own, 1.05)
    rng = np.random.default_rng(4000 + number)
    length = len(play)
    talk = None
    if case.person >= 0:
        said, who, language = PEOPLE[case.person]
        if who == own[0]:
            who = "am_eric" if who[1] == "m" else "af_nicole"
        talk = _speech(said, who, language, 1.0) * case.level
        length = max(length, int(BEGINS * RATE) + len(talk) + RATE)
    mic = _in_room(play, ROOMS[case.room], length, rng)
    if case.noise:
        _add_noise(mic, case.noise, rng)
    if talk is not None:
        mic[int(BEGINS * RATE) :][: len(talk)] += talk
    # What was played, with the silence before it and after it.
    ahead = 5 * RATE
    played = np.concatenate([np.zeros(ahead, np.float32), play, np.zeros(length, np.float32)])
    now = [0.0]
    old = voice.BargeInDetector(voice.SileroStream(), clock=lambda: now[0])
    new = InterruptionJudge(voice.SileroStream(), _models()[1].recognise_window)
    until = len(play) + int(ROOMS[case.room].late_s * RATE)

    def first(sure: Callable[[Any, Callable[[float], Any], str], bool]) -> float | None:
        for start in range(0, length - FRAME, FRAME):
            end = ahead + start + FRAME
            now[0] = (start + FRAME) / RATE

            def back(seconds: float, end: int = end) -> Any:
                return played[end - int(seconds * RATE) : end]

            if sure(mic[start : start + FRAME], back, text if start < until else ""):
                return now[0]
        return None

    return number, first(lambda f, back, _spoken: old.feed(f, back(0.4))), first(new.feed)


def main() -> int:
    """Run all cases and print how the old and the new check did."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="exit with 1 if the new check is worse than its limits")
    args = parser.parse_args()
    started = time.perf_counter()
    everything = cases()
    with ProcessPoolExecutor(PARTS) as pool:
        # Cases with the same answer stay together, so that each process makes few sentences twice.
        order = sorted(range(len(everything)), key=lambda n: everything[n].answer)
        found = {n: (old, new) for n, old, new in pool.map(try_case, order, chunksize=6)}
    print(f"{len(everything)} cases in {time.perf_counter() - started:.0f} s")
    cut = 0
    for title, kind in (("own voice alone", ""), ("with key clicks", "clicks"), ("with coughs", "coughs")):
        some = [n for n, c in enumerate(everything) if c.noise == kind and c.person < 0]
        before, after = (sum(found[n][which] is not None for n in some) for which in (0, 1))
        cut += after
        print(f"{title}: cut off {before} of {len(some)} before, {after} of {len(some)} now")
        for n in some:
            if found[n][1] is not None:
                room, answer = ROOMS[everything[n].room].name, ANSWERS[everything[n].answer][0]
                print(f"    now, after {found[n][1]:.1f} s: {room}: {answer[:50]}")
    people = [n for n, c in enumerate(everything) if c.person >= 0]
    noticed = 0
    for title, which in (("before", 0), ("now", 1)):
        times = sorted(t - BEGINS for n in people if (t := found[n][which]) is not None and t >= BEGINS)
        early = sum((t := found[n][which]) is not None and t < BEGINS for n in people)
        noticed = len(times)
        if times:
            print(
                f"somebody talks over it, {title}: noticed {len(times)} of {len(people)}, "
                f"median {times[len(times) // 2]:.2f} s, 90% within {times[int(0.9 * len(times))]:.2f} s; "
                f"silent before anybody spoke: {early}"
            )
    for n in people:
        if found[n][1] is None:
            print(f"    not noticed: {PEOPLE[everything[n].person][0]} ({ROOMS[everything[n].room].name})")
    if args.check and (cut > MAX_CUT or noticed < MIN_NOTICED):
        print(f"worse than the limits: at most {MAX_CUT} cut off and at least {MIN_NOTICED} noticed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
