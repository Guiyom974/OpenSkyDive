"""Task history, readable step descriptions (EN/FR), five-clock timing medians, replay data and wipe (CR14).

Reads ``data/log/YYYY-MM-DD.jsonl`` written by :mod:`openskydive.audit` and optional 480 px JPEGs in
``data/history/``. Nothing here ever invokes input injection or modifies the desktop; replay is strictly read-only.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import re
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openskydive.audit import KEEP_DAYS, KEEP_PICTURE_DAYS, file_lock, prune_logs, prune_pictures
from openskydive.paths import HISTORY_PICTURES_DIR, LOG_DIR
from openskydive.state import clean

if TYPE_CHECKING:
    from openskydive.experience import ExperienceStore

_SAFE_DATE_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")

_SCROLL_FR = {"up": "vers le haut", "down": "vers le bas", "top": "tout en haut", "bottom": "tout en bas"}
_ARRANGE_EN = {
    "maximize": "Maximized window",
    "minimize": "Minimized window",
    "restore": "Restored window",
    "close": "Closed window",
    "left half": "Snapped window to left half",
    "right half": "Snapped window to right half",
}
_ARRANGE_FR = {
    "maximize": "Agrandi la fenêtre",
    "minimize": "Réduit la fenêtre",
    "restore": "Restauré la fenêtre",
    "close": "Fermé la fenêtre",
    "left half": "Placé la fenêtre à gauche",
    "right half": "Placé la fenêtre à droite",
}
_STATUS_EN = {"failed": " (failed)", "declined": " (declined)", "unverified": " (unverified)"}
_STATUS_FR = {"failed": " (échoué)", "declined": " (refusé)", "unverified": " (non vérifié)"}


@dataclass(frozen=True)
class HistoryStep:
    """One recorded step or confirmation within a task."""

    number: int
    raw: dict[str, Any]
    hear_ms: float
    plan_ms: float
    act_ms: float
    react_ms: float
    check_ms: float
    picture: str = ""
    effect: str = ""
    channel: str = ""

    def describe(self, lang: str = "en") -> str:
        """Return a plain-words description in ``en`` or ``fr``."""
        return describe_entry(self.raw, lang)

    def timing_text(self) -> str:
        """Return the five-clock breakdown for this step."""
        return (
            f"hear {self.hear_ms:.0f} ms · plan {self.plan_ms:.0f} ms · act {self.act_ms:.0f} ms · "
            f"react {self.react_ms:.0f} ms · check {self.check_ms:.0f} ms"
        )


@dataclass(frozen=True)
class TaskRecord:
    """One task reconstructed from the step log, newest first in listings."""

    task_id: str
    date: dt.date
    started_at: str
    request: str
    redacted: bool
    end: str
    seconds: float
    hear_ms: float
    steps: tuple[HistoryStep, ...]
    source_file: Path
    # ``"mcp:<client>"`` for another agent or ``"remote:<id>"`` for a paired phone (CR11, CR25, CR57).
    origin: str = ""
    outcome_kind: str = ""
    requires_review: bool = False

    @property
    def by_agent(self) -> str:
        """The name of the agent that asked for this task, or ``""`` for the user's own or phone requests (CR11)."""
        if not self.origin or self.origin.startswith("remote:"):
            return ""
        return self.origin.removeprefix("mcp:").strip()

    @property
    def by_note(self) -> str:
        """Human-readable origin suffix: ``" (via Phone)"`` for remote phones, ``" (by <agent>)"`` for MCP (CR57)."""
        if not self.origin:
            return ""
        if self.origin.startswith("remote:"):
            return " (via Phone)"
        return f" (by {self.by_agent or 'an agent'})"

    def total_clocks(self) -> tuple[float, float, float, float, float]:
        """Return ``(hear, plan, act, react, check)`` sums in milliseconds for this task."""
        hear = self.hear_ms or sum(s.hear_ms for s in self.steps)
        plan = sum(s.plan_ms for s in self.steps)
        act = sum(s.act_ms for s in self.steps)
        react = sum(s.react_ms for s in self.steps)
        check = sum(s.check_ms for s in self.steps)
        return hear, plan, act, react, check


