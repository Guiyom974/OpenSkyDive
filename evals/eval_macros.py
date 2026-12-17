"""Measures how the local model drafts macros from descriptions: ``python evals/eval_macros.py [dev|new]``.

A draft is right if the steps, the skipping, the inputs and the limits are right. What a case does not mention is not
compared. ``new`` was written before the first run and is not used for tuning.

``fr`` (French, CR10) was also written before its first run. First run with the Strata brain: 4 of 10, because the code
recognised loops, counts, skipping and stopping by English words only. After French cues were added to
``macro_words``: brain 9 of 10, Holo 5 of 10 (17 December 2026). Those later numbers come from the same cases that
led to the change, so they flatter.
"""

from __future__ import annotations

import fnmatch
import json
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from brains import brain_or_holo
from openskydive.macro_maker import Maker, MakerError
from openskydive.macros import Macro, describe, outline
from openskydive.sheets import Cell, Table

CASES = json.loads((Path(__file__).parent / "macro_cases.json").read_text(encoding="utf-8"))


def table_of(names: list[str] | None) -> Table | None:
    """Make a small sheet with these columns; the one that sounds like it holds addresses."""
    if not names:
        return None
    links = next(n for n in names if re.search(r"site|page|link|lien|article|adresse", n, re.IGNORECASE))
    cells = {1: {"ABCDEF"[i]: Cell(name) for i, name in enumerate(names)}}
    cells[2] = {"ABCDEF"[i]: Cell("https://example.com" if name == links else "") for i, name in enumerate(names)}
    return Table("Test", cells)


def short(step: Any) -> str:
    """Write a step the way the cases do."""
    details = {
        "open_page": lambda: step.address,
        "click_result": lambda: step.name,
        "wait": lambda: step.text,
        "write": lambda: f"{step.field}={step.text}",
        "set_cell": lambda: f"{step.column}={step.value}",
    }
    return f"{step.do} {details[step.do]() if step.do in details else ''}".strip()


def fits(found: list[str], wanted: list[str]) -> bool:
    """Compare steps; a wanted one without details only names the kind, and ``*`` stands for anything."""
    return len(found) == len(wanted) and all(
        have.split(" ")[0] == want
        if " " not in want
        else fnmatch.fnmatchcase(have.casefold(), want.casefold()) or have.casefold().startswith(f"{want.casefold()}=")
        for have, want in zip(found, wanted, strict=True)
    )


def problems(macro: Macro, case: dict[str, Any]) -> list[str]:
    """Return what is wrong with a draft."""
    wrong = []
    steps = [short(step) for _, step in outline(macro)]
    if not any(fits(steps, wanted) for wanted in case.get("steps_any", [case.get("steps")])):
        wrong.append(f"steps {steps}")
    loop = macro.loop()
    if loop:
        skip = loop.skip_when
        text = f"{skip.value} {skip.test} {skip.than}".strip().casefold() if skip else ""
        if text != case.get("skip", "").casefold():
            wrong.append(f"skip {text!r}")
        if loop.on_error != case.get("on_error", "continue"):
            wrong.append(f"on error {loop.on_error}")
    required = macro.input_schema()["required"]
    if "required" in case and sorted(required) != sorted(case["required"]):
        wrong.append(f"asks for {required}")
    for name, value in case.get("defaults", {}).items():
        item = macro.input(name)
        if item is None or item.default != value:
            wrong.append(f"{name} is {item and item.default}")
    if len(macro.inputs) < case.get("inputs_min", 0):
        wrong.append(f"inputs {[i.name for i in macro.inputs]}")
    return wrong


def main() -> int:
    """Run one set and print every miss. ``--brain URL`` drafts with the bigger local model instead of Holo."""
    name = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "dev"
    with brain_or_holo() as (client, slot):
        maker = Maker(client, slot)
        right, times = 0, []
        for case in CASES[name]:
            started = time.perf_counter()
            macro = None
            try:
                macro = maker.draft(case["say"], table=table_of(case.get("columns")))
                wrong = problems(macro, case)
            except MakerError as exc:
                wrong = [str(exc)]
            times.append((time.perf_counter() - started) * 1000)
            right += not wrong
            print("MISS" if wrong else "ok  ", f"{times[-1]:5.0f} ms", case["say"][:90])
            if wrong:
                print("      ", "; ".join(wrong))
                if macro and "-v" in sys.argv:
                    print(describe(macro))
        print(f"{name}: {right} of {len(CASES[name])} right, median {statistics.median(times):.0f} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
