"""Measures whether an unclear request is asked about before anything is done, and a clear one is simply carried out.

The real agent runs with the real local models on made-up screens. Its hands do nothing: the first step it wants to take
ends the case. So a case counts as asked only when the question comes before every step, a web search included.

Usage: uv run python evals/eval_clarity.py [--set dev heldout planner] [--without] [--check] [--show]

``--without`` leaves the plain rules of :mod:`openskydive.clarity` out, to see what the planner does alone. ``--check``
ends with an error if too few unclear requests are asked about or too many clear ones are held up.

``dev`` and ``heldout`` come from ``clarity_cases.json``; tune on ``dev`` only. ``planner`` takes the fresh requests of
``cases_dev.json``, nearly all of them clear, to see how often a plain request is held up by a question.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import openskydive.engine as engine_module
from openskydive import clarity
from openskydive.agent import Agent
from openskydive.decider import Decider
from openskydive.engine import ALL_MODELS, PLANNER_SLOT, Engine
from openskydive.geometry import Layout, Monitor, Rect
from openskydive.guard import Stopped
from openskydive.planner import Planner
from openskydive.state import Element, Snapshot, Window
from openskydive.tools import Call

HERE = Path(__file__).parent
SETS = ("dev", "heldout", "planner")
# For --check: the least share of unclear requests asked about, and the greatest share of clear ones held up.
MIN_ASKED, MAX_HELD_UP = 0.75, 0.05
SCREENS = Layout(
    (
        Monitor("DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False),
        Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True),
    )
)
# The program behind a window title, because the agent has tips and rules per program.
PROGRAMS = {
    "word": "winword.exe", "excel": "excel.exe", "outlook": "outlook.exe", "google chrome": "chrome.exe",
    "edge": "msedge.exe", "paint": "mspaint.exe", "notepad": "notepad.exe", "teams": "ms-teams.exe",
    "file explorer": "explorer.exe", "explorateur de fichiers": "explorer.exe", "calculator": "calculatorapp.exe",
    "settings": "systemsettings.exe", "spotify premium": "spotify.exe",
}  # fmt: skip
APPS = frozenset("notepad paint calculator word excel outlook chrome edge teams spotify settings".split())


@dataclass(frozen=True)
class Case:
    """One request on one screen, and whether it has to be asked about."""

    name: str
    goal: str
    unclear: bool
    seen: Snapshot


@dataclass(frozen=True)
class Answer:
    """What the agent did with a case: the question it asked, or the first step it wanted to take."""

    case: Case
    question: str
    first: Call | None
    seconds: float
    # How the task ended and what was said, for a case without a question or a step.
    ended: str = ""

    @property
    def right(self) -> bool:
        """Whether an unclear request was asked about, or a clear one was not."""
        return bool(self.question) == self.case.unclear


class StillHands:
    """Shows one screen and ends the task at the first step, without doing it."""

    def __init__(self, seen: Snapshot) -> None:
        self.seen, self.first = seen, None

    def observe(self, _goal: str) -> Snapshot:
        """Return the screen of the case."""
        return self.seen

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is one of a few programs that every test computer has."""
        return name.casefold() in APPS

    def perform(self, call: Call, _seen: Snapshot, _goal: str) -> None:
        """Keep the first step and stop."""
        self.first = call
        raise Stopped


class CalmWatch:
    """A guard that never objects."""

    def check_running(self) -> None:
        """Let the task go on."""

    def wait_idle(self, _quiet: float = 0, _on_wait: object = None) -> float:
        """Report no waiting time."""
        return 0.0


def screen(windows: list[str], elements: list[str], on: dict[int, str] | None = None) -> Snapshot:
    """Build what the agent sees from window titles (the active one first) and lines such as ``Button "Save"``."""
    shown = []
    for i, title in enumerate(windows):
        left = (on or {}).get(i) == "left"
        rect = Rect(-1800, 100, -300, 900) if left else Rect(100 + 40 * i, 100 + 40 * i, 1700, 1300)
        program = title.replace("—", "-").rpartition(" - ")[2].casefold()
        shown.append(Window(100 + i, title, PROGRAMS.get(program, "app.exe"), 1 + i, rect))
    controls = []
    for number, line in enumerate(elements, 1):
        found = re.match(r'(?:\[\d+\] )?(\w+) "(.*?)"(.*)', line)
        if found is None:
            raise ValueError(f"not an element: {line}")
        value = re.search(r'value="(.*?)"', found[3])
        flags = set(re.sub(r'value=".*?"', "", found[3]).split())
        controls.append(
            Element(
                number,
                found[1],
                found[2],
                Rect(120, 100 + 20 * number, 420, 118 + 20 * number),
                100,
                value[1] if value else "",
                on=True if "on" in flags else False if "off" in flags else None,
                selected=True if "selected" in flags else None,
                focused="focused" in flags,
                value_complete=True,
            )
        )
    return Snapshot(SCREENS, tuple(shown), shown[0] if shown else None, tuple(controls), len(controls))


