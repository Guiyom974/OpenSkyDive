"""Other language models that the user may switch on: MiMo, Claude and any model on Poe. All are off by default.

This is the only part of the app that sends anything to the internet. A helper gets text and returns text. MiMo and
Claude are complete agents with file and shell tools, so they are started with every tool denied, without the user's
tool servers, and in an empty folder; what they write is only ever run in the sandbox (see openskydive.sandbox).

The sign-ins stay where the user put them: the command line programs use their own, and Poe's key is read from the same
places as in the ``poe-model-access`` skill.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx

from openskydive.chat import ChatError, Route, as_route
from openskydive.loopback import default_ssl_context
from openskydive.processes import ProcessError, run
from openskydive.redact import holds_key, register_secret

log = logging.getLogger(__name__)

# A whole web page in one answer took Claude a little over three minutes.
ANSWER_TIMEOUT_S = 360.0
MAX_PROMPT = 120_000
MAX_ANSWER_TOKENS = 8000
# What Poe charges: 1,000,000 points cost 30 US dollars.
POINTS_PER_DOLLAR = 1_000_000 / 30
_POE_HOST = "api.poe.com"
_POE_PRICE_TTL_S = 600.0
_POE_PRICE_LOCK = threading.Lock()
_POE_PRICE_CACHE: dict[str, tuple[float, tuple[float, float]]] = {}


class HelperError(RuntimeError):
    """The helper is not set up, refused or failed. The message is written for the user."""


class Helper(Protocol):
    """A model that turns one text into another."""

    # What the user calls it, and where the text goes.
    name: str
    place: str

    def new_task(self) -> None:
        """Forget what the last request used up; only helpers with a budget have anything to do."""
        return

    def problem(self) -> str:
        """Return why the helper cannot be used, or an empty text."""

    def ask(self, prompt: str, check: Callable[[], None]) -> str:
        """Return the reply to ``prompt``; ``check`` raises to stop."""


def holds_secret(text: str) -> bool:
    """Return whether ``text`` contains something that looks like a key; the logs mask the same shapes (CR22)."""
    return holds_key(text)


def _guarded(prompt: str) -> str:
    if holds_secret(prompt):
        raise HelperError("the text contains something that looks like a key, so I did not send it")
    if len(prompt) > MAX_PROMPT:
        raise HelperError("the text is too long to send")
    return prompt


class LocalHelper(Helper):
    """A model on this computer: Holo, or the bigger local model when one runs. Nothing leaves the computer.

    Holo is small and only good for short scripts; Qwen4 on Magnitude also manages web pages.
    """

    name = "local"
    place = "this computer"

    def __init__(self, client: httpx.Client | Route, slot: int = -1) -> None:
        """Use the model server behind ``client``, or the route that picks the server."""
        self._route = as_route(client, slot, "code")

    def problem(self) -> str:
        """Nothing can be missing: the app does not run without this model."""
        return ""

    def ask(self, prompt: str, check: Callable[[], None]) -> str:
        """Return the reply of the local model.

        Raises:
            HelperError: if the server fails.
        """
        budget = self._route.budget
        body = {
            # Holo's slot has 8192 tokens, the brain 32K; the end of a prompt holds the task, so the start is cut.
            "messages": [{"role": "user", "content": prompt[-budget.prompt :]}],
            "temperature": 0,
            "max_tokens": budget.answer,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        try:
            return self._route.chat(body, check)
        except ChatError as exc:
            raise HelperError("the local model did not answer") from exc


class ClaudeHelper(Helper):
    """Claude Code in print mode with the user's own sign-in, with all tools and customisations off."""

    name = "claude"
    place = "Anthropic"

    def __init__(self, model: str) -> None:
        """Use ``model``, an alias such as ``sonnet`` or a full name."""
        self._model = model

    def problem(self) -> str:
        """Return why Claude Code cannot be used, or an empty text."""
        return "" if shutil.which("claude") else "Claude Code is not installed"

    def ask(self, prompt: str, check: Callable[[], None]) -> str:
        """Return Claude's reply.

        Raises:
            HelperError: if it is not signed in, over its limit, or fails otherwise.
        """
        program = shutil.which("claude")
        if not program or Path(program).suffix.casefold() in {".cmd", ".bat"}:
            raise HelperError("Claude Code is not installed as a program")
        args = [
            program, "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--output-format", "json", "--model", self._model,
        ]  # fmt: skip
        out = _in_empty_folder(args, _guarded(prompt), check, dict(os.environ))
        try:
            reply = json.loads(out)
            text = str(reply["result"])
            failed = bool(reply.get("is_error"))
        except (ValueError, KeyError, TypeError) as exc:
            raise HelperError("Claude gave no usable reply; is Claude Code signed in?") from exc
        if failed or not text.strip():
            log.warning("claude failed: %s", reply.get("subtype"))
            raise HelperError("Claude could not answer; it may be signed out or over its limit")
        return text


