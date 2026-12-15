"""Scores the decision model on telling requests apart: act, answer, look or ask.

Usage: uv run python evals/eval_router.py [dev|heldout]
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from openskydive.decider import Decider
from openskydive.engine import DECIDER, Engine


def main() -> int:
    """Run the chosen set and print every miss with its probability."""
    sys.stdout.reconfigure(encoding="utf-8")
    name = sys.argv[1] if len(sys.argv) > 1 else "dev"
    data = json.loads(Path(__file__).with_name("routes.json").read_text(encoding="utf-8"))
    with Engine().start((DECIDER,)) as engine:
        decider = Decider(engine.client("decider"))
        decider.route("hello", [])  # warm-up
        right, times = 0, []
        for goal, label in data[name]:
            started = time.perf_counter()
            choice = decider.route(goal, data["windows"])
            times.append((time.perf_counter() - started) * 1000)
            right += choice.option == label
            mark = "ok  " if choice.option == label else "MISS"
            print(f"  {mark} {goal:<50} want {label:<7} got {choice.option:<7} p={choice.probability:.2f}")
        times.sort()
        print(f"{name}: {right}/{len(data[name])} correct, median {times[len(times) // 2]:.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
