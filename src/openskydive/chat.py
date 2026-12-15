"""One chat request to a local model, read piece by piece so that a stop takes effect in the middle of a reply."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx


class ChatError(RuntimeError):
    """The model server gave no usable reply."""


def chat(client: httpx.Client, body: dict[str, Any], check: Callable[[], None] = lambda: None) -> str:
    """Send ``body`` to the chat endpoint and return the whole reply.

    Args:
        client: Loopback client of the model server.
        body: The request without ``stream``.
        check: Called for every piece. Whatever it raises ends the reply and is passed on; the server notices the closed
            connection and stops generating.

    Raises:
        ChatError: if the server fails or sends something unreadable.
    """
    try:
        with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True}) as response:
            response.raise_for_status()
            parts = []
            for part in _pieces(response.iter_lines()):
                check()
                parts.append(part)
            return "".join(parts)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise ChatError(type(exc).__name__) from exc


def _pieces(lines: Iterator[str]) -> Iterator[str]:
    """Yield the text of each server-sent event."""
    for line in lines:
        if not line.startswith("data: "):
            continue
        data = line.removeprefix("data: ")
        if data == "[DONE]":
            return
        event = json.loads(data)
        if "error" in event:
            raise ValueError("the server reported an error")
        # The last event only carries statistics.
        if event["choices"]:
            yield event["choices"][0]["delta"].get("content") or ""