class MimoHelper(Helper):
    """Xiaomi's MiMo command line program with the user's own sign-in, with all tools and tool servers off."""

    name = "mimo"
    place = "Xiaomi"

    def __init__(self, model: str) -> None:
        """Use ``model`` in the form ``provider/model``."""
        self._model = model

    def problem(self) -> str:
        """Return why MiMo cannot be used, or an empty text."""
        return "" if find_mimo() else "the MiMo program is not installed"

    def ask(self, prompt: str, check: Callable[[], None]) -> str:
        """Return MiMo's reply.

        Raises:
            HelperError: if it is not signed in, over its limit, or fails otherwise.
        """
        program = find_mimo()
        if not program:
            raise HelperError("the MiMo program is not installed")
        # The prompt goes through standard input: it would otherwise show in the list of running programs.
        args = [*program, "run", "--pure", "--format", "json", "--agent", "writer", "--model", self._model]
        out = _in_empty_folder(args, _guarded(prompt), check, _mimo_environment(self._model))
        text, error = read_mimo_events(out)
        if error:
            log.warning("mimo failed: %s", error)
            raise HelperError("MiMo is not signed in" if error == 401 else "MiMo could not answer")
        if not text.strip():
            raise HelperError("MiMo gave no reply")
        return text


def find_mimo() -> list[str]:
    """Return how to start MiMo, or an empty list.

    npm installs a batch file, and Windows hands the arguments of those to a command shell; so the real program that
    the batch file starts is used instead.
    """
    found = os.environ.get("MIMO_CLI") or shutil.which("mimo")
    if not found:
        return []
    path = Path(found)
    if path.suffix.casefold() == ".exe":
        return [str(path)]
    package = path.parent / "node_modules" / "@mimo-ai" / "cli"
    real = sorted(package.glob("node_modules/@mimo-ai/mimocode-windows-*/bin/mimo.exe"))
    return [str(real[0])] if real else []


def _mimo_environment(model: str) -> dict[str, str]:
    """Return an environment in which MiMo has no tools: not its own, not the user's tool servers, no project files."""
    denied = {"*": "deny"}
    writer: dict[str, Any] = {
        "mode": "primary", "prompt": "Answer with text only.", "permission": denied, "tools": {"*": False}
    }  # fmt: skip
    if model.startswith("xiaomi/"):
        # Left to itself it thinks for more than five minutes about a small game; without, it answers in under one.
        writer["options"] = {"thinking": {"type": "disabled"}}
    settings = {
        "permission": denied,
        "share": "disabled",
        "mcp": {name: {"enabled": False} for name in _mimo_tool_servers()},
        "agent": {"writer": writer},
    }
    switched_off = (
        "CLAUDE_CODE", "CLAUDE_CODE_MCP", "PROJECT_CONFIG", "AUTOUPDATE", "INSTRUCTIONS", "SHARE", "CRON"
    )  # fmt: skip
    return {
        **os.environ,
        "MIMOCODE_CONFIG_CONTENT": json.dumps(settings),
        "MIMOCODE_PERMISSION": json.dumps(denied),
        "MIMOCODE_DANGEROUSLY_SKIP_PERMISSIONS": "",
        **{f"MIMOCODE_DISABLE_{name}": "1" for name in switched_off},
    }


def _mimo_tool_servers() -> list[str]:
    """Return the names of the tool servers in MiMo's settings. Denied tools are useless, but starting them is slow."""
    path = Path.home() / ".config" / "mimocode" / "mimocode.jsonc"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    servers = settings.get("mcp") if isinstance(settings, dict) else None
    return list(servers) if isinstance(servers, dict) else []


def read_mimo_events(out: str) -> tuple[str, int]:
    """Return the text in MiMo's event stream and the number of an error, 0 if there was none.

    The program ends without an error code even when the sign-in was refused, so the events decide.
    """
    parts: list[str] = []
    error = 0
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "error":
            data = (event.get("error") or {}).get("data") or {}
            status = data.get("statusCode") if isinstance(data, dict) else None
            error = status if isinstance(status, int) else 1
        elif event.get("type") == "text":
            parts.append(str((event.get("part") or {}).get("text") or ""))
    return "".join(parts), error


def _in_empty_folder(args: list[str], prompt: str, check: Callable[[], None], env: dict[str, str]) -> str:
    """Run a command line helper where it finds no files of the user."""
    with tempfile.TemporaryDirectory(prefix="openskydive-", ignore_cleanup_errors=True) as folder:
        try:
            done = run(
                args, given=prompt.encode("utf-8"), timeout=ANSWER_TIMEOUT_S, check=check, env=env, cwd=Path(folder)
            )
        except ProcessError as exc:
            raise HelperError(str(exc)) from exc
    return done.out.decode("utf-8", errors="replace")