@dataclass(frozen=True)
class TimingSummary:
    """Median milliseconds per clock across the last ``task_count`` tasks."""

    task_count: int
    step_count: int
    hear_ms: float
    plan_ms: float
    act_ms: float
    react_ms: float
    check_ms: float


@dataclass(frozen=True)
class WipeResult:
    """Counts of what was removed by a delete or wipe operation."""

    tasks: int
    log_files: int
    pictures: int
    cleared_memory: bool = False
    # Ways that worked or failed before, kept to repeat requests and as examples (CR18).
    ways: int = 0

    def summary(self) -> str:
        """Return a human-readable report of what was deleted."""
        parts = [f"{self.log_files} log file(s)", f"{self.pictures} picture(s)"]
        if self.ways:
            parts.append(f"{self.ways} learned way(s)")
        if self.cleared_memory:
            parts.append("recent request memory")
        return "Deleted " + ", ".join(parts) + "."


def _parse_char_count(raw: object) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and (m := re.match(r"^(\d+)\s+chars?$", raw.strip())):
        return int(m[1])
    return None


def _safe_int(value: object, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return default
    return default


def _safe_float(value: object, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float, str)):
        try:
            num = float(value)
        except ValueError:
            return default
        return num if math.isfinite(num) else default
    return default


# How a question ended without an answer, in English and French.
_UNANSWERED = {
    "expired": ("Nobody answered in time", "Personne n'a répondu à temps"),
    "withdrawn": ("Withdrawn, because you changed the request", "Retirée, car vous avez changé la demande"),
    "stopped": ("Stopped before an answer", "Arrêtée avant une réponse"),
}


def _format_keys(keys: str) -> str:
    if not keys:
        return ""
    return "+".join(part.capitalize() for part in keys.split("+"))


def describe_entry(entry: dict[str, Any], lang: str = "en") -> str:
    """Turn one audit JSON record into a plain-words line using a fixed vocabulary (EN or FR)."""
    fr = lang == "fr"
    event = entry.get("event")
    if event == "confirm":
        question = str(entry.get("question") or "").strip()
        if entry.get("waived"):
            if fr:
                return f"Demandé : {question} Autorisé par la pause" if question else "Autorisé par la pause"
            return f"Asked: {question} Allowed by pause" if question else "Allowed by pause"
        approved = bool(entry.get("approved"))
        if (unanswered := _UNANSWERED.get(str(entry.get("ended") or ""))) is not None:
            ans = unanswered[1 if fr else 0]
            return f"{'Demandé :' if fr else 'Asked:'} {question} {ans}" if question else ans
        if fr:
            ans = "Vous avez dit oui" if approved else "Vous avez dit non"
            return f"Demandé : {question} {ans}" if question else f"Confirmation : {ans}"
        ans = "You said yes" if approved else "You said no"
        return f"Asked: {question} {ans}" if question else f"Asked: {ans}"

    if event != "step":
        return str(entry.get("event") or "")

    tool = str(entry.get("tool") or "")
    raw_args = entry.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    raw_target = entry.get("target")
    target: list[Any] = raw_target if isinstance(raw_target, list) else []
    target_type = str(target[0]) if len(target) > 0 else ""
    target_name = str(target[1]) if len(target) > 1 else ""
    label = target_name or (target_type.lower() if target_type else ("commande" if fr else "control"))
    status = str(entry.get("status") or "ok")
    app = str(entry.get("app") or "")

    line = _describe_tool(tool, args, app, label, str(entry.get("keys") or ""), bool(entry.get("password")), status, fr)
    mode = str(entry.get("mode") or "act")
    if mode == "preview":
        line = f"[{'Aperçu' if fr else 'Preview'}] {line}"
    elif mode == "guide":
        line = f"[Guide] {line}"
    elif entry.get("background"):
        line = f"[{'Arrière-plan' if fr else 'Background'}] {line}"
    if entry.get("took_foreground"):
        line = f"{line} ({'a pris le premier plan' if fr else 'took the foreground'})"
    if entry.get("replayed") is True:
        # Repeated from a way that worked before, without the planner (CR18).
        line = f"{line} ({'comme la dernière fois' if fr else 'as last time'})"
    suffix = (_STATUS_FR if fr else _STATUS_EN).get(status, "")
    return f"{line}{suffix}"


