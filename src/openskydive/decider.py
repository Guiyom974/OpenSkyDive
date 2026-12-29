"""Asks the jev-type decision model typed questions and returns probabilities instead of prose.

A decision model reads a state (text and pictures) once and scores a fixed set of options. That makes it a good judge
(is this the right element, what kind of request is this, did it work) and it can never invent an action. In this app
its answers may route a request or stop an action; they never approve one (see :mod:`openskydive.policy`).
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

log = logging.getLogger(__name__)

Route = Literal["act", "answer", "look", "ask"]


class DeciderError(RuntimeError):
    """The decision model gave no usable answer."""


@dataclass(frozen=True)
class Choice:
    """The winning option and how sure the model is about it."""

    option: str
    probability: float
    margin: float
    # How likely every option is, for whoever has to add some of them up; empty if the model names only the best.
    all: Mapping[str, float] = field(default_factory=dict)


def jpeg_url(jpeg: bytes) -> str:
    """Wrap JPEG bytes the way the model server accepts pictures."""
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


class Decider:
    """Client for the decision model."""

    def __init__(self, client: httpx.Client) -> None:
        """Use ``client``, the loopback client of the decision server."""
        self._client = client

    def _ask(self, state: Any, questions: dict[str, Any], images: tuple[bytes, ...] = ()) -> dict[str, Any]:
        body: dict[str, Any] = {"state": state, "questions": questions}
        if images:
            body["images"] = [jpeg_url(i) for i in images]
        try:
            response = self._client.post("/v1/systemone", json=body, timeout=15)
            response.raise_for_status()
            answers = response.json()["answers"]
            if not isinstance(answers, dict):
                raise DeciderError("the decision model sent an unexpected reply")
            return answers
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise DeciderError(f"the decision model did not answer: {type(exc).__name__}") from exc

    def choose(self, state: Any, instructions: str, options: dict[str, str], images: tuple[bytes, ...] = ()) -> Choice:
        """Pick one of ``options`` (name to description).

        Raises:
            DeciderError: if the server fails or the reply is malformed.
        """
        question = {"q": {"type": "choice", "instructions": instructions, "criteria": options}}
        answer = self._ask(state, question, images).get("q", {})
        try:
            ranked = sorted(((float(answer["probabilities"][o]), o) for o in options), reverse=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise DeciderError("the decision model sent malformed probabilities") from exc
        (best, option), (second, _) = ranked[0], ranked[1]
        return Choice(option, best, best - second, {name: likely for likely, name in ranked})

    def probability(self, state: Any, instructions: str, yes: str, no: str, images: tuple[bytes, ...] = ()) -> float:
        """Return how likely it is that ``yes`` describes the state better than ``no``.

        Raises:
            DeciderError: if the server fails or the reply is malformed.
        """
        question = {"q": {"type": "noul", "instructions": instructions, "criteria": {"true": yes, "false": no}}}
        answer = self._ask(state, question, images).get("q", {})
        try:
            return float(answer["noul"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DeciderError("the decision model sent a malformed probability") from exc

    def matches(self, what: str, marked_crop: bytes) -> float:
        """Return how likely it is that the magenta square in ``marked_crop`` is around ``what``."""
        return self.probability(
            {"target": what},
            f"Does the magenta square point at {what}?",
            f"The magenta square points at {what}",
            "The magenta square points at something else",
            (marked_crop,),
        )

    def finished(self, goal: str, history: list[str], windows: list[str], elements: list[str]) -> float:
        """Return how likely it is that everything in ``goal`` has been done."""
        return self.probability(
            {"request": goal, "done_so_far": history, "windows": windows, "active_window_shows": elements[:20]},
            "An assistant works on the request step by step. Is everything the person asked for already done?",
            "Yes, every part of the request is done and nothing is left to do",
            "No, at least one part of the request still has to be done",
        )

    def route(self, goal: str, windows: list[str]) -> Choice:
        """Decide what kind of request ``goal`` is: ``act``, ``answer``, ``look`` or ``ask``."""
        return self.choose(
            {"request": goal, "open_windows": windows},
            "A person says this to the assistant that operates their computer. What do they want?",
            {
                "act": (
                    "They want something done on the computer: open, click, draw, drag, type, search, move, close, "
                    "change, save, show, highlight, point out, wait or remember"
                ),
                "answer": (
                    "They want general knowledge, a calculation or a chat reply that has nothing to do with the screen"
                ),
                "look": (
                    "They want to be told what is on the screen: what a picture, chart, mail, page or message "
                    "shows or says"
                ),
                "ask": (
                    "Nobody can tell what they mean: a word like it, him, her or that one stands for something "
                    "never named"
                ),
            },
        )
