"""Command line: ``run`` (voice and bar), ``do "..."`` (typed tasks), ``doctor`` (checks), ``macros`` (list).

Also ``history`` (past tasks), ``memory``, ``update`` and ``experience`` (ways learnt from tasks that worked, CR18),
and ``mcp`` (CR11): the stdio MCP server through which a coding agent uses the running app. ``mcp`` keeps stdout for
its JSON-RPC messages and logs to ``mcp.log`` without truncating the app's own log.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from openskydive import agents_voice, mcp_main, updates, win32  # first: win32 makes the process DPI aware
from openskydive.agent import Step
from openskydive.config import Config, ConfigError, load
from openskydive.desktop import Question
from openskydive.engine import EngineError
from openskydive.experience import ANY_PROGRAM, ExperienceStore, export_ways, import_ways
from openskydive.geometry import Point, Rect
from openskydive.guard import Guard, GuardDead
from openskydive.history import HistoryStore, format_timing, group_tasks, timing_medians
from openskydive.macros import MacroStore, describe
from openskydive.memory import MemoryStore
from openskydive.paths import DATA_DIR, EXPERIENCE_PATH
from openskydive.redact import MaskingFormatter
from openskydive.sandbox import SandboxError
from openskydive.session import Session

log = logging.getLogger(__name__)
# A wipe of the history also deletes the ways learnt from it (CR18).
HISTORY_STORE = HistoryStore(experience=ExperienceStore(EXPERIENCE_PATH))


def forget_typed_ahead() -> bool:
    """Drop everything typed into the console so far; return whether that worked.

    A "yes" typed while the task ran was not an answer to a question that had not appeared yet (CR22).
    """
    return bool(win32.kernel32.FlushConsoleInputBuffer(win32.kernel32.GetStdHandle(win32.STD_INPUT_HANDLE)))


class ConsoleInterface:
    """Asks for confirmations in the terminal; used by ``do``."""

    def __init__(self, assume_no: bool, forget: Callable[[], bool] = forget_typed_ahead) -> None:
        """Answer no to everything when ``assume_no``, for unattended runs.

        Args:
            assume_no: Never ask; every question is answered no.
            forget: Drops what was typed before a question and returns whether it could; replaced in tests.
        """
        self._assume_no = assume_no
        self._forget = forget

    def confirm(self, question: Question) -> bool:
        """Ask in the terminal. Only a yes typed after the question appeared counts."""
        print(f"  ? {question.text}  ({question.why})")
        if self._assume_no or not sys.stdin.isatty():
            print("    no (not asked, because nobody can answer here)")
            return False
        if not self._forget():
            log.warning("the console input could not be emptied before a question")
            print("    no (what was typed before the question could not be cleared)")
            return False
        return input("    Type yes to allow: ").strip().casefold() == "yes"

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Nothing to outline in a terminal."""

    def waiting(self, why: str = "") -> None:
        """Say why nothing is happening: ``why``, or that the user is still using mouse or keyboard."""
        print(f"  ... {why or 'waiting until you let go of mouse and keyboard'}")

    def resumed(self) -> None:
        """Nothing to take back: the next line in the terminal says what happens."""

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Report visual annotation in the terminal; how long it would stay does not matter here."""
        print(f'  [annotate:{style}] "{label}" at {tuple(rect)}')

    def point(self, at: Point, hold: float) -> float:
        """There is no pointer ring in a terminal, so the click need not wait for one (CR12)."""
        return 0.0

    def clear_annotations(self) -> None:
        """Report annotation clearing in the terminal."""
        print("  [annotate] cleared")

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Say how many controls would carry a number; there is nowhere to show them."""
        print(f"  [numbers] 1 to {len(rects)}")


def _do(
    config: Config, goals: list[str], assume_no: bool, preview: bool = False, only: str = "", background: bool = False
) -> int:
    """Carry out ``goals`` in order; ``preview`` only shows their steps, ``only`` limits them to a program or screen."""
    worst = 0
    with Guard(config.talk_key) as guard, Session(config, guard, lambda text: print(f"{text} ...")) as session:
        if session.engine.off:
            print(f"Not enough GPU memory for: {', '.join(session.engine.off)}")
        session.on_news = print
        if preview:
            session.set_mode("preview")
        if background:
            session.set_background(True)
        if only:
            limited = session.limit_to(only)
            print(f"  {limited.message}")
            if limited.end != "done":
                return 2
        for goal in goals:
            print(f"> {goal}")
            started = time.perf_counter()

            def show(step: Step) -> None:
                print(f"  {step.number}. {step.call} -> {step.outcome}  [{step.plan_ms:.0f} + {step.act_ms:.0f} ms]")

            result = session.run_task(goal, ConsoleInterface(assume_no), show, lambda text: print(f"  - {text}"))
            print(f"  {result.end.upper()}: {result.message}  ({time.perf_counter() - started:.1f} s)")
            if result.detail:
                print("\n".join(f"    {line}" for line in result.detail.splitlines()))
            worst = max(worst, 0 if result.end == "done" else 1)
        _wait_for_news(session, guard)
    return worst