def _describe_tool(
    tool: str,
    args: dict[str, Any],
    app: str,
    label: str,
    keys: str,
    password: bool,
    status: str,
    fr: bool,
) -> str:
    if tool == "open_app":
        name = app or ("une application" if fr else "an app")
        if fr:
            return f"Ouvert {name}" if status in {"ok", "unverified"} else f"Tenté d'ouvrir {name}"
        return f"Opened {name}" if status in {"ok", "unverified"} else f"Tried to open {name}"
    if tool == "open_url":
        return "Ouvert une page web" if fr else "Opened a web page"
    if tool == "switch_window":
        if app:
            return f"Basculé vers {app}" if fr else f"Switched to {app}"
        return "Changé de fenêtre" if fr else "Switched window"
    if tool == "move_window":
        screen = str(args.get("screen") or "")
        return f"Déplacé la fenêtre vers l'écran {screen}".strip() if fr else f"Moved window to the {screen} screen"
    if tool == "arrange_window":
        how = str(args.get("how") or "")
        table = _ARRANGE_FR if fr else _ARRANGE_EN
        return table.get(how, "Modifié la fenêtre" if fr else "Arranged window")
    if tool == "click":
        kind = str(args.get("kind") or "left")
        if fr:
            verb = {"double": "Double-cliqué sur", "right": "Clic droit sur"}.get(kind, "Cliqué sur")
        else:
            verb = {"double": "Double-clicked", "right": "Right-clicked"}.get(kind, "Clicked")
        return f"{verb} {label}"
    if tool == "ask_secret":
        if status in {"ok", "unverified"}:
            return f"Secret saisi dans {label}" if fr else f"Entered a secret into {label}"
        return "Saisie du secret annulée" if fr else "Secret entry was not completed"
    if tool == "write":
        if password or args.get("text") == "[password]":
            return "Refusé de saisir dans un champ mot de passe" if fr else "Refused typing in a password field"
        count = _parse_char_count(args.get("text"))
        if fr:
            if count is None:
                return "Saisi du texte"
            return f"Saisi {count} caractère{'s' if count != 1 else ''}"
        if count is None:
            return "Typed text"
        return f"Typed {count} character{'s' if count != 1 else ''}"
    if tool == "press":
        shown = _format_keys(keys)
        if fr:
            return f"Appuyé sur {shown}" if shown else "Appuyé sur une touche"
        return f"Pressed {shown}" if shown else "Pressed keys"
    if tool == "hold":
        raw_keys = keys or str(args.get("keys") or "")
        shown = "" if _parse_char_count(raw_keys) is not None else _format_keys(raw_keys)
        sec = str(args.get("seconds") or "")
        if fr:
            return f"Maintenu {shown} pendant {sec} s".strip() if shown else f"Maintenu une touche pendant {sec} s"
        return f"Held {shown} for {sec} s".strip() if shown else f"Held key for {sec} s"
    if tool == "release":
        return "Relâché les touches maintenues" if fr else "Released held keys"
    if tool == "repeat":
        raw_target = str(args.get("target") or "")
        target = "" if _parse_char_count(raw_target) is not None else clean(raw_target, 60)
        raw_action = str(args.get("action") or "")
        action = "" if _parse_char_count(raw_action) is not None else clean(raw_action, 60)
        if fr:
            return f"Répété {action} {target}".strip() or "Répété une action"
        return f"Repeated {action} {target}".strip() or "Repeated action"
    if tool == "office":
        op = clean(str(args.get("op") or "").replace("_", " "), 60)
        if fr:
            return f"Office : {op}" if op else "Action Office"
        return f"Office: {op}" if op else "Ran Office action"
    if tool == "search_web":
        return "Recherché sur le web" if fr else "Searched the web"
    if tool == "scroll":
        direction = str(args.get("direction") or "")
        if fr:
            return f"Défilé ({_SCROLL_FR.get(direction, direction)})" if direction else "Défilé"
        return f"Scrolled {direction}".strip()
    if tool == "wait":
        sec = str(args.get("seconds") or "")
        return f"Attendu {sec} s".strip() if fr else f"Waited {sec} s".strip()
    fixed = {
        "click_by_sight": ("Cliqué à vue", "Clicked by sight"),
        "sketch": ("Dessiné une image", "Drew a picture"),
        "draw": ("Dessiné des formes", "Drew shapes"),
        "fill": ("Colorié une partie du dessin", "Coloured part of a drawing"),
        "drag": ("Glissé à l'écran", "Dragged on screen"),
        "annotate": ("Mis en évidence une commande", "Highlighted a control"),
        "clear_annotations": ("Effacé les repères", "Cleared highlights"),
        "show_numbers": ("Numéroté les commandes", "Numbered controls"),
        "remember": ("Enregistré une note", "Saved a note"),
        "look": ("Observé la fenêtre", "Looked at the window"),
        "read": ("Lu une page ou un document", "Read a page or document"),
        "mail": ("Préparé un brouillon de courriel", "Drafted an email"),
        "note": ("Écrit une note dans le Bloc-notes", "Wrote a note in Notepad"),
        "code": ("Écrit un programme", "Wrote a program"),
        "ask": ("Consulté un modèle d'aide", "Asked a helper model"),
    }
    if tool in fixed:
        return fixed[tool][0 if fr else 1]
    return tool


