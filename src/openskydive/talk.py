"""A plain conversation with the brain (the bigger local model on Strata), for the chat window of the right-click menu.

The chat only talks. The model sees the user's messages and its own replies, nothing of the screen, and none of its
words become actions. The history lives in memory until the app quits and is never written to disk; when it grows
past what the model takes, the oldest turns are left out of the request.

Entry point: :class:`Conversation`, whose :meth:`Conversation.send` runs in a worker thread.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import httpx

from openskydive.chat import BIG, ChatError, chat

# The longest message the user may send at once, in characters.
MAX_MESSAGE_CHARS = 8000
# Tokens of one reply; long enough for a page of text or a function.
ANSWER_TOKENS = 4000
SYSTEM = (
    "You are the assistant in the chat window of OpenSkyDive, running entirely on the user's own computer. "
    "You cannot see the screen or act on the computer from this chat; you only talk. "
    "Answer in the language of the user's last message, clearly and without filler."
)


class Stopped(Exception):  # noqa: N818 - it is an event, not an error
    """The user stopped the reply."""


class Conversation:
    """The messages of one chat, and the requests that continue it."""

    def __init__(
        self, client: httpx.Client, budget_chars: int = BIG.prompt, answer_tokens: int = ANSWER_TOKENS
    ) -> None:
        """Start an empty conversation.

        Args:
            client: Loopback client of the brain server.
            budget_chars: The most characters of history sent with a request.
            answer_tokens: The most tokens of one reply.
        """
        self._client, self._budget, self._answer = client, budget_chars, answer_tokens
        self._turns: list[dict[str, str]] = []
        self._lock = threading.Lock()

    @property
    def turns(self) -> tuple[dict[str, str], ...]:
        """The messages so far, oldest first."""
        with self._lock:
            return tuple(self._turns)

    def clear(self) -> None:
        """Forget every message."""
        with self._lock:
            self._turns.clear()

    def send(self, text: str, on_piece: Callable[[str], None], stop: threading.Event) -> str:
        """Send the user's ``text`` and return the whole reply, passing each piece to ``on_piece`` as it arrives.

        A reply that the user stops is kept as far as it got, so that the conversation still reads as it was shown.

        Raises:
            ValueError: if ``text`` is empty or longer than :data:`MAX_MESSAGE_CHARS`.
            Stopped: if ``stop`` was set before any text came.
            ChatError: if the server fails; the message is then taken back, so that it can be sent again.
        """
        message = text.strip()
        if not message:
            raise ValueError("the message is empty")
        if len(message) > MAX_MESSAGE_CHARS:
            raise ValueError(f"the message is longer than {MAX_MESSAGE_CHARS} characters")
        with self._lock:
            self._turns.append({"role": "user", "content": message})
            history = self._recent()
        written: list[str] = []

        def check() -> None:
            if stop.is_set():
                raise Stopped

        def piece(part: str) -> None:
            written.append(part)
            on_piece(part)

        body = {
            "messages": [{"role": "system", "content": SYSTEM}, *history],
            "max_tokens": self._answer,
            # Strata's Qwen4 thinks before answering unless told not to; a chat wants the answer.
            "reasoning_effort": "none",
        }
        try:
            check()
            reply = chat(self._client, body, check, piece)
        except Stopped:
            reply = "".join(written)
            if not reply:
                self._take_back()
                raise
        except ChatError:
            self._take_back()
            raise
        with self._lock:
            self._turns.append({"role": "assistant", "content": reply})
        return reply

    def _take_back(self) -> None:
        with self._lock:
            if self._turns and self._turns[-1]["role"] == "user":
                self._turns.pop()

    def _recent(self) -> list[dict[str, str]]:
        """Return the newest turns that fit the budget, always starting with a message of the user."""
        kept: list[dict[str, str]] = []
        size = 0
        for turn in reversed(self._turns):
            size += len(turn["content"])
            if kept and size > self._budget:
                break
            kept.append(turn)
        kept.reverse()
        while len(kept) > 1 and kept[0]["role"] != "user":
            kept.pop(0)
        return kept