class _OnlyPoe(httpx.HTTPTransport):
    """Transport that reaches Poe and nothing else, so that the key can go nowhere else either."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https" or request.url.host != _POE_HOST:
            raise HelperError("refused an address that is not Poe")
        return super().handle_request(request)


class PoeHelper(Helper):
    """One model on Poe. Points cannot be refunded, so every call is estimated first and the task has a budget."""

    name = "poe"
    place = "Poe"

    def __init__(self, model: str, budget: int, transport: httpx.BaseTransport | None = None) -> None:
        """Use ``model`` and spend at most ``budget`` points; ``transport`` is replaced in tests."""
        self._model, self._budget, self._left = model, float(budget), float(budget)
        self._transport = transport

    def new_task(self) -> None:
        """Give the next request the whole budget again."""
        self._left = self._budget

    def problem(self) -> str:
        """Return why Poe cannot be used, or an empty text."""
        return "" if poe_key() else "there is no Poe key; put POE_API_KEY_PRIMARY into .poe.env in your user folder"

    def ask(self, prompt: str, check: Callable[[], None]) -> str:
        """Return the reply of the Poe model.

        Raises:
            HelperError: if the key is missing, the budget or the balance is used up, or Poe fails. Never tried again:
                a second attempt would be charged as well.
        """
        key = poe_key()
        if not key:
            raise HelperError(self.problem())
        _guarded(prompt)
        # Windows' own certificate store (cached once per process); certificates are always checked (CR54).
        transport = self._transport or _OnlyPoe(verify=default_ssl_context())
        with httpx.Client(
            base_url=f"https://{_POE_HOST}", headers={"Authorization": f"Bearer {key}"}, transport=transport,
            timeout=httpx.Timeout(ANSWER_TIMEOUT_S, connect=15), trust_env=False, follow_redirects=False,
        ) as client:  # fmt: skip
            try:
                prices = self._prices(client)
                expected = _points(prices, len(prompt) / 3, MAX_ANSWER_TOKENS)
                if expected > self._left:
                    raise HelperError(
                        f"this could cost up to {expected:.0f} Poe points, more than the {self._left:.0f} that are "
                        "left of the limit for one task (poe_points in config.toml)"
                    )
                check()
                body = {
                    "model": self._model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": MAX_ANSWER_TOKENS,
                    "stream": False,
                }
                # The estimate stays booked if the call fails half-way: it may have been charged.
                self._left -= expected
                reply = self._checked(client.post("/v1/chat/completions", json=body))
                usage = reply.get("usage") or {}
                spent = _points(prices, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
                if spent:
                    self._left += expected - spent
                text = str(reply["choices"][0]["message"].get("content") or "")
            except httpx.HTTPError as exc:
                raise HelperError("Poe could not be reached") from exc
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise HelperError("Poe gave no usable reply") from exc
        if not text.strip():
            raise HelperError("Poe gave no reply")
        return text

    def _prices(self, client: httpx.Client) -> tuple[float, float]:
        """Return the price in dollars of one token sent and one received, cached for 10 minutes (CR54)."""
        key = self._model.casefold()
        now = time.monotonic()
        if self._transport is None:
            with _POE_PRICE_LOCK:
                cached = _POE_PRICE_CACHE.get(key)
                if cached is not None and now - cached[0] < _POE_PRICE_TTL_S:
                    return cached[1]
        models = self._checked(client.get("/v1/models"))["data"]
        entry = next((m for m in models if str(m["id"]).casefold() == key), None)
        if entry is None:
            raise HelperError(f"Poe has no model called {self._model}")
        pricing = entry.get("pricing") or {}
        if pricing.get("prompt") is None or pricing.get("completion") is None:
            raise HelperError(f"Poe does not say what {self._model} costs, so I do not use it")
        prices = (float(pricing["prompt"]), float(pricing["completion"]))
        if self._transport is None:
            with _POE_PRICE_LOCK:
                _POE_PRICE_CACHE[key] = (now, prices)
        return prices

    @staticmethod
    def _checked(response: httpx.Response) -> dict[str, Any]:
        if response.status_code == httpx.codes.OK:
            data = response.json()
            if isinstance(data, dict):
                return data
            raise ValueError("not an object")
        log.warning("poe answered with status %s", response.status_code)
        reasons: dict[int, str] = {
            httpx.codes.UNAUTHORIZED: "Poe did not accept the key",
            httpx.codes.PAYMENT_REQUIRED: "your Poe points are used up",
        }
        raise HelperError(reasons.get(response.status_code, "Poe could not answer"))


def _points(prices: tuple[float, float], sent: float, received: float) -> float:
    return (sent * prices[0] + received * prices[1]) * POINTS_PER_DOLLAR


def poe_key() -> str:
    """Return the user's Poe key from the environment or ``.poe.env`` in their folder; empty if there is none.

    The key is registered with :func:`openskydive.redact.register_secret` so that no log line, audit record or helper
    prompt can ever show it (CR60).
    """
    names = ("POE_API_KEY_PRIMARY", "POE_API_KEY")
    for name in names:
        if value := os.environ.get(name, "").strip():
            register_secret(value)
            return value
    try:
        lines = (Path.home() / ".poe.env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    values = {}
    for line in lines:
        name, equals, value = line.strip().removeprefix("export ").partition("=")
        if equals:
            values[name.strip()] = value.strip().strip("\"'")
    found = next((values[name] for name in names if values.get(name)), "")
    register_secret(found)
    return found