def group_tasks(tasks: Sequence[TaskRecord], today: dt.date | None = None) -> list[tuple[str, list[TaskRecord]]]:
    """Group ``tasks`` into ``Today``, ``Yesterday`` and ``Earlier``, keeping existing newest-first order."""
    current = today or dt.date.today()
    yesterday = current - dt.timedelta(days=1)
    buckets: dict[str, list[TaskRecord]] = {"Today": [], "Yesterday": [], "Earlier": []}
    for task in tasks:
        if task.date == current:
            buckets["Today"].append(task)
        elif task.date == yesterday:
            buckets["Yesterday"].append(task)
        else:
            buckets["Earlier"].append(task)
    return [(label, items) for label, items in buckets.items() if items]


def timing_medians(tasks: Sequence[TaskRecord], limit: int = 20) -> TimingSummary:
    """Return median milliseconds for all five clocks across the newest ``limit`` tasks."""
    chosen = list(tasks[: max(1, limit)])
    hears = [t.hear_ms or (t.steps[0].hear_ms if t.steps else 0.0) for t in chosen]
    steps = [s for t in chosen for s in t.steps if s.raw.get("event") == "step"]
    return TimingSummary(
        task_count=len(chosen),
        step_count=len(steps),
        hear_ms=float(statistics.median(hears)) if hears else 0.0,
        plan_ms=float(statistics.median(s.plan_ms for s in steps)) if steps else 0.0,
        act_ms=float(statistics.median(s.act_ms for s in steps)) if steps else 0.0,
        react_ms=float(statistics.median(s.react_ms for s in steps)) if steps else 0.0,
        check_ms=float(statistics.median(s.check_ms for s in steps)) if steps else 0.0,
    )


def format_timing(summary: TimingSummary) -> str:
    """Format ``summary`` for ``openskydive history --timing``."""
    if summary.task_count == 0:
        return "No tasks in history yet."
    return "\n".join(
        [
            f"Timing medians over the last {summary.task_count} tasks ({summary.step_count} steps):",
            f"  hear:  {summary.hear_ms:.0f} ms",
            f"  plan:  {summary.plan_ms:.0f} ms",
            f"  act:   {summary.act_ms:.0f} ms",
            f"  react: {summary.react_ms:.0f} ms",
            f"  check: {summary.check_ms:.0f} ms",
        ]
    )


