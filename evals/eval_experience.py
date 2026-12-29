"""Measures what learning from tasks that worked (CR18) saves on a second run, offline and with pretend desktops.

Each case is a desktop task modelled on the live task set (``evals/live_tasks.py``): the screens it passes through and
the steps the planner chose. Every case runs twice through the real task loop (:class:`openskydive.agent.Agent`), the
real experience store (in a scratch folder) and the real replay, with a scripted planner and a pretend desktop. The
count of planner calls, steps and finish checks is exact; the seconds are a model of them, with the planner's measured
median per step (710 ms, docs/PLAN.md section 2) and assumed times for acting and checking, which can be changed.

The live measurement of acceptance 4 (a second run at least 2x faster in median for replayed tasks) needs the real
desktop and models: ``uv run python evals/live_tasks.py --repeat 2`` prints it.

Nothing touches the real desktop, the network or the owner's data folder.

Usage: uv run python evals/eval_experience.py [--check] [--plan-ms 710] [--act-ms 300] [--check-ms 150]
"""

from __future__ import annotations

import argparse
import itertools
import statistics
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from openskydive.agent import Agent
from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.experience import ExperienceStore, Learner, ReplayGate
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.planner import Situation
from openskydive.state import Element, Snapshot, Window
from openskydive.tools import Call

MAIN = Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True)
LAYOUT = Layout((MAIN,))
SETTINGS = Window(10, "Settings", "SystemSettings.exe", 10, Rect(100, 100, 1100, 800), "ApplicationFrameWindow")
CALC = Window(11, "Calculator", "CalculatorApp.exe", 11, Rect(100, 100, 500, 700), "ApplicationFrameWindow")
NOTEPAD = Window(12, "notes.txt - Notepad", "notepad.exe", 12, Rect(100, 100, 900, 700), "Notepad")
EXPLORER = Window(13, "osd-files - File Explorer", "explorer.exe", 13, Rect(100, 100, 1000, 700), "CabinetWClass")
TARGET = Window(14, "OpenSkyDive test target", "python.exe", 14, Rect(100, 100, 1000, 900), "TkTopLevel")
PAINT = Window(15, "Untitled - Paint", "mspaint.exe", 15, Rect(100, 100, 1000, 800), "MSPaintApp")
DONE = Call("done", {"message": "Done."})


def _screen(window: Window, *names: tuple[str, str]) -> Snapshot:
    elements = tuple(
        Element(number, kind, name, Rect(120, 100 + 40 * number, 300, 130 + 40 * number), window.hwnd)
        for number, (kind, name) in enumerate(names, 1)
    )
    return Snapshot(LAYOUT, (window,), window, elements, len(elements))


def _click(number: int) -> Call:
    return Call("click", {"element": number, "kind": "left"})


@dataclass(frozen=True)
class Case:
    """One task: the screens it passes through, one per step, and the steps the planner chooses."""

    goal: str
    screens: tuple[Snapshot, ...]
    calls: tuple[Call, ...]
    # Whether its way may be kept; a click by sight may not (acceptance 3).
    learnable: bool = True
    # Whether the app knows the way itself, so that not even the first run asks the planner.
    direct: bool = False


def cases() -> list[Case]:
    """Desktop tasks shaped like those of the live task set."""
    settings = _screen(
        SETTINGS, ("ListItem", "Personalization"), ("ListItem", "Colors"), ("ComboBox", "Choose your mode"),
        ("ListItem", "Dark"), ("ListItem", "Bluetooth & devices"),
    )  # fmt: skip
    keys = ("One", "Two", "Multiply by", "Three", "Four", "Equals", "Seven", "Eight")
    calc = _screen(CALC, *(("Button", name) for name in keys))
    explorer = _screen(EXPLORER, ("Button", "New"), ("MenuItem", "Folder"), ("Edit", "Name"))
    notepad = _screen(NOTEPAD, ("Document", "Text editor"))
    target = _screen(TARGET, *(("Button", f"Button {n}") for n in range(1, 10)))
    paint = _screen(PAINT, ("Button", "Brushes"))
    write = Call("write", {"element": 3, "text": "Taxes", "mode": "replace"})
    hello = Call("write", {"element": 1, "text": "hello from OpenSkyDive", "mode": "add"})
    maximize = Call("arrange_window", {"window": 1, "how": "maximize"})
    return [
        Case("turn on dark mode in settings", (settings,), (_click(1), _click(2), _click(3), _click(4))),
        Case("go to bluetooth in settings", (settings,), (_click(5),)),
        Case(
            "multiply 12 by 34 with the calculator",
            (calc,),
            (_click(1), _click(2), _click(3), _click(4), _click(5), _click(6)),
        ),
        Case("multiply 7 by 8 with the calculator", (calc,), (_click(7), _click(3), _click(8), _click(6))),
        Case(
            "make a new folder called Taxes",
            (explorer,),
            (_click(1), _click(2), write, Call("press", {"keys": "enter"})),
        ),
        Case("write hello from OpenSkyDive in notepad", (notepad,), (hello,)),
        Case("give notepad the whole screen", (notepad,), (maximize,)),
        # The same step said plainly: known by heart since work item 011, so there is nothing to learn.
        Case("maximize notepad", (notepad,), (maximize,), learnable=False, direct=True),
        Case("press button 7 and then button 9", (target,), (_click(7), _click(9))),
        Case(
            "draw a sun in paint",
            (paint,),
            (_click(1), Call("click_by_sight", {"what": "the canvas"})),
            learnable=False,
        ),
    ]


