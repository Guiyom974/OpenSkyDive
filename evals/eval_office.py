"""Scores the local planner/brain on 20 Office COM requests (CR20).

Usage:
    uv run python evals/eval_office.py --check          # offline schema check only (no model needed)
    uv run python evals/eval_office.py --url http://127.0.0.1:8080  # run against local brain/planner
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from openskydive import office
from openskydive.loopback import local_client
from openskydive.planner import Planner, PlannerError, Situation
from openskydive.state import element_key, window_key
from openskydive.tools import Call, Choices

HERE = Path(__file__).parent
CASES_PATH = HERE / "office_cases.json"
PASS_THRESHOLD = 18


def _situation(case: dict[str, Any], screens: list[str]) -> Situation:
    """Build a :class:`Situation` for one Office eval case."""
    found = [m for e in case["elements"] if (m := re.match(r'\[(\d+)\] (\w+) "(.*?)"(.*)', e))]
    elements = {element_key(m[2], m[3], int(m[1])): int(m[1]) for m in found}
    lines = [element_key(m[2], m[3], int(m[1])) + m[4] for m in found]
    shown = [m for w in case["windows"] if (m := re.match(r'w(\d+)\*? "(.*?)"', w))]
    windows = {window_key(m[2], int(m[1])): int(m[1]) for m in shown}
    choices = Choices(elements, {}, windows, screens)
    return Situation(case["goal"], [], screens, case["windows"], lines, choices)


def matches(call: Call, expect: dict[str, Any]) -> bool:
    """Return whether ``call`` matches the expected Office tool, op, and core arguments."""
    if call.tool != expect["tool"]:
        return False
    if call.tool != "office":
        return True
    if call.args.get("op") != expect["op"]:
        return False
    try:
        _op, got_args = office.parse_and_validate(call.args["op"], call.args["args"])
    except office.OfficeValidationError:
        return False
    for key, wanted in expect["args"].items():
        actual = got_args.get(key)
        if isinstance(wanted, str):
            if not isinstance(actual, str) or actual.strip().casefold() != wanted.strip().casefold():
                return False
        elif actual != wanted:
            return False
    return True


def main() -> int:
    """Check schemas offline or evaluate all 20 Office requests against a loopback model server."""
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]  # TextIO typing omits reconfigure on TextIOWrapper
    parser = argparse.ArgumentParser(description="Evaluate 20 Office requests (CR20).")
    parser.add_argument("--check", action="store_true", help="validate cases offline without calling a model")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="loopback model server URL")
    args = parser.parse_args()

    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = data["cases"]
    if args.check:
        for case in cases:
            exp = case["expect"]
            if exp["tool"] == "office":
                office.parse_and_validate(exp["op"], json.dumps(exp["args"]))
        print(f"office_cases.json: {len(cases)} valid cases (threshold {PASS_THRESHOLD}/{len(cases)})")
        return 0

    planner = Planner(local_client(args.url), thought=True)
    passed = 0
    for case in cases:
        try:
            call = planner.next_action(_situation(case, data["screens"]))
            ok = matches(call, case["expect"])
            detail = str(call)
        except PlannerError as exc:
            ok = False
            detail = f"ERROR {exc}"
        passed += int(ok)
        print(f"  {'ok  ' if ok else 'FAIL'} {case['id']:<28} {detail}")
    print(f"\nScore: {passed}/{len(cases)} (need >= {PASS_THRESHOLD})")
    return 0 if passed >= PASS_THRESHOLD else 1


if __name__ == "__main__":
    raise SystemExit(main())
