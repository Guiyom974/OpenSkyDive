"""Scores Guide mode (CR12): does the planner point at the right control, in Windows Settings and Paint?

Each case is one pointing decision on a recorded screen, planned with the Guide note exactly as in a real run; nothing
touches the real desktop. ``--check`` only builds the cases and their prompts, without models.

Usage: uv run python evals/eval_guide.py [--check] [--show]
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
from pathlib import Path

from eval_planner import accepted, situation
from openskydive.modes import GUIDE_NOTE
from openskydive.planner import PlannerError, Situation
from openskydive.tools import Choices

HERE = Path(__file__).parent
# In Guide the person does every step, so only these can be pointed at.
POINTABLE = frozenset({"click", "write", "press", "scroll", "click_by_sight", "done"})


def guide_situations() -> list[tuple[dict, Situation]]:
    """Return every case with its planner input, which carries the Guide note."""
    data = json.loads((HERE / "guide_cases.json").read_text(encoding="utf-8"))
    return [(case, dataclasses.replace(situation(case, data["screens"]), note=GUIDE_NOTE)) for case in data["cases"]]


def main() -> int:
    """Run every case and print the score."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="only build the cases and prompts, without models")
    parser.add_argument("--show", action="store_true", help="print correct answers too")
    args = parser.parse_args()
    cases = guide_situations()
    if args.check:
        for case, built in cases:
            assert GUIDE_NOTE in built.prompt(), case["id"]
        print(f"{len(cases)} guide cases build")
        return 0

    from openskydive.engine import HOLO, PLANNER_SLOT, Engine
    from openskydive.planner import Planner

    with Engine().start((HOLO,)) as engine:
        planner = Planner(engine.client("holo"), slot=PLANNER_SLOT)
        planner.next_action(Situation("say hello", [], ["main"], [], [], Choices()))  # warm-up
        passed, times = 0, []
        for case, built in cases:
            started = time.perf_counter()
            try:
                call = planner.next_action(built)
                ok = accepted(call, case["accept"]) and call.tool in POINTABLE
                shown = f"{call}  <- {call.thought}"
            except PlannerError as exc:
                ok, shown = False, f"ERROR {exc}"
            times.append((time.perf_counter() - started) * 1000)
            passed += ok
            if not ok or args.show:
                print(f"  {'ok  ' if ok else 'FAIL'} {case['id']:<26} {shown[:240]}")
        times.sort()
        print(f"guide: {passed}/{len(cases)} pointed right, median {times[len(times) // 2]:.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