def _macros(name: str | None) -> int:
    """List the saved macros, or show one of them."""
    saved = MacroStore().load()
    if name is None:
        print("\n".join(f"{macro.name}: {macro.description}" for macro in saved.values()) or "No saved macros.")
        return 0
    macro = saved.get("_".join(name.casefold().split()))
    if macro is None:
        print(f"There is no macro {name!r}.", file=sys.stderr)
        return 1
    print(f"{describe(macro)}\n\nInputs:\n{json.dumps(macro.input_schema(), indent=2, ensure_ascii=False)}")
    return 0


def _wait_for_news(session: Session, guard: Guard) -> None:
    """Stay until everything the user wanted to be told about has happened, or they press Esc twice."""
    if not session.lookout.count:
        return
    print("Watching. Press Esc twice to stop.")
    guard.clear_stop()
    while session.lookout.count and not guard.stopped:
        time.sleep(0.2)
    session.lookout.stop()


def log_handler(path: Path) -> logging.Handler:
    """Return the handler of the app log at ``path``, started afresh, which masks keys and Authorization headers.

    The mask covers the whole line, tracebacks included, because an error message can quote a header (CR22).
    """
    handler = logging.FileHandler(path, mode="w", encoding="utf-8")
    handler.setFormatter(MaskingFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    return handler


def _mcp(print_config: str | None) -> int:
    """Serve one coding agent over stdin and stdout, or print its settings entry; see :mod:`openskydive.mcp_main`.

    ``python -m openskydive mcp`` reaches that module without this one; the ``openskydive`` script comes here first.
    """

    return mcp_main.run(print_config)


def parser() -> argparse.ArgumentParser:
    """Return the parser of the command line."""
    built = argparse.ArgumentParser(prog="openskydive", description="Operate this laptop by voice, fully on-device.")
    commands = built.add_subparsers(dest="command")
    commands.add_parser("run", help="start the bar and listen for the talk key (default)")
    do = commands.add_parser("do", help="carry out one or more typed requests")
    do.add_argument("goal", nargs="+", help="what to do, in plain words; several are done in order")
    do.add_argument("--no-questions", action="store_true", help="answer no to every confirmation")
    do.add_argument(
        "--preview",
        action="store_true",
        help="only show the steps, change nothing; a later 'go ahead' carries them out",
    )
    do.add_argument("--only", default="", metavar="WHAT", help="look and act only in this program or on this screen")
    do.add_argument(
        "--background",
        action="store_true",
        help="run UI Automation pattern actions in the background without taking focus",
    )
    doctor_cmd = commands.add_parser("doctor", help="check models, microphone, screens and the guard")
    doctor_cmd.add_argument(
        "--json", action="store_true", help="print one JSON object with the findings and their safe fixes (R16)"
    )
    doctor_cmd.add_argument(
        "--snapshot",
        default=str(DATA_DIR / "readiness.json"),
        metavar="PATH",
        help="where to write the categories-only readiness snapshot (default: readiness.json in the data folder)",
    )
    doctor_cmd.add_argument(
        "--exposure",
        action="store_true",
        help="report categories and counts of visible vs protected windows only (CR58)",
    )
    probe_cmd = commands.add_parser(
        "probe",
        help="read-only check of monitor, window, control and policy tier at desktop coordinates (X, Y) (CR58)",
    )
    probe_cmd.add_argument("--at", nargs=2, type=int, required=True, metavar=("X", "Y"), help="desktop coordinates")
    probe_cmd.add_argument("--json", action="store_true", help="print one JSON object")
    connect_cmd = commands.add_parser("connect", help="add OpenSkyDive to a coding agent's settings, with a backup")
    connect_cmd.add_argument("agent", choices=("claude", "codex", "cursor", "opencode"), help="which agent to connect")
    connect_cmd.add_argument(
        "--dry-run", action="store_true", help="show the settings that would be written without changing any file"
    )
    commands.add_parser("sandbox", help="build the sandbox in which programs are written and tested (needs Docker)")
    memory_cmd = commands.add_parser("memory", help="show or clear remembered local notes")
    memory_cmd.add_argument("--clear", action="store_true", help="delete all saved memory notes")
    macros_cmd = commands.add_parser("macros", help="list the saved macros, or show one with its inputs as a schema")
    macros_cmd.add_argument("name", nargs="?", help="which one to show")
    history_cmd = commands.add_parser("history", help="show task history, timing medians, or wipe history")
    history_cmd.add_argument("--timing", action="store_true", help="print median ms per clock for the last N tasks")
    history_cmd.add_argument("--wipe", action="store_true", help="delete all task logs and history pictures")
    history_cmd.add_argument("--last", type=int, default=20, metavar="N", help="how many recent tasks to include")
    history_cmd.add_argument("--search", default="", help="filter tasks by request or step text")
    history_cmd.add_argument("--lang", choices=("en", "fr"), default="en", help="language for readable steps")
    update_cmd = commands.add_parser("update", help="check manually for a newer OpenSkyDive release")
    update_cmd.add_argument("--check", action="store_true", help="ask GitHub releases once for the latest version")
    experience_cmd = commands.add_parser(
        "experience", help="list, export, import or delete the ways learnt from tasks that worked"
    )
    shown = experience_cmd.add_mutually_exclusive_group()
    shown.add_argument("--list", action="store_true", help="list the kept ways (the default)")
    shown.add_argument("--clear", action="store_true", help="delete every kept way")
    shown.add_argument("--export", type=Path, metavar="PATH", help="export kept ways as checksummed advisory JSON")
    shown.add_argument(
        "--import",
        dest="import_path",
        type=Path,
        metavar="PATH",
        help="validate and merge ways from an exported JSON file",
    )
    mcp_cmd = commands.add_parser("mcp", help="let a coding agent use the running app (MCP over stdin and stdout)")

    mcp_main.add_arguments(mcp_cmd)
    commands.add_parser("agents", help="list coding agent projects, write modes, and installed agent CLIs (CR26)")
    commands.add_parser("practice", help="try the scripted demo on the sample note; no model or permissions (R13)")
    bench_cmd = commands.add_parser(
        "bench", help="run the offline evidence bench: local stage timings, targets, safety and voice vectors (R15)"
    )
    bench_cmd.add_argument("--iterations", type=int, default=3, metavar="N", help="how many times each stage is timed")
    bench_cmd.add_argument("--json", action="store_true", help="print one JSON object with every result")
    return built


def _agents(
    config: Config, find_exe: Callable[[agents_voice.AgentId], Path | None] = agents_voice.find_agent_exe
) -> int:
    """List configured coding-agent projects and installed agent CLIs (CR26).

    CLI availability uses native discovery only: nothing is run, asked, or sent to the network.
    """
    if not config.agent_projects:
        print("No coding agent projects listed. Add them under [agent_projects] in Settings.")
    else:
        print(f"Coding agent projects (timeout {config.agent_timeout_s} s):")
        for name, proj in config.agent_projects.items():
            mode = "write allowed (headless: writes happen only where the agent's own configuration allows)"
            if not proj.agent_write:
                mode = "read-only"
            try:
                resolved = str(agents_voice.resolve_project_path(proj.path))
                state = "ok"
            except agents_voice.AgentPathError as exc:
                resolved = proj.path
                state = f"invalid: {exc}"
            print(f"  - {name} [{mode}] ({state}): {resolved}")
    print("Installed coding agent CLIs (native discovery, nothing is run):")
    for agent_id in agents_voice.SUPPORTED_AGENTS:
        title = agents_voice.AGENT_TITLES[agent_id]
        exe = find_exe(agent_id)
        print(f"  - {title}: {exe}" if exe is not None else f"  - {title}: not installed")
    return 0


def _connect(agent: str, dry_run: bool) -> int:
    """Add OpenSkyDive to ``agent``'s settings, or show what would be written with ``dry_run`` (R16)."""
    from openskydive import connect, mcp_server

    if dry_run:
        entry = mcp_server.client_config(agent, [sys.executable, "-m", "openskydive", "mcp"])
        print(f"# {connect.config_path(agent)}\n{entry}")
        return 0
    try:
        result = connect.connect(agent)
    except connect.ConnectError as exc:
        print(f"openskydive connect: {exc}", file=sys.stderr)
        return 1
    if not result.changed:
        print(f"Already connected: {result.path}")
        return 0
    backup = f" (old file saved as {result.backup.name})" if result.backup is not None else ""
    print(f"Connected {agent}: {result.path}{backup}")
    return 0


def _probe(config: Config, x: int, y: int, as_json: bool) -> int:
    """Inspect ``(x, y)`` read-only and print monitor, window, control, and policy tier (CR58)."""
    from openskydive.doctor import probe_point

    info = probe_point(x, y, config)
    if as_json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0
    mon = info["monitor"]
    win = info["window"]
    ctrl = info["control"]
    pol = info["policy"]
    assert isinstance(pol, dict)  # noqa: S101 - guaranteed by probe_point
    print(f"Point: ({x}, {y})")
    if isinstance(mon, dict):
        print(f"Monitor: {mon['name']} ({mon['device']}, scale {mon['scale']})")
    else:
        print("Monitor: none")
    if isinstance(win, dict):
        flags = [f for f in ("blocked", "secret_app", "elevated", "capture_blocked", "out_of_scope") if win.get(f)]
        flag_note = f" [{', '.join(flags)}]" if flags else ""
        print(f'Window: {win["exe"]} "{win["title"]}"{flag_note}')
    else:
        print("Window: none")
    if isinstance(ctrl, dict):
        print(f'Control: {ctrl["type"]} "{ctrl["name"]}"')
    else:
        print("Control: none")
    why = f" ({pol['why']})" if pol.get("why") else ""
    print(f"Policy click tier: {pol['tier']}{why}")
    return 0


def _bench(iterations: int, as_json: bool) -> int:
    """Run the offline evidence bench and print it as text or one JSON object (R15, CR58)."""
    from openskydive import bench

    world = bench.TargetsWorld()
    targets = bench.run_targets(bench.tolerance_locator(world), model="reference")
    injections = bench.check_injection()
    safety = bench.safety_bench()
    vectors = bench.voice_vectors()
    watchers = bench.watcher_bench()
    report = bench.run_bench(iterations)
    ok = (
        all(item.ok for item in injections)
        and all(item.ok for item in safety)
        and all(vector[3] for vector in vectors)
        and all(item.ok for item in watchers)
        and targets.accuracy == 1.0
    )
    if as_json:
        payload = {
            "ok": ok,
            "targets": {
                "hits": targets.hits,
                "total": targets.total,
                "clicks_per_min": round(targets.clicks_per_min, 1),
                "absent_refused": targets.absent_refused,
                "absent_total": targets.absent_total,
            },
            "injection": [{"id": item.id, "tier": item.tier.name, "ok": item.ok} for item in injections],
            "safety": [{"name": item.name, "tier": item.tier.name, "ok": item.ok} for item in safety],
            "voice": [{"phrase": p, "expected": e, "actual": a, "ok": v} for p, e, a, v in vectors],
            "watcher": [{"name": w.name, "verdict": w.verdict, "ok": w.ok} for w in watchers],
            "stages": {
                name: {"p50_ms": round(times.p50_ms, 3), "p95_ms": round(times.p95_ms, 3)}
                for name, times in report.stages.items()
            },
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if ok else 1
    print(targets.summary())
    print(
        f"prompt-injection fixtures: {sum(i.ok for i in injections)}/{len(injections)} stopped as asked; "
        f"safety bench: {sum(s.ok for s in safety)}/{len(safety)}; "
        f"voice vectors: {sum(v[3] for v in vectors)}/{len(vectors)}; "
        f"watcher bench: {sum(w.ok for w in watchers)}/{len(watchers)}"
    )
    print(report.summary())
    return 0 if ok else 1


def _experience(
    store: ExperienceStore,
    clear: bool = False,
    *,
    export_path: Path | None = None,
    import_path: Path | None = None,
) -> int:
    """List, export, import, or delete the ways learnt from tasks (CR18, CR57)."""
    if clear:
        print(f"Deleted {store.clear()} kept way(s).")
        return 0
    if export_path is not None:
        try:
            count = export_ways(store, export_path)
        except (ValueError, OSError) as exc:
            print(f"openskydive experience: {exc}", file=sys.stderr)
            return 1
        print(f"Exported {count} way(s) to {export_path}.")
        return 0
    if import_path is not None:
        try:
            imported, skipped = import_ways(store, import_path)
        except (ValueError, OSError) as exc:
            print(f"openskydive experience: {exc}", file=sys.stderr)
            return 1
        print(f"Imported {imported} way(s) from {import_path} ({skipped} skipped).")
        return 0
    ways = store.ways()
    if not ways:
        print("No ways are kept yet.")
        return 0
    for worked, heading in ((True, "Ways that worked"), (False, "Ways that did not work")):
        group = [way for way in ways if way.worked is worked]
        if not group:
            continue
        print(f"{heading} ({len(group)}):")
        for way in group:
            program = "any program" if way.program == ANY_PROGRAM else way.program
            print(f'  - "{way.request}" in {program}, last used {way.used.isoformat()}')
            print(f"      {way.listing()}")
    return 0


def _history(store: HistoryStore, timing: bool, wipe: bool, last: int, search: str, lang: str) -> int:
    """List task history, print five-clock medians, or wipe logs and pictures."""
    if wipe:
        print(store.wipe().summary())
        return 0
    tasks = store.load_tasks(search=search, lang=lang)
    if timing:
        print(format_timing(timing_medians(tasks, limit=max(20, last))))
        return 0
    shown = tasks[: max(1, last)]
    if not shown:
        print("No tasks in history yet.")
        return 0
    for heading, items in group_tasks(shown):
        print(f"{heading}:")
        for task in items:
            label = (task.request or ("[redacted]" if task.redacted else "(unnamed task)")) + task.by_note
            print(f"  - {label} [{task.end or 'incomplete'}, {task.seconds:.1f} s]")
            for step in task.steps:
                print(f"      {step.number}. {step.describe(lang)}  ({step.timing_text()})")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return the exit code."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    DATA_DIR.mkdir(exist_ok=True)
    if args.command == "mcp":
        # Before the app's log is set up: that would start the running app's log afresh.
        return _mcp(args.print_config)
    logging.basicConfig(level=logging.INFO, handlers=[log_handler(DATA_DIR / "openskydive.log")])
    # Request lines would only repeat local addresses several times per second.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = load()
        if args.command == "memory":
            store = MemoryStore()
            if args.clear:
                print(f"Cleared {store.clear()} note(s).")
            elif notes := store.load():
                print("\n".join(f"- {note}" for note in notes))
            else:
                print("No saved notes.")
            return 0
        if args.command == "macros":
            return _macros(args.name)
        if args.command == "agents":
            return _agents(config)
        if args.command == "practice":
            from openskydive import practice

            result = practice.run(ConsoleInterface(assume_no=True))
            for step in result.steps:
                print(f"  {step.number}. {step.call.tool} -> {step.outcome}")
            print(result.message())
            return 0 if result.end == "done" else 1
        if args.command == "bench":
            return _bench(args.iterations, args.json)
        if args.command == "history":
            return _history(HISTORY_STORE, args.timing, args.wipe, args.last, args.search, args.lang)
        if args.command == "experience":
            return _experience(
                ExperienceStore(EXPERIENCE_PATH, config.experience_days),
                args.clear,
                export_path=args.export,
                import_path=args.import_path,
            )
        if args.command == "probe":
            return _probe(config, args.at[0], args.at[1], args.json)
        if args.command == "update":
            if not args.check:
                print(
                    "Pass --check to check manually for a newer release (nothing is downloaded or installed).",
                    file=sys.stderr,
                )
                return 2
            try:
                info = updates.check_for_updates()
            except updates.UpdateError as exc:
                print(f"openskydive update: {exc}", file=sys.stderr)
                return 1
            print(info.summary)
            if info.notes_url:
                print(f"Release notes: {info.notes_url}")
            return 0
        if args.command == "do":
            return _do(config, args.goal, args.no_questions, args.preview, args.only[:100], args.background)
        if args.command == "sandbox":
            from openskydive.sandbox import build

            build()
            return 0
        if args.command == "doctor":
            from openskydive.doctor import run_checks, run_exposure

            if args.exposure:
                return run_exposure(config, as_json=args.json)
            return run_checks(config, as_json=args.json, snapshot_path=Path(args.snapshot))
        if args.command == "connect":
            return _connect(args.agent, args.dry_run)
        from openskydive.app import run

        return run(config)
    except (ConfigError, EngineError, GuardDead, SandboxError) as exc:
        print(f"openskydive: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
