"""Keeps a local record of what the assistant did, without typed content, passwords or secrets.

One JSON line per event in ``data/log/YYYY-MM-DD.jsonl``: task start, step with five-clock timings (hear, plan, act,
react, check), confirmations, and task end. Texts appear only as lengths; typed text from web pages or helpers,
passwords, and secret-looking strings are never written (CR14, CR22). Records older than ``history_days`` (default 30)
and optional 480 px step JPEGs older than ``history_picture_days`` (default 7) are pruned on start-up.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import logging
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from openskydive.agent import Result, Step
from openskydive.paths import LOG_DIR
from openskydive.policy import holds_secret as holds_policy_secret
from openskydive.redact import holds_key, mask
from openskydive.state import clean

log = logging.getLogger(__name__)

KEEP_DAYS = 30
KEEP_PICTURE_DAYS = 7

# Confirmation prompts that embed untrusted typed/helper/sheet/URL payloads: strip the payloads before logging.
_TYPED_QUESTION = re.compile(
    r'^(?P<prefix>(?:Type|Write|Remember|Open the web page)\s+)"(?P<payload>.*)"(?P<suffix>.*)$',
    re.DOTALL,
)
_SEND_HELPER_QUESTION = re.compile(
    r'^(?P<prefix>Send this to [^?]+\?\s*)"(?P<payload>.*)"(?P<suffix>.*)$',
    re.DOTALL,
)
_OPEN_MANY_QUESTION = re.compile(
    r'^(?P<prefix>Open \d+ web pages? from )"(?P<payload>[^"]*)"\?.*$',
    re.DOTALL,
)
_FILL_MANY_QUESTION = re.compile(
    r'^(?P<prefix>Type values from \d+ rows? of )"(?P<payload>[^"]*)"(?P<suffix> into the form\?).*$',
    re.DOTALL,
)
_SEARCH_QUESTION = re.compile(
    r'^(?P<prefix>Search .+?\s+for )"(?P<payload>.*)"(?P<suffix>.*)$',
    re.DOTALL,
)
_DRAFT_QUESTION = re.compile(
    r'^(?P<prefix>Put the draft )"(?P<payload>.*)"(?P<suffix> into Gmail.*)$',
    re.DOTALL,
)
_OFFICE_REPLACE_QUESTION = re.compile(
    r'^Replace "(?P<find>.*)" with "(?P<replace>.*)" in the whole document\?$',
    re.DOTALL,
)
_OFFICE_DELETE_SHEET_QUESTION = re.compile(
    r'^Delete sheet "(?P<payload>.*)"\?$',
    re.DOTALL,
)
# Coding-agent prompts and job confirmations (mail drafts, chat messages, web lookups, cleanup rows) carry private text.
_AGENT_PROMPT_QUESTION = re.compile(
    r'^(?P<prefix>Ask .+?\?\s*)"(?P<payload>.*)"(?P<suffix>.*)$',
    re.DOTALL,
)
_JOB_QUOTED_QUESTION = re.compile(
    r"^(?P<prefix>(?:Send|Post|Reply|Message|Look up|Check|Save|Delete|Remove|Update|Add)\b[^\"]*?)"
    r'"(?P<payload>.*)"(?P<suffix>.*)$',
    re.DOTALL | re.IGNORECASE,
)
_MULTILINE_BODY_QUESTION = re.compile(r"^(?P<head>[^\r\n]{1,140})[\r\n]+(?P<rest>[\s\S]+)$")

_FILE_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS: dict[Path, threading.Lock] = {}


def file_lock(path: Path) -> threading.Lock:
    """Return the process-wide lock for ``path`` so log writers and history deletion never race."""
    key = path.resolve()
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[key] = lock
        return lock


def _safe_label(text: str, limit: int = 80) -> str:
    """Return a cleaned, masked label, or empty string if it looks like a secret."""
    if not text or holds_key(text) or holds_policy_secret(text) or mask(text) != text:
        return ""
    return clean(text, limit)


def _sanitize_request(request: str) -> tuple[str, bool]:
    """Return ``(safe_request, redacted)`` without ever keeping secrets or keys."""
    if not request.strip():
        return "", False
    if holds_key(request) or holds_policy_secret(request) or mask(request) != request:
        return "", True
    return clean(request, 500), False


def _sanitize_question(question: str) -> str:
    """Return a confirmation question safe to log, stripping quoted typed/page/helper text and secrets."""
    if not question.strip():
        return ""
    if holds_key(question) or holds_policy_secret(question) or mask(question) != question:
        return ""
    if match := _OFFICE_REPLACE_QUESTION.match(question):
        return f"Replace ({len(match['find'])} chars) with ({len(match['replace'])} chars) in the whole document?"
    if match := _OFFICE_DELETE_SHEET_QUESTION.match(question):
        return f"Delete sheet ({len(match['payload'])} chars)?"
    if match := _AGENT_PROMPT_QUESTION.match(question):
        # Never leak unquoted "Prompt: ..." tails or local file paths appended after the quoted prompt (CR51).
        suffix = re.sub(r"\s*Prompt:[\s\S]*$", "", match["suffix"], flags=re.IGNORECASE)
        return clean(f"{match['prefix']}({len(match['payload'])} chars){suffix}", 200)
    for pattern in (
        _FILL_MANY_QUESTION,
        _OPEN_MANY_QUESTION,
        _TYPED_QUESTION,
        _SEND_HELPER_QUESTION,
        _SEARCH_QUESTION,
        _DRAFT_QUESTION,
        _JOB_QUOTED_QUESTION,
    ):
        if match := pattern.match(question):
            length = len(match["payload"])
            suffix = match.groupdict().get("suffix") or ("?" if pattern is _OPEN_MANY_QUESTION else "")
            return clean(f"{match['prefix']}({length} chars){suffix}", 200)
    if match := _MULTILINE_BODY_QUESTION.match(question):
        return clean(f"{match['head']} ({len(match['rest'])} chars)", 200)
    return clean(question, 200)


def prune_logs(folder: Path, keep_days: int, today: dt.date | None = None) -> int:
    """Delete ``YYYY-MM-DD.jsonl`` log files older than ``keep_days``; return how many were removed."""
    if not folder.exists():
        return 0
    current = today or dt.date.today()
    oldest = current - dt.timedelta(days=keep_days)
    removed = 0
    for path in folder.glob("????-??-??.jsonl"):
        if path.stem < oldest.isoformat():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def prune_pictures(pictures_dir: Path, keep_days: int, today: dt.date | None = None) -> int:
    """Delete history JPEG pictures older than ``keep_days``; return how many image files were removed."""
    if not pictures_dir.exists():
        return 0
    current = today or dt.date.today()
    oldest = current - dt.timedelta(days=keep_days)
    removed = 0
    for entry in pictures_dir.iterdir():
        if not entry.is_dir():
            continue
        if len(entry.name) == 10 and entry.name < oldest.isoformat():
            for pic in entry.glob("*"):
                if pic.is_file():
                    pic.unlink(missing_ok=True)
                    removed += 1
            with contextlib.suppress(OSError):
                entry.rmdir()
    return removed


class Audit:
    """Appends to today's log file and optionally saves masked 480 px step pictures."""

    def __init__(
        self,
        folder: Path = LOG_DIR,
        keep_days: int = KEEP_DAYS,
        pictures_dir: Path | None = None,
        picture_days: int = KEEP_PICTURE_DAYS,
        *,
        save_pictures: bool = False,
    ) -> None:
        """Prepare ``folder`` and delete old logs and pictures."""
        self._folder = folder
        self._pictures_dir = pictures_dir
        self._save_pictures = save_pictures
        self._lock = threading.Lock()
        self._task_id = ""
        # Who asked for the current task: "" for the user, "mcp:<client>" for another agent (CR11).
        self._origin = ""
        folder.mkdir(parents=True, exist_ok=True)
        prune_logs(folder, keep_days)
        if pictures_dir is not None:
            prune_pictures(pictures_dir, min(keep_days, picture_days))

    def begin(self, request: str, *, mode: str = "act", hear_ms: float = 0.0, origin: str = "") -> str:
        """Start a new task record in today's log and return its task ID.

        ``origin`` names another agent that asked for the task, as ``"mcp:<client>"`` (CR11); the task's start, its
        steps, its questions and its end then carry it.
        """
        now = dt.datetime.now().astimezone()
        task_id = f"{now:%H%M%S}-{uuid.uuid4().hex[:6]}"
        safe_request, redacted = _sanitize_request(request)
        with self._lock:
            self._task_id = task_id
            self._origin = clean(origin, 60)
        entry: dict[str, object] = {
            "event": "task",
            "task": task_id,
            "request": safe_request,
            "mode": mode,
            "hear_ms": round(hear_ms),
        }
        if redacted:
            entry["redacted"] = True
        self._write(entry)
        return task_id

    def step(self, step: Step, *, task: str | None = None, origin: str | None = None) -> None:
        """Record one step.

        Pass ``task=""`` and ``origin="watch"`` for background actions so they are never misattributed to a concurrent
        foreground or MCP task.
        """
        # Numbers and fixed choices are kept; anything that could hold content becomes its length.
        args: dict[str, object] = {}
        for name, value in step.call.args.items():
            if step.password and name == "text":
                args[name] = "[password]"
            elif isinstance(value, int) or name in {
                "kind",
                "mode",
                "direction",
                "screen",
                "how",
                "style",
                "seconds",
                "op",
                "action",
            }:
                args[name] = value
            else:
                args[name] = f"{len(value)} chars"
        entry: dict[str, object] = {
            "event": "step",
            "n": step.number,
            "tool": step.call.tool,
            "args": args,
            "status": step.outcome.status,
            "effect": step.outcome.effect.value,
            "hear_ms": round(step.hear_ms),
            "plan_ms": round(step.plan_ms),
            "act_ms": round(step.act_ms),
            "react_ms": round(step.react_ms),
            "check_ms": round(step.check_ms),
        }
        resolved_task = self._task_id if task is None else task
        if resolved_task:
            entry["task"] = resolved_task
        if step.password:
            entry["password"] = True
        if step.target != ("", "") and (step.call.tool == "ask_secret" or not step.password):
            entry["target"] = [step.target[0], _safe_label(step.target[1])]
        if step.call.tool == "open_app" and (app := _safe_label(str(step.call.args.get("name", "")))):
            entry["app"] = app
        if step.call.tool in {"press", "hold"} and (keys := _safe_label(str(step.call.args.get("keys", "")), 40)):
            entry["keys"] = keys
        if step.mode != "act":
            # A step of Preview or Guide was only shown, never carried out (CR12).
            entry["mode"] = step.mode
        if step.background:
            entry["background"] = True
        if step.took_foreground:
            entry["took_foreground"] = True
        if step.replayed:
            # Repeated from a way that worked before, without the planner (CR18).
            entry["replayed"] = True
        if step.picture:
            entry["picture"] = step.picture
        self._write(entry, origin=origin)

    def save_picture(self, step_number: int, image: Any) -> str:
        """Save an already-masked 480 px JPEG if ``history_pictures`` is enabled; return its relative path."""
        if not self._save_pictures or self._pictures_dir is None:
            return ""
        now = dt.datetime.now().astimezone()
        day = now.date().isoformat()
        with self._lock:
            task_id = self._task_id or f"{now:%H%M%S}-{uuid.uuid4().hex[:6]}"
        folder = self._pictures_dir / day
        try:
            folder.mkdir(parents=True, exist_ok=True)
            sized = image.copy()
            if max(sized.size) > 480:
                from PIL import Image

                sized.thumbnail((480, 480), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            sized.convert("RGB").save(buf, "JPEG", quality=80)
            filename = f"{task_id}-{step_number}.jpg"
            (folder / filename).write_bytes(buf.getvalue())
            return f"{day}/{filename}"
        except OSError as exc:
            log.warning("cannot write history picture: %s", exc)
            return ""

    def result(self, result: Result, seconds: float) -> None:
        """Record how a task ended, including honest ``outcome_kind`` and ``requires_review`` (CR57)."""
        if result.requires_review:
            outcome_kind = "unverified"
        elif result.end == "stopped":
            outcome_kind = "stopped"
        elif result.end == "done":
            outcome_kind = "done"
        elif result.end == "ask" or (
            result.steps
            and any(s.outcome.refused or s.outcome.limit or s.outcome.status == "declined" for s in result.steps[-2:])
        ):
            outcome_kind = "blocked"
        else:
            outcome_kind = "failed"
        entry: dict[str, object] = {
            "event": "end",
            "end": result.end,
            "outcome_kind": outcome_kind,
            "steps": len(result.steps),
            "seconds": round(seconds, 1),
        }
        if result.requires_review:
            entry["requires_review"] = True
        if replayed := sum(step.replayed for step in result.steps):
            entry["replayed"] = replayed
        with self._lock:
            if self._task_id:
                entry["task"] = self._task_id
                self._task_id = ""
            origin, self._origin = self._origin, ""
        if origin:
            entry["origin"] = origin
        self._write(entry)

    def turn(self, index: int, row: int, state: str, seconds: float) -> None:
        """Record one turn of a macro's loop, without what the row says."""
        self._write({"event": "turn", "index": index, "row": row, "state": state, "seconds": round(seconds, 1)})

    def served(self, job: str, model: str) -> None:
        """Record which local model served a job (split, draft, write, code)."""
        self._write({"event": "model", "job": job, "model": model[:80]})

    def note_agent_run(self, answer: Any) -> None:
        """Record metadata of a coding-agent run (CR26) without its full answer body or file contents."""
        entry: dict[str, object] = {
            "event": "coding_agent",
            "agent": str(getattr(answer, "agent", ""))[:20],
            "project": _safe_label(str(getattr(answer, "project", "")), 60),
            "write": bool(getattr(answer, "write", False)),
            "timed_out": bool(getattr(answer, "timed_out", False)),
            "truncated": bool(getattr(answer, "truncated", False)),
            "seconds": round(float(getattr(answer, "elapsed_s", 0.0)), 1),
            "chars": len(str(getattr(answer, "full_text", ""))),
        }
        with self._lock:
            if self._task_id:
                entry["task"] = self._task_id
        self._write(entry)

    def confirmation(
        self,
        strict: bool,
        approved: bool,
        *,
        waived: bool = False,
        question: str = "",
        ended: str = "",
        channel: str = "",
    ) -> None:
        """Record that the user was asked, the answer, and the confirmation channel (CR57).

        ``ended`` is how the question ended without an answer: ``expired``, ``withdrawn`` or ``stopped``.
        ``channel`` identifies how approval arrived (``click``, ``keyboard``, ``voice``, ``waiver``, ``remote``).
        """
        entry: dict[str, object] = {"event": "confirm", "strict": strict, "approved": approved}
        if self._task_id:
            entry["task"] = self._task_id
        if waived:
            entry["waived"] = True
        resolved_channel = channel or ("waiver" if waived else "")
        if resolved_channel:
            entry["channel"] = clean(resolved_channel, 20)
        if ended:
            entry["ended"] = ended
        if safe_q := _sanitize_question(question):
            entry["question"] = safe_q
        self._write(entry)

    def _write(self, entry: dict[str, object], *, origin: str | None = None) -> None:
        resolved_origin = self._origin if origin is None else clean(origin, 60)
        if resolved_origin and entry.get("event") in {"task", "step", "confirm"}:
            entry = {**entry, "origin": resolved_origin}
        now = dt.datetime.now().astimezone()
        # Texts are lengths already; a model name or a state could still carry a key, so every text is masked (CR22).
        # Masking the values, not the finished line, keeps the JSON valid.
        line = json.dumps({"time": now.isoformat(timespec="seconds"), **_masked(entry)}, ensure_ascii=False)
        target = self._folder / f"{now.date().isoformat()}.jsonl"
        with self._lock, file_lock(target):
            try:
                with target.open("a", encoding="utf-8") as sink:
                    sink.write(line + "\n")
            except OSError as exc:
                # A full disk must not stop a task half-way.
                log.warning("cannot write the step log: %s", exc)


def _masked(value: object) -> Any:
    """Return ``value`` with every text in it, also inside dictionaries and lists, masked by :func:`redact.mask`."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {key: _masked(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(item) for item in value]
    return value
