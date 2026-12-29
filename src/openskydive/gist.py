"""Finds out what kind of request a sentence is when no rule knows its words, by asking the local decision model.

People ask for the weather in hundreds of ways: "is it coat weather in Oslo", "do I have to water the plants tomorrow".
No table of words holds them all. The small decision model reads the sentence and one line for each kind of request
(:data:`MEANINGS`) and can only choose among them. One such question takes less than a tenth of a second.

A request for the web is typed into a search page, so its words leave the computer. Two locks decide whether they may:
fixed rules (:func:`openskydive.lookup.of_kind`, which refuses "my", "this page" and a second task), and a second
question to the model, :func:`may_leave`. "What is the dress code for the party" is in nobody's encyclopedia.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal, Protocol, cast, get_args

from openskydive import judging, lookup, questions
from openskydive.decider import Choice, DeciderError
from openskydive.lookup import Lookup
from openskydive.wishes import Wish

log = logging.getLogger(__name__)

Kind = Literal[
    "weather", "news", "fact", "play", "place", "way", "own", "act", "home", "computer", "talk"
]  # fmt: skip
MEANINGS: dict[Kind, str] = {
    "weather": "know the weather or the temperature outside, or whether they need an umbrella, a coat or sunscreen",
    "news": "hear or read the news, about anything",
    "fact": "know something that anybody could look up: a fact, a public person, a word, a price, an exchange rate, a "
    "share, a sports result, a film, the time in a city, a date, how to cook or do something",
    "play": "listen to music, a radio station, a podcast or an audiobook, or watch a video that they name or describe",
    "place": "find a restaurant, shop, cinema, event or other place to go to",
    "way": "know the way, the traffic, or when a train, bus or plane goes",
    "own": "know or change something of their own: calendar, appointments, reminders, alarms, lists, mails, messages, "
    "contacts, friends, posts, files, notes, accounts",
    "act": "have the assistant do something in a program, a page or a window: click, open, write, send, move, change, "
    "book, order, buy",
    "home": "control a device at home: lamps, a socket, a coffee machine, a vacuum cleaner, heating",
    "computer": "change or know something about this computer: sound, screen, battery, network, windows",
    "talk": "just talk with the assistant, joke, thank, complain, or say what they feel or like",
}
ON_THE_WEB: frozenset[Kind] = frozenset({"weather", "news", "fact", "place", "way"})
# The kinds behind which one of the everyday actions of :mod:`openskydive.judging` may be.
_EVERYDAY: frozenset[Kind] = frozenset({"computer", "talk", "play"})
# Chosen on the training and development parts of a public set of requests and on this project's own phrases, by keeping
# every answer of the model and comparing the limits on them; docs/RESULTS.md has the scores.
SURE = 0.7
# Enough for a page, because the second question has to agree too; and enough to open it without asking whether an
# action of this computer would fit as well.
FOR_THE_WEB, SURELY_FOR_THE_WEB = 0.6, 0.9
# From the first on, an everyday action needs near certainty; from the second on, nobody asks for one.
HARDLY_EVERYDAY, SURELY_NOT_EVERYDAY = 0.8, 0.9
# How likely an answer may be a private one. Words such as "event" or "list" are in most private questions, so with
# them the model has to be much surer.
MAY_BE_PRIVATE, MAY_BE_PRIVATE_IF_IT_SOUNDS_SO = 0.3, 0.1
_ASKS = "Somebody says this to the voice assistant on their computer. What do they want? They want to ..."
_WHERE = "Somebody asks their voice assistant this. Where is the answer?"
_PRIVATE = (
    "Only in what belongs to them or their friends: a calendar, an invitation, a list, mails, messages, contacts, "
    "files, or something they talked about before"
)
_PUBLIC = "In public: an encyclopedia, a dictionary, the news, a timetable, a shop or any web site would have it"


class Judge(Protocol):
    """The two questions that are asked; :class:`openskydive.decider.Decider` answers them."""

    def choose(self, state: object, instructions: str, options: dict[str, str]) -> Choice:
        """Pick one of ``options``."""

    def probability(self, state: object, instructions: str, yes: str, no: str) -> float:
        """Return how likely ``yes`` is."""


@dataclass(frozen=True)
class Gist:
    """What kind of request a sentence is, and how sure the model is of it."""

    kind: Kind
    sure: float
    # How likely it is one of the kinds of ``ON_THE_WEB``, whichever of them: a concert is a place and a fact.
    web: float = 0.0

    @property
    def may_be_everyday(self) -> bool:
        """Whether it is worth asking which everyday action is meant."""
        return self.kind in _EVERYDAY or self.sure < SURELY_NOT_EVERYDAY

    @property
    def is_hardly_everyday(self) -> bool:
        """Whether an everyday action would be a surprise, so that the model has to be all but certain of it."""
        return self.kind not in _EVERYDAY and self.sure >= HARDLY_EVERYDAY


def of(text: str, judge: Judge) -> Gist | None:
    """Return the kind of request that ``judge`` takes ``text`` for; ``None`` if it does not answer."""
    try:
        choice = judge.choose({"they_say": text}, _ASKS, {str(kind): meaning for kind, meaning in MEANINGS.items()})
    except DeciderError as exc:
        log.info("no judgement about the kind of a request: %s", exc)
        return None
    if choice.option not in get_args(Kind):
        return None
    web = sum(choice.all.get(kind, 0.0) for kind in ON_THE_WEB)
    return Gist(cast(Kind, choice.option), choice.probability, web)


def may_leave(text: str, judge: Judge) -> bool:
    """Return whether the answer to ``text`` is public, so that its words may be typed into a search page.

    A model that does not answer has not agreed.
    """
    try:
        private = judge.probability({"they_say": text}, _WHERE, _PRIVATE, _PUBLIC)
    except DeciderError as exc:
        log.info("no judgement about whether a question is private: %s", exc)
        return False
    return private <= (MAY_BE_PRIVATE_IF_IT_SOUNDS_SO if questions.sounds_private(text) else MAY_BE_PRIVATE)


def on_the_web(text: str, gist: Gist, judge: Judge) -> Lookup | None:
    """Return the page that answers ``text``, or ``None`` if it is no question for the web or not surely one.

    Args:
        text: The request as it was said.
        gist: What :func:`of` returned for it.
        judge: The decision model, which is asked whether the words may leave the computer.
    """
    if gist.kind not in ON_THE_WEB or max(gist.sure, gist.web) < FOR_THE_WEB:
        return None
    found = lookup.of_kind(gist.kind, text)
    # The weather is no secret, wherever it is.
    is_weather = gist.kind == "weather" and gist.sure >= SURE and questions.about_the_weather(text)
    return found if found is not None and (is_weather or may_leave(text, judge)) else None


def to_play(text: str, gist: Gist, judge: Judge) -> Lookup | None:
    """Return the music, station or podcast that ``text`` names, or ``None`` if it names none or not surely.

    Args:
        text: The request as it was said.
        gist: What :func:`of` returned for it.
        judge: The decision model; "I'm still listening" is about music and names none.
    """
    found = lookup.of_kind("play", text) if gist.kind == "play" and gist.sure >= SURE else None
    if found is None:
        return None
    try:
        return found if judging.names_music(text, judge) >= judging.NAMED else None
    except DeciderError as exc:
        log.info("no judgement about whether music is named: %s", exc)
        return None


def judged(text: str, judge: Judge) -> Wish | Lookup | None:
    """Return what ``text`` asks for in words that no rule knows: a page, music, or an action of this computer.

    This is the whole decision, for the app and for ``evals/eval_everyday.py`` alike. "What sort of stuff can I ask you"
    looks like a question for the web and like a call for help; the action goes first, because it had to pass two
    questions about exactly this sentence.

    Args:
        text: The request as it was said.
        judge: The decision model.

    Returns:
        ``None`` if the model is in doubt or the request is one for the planner.
    """
    gist = of(text, judge)
    if gist is None:
        return judging.read(text, judge)
    page = on_the_web(text, gist, judge)
    if page is not None and max(gist.sure, gist.web) >= SURELY_FOR_THE_WEB:
        return page
    wish = judging.read(text, judge, surprising=gist.is_hardly_everyday) if gist.may_be_everyday else None
    return wish or page or to_play(text, gist, judge)
