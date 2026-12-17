"""Keeps a local record of what the assistant did, without what was said, typed or shown.

One JSON line per step: time, action name, program, outcome and timings. Texts appear only as lengths. Files are
deleted after 14 days.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

from openskydive.agent import Result, Step
from openskydive.paths import DATA_DIR

log = logging.getLogger(__name__)

KEEP_DAYS = 14
LOG_DIR = DATA_DIR / "log"


class Audit:
    """Appends to today's log file."""

    def __init__(self, folder: Path = LOG_DIR) -> None:
        """Prepare ``folder`` and delete old files in it."""
        self._folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        oldest = dt.date.today() - dt.timedelta(days=KEEP_DAYS)
        for path in folder.glob("????-??-??.jsonl"):
            if path.stem < oldest.isoformat():
                path.unlink()

    def step(self, step: Step) -> None:
        """Record one step."""
        # Numbers and fixed choices are kept; anything that could hold content becomes its length.
        args = {
            name: value
            if isinstance(value, int) or name in {"kind", "mode", "direction", "screen", "how", "style", "seconds"}
            else f"{len(value)} chars"
            for name, value in step.call.args.items()
        }
        self._write(
            {
                "event": "step",
                "n": step.number,
                "tool": step.call.tool,
                "args": args,
                "status": step.outcome.status,
                "plan_ms": round(step.plan_ms),
                "act_ms": round(step.act_ms),
            }
        )

    def result(self, result: Result, seconds: float) -> None:
        """Record how a task ended."""
        self._write({"event": "end", "end": result.end, "steps": len(result.steps), "seconds": round(seconds, 1)})

    def turn(self, index: int, row: int, state: str, seconds: float) -> None:
        """Record one turn of a macro's loop, without what the row says."""
        self._write({"event": "turn", "index": index, "row": row, "state": state, "seconds": round(seconds, 1)})

    def served(self, job: str, model: str) -> None:
        """Record which local model served a job (split, draft, write, code)."""
        self._write({"event": "model", "job": job, "model": model[:80]})

    def confirmation(self, strict: bool, approved: bool) -> None:
        """Record that the user was asked, and the answer."""
        self._write({"event": "confirm", "strict": strict, "approved": approved})

    def _write(self, entry: dict[str, object]) -> None:
        now = dt.datetime.now().astimezone()
        line = json.dumps({"time": now.isoformat(timespec="seconds"), **entry}, ensure_ascii=False)
        try:
            with (self._folder / f"{now.date().isoformat()}.jsonl").open("a", encoding="utf-8") as sink:
                sink.write(line + "\n")
        except OSError as exc:
            # A full disk must not stop a task half-way.
            log.warning("cannot write the step log: %s", exc)
