"""The fixed set of actions the planner may choose from, and validation of what it returns.

The planner's output is untrusted: names must be in :data:`TOOLS`, arguments must match the schema, and nothing else
is ever executed. The same table produces the model's instructions, the grammar that constrains its output, and the
checks applied afterwards, so the three cannot drift apart.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from openskydive import office as office_mod

MAX_TEXT = 4000
# The planner's private one-line reasoning. Long enough to weigh the situation, short enough to stay fast.
MAX_THOUGHT = 160
# Hard bounds for hold and repeat actions (CR23).
MIN_HOLD_S = 0.1
MAX_HOLD_S = 10.0
MAX_REPEAT_ROUNDS = 500
MAX_REPEAT_SECONDS = 2 * 3600.0
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$")

_STR = {"type": "string", "minLength": 1, "maxLength": MAX_TEXT}
_SHORT = {"type": "string", "minLength": 1, "maxLength": 300}
# Filled in per step with what exists on screen right now. Elements and windows are written as name and number, such as
# 'Button "Save" [12]': a model that only writes a number mixes up "Button 7" with entry 7; the name keeps them clear.
_ELEMENT = {"type": "string", "from": "elements"}
_FIELD = {"type": "string", "from": "fields"}
_SECRET_FIELD = {"type": "string", "from": "secret_fields"}
_WINDOW = {"type": "string", "from": "windows"}
_SCREEN = {"type": "string", "from": "screens"}


@dataclass(frozen=True)
class Tool:
    """One action: its description for the model and the JSON types of its arguments."""

    description: str
    args: dict[str, dict[str, Any]] = field(default_factory=dict)


TOOLS: dict[str, Tool] = {
    "open_app": Tool("start an app that is not in the window list (also Settings, Calculator, ...)", {"name": _SHORT}),
    "open_url": Tool("open a web address in the browser", {"url": _SHORT}),
    "switch_window": Tool("bring a listed window to the front", {"window": _WINDOW}),
    "move_window": Tool("move a listed window to another screen", {"window": _WINDOW, "screen": _SCREEN}),
    "arrange_window": Tool(
        "change the size of a listed window or close it",
        {
            "window": _WINDOW,
            "how": {
                "type": "string",
                "enum": ["maximize", "minimize", "restore", "left half", "right half", "close"],
            },
        },
    ),
    "click": Tool(
        "click a listed element",
        {"element": _ELEMENT, "kind": {"type": "string", "enum": ["left", "double", "right"]}},
    ),
    "write": Tool(
        "put text in a listed field or document. mode=replace: the new text takes the place of the old. mode=add: the "
        "old text stays and the new text comes after it",
        {"element": _FIELD, "text": _STR, "mode": {"type": "string", "enum": ["replace", "add"]}},
    ),
    "ask_secret": Tool(
        "ask the person to enter a password, PIN, key or token directly into this field; never ask for the value",
        {"element": _SECRET_FIELD},
    ),
    "press": Tool("press a key or shortcut, such as enter, esc, ctrl+s", {"keys": _SHORT}),
    "hold": Tool(
        "hold a key, modifier or chord down for 0.1 to 10 seconds (for games, media or shift-click)",
        {"keys": _SHORT, "seconds": _SHORT},
    ),
    "repeat": Tool(
        "repeat one action (click, press or scroll) until a control disappears, text appears, or a count/time limit "
        "is reached (at most 500 rounds or 2 hours)",
        {
            "action": {"type": "string", "enum": ["click", "press", "scroll"]},
            "target": _SHORT,
            "until": {"type": "string", "enum": ["gone", "text", "count", "time"]},
            "value": _SHORT,
            "max_rounds": _SHORT,
        },
    ),
    "scroll": Tool(
        "scroll the active window a bit (up, down) or all the way to the beginning or end (top, bottom)",
        {"direction": {"type": "string", "enum": ["up", "down", "top", "bottom"]}},
    ),
    "click_by_sight": Tool("click something in a picture or drawing that is not a listed element", {"what": _SHORT}),
    "sketch": Tool(
        "draw things or a whole scene on the sheet of a paint app, in colour. what: everything the goal wants drawn, "
        "in one go, with numbers, colours and places, in English",
        {"what": _SHORT},
    ),
    "draw": Tool(
        "draw exact geometric shapes on the active canvas using 0..1000 coordinates, separated by ';'. Shapes: "
        "line x1,y1 x2,y2; rect x1,y1 x2,y2; triangle x1,y1 x2,y2 x3,y3; poly x1,y1 x2,y2 ...; "
        "polygon x1,y1 x2,y2 x3,y3; circle cx,cy r; ellipse cx,cy rx,ry; arc cx,cy r a1 a2",
        {"shapes": _STR},
    ),
    "drag": Tool(
        "drag the mouse from start to end in the active window (each is 'x,y' in 0..1000 window coordinates "
        "or a visual or element description)",
        {"start": _SHORT, "end": _SHORT},
    ),
    "annotate": Tool(
        "highlight something visually on screen for the user with a non-blocking overlay, without clicking it",
        {
            "target": _SHORT,
            "style": {"type": "string", "enum": ["circle", "box", "arrow"]},
            "label": _SHORT,
        },
    ),
    "clear_annotations": Tool("clear all on-screen visual annotations", {}),
    "wait": Tool(
        "wait briefly for an app, animation or page to finish loading",
        {"seconds": {"type": "string", "enum": ["1", "2", "3", "5"]}},
    ),
    "remember": Tool(
        "save a short user preference or note locally for future sessions when the user asks to remember it",
        {"note": _SHORT},
    ),
    "office": Tool(
        "run one fixed operation on the active Excel, Word or PowerPoint document (no macros or saving). "
        'args is a JSON object string, e.g. \'{"column": "Date", "order": "desc"}\'',
        {"op": {"type": "string", "enum": list(office_mod.OFFICE_OPS)}, "args": _STR},
    ),
    "look": Tool("look at the pixels to learn what a picture, chart, video or page shows", {"question": _SHORT}),
    "ask": Tool("ask the user for something only they know", {"question": _SHORT}),
    "done": Tool("the goal is reached, or the question can be answered now: tell the user", {"message": _STR}),
    "fail": Tool("the goal cannot be reached: tell the user why", {"message": _STR}),
}

# These end the task instead of acting on the computer.
FINAL_TOOLS = frozenset({"ask", "done", "fail"})


class InvalidCallError(ValueError):
    """The planner returned something that is not a valid action."""


@dataclass(frozen=True)
class Choices:
    """What exists at this step, and therefore the only things an action may use.

    ``elements``, ``fields`` (the elements that take text) and ``windows`` map what the planner writes to the number it
    stands for.
    """

    elements: Mapping[str, int] = field(default_factory=dict)
    fields: Mapping[str, int] = field(default_factory=dict)
    windows: Mapping[str, int] = field(default_factory=dict)
    screens: Collection[str] = ()
    secret_fields: Mapping[str, int] = field(default_factory=dict)

    def of(self, kind: str) -> list[str]:
        """Return the allowed values for one of the attributes."""
        return list(getattr(self, kind))

    def meaning(self, kind: str, value: str) -> str | int:
        """Return the number behind a written element or window; a screen stands for itself."""
        table = getattr(self, kind)
        return int(table[value]) if isinstance(table, Mapping) else value


@dataclass(frozen=True)
class Call:
    """A validated action chosen by the planner."""

    tool: str
    args: dict[str, Any]
    thought: str = ""

    def __str__(self) -> str:
        inner = ", ".join(f"{k}={v!r}" if isinstance(v, str) else f"{k}={v}" for k, v in self.args.items())
        return f"{self.tool}({inner})"


def tool_list() -> str:
    """Describe the tools in the compact form used in the system prompt."""
    lines = []
    for name, tool in TOOLS.items():
        args = ", ".join(a + ("=" + "|".join(s["enum"]) if "enum" in s else "") for a, s in tool.args.items())
        lines.append(f"- {name}({args}): {tool.description}")
    return "\n".join(lines)


def action_schema(choices: Choices, *, thought: bool = True, exclude: Collection[str] = ()) -> dict[str, Any]:
    """Build the JSON schema the model server enforces while the planner writes.

    Tools that need an element, window or screen are left out when there is none, so the model cannot invent one.
    """
    options = []
    for name, tool in TOOLS.items():
        if name in exclude:
            continue
        properties: dict[str, Any] = {"tool": {"const": name}}
        usable = True
        for arg, spec in tool.args.items():
            if source := spec.get("from"):
                allowed = choices.of(source)
                usable = usable and bool(allowed)
                properties[arg] = {"enum": allowed}
            else:
                properties[arg] = spec
        if usable:
            options.append(_object(properties))
    body: dict[str, Any] = {"action": {"anyOf": options}}
    if thought:
        body = {"thought": {"type": "string", "maxLength": MAX_THOUGHT}, **body}
    return _object(body)


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def validate(reply: object, choices: Choices, *, exclude: Collection[str] = ()) -> Call:
    """Check the planner's parsed reply and return it as a :class:`Call`.

    The grammar should already guarantee all of this; it is checked again because the reply crosses a process boundary.

    Raises:
        InvalidCallError: for an unknown or excluded tool, missing or extra arguments, wrong types, things that are not
            on screen, or oversized text.
    """
    if not isinstance(reply, dict) or not isinstance(reply.get("action"), dict):
        raise InvalidCallError("the reply has no action")
    args = dict(reply["action"])
    name = args.pop("tool", None)
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None or not isinstance(name, str):
        raise InvalidCallError(f"unknown tool {name!r}")
    if name in exclude:
        raise InvalidCallError(f"tool {name!r} is not allowed here")
    if set(args) != set(tool.args):
        raise InvalidCallError(f"{name} needs exactly: {', '.join(tool.args)}")
    for arg, spec in tool.args.items():
        value = args[arg]
        if not isinstance(value, str) or not 0 < len(value) <= spec.get("maxLength", MAX_TEXT):
            raise InvalidCallError(f"{name}: {arg} must be text of a sensible length")
        allowed = choices.of(spec["from"]) if "from" in spec else spec.get("enum")
        if allowed is not None and value not in allowed:
            raise InvalidCallError(f"{name}: {arg} {value!r} is not one of the listed values")
        if "from" in spec:
            args[arg] = choices.meaning(spec["from"], value)
    _validate_bounds(name, args)
    thought = reply.get("thought", "")
    return Call(name, args, thought if isinstance(thought, str) else "")


def _parse_ascii_int(raw: str) -> int | None:
    return int(raw) if _INT_RE.fullmatch(raw.strip()) else None


def _parse_ascii_float(raw: str) -> float | None:
    text = raw.strip()
    if not _FLOAT_RE.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


def _validate_bounds(name: str, args: dict[str, Any]) -> None:
    """Reject out-of-range or unsafe arguments for ``hold``, ``repeat`` (CR23) and ``office`` (CR20)."""
    if name == "office":
        try:
            office_mod.parse_and_validate(args["op"], args["args"])
        except office_mod.OfficeValidationError as exc:
            raise InvalidCallError(f"office: {exc}") from exc
    elif name == "hold":
        seconds = _parse_ascii_float(args["seconds"])
        if seconds is None:
            raise InvalidCallError("hold: seconds must be a number between 0.1 and 10")
        if not MIN_HOLD_S <= seconds <= MAX_HOLD_S:
            raise InvalidCallError("hold: seconds must be between 0.1 and 10")
    elif name == "repeat":
        max_rounds = _parse_ascii_int(args["max_rounds"])
        if max_rounds is None:
            raise InvalidCallError("repeat: max_rounds must be an integer between 1 and 500")
        if not 1 <= max_rounds <= MAX_REPEAT_ROUNDS:
            raise InvalidCallError(f"repeat: max_rounds must be between 1 and {MAX_REPEAT_ROUNDS}")
        if args["until"] == "count":
            count = _parse_ascii_int(args["value"])
            if count is None:
                raise InvalidCallError("repeat: count value must be an integer between 1 and 500")
            if not 1 <= count <= MAX_REPEAT_ROUNDS:
                raise InvalidCallError(f"repeat: count value must be between 1 and {MAX_REPEAT_ROUNDS}")
        elif args["until"] == "time":
            seconds = _parse_ascii_float(args["value"])
            if seconds is None:
                raise InvalidCallError("repeat: time value must be seconds between 0.1 and 7200")
            if not 0.1 <= seconds <= MAX_REPEAT_SECONDS:
                raise InvalidCallError(f"repeat: time value must be between 0.1 and {int(MAX_REPEAT_SECONDS)} seconds")
