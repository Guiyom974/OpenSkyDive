"""Asks the local model what belongs in a picture. It names things and places, never coordinates of a whole scene.

Only for a single thing that the library lacks does the model draw itself, in a small box of its own, where its weak
sense of space does the least harm.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx

from openskydive.chat import ChatError, chat
from openskydive.drawing import DrawSpecError, parse_shapes
from openskydive.geometry import Rect
from openskydive.sketch import COLOURS, MAX_COUNT, MAX_ITEMS, PLACES, Figure, Item, Scene

log = logging.getLogger(__name__)

_PLAN = f"""You plan simple pictures. List the things to draw, the main thing first. Reply with JSON.

thing: one plain English noun in the singular, such as "dog" or "palm tree". No adjectives.
count: how many of it.
size: how big it is compared with the other things in the picture.
where: {", ".join(PLACES)}. Use "on the thing before" only for a part of it or something worn, such as a door of a \
house or a hat on a head; list it right after that thing. "below" means under water and is for nothing else.
colour: the colour that the user asks for, else the natural one. Use black when nothing fits better.
setting: "water" when something floats or swims, "ground" when things stand outdoors, else "none".

List only what the request asks for. Do not add anything else. Ignore what is not about the picture, such as \
opening an app or saving. List each kind of thing once, with its number in count: \
"four kites" is one entry with count 4 and one colour.

Examples:
"two cows and a barn at night": {{"items": [\
{{"thing": "barn", "count": 1, "size": "large", "where": "left", "colour": "red"}}, \
{{"thing": "cow", "count": 2, "size": "medium", "where": "right", "colour": "black"}}, \
{{"thing": "moon", "count": 1, "size": "small", "where": "sky right", "colour": "yellow"}}], "setting": "ground"}}
"a penguin with a hat": {{"items": [\
{{"thing": "penguin", "count": 1, "size": "large", "where": "middle", "colour": "black"}}, \
{{"thing": "hat", "count": 1, "size": "small", "where": "on the thing before", "colour": "black"}}], "setting": "none"}}
"a blue guitar": {{"items": [\
{{"thing": "guitar", "count": 1, "size": "large", "where": "middle", "colour": "blue"}}], "setting": "none"}}"""

_ITEM = {
    "type": "object",
    "properties": {
        "thing": {"type": "string", "minLength": 2, "maxLength": 30},
        "count": {"type": "integer", "minimum": 1, "maximum": MAX_COUNT},
        "size": {"enum": ["small", "medium", "large"]},
        "where": {"enum": list(PLACES)},
        "colour": {"enum": list(COLOURS)},
    },
    "required": ["thing", "count", "size", "where", "colour"],
    "additionalProperties": False,
}
_SCENE = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS, "items": _ITEM},
        "setting": {"enum": ["none", "ground", "water"]},
    },
    "required": ["items", "setting"],
    "additionalProperties": False,
}

_SHAPES = """You draw one thing with a few simple shapes on a square sheet. x goes right from 0 to 1000, y goes DOWN \
from 0 (top) to 1000 (bottom). Use 3 to 10 shapes that touch each other, fill the sheet, and make it easy to recognise.
Shapes: line x1,y1 x2,y2; rect x1,y1 x2,y2; triangle x1,y1 x2,y2 x3,y3; polygon x1,y1 x2,y2 x3,y3 ...; circle cx,cy r; \
ellipse cx,cy rx,ry.

Example, a lollipop: {"shapes": ["circle 500,300 280", "circle 500,300 140", "line 500,580 500,980"]}"""
_SHAPES_SCHEMA = {
    "type": "object",
    "properties": {
        "shapes": {"type": "array", "minItems": 2, "maxItems": 12, "items": {"type": "string", "maxLength": 80}}
    },
    "required": ["shapes"],
    "additionalProperties": False,
}


class ComposerError(RuntimeError):
    """The model gave no usable plan for a picture."""


class Composer:
    """Client for the model that plans pictures."""

    def __init__(self, client: httpx.Client, slot: int = -1) -> None:
        """Use ``client``; ``slot`` keeps this prompt out of the planner's cached one."""
        self._client = client
        self._slot = slot
        # Called while a reply comes in; raising ends it.
        self.check: Callable[[], None] = lambda: None

    def plan(self, request: str) -> Scene:
        """Return what belongs in the picture that ``request`` describes.

        Raises:
            ComposerError: if the model fails or its reply is unusable.
        """
        reply = self._ask(_PLAN, f'"{request}"', 700, _SCENE)
        try:
            items = tuple(Item(**item) for item in reply["items"][:MAX_ITEMS])
            valid = all(
                isinstance(i.thing, str) and isinstance(i.count, int) and i.size in {"small", "medium", "large"}
                for i in items
            )
            if not items or not valid or reply["setting"] not in {"none", "ground", "water"}:
                raise ComposerError("the plan for the picture is not valid")
            return Scene(items, reply["setting"])
        except (KeyError, TypeError) as exc:
            raise ComposerError("the plan for the picture is not valid") from exc

    def invent(self, thing: str) -> Figure:
        """Return the model's own drawing of one ``thing``; expect it to be rough.

        Raises:
            ComposerError: if the model fails or its shapes cannot be drawn.
        """
        reply = self._ask(_SHAPES, f"Draw: {thing}", 600, _SHAPES_SCHEMA)
        shapes = reply.get("shapes")
        strokes = []
        for shape in shapes if isinstance(shapes, list) else []:
            # One malformed shape does not spoil the others.
            with contextlib.suppress(DrawSpecError):
                strokes += parse_shapes(str(shape), Rect(0, 0, 1001, 1001))
        if len(strokes) < 2:
            raise ComposerError(f"I do not know how to draw {thing}")
        return Figure.of([[(float(p.x), float(p.y)) for p in stroke] for stroke in strokes])

    def _ask(self, system: str, user: str, max_tokens: int, schema: dict[str, Any]) -> dict[str, Any]:
        body = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "cache_prompt": True,
            "id_slot": self._slot,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "picture", "schema": schema}},
        }
        try:
            reply = json.loads(chat(self._client, body, self.check))
        except (ChatError, json.JSONDecodeError) as exc:
            log.warning("no plan for the picture: %s", type(exc).__name__)
            raise ComposerError("the model gave no plan for the picture") from exc
        if not isinstance(reply, dict):
            raise ComposerError("the model gave no plan for the picture")
        return reply
