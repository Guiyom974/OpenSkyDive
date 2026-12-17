"""Scores the decision model on telling requests apart: act, answer, look or ask.

Usage: uv run python evals/eval_router.py [dev|heldout] [--brain http://127.0.0.1:8080]
With ``--brain`` the bigger local model sorts instead of d1-2B (CR2: it takes over when d1-2B does not fit).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from brains import brain_url
from openskydive.chat import BIG, Route, Server
from openskydive.decider import Decider
from openskydive.engine import DECIDER, Engine
from openskydive.lineup import BrainDecider
from openskydive.loopback import local_client


def score(decider: Decider, name: str, data: dict) -> None:
    """Run one set and print every miss with its probability."""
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


def main() -> int:
    """Score d1-2B, or the brain with ``--brain``."""
    sys.stdout.reconfigure(encoding="utf-8")
    name = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "dev"
    data = json.loads(Path(__file__).with_name("routes.json").read_text(encoding="utf-8"))
    if url := brain_url(sys.argv):
        score(BrainDecider(Route(Server(local_client(url, timeout=60.0), "brain", BIG))), name, data)
        return 0
    with Engine().start((DECIDER,)) as engine:
        score(Decider(engine.client("decider")), name, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
