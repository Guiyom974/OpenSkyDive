"""Measures how the local model splits requests into steps: ``python evals/eval_errands.py [dev|new]``.

A case is right if the kinds of steps, their order and the listed details are right.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

from openskydive.engine import HOLO, VISION_SLOT, Engine
from openskydive.errands import ErrandError, Writer, may_have_parts

CASES = json.loads((Path(__file__).parent / "errand_cases.json").read_text(encoding="utf-8"))


def main() -> int:
    """Run one set and print every miss."""
    name = sys.argv[1] if len(sys.argv) > 1 else "dev"
    with Engine().start((HOLO,)) as engine:
        client = engine.client("holo")
        assert client is not None
        writer = Writer(client, VISION_SLOT, ("mimo", "claude", "poe"))
        right, times = 0, []
        for case in CASES[name]:
            started = time.perf_counter()
            try:
                steps = writer.split(case["say"]) if may_have_parts(case["say"]) else []
            except ErrandError as exc:
                steps = []
                print("  error:", exc)
            times.append((time.perf_counter() - started) * 1000)
            kinds = [s.do for s in steps]
            if all(kind == "computer" for kind in kinds):
                kinds = []
            good = kinds == case["want"] and all(
                steps[int(key.split(".")[0])].args.get(key.split(".")[1], "").casefold() == value
                for key, value in case.get("args", {}).items()
            )
            right += good
            print("ok  " if good else "MISS", f"{times[-1]:5.0f} ms", case["say"])
            if not good:
                print("       ", [(s.do, s.args) for s in steps])
        print(f"{name}: {right} of {len(CASES[name])} right, median {statistics.median(times):.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