def cases(wanted: str) -> list[Case]:
    """Read one of the :data:`SETS`."""
    if wanted != "planner":
        data = json.loads((HERE / "clarity_cases.json").read_text(encoding="utf-8"))
        screens = {
            name: screen([w for w in s["windows"] if w != "none"], s["elements"]) for name, s in data["screens"].items()
        }
        return [Case(name, goal, label == "unclear", screens[name]) for name, goal, label in data[wanted]]
    found = []
    for case in json.loads((HERE / "cases_dev.json").read_text(encoding="utf-8"))["cases"]:
        if case["history"]:
            continue
        lines = [re.match(r'w\d+(\*?) "(.*?)" on (\w+)', w) for w in case["windows"]]
        ordered = sorted((m for m in lines if m), key=lambda m: not m[1])
        seen = screen([m[2] for m in ordered], case["elements"], {i: m[3] for i, m in enumerate(ordered)})
        found.append(Case(case["id"], case["goal"], case["accept"] == [["ask", {}]], seen))
    return found


def run(case: Case, planner: Planner, decider: Decider, *, check: bool = True) -> Answer:
    """Let the agent work on one case until it asks, answers or wants to take its first step."""
    hands = StillHands(case.seen)

    def unclear(goal: str, seen: Snapshot) -> str:
        return clarity.question(goal, seen, is_app=hands.is_app)

    started = time.perf_counter()
    result = Agent(planner, hands, CalmWatch(), decider, unclear=unclear if check else None).run(case.goal)
    asked = result.message if result.end == "ask" and hands.first is None else ""
    return Answer(case, asked, hands.first, time.perf_counter() - started, f"{result.end}: {result.message}")


def report(name: str, answers: list[Answer], *, show: bool) -> bool:
    """Print the mistakes, or everything, and the two counts that matter; return whether they are within the limits."""
    for a in answers:
        if show or not a.right:
            did = f"asked: {a.question}" if a.question else f"did: {a.first}" if a.first else a.ended
            label = "unclear" if a.case.unclear else "clear"
            print(f"  {'ok  ' if a.right else 'FAIL'} {label:<8}{a.case.name:<14.14} {a.case.goal[:48]:<49}{did[:150]}")
    unclear, clear = [a for a in answers if a.case.unclear], [a for a in answers if not a.case.unclear]
    times = sorted(a.seconds for a in answers)
    print(
        f"{name}: asked about {sum(a.right for a in unclear)} of {len(unclear)} unclear requests, "
        f"held up {sum(not a.right for a in clear)} of {len(clear)} clear ones; "
        f"until the first step or question: median {times[len(times) // 2]:.2f} s, slowest {times[-1]:.2f} s"
    )
    enough = sum(a.right for a in unclear) >= MIN_ASKED * len(unclear)
    return enough and sum(not a.right for a in clear) <= MAX_HELD_UP * len(clear)


def main() -> int:
    """Run the chosen sets and print the scores."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", nargs="+", default=["dev", "planner"], choices=SETS, dest="sets")
    parser.add_argument("--show", action="store_true", help="print the right answers too")
    parser.add_argument("--without", action="store_true", help="leave the plain rules out")
    parser.add_argument("--check", action="store_true", help="fail if the scores are outside the limits")
    args = parser.parse_args()
    good = True

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        # The model servers write their logs here, so a measurement never replaces those of the app.
        engine_module.DATA_DIR = Path(folder)
        with Engine().start(ALL_MODELS) as engine:
            planner = Planner(engine.client("holo"), slot=PLANNER_SLOT)
            decider = Decider(engine.client("decider"))
            run(cases("dev")[0], planner, decider)  # warm-up
            for name in args.sets:
                answers = [run(case, planner, decider, check=not args.without) for case in cases(name)]
                good = report(name, answers, show=args.show) and good
    return 1 if args.check and not good else 0


if __name__ == "__main__":
    raise SystemExit(main())
