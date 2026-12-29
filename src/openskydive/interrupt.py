"""Decides whether somebody really talks over OpenSkyDive, so that its voice is never cut off by itself or by a noise.

Entry points: :class:`InterruptionJudge`, fed with every microphone frame while OpenSkyDive speaks, and
:func:`foreign_words`, which compares what was heard with what is being said.

The first version (:class:`openskydive.voice.BargeInDetector`) compared loudness patterns and fell silent after two
odd frames. Measured on 2026-12-28 in made-up rooms, it stopped OpenSkyDive's own voice in about half of all answers, no
matter how it was tuned. So now the own voice is taken out of the microphone sound (:mod:`openskydive.echo`), what is
left is turned into words, and only words that OpenSkyDive is not saying itself end the speech. A cough, a click or an
echo has no such words. This takes up to a second; the talk key and Esc still stop the voice at once.
"""

from __future__ import annotations

import logging
import re
from collections import deque
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher

import numpy as np

from openskydive import language
from openskydive.audio import RATE, Samples
from openskydive.echo import remove_echo
from openskydive.language import fold
from openskydive.state import word_list
from openskydive.voice import VAD_FRAME, SpeechDetector

log = logging.getLogger(__name__)

# The piece of sound from which the own voice is taken out, the least that is enough for it, and how often it is done.
PIECE_S = 2.5
LEAST_S = 1.2
EVERY_S = 0.4
# How far back is asked for what was played: the piece and a wireless loudspeaker that plays late.
PLAYED_S = 4.0
# Only the end of the piece is turned into words; what came before was looked at already.
WORDS_S = 1.6
# Below this loudness, or this much weaker than the whole sound, nothing but the own voice was there.
SILENT = 1e-3
OWN_ONLY = 0.1
# Share of speech-like frames since the last look that makes a new one worth its time.
VOICED = 0.55
LEAST_VOICED = 3
# With how many earlier looks the words are compared: all that share sound with the present one. A look that cuts a word
# in half often finds nothing, sometimes twice in a row.
LOOKS_BACK = 3
# How alike two words must be to count as the same one, since an echo is heard less well than a voice.
ALIKE = 0.7
# Words this short are only the same when they are equal: "no" and "not" or "is" and "it" are alike by chance.
SHORT = 3

# The recogniser writes these for breathing, coughs and noise ("thank you" above all); nobody stops a speaker with them.
_FILLERS = frozenset("a ah aha eh er euh hm hmm huh mhm mm mmm mhmm oh uh um yeah thank thanks merci".split())
# One of these is enough on its own, because it can only be meant for the one who speaks. "No", "wait" and "attends"
# are not among them: an echo turned into each of them when it was measured, so they have to be heard twice.
_ENOUGH = (
    language.words_for("stop") | language.words_for("cancel") | frozenset("stop quiet silence shush arrete".split())
) - frozenset("no non pas".split())
# What is joined to a word with an apostrophe is no word of its own: "it's" is heard in many an echo and counts once.
_JOINED = re.compile(r"['\u2019](?:s|t|re|ve|ll|d|m)\b|\b(?:[cdjlmnst]|qu)['\u2019]", re.IGNORECASE)
# Small words are what a badly heard echo turns into most easily, so they count for less than others.
_SMALL = frozenset(
    "a an the this that these those it its is are was were be been i im you he she we they me my your his her our "
    "their what which who when where how why did do does done dont has have had yet not and or but so if in on of "
    "to at by for from with as up out all there theres then than one will would can cant could should just now here "
    "well okay ok yes good right alright sure fine like get got go going see say said think know kind thing things "
    "able no don didn doesn isn aren wasn weren won couldn wouldn shouldn hasn haven hadn le la les un une des et "
    "est ce que qui je tu il elle de du en ai ne non pas te se".split()
)
# What a digit or a sign in the text turns into when it is spoken.
_SPOKEN_SIGNS = frozenset(
    "zero one hundred thousand million percent dollar dollars euro euros pound pounds dot point slash dash minus "
    "plus and oclock clock past half quarter first second third thirteen fourteen fifteen sixteen seventeen "
    "eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety cent pourcent virgule heures".split()
)


def _is_own(word: str, own: Sequence[str], signs: bool) -> bool:
    """Return whether ``word`` is one that OpenSkyDive says itself, perhaps heard badly or only in part."""
    if signs and (word.isdigit() or word in _SPOKEN_SIGNS):
        return True
    return any(
        _same(word, mine) or (len(word) >= SHORT and word in mine) or (len(mine) > SHORT and mine in word)
        for mine in own
    )


def _words(text: str) -> list[str]:
    """Return the words of ``text`` in order, without accents and without what is joined to them."""
    return word_list(_JOINED.sub(" ", fold(text)))