class HistoryStore:
    """Reads, searches, deletes, prunes and wipes task logs and step pictures."""

    def __init__(
        self,
        log_dir: Path = LOG_DIR,
        pictures_dir: Path = HISTORY_PICTURES_DIR,
        experience: ExperienceStore | None = None,
    ) -> None:
        """Use the logs in ``log_dir`` and the pictures in ``pictures_dir``.

        Args:
            log_dir: Where the daily JSONL logs are.
            pictures_dir: Where the step pictures are.
            experience: The ways learnt from tasks that worked (CR18); a wipe deletes them too.
        """
        self.log_dir = log_dir
        self.pictures_dir = pictures_dir
        self.experience = experience

    def prune(self, keep_days: int = KEEP_DAYS, picture_days: int = KEEP_PICTURE_DAYS) -> tuple[int, int]:
        """Remove expired logs and pictures according to configured retention."""
        return prune_logs(self.log_dir, keep_days), prune_pictures(self.pictures_dir, min(keep_days, picture_days))

    def picture_path(self, relative: str) -> Path | None:
        """Resolve ``relative`` inside ``pictures_dir``; return ``None`` on traversal or missing file."""
        if not relative:
            return None
        root = self.pictures_dir.resolve()
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return None
        return candidate

    def load_tasks(self, search: str = "", lang: str = "en") -> list[TaskRecord]:
        """Return tasks from all daily logs, newest first, optionally filtered by ``search``."""
        if not self.log_dir.exists():
            return []
        tasks: list[TaskRecord] = []
        for path in sorted(self.log_dir.glob("????-??-??.jsonl"), reverse=True):
            if not _SAFE_DATE_FILE.fullmatch(path.name):
                continue
            try:
                day = dt.date.fromisoformat(path.stem)
            except ValueError:
                continue
            tasks.extend(self._read_file(path, day))
        tasks.sort(key=lambda t: (t.date.isoformat(), t.started_at, t.task_id), reverse=True)
        needle = search.strip().casefold()
        if not needle:
            return tasks
        return [t for t in tasks if self._matches(t, needle, lang)]

    def _matches(self, task: TaskRecord, needle: str, lang: str) -> bool:
        if needle in task.request.casefold() or needle in task.date.isoformat():
            return True
        return any(needle in s.describe(lang).casefold() for s in task.steps)

    def _read_file(self, path: Path, day: dt.date) -> list[TaskRecord]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        by_id: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        orphan_steps: list[dict[str, Any]] = []
        orphan_seq = 0

        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            event = entry.get("event")
            if event not in {"task", "step", "confirm", "end"}:
                continue
            tid = entry.get("task")
            if isinstance(tid, str) and tid:
                bucket = by_id.get(tid)
                if bucket is None:
                    bucket = {"task": tid, "events": [], "end": None, "meta": None}
                    by_id[tid] = bucket
                    order.append(tid)
                if event == "task":
                    bucket["meta"] = entry
                elif event == "end":
                    bucket["end"] = entry
                else:
                    bucket["events"].append(entry)
            else:
                if event in {"step", "confirm"}:
                    orphan_steps.append(entry)
                elif event == "end":
                    orphan_seq += 1
                    synthetic_id = f"{path.stem}-legacy-{orphan_seq}"
                    by_id[synthetic_id] = {
                        "task": synthetic_id,
                        "meta": None,
                        "events": orphan_steps,
                        "end": entry,
                    }
                    order.append(synthetic_id)
                    orphan_steps = []

        if orphan_steps:
            orphan_seq += 1
            synthetic_id = f"{path.stem}-legacy-{orphan_seq}"
            by_id[synthetic_id] = {"task": synthetic_id, "meta": None, "events": orphan_steps, "end": None}
            order.append(synthetic_id)

        records: list[TaskRecord] = []
        for tid in order:
            bucket = by_id[tid]
            meta = bucket["meta"] or {}
            end_entry = bucket["end"] or {}
            events: list[dict[str, Any]] = bucket["events"]
            started_at = str(
                meta.get("time") or (events[0].get("time") if events else "") or end_entry.get("time") or ""
            )
            redacted = bool(meta.get("redacted"))
            request = str(meta.get("request") or "")
            if not request and not redacted and not meta and events:
                request = describe_entry(events[0], "en")
            steps = tuple(self._to_step(i, ev) for i, ev in enumerate(events, 1))
            fallback_hear = steps[0].hear_ms if steps else 0.0
            parsed_hear = _safe_float(meta.get("hear_ms"), 0.0)
            records.append(
                TaskRecord(
                    task_id=tid,
                    date=day,
                    started_at=started_at,
                    request=request,
                    redacted=redacted,
                    end=str(end_entry.get("end") or ""),
                    seconds=_safe_float(end_entry.get("seconds"), 0.0),
                    hear_ms=parsed_hear or fallback_hear,
                    steps=steps,
                    source_file=path,
                    origin=str(meta.get("origin") or end_entry.get("origin") or "")[:80],
                    outcome_kind=str(end_entry.get("outcome_kind") or ""),
                    requires_review=bool(end_entry.get("requires_review", False)),
                )
            )
        return records

    @staticmethod
    def _to_step(number: int, ev: dict[str, Any]) -> HistoryStep:
        raw_n = ev.get("n")
        return HistoryStep(
            number=_safe_int(raw_n, number) if raw_n else number,
            raw=ev,
            hear_ms=_safe_float(ev.get("hear_ms"), 0.0),
            plan_ms=_safe_float(ev.get("plan_ms"), 0.0),
            act_ms=_safe_float(ev.get("act_ms"), 0.0),
            react_ms=_safe_float(ev.get("react_ms"), 0.0),
            check_ms=_safe_float(ev.get("check_ms"), 0.0),
            picture=str(ev.get("picture") or ""),
            effect=str(ev.get("effect") or ""),
            channel=str(ev.get("channel") or ""),
        )

    def delete_task(self, task: TaskRecord) -> WipeResult:
        """Remove ``task`` from its log file and delete any saved step pictures for it."""
        pictures = 0
        for step in task.steps:
            if step.picture and (pic := self.picture_path(step.picture)) is not None:
                pic.unlink(missing_ok=True)
                pictures += 1
                with contextlib.suppress(OSError):
                    pic.parent.rmdir()
        log_files = 0
        root = self.log_dir.resolve()
        source = task.source_file.resolve()
        if source.is_relative_to(root) and _SAFE_DATE_FILE.fullmatch(source.name) and source.is_file():
            with file_lock(source):
                if source.is_file():
                    orphan_seq = 0
                    kept: list[str] = []
                    for line in source.read_text(encoding="utf-8").splitlines():
                        if not line.strip():
                            continue
                        try:
                            entry = json.loads(line)
                        except ValueError:
                            kept.append(line)
                            continue
                        if not isinstance(entry, dict):
                            kept.append(line)
                            continue
                        tid = entry.get("task")
                        if isinstance(tid, str) and tid:
                            if tid == task.task_id:
                                continue
                        else:
                            event = entry.get("event")
                            if event in {"step", "confirm"}:
                                if f"{source.stem}-legacy-{orphan_seq + 1}" == task.task_id:
                                    continue
                            elif event == "end":
                                orphan_seq += 1
                                if f"{source.stem}-legacy-{orphan_seq}" == task.task_id:
                                    continue
                        kept.append(line)
                    if kept:
                        tmp = source.with_suffix(".tmp")
                        tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
                        tmp.replace(source)
                    else:
                        source.unlink(missing_ok=True)
                        log_files = 1
        return WipeResult(tasks=1, log_files=log_files, pictures=pictures)

    def wipe(self, on_wipe_memory: Callable[[], None] | None = None) -> WipeResult:
        """Delete all task log files, all saved pictures and learned ways, and clear recent request memory."""
        tasks = len(self.load_tasks())
        log_files = 0
        if self.log_dir.exists():
            for path in self.log_dir.glob("????-??-??.jsonl"):
                with file_lock(path):
                    if path.is_file():
                        path.unlink(missing_ok=True)
                        log_files += 1
        pictures = 0
        if self.pictures_dir.exists():
            for pic in sorted(self.pictures_dir.rglob("*"), reverse=True):
                if pic.is_file():
                    pic.unlink(missing_ok=True)
                    pictures += 1
                elif pic.is_dir():
                    with contextlib.suppress(OSError):
                        pic.rmdir()
        # The steps of past tasks live on in the ways learnt from them, so they go with the history (CR18).
        ways = self.experience.clear() if self.experience is not None else 0
        cleared = False
        if on_wipe_memory is not None:
            on_wipe_memory()
            cleared = True
        return WipeResult(tasks=tasks, log_files=log_files, pictures=pictures, cleared_memory=cleared, ways=ways)
