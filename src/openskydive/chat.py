"""Chat requests to the local models, read piece by piece so that a stop takes effect in the middle of a reply.

:func:`chat` sends one request. :class:`Server` and :class:`Route` decide which local model serves a job: Holo, or a
bigger local model such as Qwen4 on Magnitude (the "brain") with Holo as the fallback when the brain fails.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

# The brain is tried again this long after it failed.
RETRY_AFTER_S = 60.0
# Failures in a row after which the brain counts as down.
FAILURES_TO_DOWN = 2
PROBE_TIMEOUT_S = 3.0


class ChatError(RuntimeError):
    """The model server gave no usable reply."""


@dataclass(frozen=True)
class Budget:
    """How much text a model takes: notes from pages per request, a whole prompt, and an answer (tokens)."""

    notes: int
    prompt: int
    answer: int


# Holo has 8,192 tokens per slot; a little over three characters are one token.
SMALL = Budget(notes=6000, prompt=16_000, answer=2600)
# A 32K context, as Magnitude serves Qwen4-35B-A3B for these jobs.
BIG = Budget(notes=30_000, prompt=80_000, answer=8000)


class Server:
    """One local model server and whether it currently answers. Shared by all jobs that use it."""

    def __init__(
        self,
        client: httpx.Client,
        name: str,
        budget: Budget = SMALL,
        extra: dict[str, Any] | None = None,
        *,
        up: bool = True,
        probe: Callable[[], str] | None = None,
        on_down: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        drop: tuple[str, ...] = (),
        send_model: bool = False,
    ) -> None:
        """Describe a server.

        Args:
            client: Loopback client of the server.
            name: The model's name, for the log and for the user.
            budget: How much text it takes.
            extra: Fields added to every request, such as ``reasoning_effort``.
            up: Whether it answered when the app started.
            probe: Returns the model's name if the server answers, else an empty string. Without it a server is
                always taken to be up.
            on_down: Told once, with a sentence for the user, when the server stops answering.
            clock: Seconds, for tests.
            drop: Request fields this server does not understand and must not receive (such as llama.cpp's
                ``chat_template_kwargs``, which Magnitude rejects beside ``reasoning_effort``).
            send_model: Whether to name this server's model in every request (Magnitude needs it).
        """
        self.client, self.name, self.budget, self.extra = client, name, budget, dict(extra or {})
        self.drop, self.send_model = drop, send_model
        self._probe, self._on_down, self._clock = probe, on_down, clock
        self._failures = 0
        self._down_since: float | None = None if up else clock()
        self._told = False
        self._lock = threading.Lock()

    def shaped(self, body: dict[str, Any]) -> dict[str, Any]:
        """Prepare one request body for this server: drop fields it cannot read and name its model when needed."""
        shaped = {key: value for key, value in body.items() if key not in self.drop}
        if self.send_model:
            shaped.setdefault("model", self.name)
        return shaped

    def usable(self) -> bool:
        """Return whether to try this server now; one that is down is probed again after :data:`RETRY_AFTER_S`."""
        with self._lock:
            if self._down_since is None:
                return True
            if self._clock() - self._down_since < RETRY_AFTER_S:
                return False
        name = self._probe() if self._probe else self.name
        with self._lock:
            if name:
                self.name, self._down_since, self._failures = name, None, 0
                log.info("the brain answers again: %s", name)
                return True
            self._down_since = self._clock()
            return False

    def worked(self) -> None:
        """Note a usable reply."""
        with self._lock:
            self._failures = 0

    def failed(self, detail: str = "") -> None:
        """Note a failure; after :data:`FAILURES_TO_DOWN` in a row the server counts as down for a while.

        ``detail`` says what went wrong when it is known (the error text). A Magnitude memory shortage is named as
        such so that the owner knows what to free, instead of being told the model does not answer (CR65).
        """
        with self._lock:
            self._failures += 1
            if self._failures < FAILURES_TO_DOWN:
                return
            self._down_since, self._failures = self._clock(), 0
            tell = not self._told
            self._told = True
        log.warning("%s counts as down", self.name)
        if tell and self._on_down:
            said = detail.casefold()
            if "memory" in said or "vram" in said:
                self._on_down(f"{self.name} has no room in GPU memory right now, so the small model writes for now.")
            else:
                self._on_down(f"{self.name} does not answer, so the small model writes for now.")


class Route:
    """Which server serves one job (splitting, drafting, writing, coding), and what to do when it fails."""

    def __init__(
        self,
        server: Server,
        slot: int = -1,
        job: str = "",
        fallback: Route | None = None,
        on_served: Callable[[str, str], None] | None = None,
    ) -> None:
        """Create a route.

        Args:
            server: The server to use first.
            slot: Its slot, so that another job's cached prompt stays.
            job: What this route is for, for the log.
            fallback: Where the job goes when the server is down, fails, or gives an unusable reply.
            on_served: Told the job and the model's name after every reply.
        """
        self.server, self.slot, self.job, self.fallback = server, slot, job, fallback
        self._on_served = on_served or (lambda _job, _name: None)

    @property
    def budget(self) -> Budget:
        """The budget of the model that will serve the next request."""
        if self.fallback is not None and not self.server.usable():
            return self.fallback.budget
        return self.server.budget

    def chat(
        self,
        body: dict[str, Any],
        check: Callable[[], None] = lambda: None,
        accept: Callable[[str], bool] | None = None,
    ) -> str:
        """Send ``body`` to the server, or to the fallback if the server is down, fails or ``accept`` refuses the reply.

        Raises:
            ChatError: if no server gives a reply.
        """
        if self.fallback is None or self.server.usable():
            try:
                text = chat(
                    self.server.client, self.server.shaped({**body, "id_slot": self.slot, **self.server.extra}), check
                )
            except ChatError as exc:
                if self.fallback is None:
                    raise
                self.server.failed(str(exc))
            else:
                if accept is None or accept(text) or self.fallback is None:
                    self.server.worked()
                    self._on_served(self.job, self.server.name)
                    return text
                self.server.failed()
        assert self.fallback is not None  # noqa: S101 - every path without a fallback returned or raised above
        return self.fallback.chat(body, check, accept)


def as_route(client: httpx.Client | Route, slot: int = -1, job: str = "") -> Route:
    """Return ``client`` as a route; a plain client becomes a route to a single small model."""
    return client if isinstance(client, Route) else Route(Server(client, "local model"), slot, job)


def probe(client: httpx.Client) -> str:
    """Return the name of the model behind ``client``, or an empty string if it does not answer."""
    try:
        response = client.get("/v1/models", timeout=PROBE_TIMEOUT_S)
        response.raise_for_status()
        listed = response.json()["data"]
        return str(listed[0]["id"]) if listed else ""
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return ""


def probe_context(client: httpx.Client) -> int:
    """Return the context length ``client`` serves its listed model with, or 0 when it does not say (CR64).

    Magnitude reports ``context_length`` in its ``/v1/models`` entry: its configured context for the model, which
    defaults to 768K there while this app's brain jobs are budgeted for 32K.
    """
    try:
        response = client.get("/v1/models", timeout=PROBE_TIMEOUT_S)
        response.raise_for_status()
        listed = response.json()["data"]
        return int(listed[0].get("context_length") or 0) if listed else 0
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        return 0


def chat(
    client: httpx.Client,
    body: dict[str, Any],
    check: Callable[[], None] = lambda: None,
    on_piece: Callable[[str], None] | None = None,
    on_meta: Callable[[dict[str, Any]], None] | None = None,
    on_finish: Callable[[str], None] | None = None,
) -> str:
    """Send ``body`` to the chat endpoint and return the whole reply.

    Args:
        client: Loopback client of the model server.
        body: The request without ``stream``.
        check: Called for every piece. Whatever it raises ends the reply and is passed on; the server notices the closed
            connection and stops generating.
        on_piece: Given every piece of text as it arrives, for a window that shows the reply while it is written.
        on_meta: Given the server timing and usage events as they arrive, and one final local summary with
            ``first_token_ms`` and ``total_ms``; measurements the server does not send arrive as ``None``
            (round 3, R15).
        on_finish: Given the server's ``finish_reason`` once it reports one (``stop``, ``length``, ...), so a caller
            can tell a complete answer from one cut off at the output limit (CR35).

    Raises:
        ChatError: if the server fails or sends something unreadable.
    """
    # A request that is already obsolete is not sent at all.
    check()
    started_ns = time.perf_counter_ns()
    first_ns: int | None = None
    try:
        with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True}) as response:
            response.raise_for_status()
            parts = []
            for part in _pieces(response.iter_lines(), on_meta, on_finish):
                check()
                parts.append(part)
                if part and first_ns is None:
                    first_ns = time.perf_counter_ns()
                if on_piece is not None and part:
                    on_piece(part)
            # The reply may have ended between two checks; a reply for an obsolete request is not returned.
            check()
            if on_meta is not None:
                # The prompt and the reply text are never handed to the callback, only measurements (R15).
                on_meta(
                    {
                        "first_token_ms": None if first_ns is None else (first_ns - started_ns) / 1_000_000,
                        "total_ms": (time.perf_counter_ns() - started_ns) / 1_000_000,
                    }
                )
            return "".join(parts)
    except httpx.HTTPStatusError as exc:
        # Keep the status and the server's own message: Magnitude names a memory shortage in a 409 JSON body (CR65).
        detail = ""
        try:
            exc.response.read()
            payload = exc.response.json()
            error = payload.get("error") if isinstance(payload, dict) else None
            message = payload.get("message") if isinstance(payload, dict) else None
            if not message and isinstance(error, dict):
                message = error.get("message")
            detail = str(message or "")
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            detail = ""
        raise ChatError(f"HTTP {exc.response.status_code} {detail}".strip()[:240]) from exc
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise ChatError(type(exc).__name__) from exc


def _pieces(
    lines: Iterator[str],
    on_meta: Callable[[dict[str, Any]], None] | None = None,
    on_finish: Callable[[str], None] | None = None,
) -> Iterator[str]:
    """Yield the text of each server-sent event; hand statistics to ``on_meta`` and the finish reason to ``on_finish``.

    The last event of a reply carries its finish reason (``stop``, ``length``, ...) and often no text; ``on_finish``
    reports it so that a caller can continue an answer that was cut off (CR35).
    """
    for line in lines:
        if not line.startswith("data: "):
            continue
        data = line.removeprefix("data: ")
        if data == "[DONE]":
            return
        event = json.loads(data)
        if "error" in event:
            raise ValueError("the server reported an error")
        # Statistics events carry no prompt and no reply text, only measurements; fields the server does not
        # send arrive as None (round 3, R15).
        if ("usage" in event or "timings" in event) and on_meta is not None:
            on_meta({"usage": event.get("usage"), "timings": event.get("timings")})
        # The last event only carries statistics.
        if event["choices"]:
            choice = event["choices"][0]
            finish = choice.get("finish_reason")
            if finish and on_finish is not None:
                on_finish(str(finish))
            yield (choice.get("delta") or {}).get("content") or ""
