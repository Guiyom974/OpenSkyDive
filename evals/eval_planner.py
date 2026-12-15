"""Scores the planner on simulated desktop situations, without touching the real desktop.

Usage: uv run python evals/eval_planner.py [--set dev|recorded] [--no-thought] [--show]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

from openskydive.agent import FINISHED_MIN
from openskydive.decider import Decider
from openskydive.engine import ALL_MODELS, HOLO, PLANNER_SLOT, Engine
from openskydive.planner import Planner, PlannerError, Situation
from openskydive.state import element_key, window_key
from openskydive.tools import Call, Choices

HERE = Path(__file__).parent


def situation(case: dict, screens: list[str], decider: Decider | None = None) -> Situation:
    """Build the planner input for one case, with the decision model's opinion if there is one."""
    found = [re.match(r'\[(\d+)\] (\w+) "(.*?)"(.*)', e) for e in case["elements"] if e.startswith("[")]
    elements = {element_key(m[2], m[3], int(m[1])): int(m[1]) for m in found}
    calculator = any("* " in w[:6] and "Calculator" in w for w in case["windows"])
    texts = ("Edit", "Document", "ComboBox", "Spinner", *(("Text", "Button") if calculator else ()))
    fields = {key: number for key, number in elements.items() if key.startswith(texts)}
    lines = [element_key(m[2], m[3], int(m[1])) + m[4] for m in found]
    shown = [re.match(r'w(\d+)\*? "(.*?)"', w) for w in case["windows"]]
    windows = {window_key(m[2], int(m[1])): int(m[1]) for m in shown}
    choices = Choices(elements, fields, windows, [s.split(" (")[0] for s in screens])
    finished = (
        decider is not None
        and bool(case["history"])
        and "FAILED" not in case["history"][-1]
        and decider.finished(case["goal"], case["history"], case["windows"], lines) >= FINISHED_MIN
    )
    return Situation(case["goal"], case["history"], screens, case["windows"], lines, choices, finished)


def accepted(call: Call, options: list[list]) -> bool:
    """Return whether ``call`` matches one of a case's acceptable actions."""

    def matches(want: object, got: object) -> bool:
        return bool(re.search(want, str(got), re.IGNORECASE)) if isinstance(want, str) else want == got

    return any(
        call.tool == tool and all(matches(v, call.args.get(k)) for k, v in args.items()) for tool, args in options
    )


def main() -> int:
    """Run every case and print the score."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--set", nargs="+", default=["dev"], choices=["dev", "recorded"], dest="sets")
    parser.add_argument("--no-thought", action="store_true")
    parser.add_argument("--no-decider", action="store_true", help="leave the decision model out")
    parser.add_argument("--show", action="store_true", help="print correct answers too")
    args = parser.parse_args()

    with Engine().start((HOLO,) if args.no_decider else ALL_MODELS) as engine:
        decider = None if args.no_decider else Decider(engine.client("decider"))
        planner = Planner(engine.client("holo"), thought=not args.no_thought, slot=PLANNER_SLOT)
        planner.next_action(Situation("say hello", [], ["main"], [], [], Choices()))  # warm-up
        for name in args.sets:
            data = json.loads((HERE / f"cases_{name}.json").read_text(encoding="utf-8"))
            passed, times = 0, []
            for case in data["cases"]:
                started = time.perf_counter()
                try:
                    call = planner.next_action(situation(case, data["screens"], decider))
                    ok, shown = accepted(call, case["accept"]), f"{call}  <- {call.thought}"
                except PlannerError as exc:
                    ok, shown = False, f"ERROR {exc}"
                times.append((time.perf_counter() - started) * 1000)
                passed += ok
                if not ok or args.show:
                    print(f"  {'ok  ' if ok else 'FAIL'} {case['id']:<20} {shown[:260]}")
            times.sort()
            print(
                f"{name}: {passed}/{len(data['cases'])} correct, "
                f"median {times[len(times) // 2]:.0f} ms, slowest {times[-1]:.0f} ms"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