class _Planner:
    """Returns the case's steps, then done, and counts how often it was asked."""

    def __init__(self, calls: Sequence[Call]) -> None:
        self._calls = itertools.chain(calls, itertools.repeat(DONE))
        self.asked = 0

    def next_action(self, _situation: Situation) -> Call:
        self.asked += 1
        return next(self._calls)

    def answer(self, _question: str) -> str:
        return ""


class _Desk:
    """A pretend desktop that shows the case's screen and accepts every step."""

    def __init__(self, case: Case) -> None:
        self._screens = case.screens
        self.performed = 0
        self.ui: object = SimpleNamespace(confirm=lambda _q: True)

    def observe(self, _goal: str) -> Snapshot:
        return self._screens[min(self.performed, len(self._screens) - 1)]

    def is_app(self, _name: str) -> bool:
        return False

    def perform(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        self.performed += 1
        return Outcome("ok", "it worked", effect=EffectStatus.OBSERVED)


class _Watch:
    def check_running(self) -> None:
        return None

    def wait_idle(self, quiet: float = 0.0, on_wait: Callable[[], None] | None = None) -> float:
        return 0.0


class _Judge:
    """Routes every request as an action; the goal counts as reached once all of the case's steps were done."""

    def __init__(self, desk: _Desk, needed: int) -> None:
        self._desk, self._needed = desk, needed
        self.routes = self.checks = 0

    def route(self, _goal: str, _titles: list[str]) -> SimpleNamespace:
        self.routes += 1
        return SimpleNamespace(option="act", probability=0.95)

    def finished(self, *_args: object) -> float:
        self.checks += 1
        return 0.9 if self._desk.performed >= self._needed else 0.3


class _Ui:
    """Answers yes; the cases ask nothing."""

    def confirm(self, _question: Question) -> bool:
        return True

    def highlight(self, rect: Rect, *also: Rect) -> None:
        return None

    def waiting(self, why: str = "") -> None:
        return None

    def resumed(self) -> None:
        return None

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        return None

    def clear_annotations(self) -> None:
        return None

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        return None

    def point(self, at: Point, hold: float) -> float:
        return 0.0


@dataclass(frozen=True)
class Run:
    """What one run of a case cost."""

    end: str
    message: str
    planner_calls: int
    steps: int
    replayed: int
    routes: int
    checks: int

    def seconds(self, plan_ms: float, act_ms: float, check_ms: float) -> float:
        """Model the run's time from its counts: planning, acting and reading the screen, and checking."""
        return (self.planner_calls * plan_ms + self.steps * act_ms + (self.checks + self.routes) * check_ms) / 1000


def run_once(case: Case, store: ExperienceStore) -> Run:
    """Run ``case`` once through the task loop, learning from and replaying with ``store``."""
    desk = _Desk(case)
    planner = _Planner(case.calls)
    judge = _Judge(desk, len(case.calls))
    gate = ReplayGate(_Ui())
    learner = Learner(store, case.goal, gate=gate)
    agent = Agent(planner, desk, _Watch(), judge, learner=learner)  # type: ignore[arg-type] - a decider stand-in
    result = agent.run(case.goal)
    return Run(
        result.end,
        result.message,
        planner.asked,
        len(result.steps),
        sum(step.replayed for step in result.steps),
        judge.routes,
        judge.checks,
    )


def measure(plan_ms: float, act_ms: float, check_ms: float) -> list[tuple[Case, Run, Run]]:
    """Run every case twice with a fresh store in a scratch folder and print one line per case."""
    rows: list[tuple[Case, Run, Run]] = []
    with tempfile.TemporaryDirectory(prefix="osd-experience-") as folder:
        store = ExperienceStore(Path(folder) / "experience.json")
        for case in cases():
            first, second = run_once(case, store), run_once(case, store)
            rows.append((case, first, second))
            print(
                f"{'replayed' if second.replayed else 'planned '} {first.seconds(plan_ms, act_ms, check_ms):5.2f} s "
                f"-> {second.seconds(plan_ms, act_ms, check_ms):5.2f} s, planner calls {first.planner_calls} -> "
                f"{second.planner_calls}  {case.goal}"
            )
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    """Print the second-run saving, and with ``--check`` fail unless it meets acceptance 1, 3 and 4 on this model."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="exit 1 unless replays need no planner and are 2x faster")
    parser.add_argument("--plan-ms", type=float, default=710.0, help="planner time per step (measured median)")
    parser.add_argument("--act-ms", type=float, default=300.0, help="assumed time to act and read the screen again")
    parser.add_argument("--check-ms", type=float, default=150.0, help="assumed time of one decision model call")
    args = parser.parse_args(argv)
    rows = measure(args.plan_ms, args.act_ms, args.check_ms)
    replayed = [(first, second) for case, first, second in rows if case.learnable]
    firsts = [first.seconds(args.plan_ms, args.act_ms, args.check_ms) for first, _ in replayed]
    seconds = [second.seconds(args.plan_ms, args.act_ms, args.check_ms) for _, second in replayed]
    speedup = statistics.median(firsts) / statistics.median(seconds) if seconds else 0.0
    print(
        f"\n{sum(s.replayed > 0 for _, s in replayed)}/{len(replayed)} learnable tasks replayed; median "
        f"{statistics.median(firsts):.2f} s first run, {statistics.median(seconds):.2f} s second run "
        f"({speedup:.1f}x faster, modelled); planner calls on second runs: {sum(s.planner_calls for _, s in replayed)}"
    )
    good = (
        all(s.planner_calls == 0 and s.end == "done" and s.replayed for _, s in replayed)
        and all(second.replayed == 0 for case, _, second in rows if not case.learnable)
        and all(run.planner_calls == 0 and run.end == "done" for case, *runs in rows if case.direct for run in runs)
        and speedup >= 2.0
    )
    return 0 if good or not args.check else 1


if __name__ == "__main__":
    raise SystemExit(main())
