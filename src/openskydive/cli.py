"""Command line: ``openskydive run`` (voice and bar), ``do "..."`` (one typed task), ``doctor`` (checks)."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from openskydive import win32  # noqa: F401 - first: it makes the process DPI aware
from openskydive.agent import Step
from openskydive.config import Config, ConfigError, load
from openskydive.desktop import Question
from openskydive.engine import EngineError
from openskydive.geometry import Rect
from openskydive.guard import Guard, GuardDead
from openskydive.memory import MemoryStore
from openskydive.paths import DATA_DIR
from openskydive.session import Session


class ConsoleInterface:
    """Asks for confirmations in the terminal; used by ``do``."""

    def __init__(self, assume_no: bool) -> None:
        """Answer no to everything when ``assume_no``, for unattended runs."""
        self._assume_no = assume_no

    def confirm(self, question: Question) -> bool:
        """Ask in the terminal."""
        print(f"  ? {question.text}  ({question.why})")
        if self._assume_no or not sys.stdin.isatty():
            print("    no (not asked, because nobody can answer here)")
            return False
        return input("    Type yes to allow: ").strip().casefold() == "yes"

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Nothing to outline in a terminal."""

    def waiting(self) -> None:
        """Say why nothing is happening."""
        print("  ... waiting until you let go of mouse and keyboard")

    def annotate(self, rect: Rect, style: str, label: str) -> None:
        """Report visual annotation in the terminal."""
        print(f'  [annotate:{style}] "{label}" at {tuple(rect)}')

    def clear_annotations(self) -> None:
        """Report annotation clearing in the terminal."""
        print("  [annotate] cleared")


def _do(config: Config, goals: list[str], assume_no: bool) -> int:
    worst = 0
    with Guard(config.talk_key) as guard, Session(config, guard, lambda text: print(f"{text} ...")) as session:
        if session.engine.off:
            print(f"Not enough GPU memory for: {', '.join(session.engine.off)}")
        for goal in goals:
            print(f"> {goal}")
            started = time.perf_counter()

            def show(step: Step) -> None:
                print(f"  {step.number}. {step.call} -> {step.outcome}  [{step.plan_ms:.0f} + {step.act_ms:.0f} ms]")

            result = session.run_task(goal, ConsoleInterface(assume_no), show)
            print(f"  {result.end.upper()}: {result.message}  ({time.perf_counter() - started:.1f} s)")
            worst = max(worst, 0 if result.end == "done" else 1)
    return worst


def main(argv: list[str] | None = None) -> int:
    """Run the command line and return the exit code."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="openskydive", description="Operate this laptop by voice, fully on-device.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("run", help="start the bar and listen for the talk key (default)")
    do = commands.add_parser("do", help="carry out one or more typed requests")
    do.add_argument("goal", nargs="+", help="what to do, in plain words; several are done in order")
    do.add_argument("--no-questions", action="store_true", help="answer no to every confirmation")
    commands.add_parser("doctor", help="check models, microphone, screens and the guard")
    memory_cmd = commands.add_parser("memory", help="show or clear remembered local notes")
    memory_cmd.add_argument("--clear", action="store_true", help="delete all saved memory notes")
    args = parser.parse_args(argv)
    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=DATA_DIR / "openskydive.log",
        filemode="w",
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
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
        if args.command == "do":
            return _do(config, args.goal, args.no_questions)
        if args.command == "doctor":
            from openskydive.doctor import run_checks

            return run_checks(config)
        from openskydive.app import run

        return run(config)
    except (ConfigError, EngineError, GuardDead) as exc:
        print(f"openskydive: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
