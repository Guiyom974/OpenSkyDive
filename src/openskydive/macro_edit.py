"""Changes to a macro during its review. Every function returns a new, checked macro and leaves the old one alone.

Steps are named by their numbers in the summary (:func:`openskydive.macros.describe`), the only thing the user sees.
All functions raise :class:`~openskydive.macros.MacroError` with a reason for the user if a change makes no sense.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Literal

from openskydive.macros import (
    FIRST_ROW,
    Condition,
    Input,
    Macro,
    MacroError,
    OpenPage,
    Step,
    make,
    outline,
    placeholders,
)
from openskydive.macros import SetCell as _SetCell
from openskydive.sheets import heading

Data = dict[str, Any]

_ROW_PLACE = re.compile(r"\{\s*row\.([^{}]+)\}")


def _find(macro: Macro, number: int) -> tuple[Data, list[Data], int]:
    """Return the whole macro as data, the list that holds step ``number``, and its place in that list."""
    places = outline(macro)
    if not 1 <= number <= len(places):
        raise MacroError(f"There is no step {number}; the last one is {len(places)}")
    data = macro.model_dump()
    inside: Data = data
    *above, (where, index) = places[number - 1][0]
    for name, position in above:
        inside = inside[name][position]
    return data, inside[where], index


def _holder(inside: Data, wanted: list[Data]) -> Data | None:
    """Return the step whose list is ``wanted``, or ``None`` if that is the list of the macro itself."""
    for name in ("steps", "then", "otherwise"):
        for step in inside.get(name, []):
            if any(step.get(inner) is wanted for inner in ("steps", "then", "otherwise")):
                return step
            if (found := _holder(step, wanted)) is not None:
                return found
    return None


def _take_out(data: Data, holder: list[Data], index: int) -> Data:
    """Remove one step. A loop or a condition without any step left would mean nothing, so the last one stays."""
    parent = _holder(data, holder)
    if len(holder) == 1 and (parent is None or parent.get("otherwise") is not holder):
        whole = "the macro" if parent is None else "what repeats or depends on it"
        raise MacroError(f"That is the only step in there. Delete {whole} instead")
    return holder.pop(index)


def delete_step(macro: Macro, number: int) -> Macro:
    """Remove a step, with everything inside it."""
    data, holder, index = _find(macro, number)
    _take_out(data, holder, index)
    return tidy(make(data))


def move_step(macro: Macro, number: int, where: Literal["before", "after"], other: int) -> Macro:
    """Move a step next to another one."""
    data, holder, index = _find(macro, number)
    if number == other:
        raise MacroError("That step is there already")
    places = outline(macro)
    if not 1 <= other <= len(places):
        raise MacroError(f"There is no step {other}; the last one is {len(places)}")
    path = places[other - 1][0]
    if path[: len(places[number - 1][0])] == places[number - 1][0]:
        raise MacroError("A step cannot be moved into itself")
    inside: Data = data
    for name, position in path[:-1]:
        inside = inside[name][position]
    target_list = inside[path[-1][0]]
    target = target_list[path[-1][1]]
    moved = _take_out(data, holder, index)
    # Found again by identity, because taking the step out may have shifted the list.
    place = next(i for i, step in enumerate(target_list) if step is target)
    target_list.insert(place + (where == "after"), moved)
    return make(data)


def swap_steps(macro: Macro, one: int, other: int) -> Macro:
    """Exchange two steps."""
    paths = [outline(macro)[n - 1][0] for n in (one, other) if 1 <= n <= len(outline(macro))]
    if len(paths) < 2 or one == other:
        raise MacroError("I need the numbers of two different steps")
    if paths[0][: len(paths[1])] == paths[1] or paths[1][: len(paths[0])] == paths[0]:
        raise MacroError("One of these steps is inside the other")
    data = macro.model_dump()
    spots = []
    for path in paths:
        inside: Data = data
        for name, position in path[:-1]:
            inside = inside[name][position]
        spots.append((inside[path[-1][0]], path[-1][1]))
    (first, i), (second, j) = spots
    first[i], second[j] = second[j], first[i]
    return make(data)


def replace_step(macro: Macro, number: int, step: Step) -> Macro:
    """Put another step in the place of one."""
    data, holder, index = _find(macro, number)
    holder[index] = step.model_dump()
    return tidy(make(data))


def insert_step(macro: Macro, step: Step, number: int = 0, where: Literal["before", "after"] = "after") -> Macro:
    """Add a step next to step ``number``; 0 means at the end.

    At the end, a step that uses the current row goes to the end of the loop, the only place where it has a meaning.
    """
    if number:
        data, holder, index = _find(macro, number)
        holder.insert(index + (where == "after"), step.model_dump())
        return make(data)
    data = macro.model_dump()
    loop = next((s for s in data["steps"] if s["do"] == "loop"), None)
    needs_row = isinstance(step, _SetCell) or any(n.startswith("row") or n == "index" for n in placeholders(step))
    (loop["steps"] if loop is not None and needs_row else data["steps"]).append(step.model_dump())
    return make(data)


def with_limits(data: Data, kind: Literal["rows", "times"], count: int | None = None, start: int | None = None) -> Data:
    """Add the inputs that say how often a loop runs, unless they are there, and return the two placeholders.

    Every loop gets them, so "for the first 15 rows" works with any macro.
    """
    names = {item["name"] for item in data["inputs"]}
    start_text = "1"
    if kind == "rows":
        start_text = "{first_row}"
        if "first_row" not in names:
            first = Input(name="first_row", type="number", description="row to begin with", default=start or FIRST_ROW)
            data["inputs"].append(first.model_dump())
    if kind not in names:
        what = "how many rows to go through" if kind == "rows" else "how many times to repeat"
        data["inputs"].append(Input(name=kind, type="number", description=what, default=count).model_dump())
    return {"start": start_text, "count": f"{{{kind}}}"}


def repeat_steps(macro: Macro, first: int, last: int, over_rows: bool, count: int | None = None) -> Macro:
    """Put the steps from ``first`` to ``last`` into a loop over the rows of a sheet or over a number of turns."""
    if macro.loop() is not None:
        raise MacroError("There is a loop already, and a macro can have only one")
    data, holder, index = _find(macro, first)
    _, _, end = _find(macro, last)
    paths = [outline(macro)[n - 1][0] for n in (first, last)]
    if first > last or any(len(path) > 1 for path in paths):
        raise MacroError("I can only repeat steps that follow one another, such as steps 2 to 4")
    loop: Data = {"do": "loop", **with_limits(data, "rows" if over_rows else "times", count)}
    if over_rows:
        loop["sheet"] = "{sheet}"
        if macro.input("sheet") is None:
            data["inputs"].insert(0, Input(name="sheet", type="sheet", description="the Google Sheet").model_dump())
    loop["steps"] = holder[index : end + 1]
    holder[index : end + 1] = [loop]
    return make(data)


def _change_loop(macro: Macro, change: Callable[[Data], None]) -> Macro:
    data = macro.model_dump()
    loop = next((s for s in data["steps"] if s["do"] == "loop"), None)
    if loop is None:
        raise MacroError('Nothing is repeated yet. Say, for example, "repeat steps 2 to 4 for every row"')
    change(loop)
    return make(data)


def set_skip(macro: Macro, condition: Condition | None) -> Macro:
    """Set when the loop leaves a row out; ``None`` means never."""
    return _change_loop(macro, lambda loop: loop.update(skip_when=condition.model_dump() if condition else None))


def set_on_error(macro: Macro, how: Literal["continue", "stop"]) -> Macro:
    """Set what happens when one turn of the loop fails."""
    return _change_loop(macro, lambda loop: loop.update(on_error=how))


def set_default(macro: Macro, name: str, value: str | int | None) -> Macro:
    """Set the usual value of an input; ``None`` means that the user is asked each time."""
    if macro.input(name) is None:
        raise MacroError(f'There is no input "{name.replace("_", " ")}"')
    data = macro.model_dump()
    for item in data["inputs"]:
        if item["name"] == name:
            item["default"] = value
    return make(data)


def make_input(macro: Macro, literal: str, name: str, kind: Literal["text", "address", "sheet"] = "text") -> Macro:
    """Turn a fixed text of the steps into an input, which keeps that text as its usual value."""
    if macro.input(name) is not None:
        raise MacroError(f'There is an input "{name.replace("_", " ")}" already')
    data = macro.model_dump()
    count = 0

    def replace(text: str) -> str:
        nonlocal count
        count += text.count(literal)
        return text.replace(literal, f"{{{name}}}")

    data["steps"] = [_map_texts(step, replace) for step in data["steps"]]
    if not literal or not count:
        raise MacroError(f'No step contains "{literal}"')
    data["inputs"].append(Input(name=name, type=kind, default=literal).model_dump())
    return make(data)


def rename_column(macro: Macro, old: str, new: str) -> Macro:
    """Use another column wherever the steps use ``old``. An empty ``old`` means the column with the addresses."""
    if not old:
        used = [_ROW_PLACE.findall(s.address) for _, s in outline(macro) if isinstance(s, OpenPage)]
        names = {heading(name) for found in used for name in found}
        if len(names) != 1:
            raise MacroError('Which column do you mean? Say, for example, "use the column Website instead of Link"')
        old = names.pop()
    if heading(old) not in columns(macro):
        raise MacroError(f'No step uses a column "{old}"')
    data = macro.model_dump()

    def replace(text: str) -> str:
        return _ROW_PLACE.sub(lambda m: f"{{row.{new}}}" if heading(m[1]) == heading(old) else m[0], text)

    def visit(step: Data) -> Data:
        changed: Data = _map_texts(step, replace)
        for inner in _all_steps(changed):
            if inner["do"] == "set_cell" and heading(inner["column"]) == heading(old):
                inner["column"] = new
        return changed

    data["steps"] = [visit(step) for step in data["steps"]]
    return make(data)


def columns(macro: Macro) -> set[str]:
    """Return the columns that the steps read or write, in the form in which they are compared."""
    used = {heading(name.removeprefix("row.")) for name in placeholders(macro) if name.startswith("row.")}
    return used | {heading(step.column) for _, step in outline(macro) if isinstance(step, _SetCell)}


def rename(macro: Macro, name: str) -> Macro:
    """Give the macro another name, which :func:`~openskydive.macros.macro_name` has made."""
    return make({**macro.model_dump(), "name": name})


def tidy(macro: Macro) -> Macro:
    """Drop inputs that no step uses any more, so that nobody is asked for them."""
    used = placeholders(make({**macro.model_dump(), "description": ""}))
    return make({**macro.model_dump(), "inputs": [i.model_dump() for i in macro.inputs if i.name in used]})


def _all_steps(step: Data) -> list[Data]:
    found = [step]
    for inner in ("steps", "then", "otherwise"):
        for below in step.get(inner, []):
            found += _all_steps(below)
    return found


def _map_texts(value: Any, change: Callable[[str], str]) -> Any:
    """Return ``value`` with every text changed, except the words that name the kind of a step or a test."""
    if isinstance(value, dict):
        fixed = {"do", "test", "mode", "on_error"}
        return {k: v if k in fixed else _map_texts(v, change) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_texts(inner, change) for inner in value]
    return change(value) if isinstance(value, str) else value