def foreign_words(heard: str, spoken: str) -> list[str]:
    """Return the words of ``heard`` that are not in ``spoken``, without the sounds that are no words."""
    own = list(dict.fromkeys(_words(spoken)))
    signs = bool(re.search(r"[\d%$€£/@]|\.\w", spoken))
    return [w for w in _words(heard) if w not in _FILLERS and not _is_own(w, own, signs)]


def says_enough(heard: str, spoken: str) -> bool:
    """Return whether ``heard`` tells the speaker to stop, in words that are not in ``spoken``."""
    return any(word in _ENOUGH for word in foreign_words(heard, spoken))


def wants_something(heard: str, spoken: str) -> bool:
    """Return whether ``heard`` can be a request of somebody else, and not a badly heard echo of ``spoken``.

    One word of weight that is not in ``spoken`` is enough; of small words, as in "no, not that one", most must be
    foreign.
    """
    foreign = foreign_words(heard, spoken)
    said = [word for word in _words(heard) if word not in _FILLERS]
    return any(word not in _SMALL for word in foreign) or 2 * len(foreign) > len(said)


def said_again(before: Sequence[str], now: Sequence[str]) -> bool:
    """Return whether two looks at overlapping sound found the same words of somebody else.

    What a person said is heard again the second time, in the same order; a badly heard echo turns into other words
    each time. One word is enough, but two if they are only small ones.
    """
    # The best common sequence, as in a comparison of two texts; row by row, so one list is enough.
    best = [0] * (len(now) + 1)
    for old in before:
        corner = 0
        for at, new in enumerate(now, start=1):
            above = best[at]
            worth = (1 if old in _SMALL or new in _SMALL else 2) if _same(old, new) else 0
            best[at] = max(above, best[at - 1], corner + worth)
            corner = above
    return best[-1] >= 2


def _same(one: str, other: str) -> bool:
    """Return whether these may be the same word, heard badly once."""
    if min(len(one), len(other)) <= SHORT:
        return one == other
    return SequenceMatcher(None, one, other).ratio() >= ALIKE


class InterruptionJudge:
    """Listens for somebody else while OpenSkyDive speaks.

    :meth:`feed` belongs to the thread that reads the microphone; :meth:`reset` may be called from any other.
    """

    def __init__(self, vad: SpeechDetector, recognise: Callable[[Samples], str]) -> None:
        """Use ``vad`` to skip silence and ``recognise`` to turn 16 kHz sound into words."""
        self._vad = vad
        self._recognise = recognise
        self._frames: deque[Samples] = deque(maxlen=round(PIECE_S * RATE / VAD_FRAME))
        self._since = self._voiced = 0
        self._stale = False
        # The words of somebody else that the last looks found, newest last.
        self._found: deque[list[str]] = deque(maxlen=LOOKS_BACK)
        # What the other person said, without the own voice, for the listener that takes over.
        self.heard: Samples = np.zeros(0, np.float32)

    def reset(self) -> None:
        """Start afresh with the next frame, because the microphone was closed or the speech has ended."""
        self._stale = True

    def feed(self, frame: Samples, played: Callable[[float], Samples], spoken: str) -> bool:
        """Take one 32 ms frame and return whether somebody talks.

        Args:
            frame: What the microphone heard, at 16 kHz.
            played: Returns the last seconds of what was played, at 16 kHz.
            spoken: The text that is being said.
        """
        if self._stale:
            self._frames.clear()
            self._since = self._voiced = 0
            self._found.clear()
            self._stale = False
        self._frames.append(frame.astype(np.float32, copy=True).ravel())
        self._since += 1
        self._voiced += self._vad.speech_probability(frame) >= VOICED
        if self._since * VAD_FRAME < EVERY_S * RATE or len(self._frames) * VAD_FRAME < LEAST_S * RATE:
            return False
        voiced, self._since, self._voiced = self._voiced, 0, 0
        if voiced < LEAST_VOICED:
            self._found.append([])
            return False
        return self._look(np.concatenate(self._frames), played(PLAYED_S), spoken)

    def _look(self, heard: Samples, played: Samples, spoken: str) -> bool:
        """Take the own voice out of ``heard`` and return whether words of somebody else are left."""
        last = round(WORDS_S * RATE)
        rest = remove_echo(heard, played)[-last:]
        loud = _loudness(rest)
        if loud < SILENT or loud < OWN_ONLY * _loudness(heard[-len(rest) :]):
            self._found.append([])
            return False
        words = self._recognise(rest)
        foreign = foreign_words(words, spoken)
        sure = says_enough(words, spoken) or any(said_again(before, foreign) for before in self._found)
        self._found.append(foreign)
        if not sure:
            return False
        # The words themselves are never logged (privacy).
        log.info("somebody talks over the voice: it stops")
        self.heard = rest
        self.reset()
        return True


def _loudness(sound: Samples) -> float:
    return float(np.sqrt(np.mean(np.square(sound)))) if len(sound) else 0.0
