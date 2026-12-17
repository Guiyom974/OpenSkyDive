"""Turns "a sailboat on the water" into pen strokes: a library of small drawings and a layout that places them.

A small model that has to invent coordinates draws overlapping boxes. It does know what belongs in a picture, so it only
names the things, how many, how big and roughly where (:mod:`openskydive.composer`). Everything that can be calculated
is calculated here: sizes, spacing, a common ground line, and room around what is already on the sheet.

The drawings come from Google's Quick, Draw! dataset (CC BY 4.0) and ``scripts/make_sketches.py``.

Entry points: :func:`find_drawing`, :func:`arrange` and :func:`free_area`.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from functools import cache
from importlib.resources import files  # nosemgrep: python37-compatibility-importlib2 - needs Python 3.12
from typing import Literal

import numpy as np
from PIL import Image

from openskydive.geometry import Point, Rect

Size = Literal["small", "medium", "large"]
Setting = Literal["none", "ground", "water"]
Line = list[tuple[float, float]]

MAX_ITEMS = 10
MAX_COUNT = 8
# A dot that somebody left on the sheet is no reason to move a drawing aside.
SPECK_PX = 20
# Every copy of every thing, with parts; keeps a drawing under a minute.
MAX_PLACED = 24

PLACES = ("left", "middle", "right", "sky left", "sky middle", "sky right", "below", "on the thing before")
COLOURS = ("black", "grey", "brown", "red", "orange", "yellow", "green", "blue", "purple", "pink")

_SAME = {
    "boat": "sailboat", "sailing boat": "sailboat", "sail boat": "sailboat", "ship": "cruise ship", "yacht": "sailboat",
    "plane": "airplane", "aeroplane": "airplane", "jet": "airplane", "bike": "bicycle", "motorcycle": "motorbike",
    "man": "person", "boy": "person", "human": "person", "people": "person", "child": "person", "kid": "person",
    "stick figure": "person", "stick man": "person", "girl": "woman", "lady": "woman", "princess": "woman",
    "kitten": "cat", "puppy": "dog", "bunny": "rabbit", "turtle": "sea turtle", "tortoise": "sea turtle",
    "teddy": "teddy bear", "smiley": "smiley face", "happy face": "smiley face", "ufo": "flying saucer",
    "phone": "cell phone", "mobile phone": "cell phone", "smartphone": "cell phone", "tv": "television",
    "glasses": "eyeglasses", "coffee": "coffee cup", "cup of coffee": "coffee cup", "tea cup": "coffee cup",
    "burger": "hamburger", "football": "soccer ball", "ball": "soccer ball", "plant": "house plant",
    "lamp": "floor lamp",
    "sofa": "couch", "police": "police car", "fire truck": "firetruck", "fire engine": "firetruck", "lorry": "truck",
    "shrub": "bush", "hedge": "bush", "pine tree": "christmas tree", "fir tree": "christmas tree",
    "pine": "christmas tree",
    "oak": "tree", "apple tree": "tree", "hill": "mountain", "volcano": "mountain", "crescent moon": "moon",
    "present": "gift", "gift box": "gift", "spaceship": "rocket", "space ship": "rocket", "rocket ship": "rocket",
    "tower": "skyscraper", "building": "skyscraper", "cottage": "house", "home": "house", "hut": "house",
    "cabin": "house",
    "palm": "palm tree", "bolt": "lightning", "lightning bolt": "lightning", "rose": "flower", "tulip": "flower",
    "sunflower": "flower", "daisy": "flower", "glass": "cup", "bag": "purse", "handbag": "purse", "key board": "piano",
    "doughnut": "donut", "eiffel tower": "eiffel tower", "watch": "wristwatch", "shirt": "t shirt", "tshirt": "t shirt",
    "parasol": "umbrella", "beach umbrella": "umbrella", "seagull": "bird", "gull": "bird", "bubble": "circle",
    "rain cloud": "rain", "birthday present": "gift", "face": "face", "bear cub": "bear", "pony": "horse",
}  # fmt: skip
# The layout draws these itself, so an item with such a name only says which setting is meant.
_WATER = frozenset({"water", "sea", "ocean", "lake", "river", "waves", "wave", "beach"})
_GROUND = frozenset({"ground", "ground line", "grass", "lawn", "field", "floor", "street", "road", "garden", "land"})
_AFLOAT = frozenset({"sailboat", "cruise ship", "speedboat", "canoe", "submarine", "duck", "swan"})
_SKY = frozenset(
    "sun moon star cloud rain rainbow airplane helicopter bird bat butterfly bee kite balloon parachute lightning "
    "snowflake".split()
) | {"hot air balloon", "flying saucer"}
_SWIMMING = frozenset({"fish", "whale", "shark", "dolphin", "octopus", "lobster", "crab", "sea turtle", "mermaid"})
_BANDS = ("red", "orange", "yellow", "green", "blue", "purple")
_WORN = frozenset({"hat", "crown", "helmet", "flag", "bowtie", "star", "bird", "headphones"})
# How tall a thing is next to a large one. Without this a flower is as tall as the house behind it.
_SMALL_THINGS = frozenset(
    "flower bush duck cat dog rabbit mouse bird butterfly bee frog snail squirrel chicken mushroom soccer apple "
    "pumpkin fish crab hedgehog spider ant gift egg hat campfire fence bicycle bench mailbox snowman person "
    "woman".split()
) | {"fire hydrant", "sea turtle", "soccer ball", "teddy bear", "house plant"}


@dataclass(frozen=True)
class Item:
    """One kind of thing in a picture, as planned by the model."""

    thing: str
    count: int = 1
    size: Size = "medium"
    where: str = "middle"
    colour: str = "black"


@dataclass(frozen=True)
class Scene:
    """Everything that should be in a picture."""

    items: tuple[Item, ...]
    setting: Setting = "none"


@dataclass
class Part:
    """One placed thing: its name and its strokes on the desktop."""

    name: str
    colour: str
    strokes: list[list[Point]]


@dataclass
class Drawing:
    """A finished layout. ``left_out`` names what could not be drawn, so that nobody claims it was."""

    parts: list[Part] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)

    @property
    def strokes(self) -> list[list[Point]]:
        """All strokes."""
        return [stroke for part in self.parts for stroke in part.strokes]

    def by_colour(self) -> dict[str, list[list[Point]]]:
        """Group the strokes by pen colour, black first, so that the pen changes as rarely as possible."""
        pens: dict[str, list[list[Point]]] = {"black": []}
        for part in self.parts:
            for index, stroke in enumerate(part.strokes):
                colour = _BANDS[index % len(_BANDS)] if part.name == "rainbow" else part.colour
                pens.setdefault(colour, []).append(stroke)
        return {colour: strokes for colour, strokes in pens.items() if strokes}


@dataclass(frozen=True)
class Figure:
    """A drawing in its own box: lines from 0 to ``width`` and 0 to ``height``."""

    lines: tuple[tuple[tuple[float, float], ...], ...]
    width: float
    height: float

    @classmethod
    def of(cls, lines: list[Line]) -> Figure:
        """Measure ``lines`` and move them to the origin."""
        xs = [x for line in lines for x, _ in line]
        ys = [y for line in lines for _, y in line]
        left, top = min(xs), min(ys)
        moved = tuple(tuple((x - left, y - top) for x, y in line) for line in lines)
        return cls(moved, max(max(xs) - left, 1.0), max(max(ys) - top, 1.0))

    def mirrored(self) -> Figure:
        """Return the figure facing the other way, so that copies do not look stamped."""
        return Figure(
            tuple(tuple((self.width - x, y) for x, y in line) for line in self.lines), self.width, self.height
        )


@cache
def library() -> dict[str, Figure]:
    """Load all drawings."""
    raw = json.loads((files("openskydive") / "sketches.json").read_text(encoding="utf-8"))
    return {
        name: Figure.of([[(float(x), float(y)) for x, y in zip(*stroke, strict=True)] for stroke in strokes])
        for name, strokes in raw.items()
    }


def find_drawing(thing: str) -> str | None:
    """Return the library's name for ``thing``, or ``None`` if it has no drawing of it.

    Adjectives are ignored ("big red car"), because the last word says what the thing is. Unknown things stay unknown:
    drawing something else and calling it done would be worse.
    """
    name = re.sub(r"[^a-z ]", " ", thing.casefold())
    words = [w for w in name.split() if w not in {"a", "an", "the", "some", "of"}]
    known = library()
    for start in range(len(words)):
        for candidate in _singulars(" ".join(words[start:])):
            candidate = _SAME.get(candidate, candidate)
            if candidate in known or candidate == "house":
                return candidate
    return None


def unknown_things(scene: Scene) -> list[str]:
    """Return what has no drawing here and so must be invented, without parts of things and without water and ground."""
    missing = [
        item.thing
        for item in scene.items
        if find_drawing(item.thing) is None
        and item.where != "on the thing before"
        and _plain(item.thing) not in _WATER | _GROUND
        and not is_house_part(item.thing)
    ]
    return list(dict.fromkeys(missing))


def _plain(thing: str) -> str:
    return re.sub(r"[^a-z ]", "", thing.casefold()).strip()


def _singulars(name: str) -> list[str]:
    forms = [name]
    if name.endswith("ies"):
        forms.append(name[:-3] + "y")
    if name.endswith("es"):
        forms.append(name[:-2])
    if name.endswith("s"):
        forms.append(name[:-1])
    if name.endswith("men"):
        forms.append(name[:-3] + "man")
    return forms


def house(doors: int = 1, windows: int = 2, chimneys: int = 0) -> Figure:
    """Build a house with exactly the parts that were asked for."""
    doors, windows, chimneys = min(doors, 3), min(windows, 8), min(chimneys, 2)
    rows = 1 if windows <= 2 and doors <= 1 else 2
    width, wall = 100.0 + 25 * max(0, doors - 1), 62.0 + 26 * (rows - 1)
    roof = 42.0
    lines: list[Line] = [
        _box(0, roof, width, roof + wall),
        [(-9, roof), (width / 2, 0), (width + 9, roof), (-9, roof)],
    ]
    for i in range(chimneys):
        # It stands on the slope of the roof, so its foot follows the slope.
        x = width * (0.74 if i == 0 else 0.18)

        def slope(at: float) -> float:
            return roof * abs(at - width / 2) / (width / 2 + 9)

        lines.append([(x, slope(x)), (x, -8), (x + 10, -8), (x + 10, slope(x + 10))])
    for i in range(doors):
        x = width * (i + 1) / (doors + 1)
        lines += [_box(x - 9, roof + wall - 36, x + 9, roof + wall), _ring(x + 5, roof + wall - 17, 1.4, 1.4)]
    for x, y in _window_spots(doors, windows, rows, width, roof, wall):
        lines += [_box(x - 9, y, x + 9, y + 18), [(x, y), (x, y + 18)], [(x - 9, y + 9), (x + 9, y + 9)]]
    return Figure.of(lines)


def _window_spots(
    doors: int, windows: int, rows: int, width: float, roof: float, wall: float
) -> list[tuple[float, float]]:
    """Spread windows evenly: beside the door on the ground floor, the rest above it."""
    if rows == 1:
        level = roof + 16
        if doors:
            return [(width * x, level) for x in (0.21, 0.79)[:windows]]
        return [(width * (i + 1) / (windows + 1), level) for i in range(windows)]
    beside = min(2, windows // 2) if doors <= 1 else 0
    above = windows - beside
    spots = [(width * x, roof + wall - 34) for x in (0.18, 0.82)[:beside]]
    # More than four in a row would touch.
    above = min(above, 4 if width <= 100 else 6)
    return spots + [(width * (i + 1) / (above + 1), roof + 10) for i in range(above)]


def _box(x1: float, y1: float, x2: float, y2: float) -> Line:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]


def _ring(cx: float, cy: float, rx: float, ry: float) -> Line:
    return [(cx + rx * math.cos(a * math.pi / 6), cy + ry * math.sin(a * math.pi / 6)) for a in range(13)]


@dataclass
class _Placed:
    """A figure with its place, in pixels of the drawing area."""

    name: str
    colour: str
    figure: Figure
    where: str
    height: float
    x: float = 0.0
    y: float = 0.0

    @property
    def width(self) -> float:
        return self.figure.width * self.height / self.figure.height

    def fit(self, width: float, height: float) -> None:
        """Set the largest size that fits, keeping proportions."""
        self.height = min(height, width * self.figure.height / self.figure.width)

    def lines(self) -> list[Line]:
        scale = self.height / self.figure.height
        return [[(self.x + x * scale, self.y + y * scale) for x, y in line] for line in self.figure.lines]


def arrange(scene: Scene, area: Rect, extra: dict[str, Figure] | None = None) -> Drawing:
    """Place every thing of ``scene`` inside ``area`` without overlaps.

    Args:
        scene: What to draw.
        area: The free part of the canvas on the desktop.
        extra: Figures for things that the library does not have.
    """
    drawing = Drawing()
    setting, things = _resolve(scene, extra or {}, drawing)
    margin = min(area.width, area.height) * 0.05
    width, height = area.width - 2 * margin, area.height - 2 * margin
    sky = [t for t in things if t.where.startswith("sky")]
    below = [t for t in things if t.where == "below"]
    standing = [t for t in things if t not in sky and t not in below]
    if setting == "none" and len(standing) + len(sky) > 1 and standing and sky:
        setting = "ground"

    band = 0.42 if any(t.name == "rainbow" for t in sky) else 0.27
    sky_height = height * (band if standing or below or setting != "none" else 0.9) if sky else 0.0
    base = height * ((0.60 if below else 0.84) if setting != "none" else 1.0)
    if below and not standing:
        # Nothing floats, so the water fills the picture.
        base = max(height * 0.14, sky_height * 1.15)
    if len(sky) == 1 and sky[0].where == "sky middle" and standing and sky[0].name in {"sun", "moon", "cloud"}:
        # Right above the roof looks like an accident; people draw the sun in a corner.
        sky[0].where = "sky right"
    _place_sky(sky, width, sky_height)
    top = sky_height * 1.06
    _place_standing(standing, width, top, base, centred=setting == "none" and not below)
    _place_row(below, width, base + height * 0.08, height)
    if setting == "water":
        for thing in standing:
            if thing.name in _AFLOAT:
                thing.y += thing.height * 0.08

    def to_desktop(lines: list[Line]) -> list[list[Point]]:
        return [
            [
                Point(
                    min(max(round(area.left + margin + x), area.left), area.right - 1),
                    min(max(round(area.top + margin + y), area.top), area.bottom - 1),
                )
                for x, y in line
            ]
            for line in lines
        ]

    if setting != "none":
        colour = "blue" if setting == "water" else "green"
        lines = _surface(setting, standing, width, height, base, bool(below))
        drawing.parts.append(Part("water" if setting == "water" else "ground", colour, to_desktop(lines)))
    for thing in [*standing, *sky, *below]:
        drawing.parts.append(Part(thing.name, thing.colour, to_desktop(thing.lines())))
    return drawing


def _resolve(scene: Scene, extra: dict[str, Figure], drawing: Drawing) -> tuple[Setting, list[_Placed]]:
    """Look up the drawings, merge parts into what they belong to, and note what is missing."""
    setting: Setting = scene.setting
    things: list[_Placed] = []
    items = _without_repeats(scene.items[:MAX_ITEMS])
    for index, item in enumerate(items):
        plain = _plain(item.thing)
        if plain in _WATER or plain in _GROUND:
            setting = "water" if plain in _WATER else setting if setting != "none" else "ground"
            continue
        if is_house_part(plain) and things and "house" in {t.name for t in things}:
            # Whatever place was named for it: a door belongs in the house, not next to it.
            continue
        name = find_drawing(item.thing)
        figure = extra.get(item.thing) or (library().get(name) if name else None)
        where = item.where if item.where in PLACES else "middle"
        if where == "on the thing before" and things:
            if _belongs_to_drawing(plain):
                continue  # the drawing has it already
            if figure and name in _WORN:
                things[-1].figure = _wear(things[-1].figure, figure)
                continue
            if figure is None:
                drawing.left_out.append(item.thing)
                continue
            # "A butterfly on a flower": next to it is better than not at all.
            where = "sky middle" if name in _SKY else things[-1].where
        elif where == "on the thing before":
            where = "middle"
        if name == "house":
            figure = _house_with(items[index + 1 :])
        if figure is None:
            drawing.left_out.append(item.thing)
            continue
        if name in {"sun", "moon", "cloud", "rainbow", "rain"} and not where.startswith("sky"):
            where = f"sky {where}" if where in {"left", "middle", "right"} else "sky right"
        if setting == "water" and name in _AFLOAT and where.startswith("sky"):
            # "By the sea with two sailboats" made the model put the boats high up, meaning far away.
            where = where.removeprefix("sky ")
        share = {"small": 0.42, "medium": 0.68, "large": 1.0}[item.size]
        if name in _SMALL_THINGS and len(items) > 1 and not where.startswith("sky"):
            share *= 0.55
        if name == "bird" and where.startswith("sky"):
            figure = library()["flying bird"]
        if name in _AFLOAT and setting == "water" and item.colour == "blue":
            # Blue is taken by the water, and a boat in the same colour disappears in it.
            item = replace(item, colour="black")
        for copy in range(min(max(item.count, 1), MAX_COUNT)):
            if len(things) < MAX_PLACED:
                shown = figure.mirrored() if copy % 2 else figure
                things.append(_Placed(name or plain, item.colour, shown, where, share))
    if setting == "water" and len(things) and all(t.where.startswith("sky") for t in things):
        for thing in things:
            if thing.name not in _SKY:
                thing.where = "middle"
    for thing in things:
        if setting == "water" and thing.name in _SWIMMING and not thing.where.startswith("sky"):
            thing.where = "below"
        elif setting != "water" and thing.where == "below":
            # "An elephant under a rainbow" stands on the ground; only water has an inside worth drawing.
            thing.where = "middle"
    return setting, things


def _without_repeats(items: tuple[Item, ...]) -> list[Item]:
    """Drop entries that repeat a counted one: for "four stars" the model may list four stars in every place."""
    kept: list[Item] = []
    for item in items:
        if item.count == 1 or not any(k.thing == item.thing and k.count == item.count for k in kept):
            kept.append(item)
    return kept


def is_house_part(thing: str) -> str | None:
    """Return which part of a house ``thing`` names, if any."""
    said = {word.rstrip("s") for word in _plain(thing).split()}
    return next((p for p in ("door", "window", "chimney", "roof", "wall") if p in said), None)


def _belongs_to_drawing(plain: str) -> bool:
    """Return whether the library's drawings already show this part, such as the sail of a boat."""
    shown = (
        "sail mast hull wheel petal leaf leaves stem trunk branch tail ear eye nose mouth whisker wing leg arm "
        "body head"
    ).split()
    return any(word.rstrip("s") in shown or word in shown for word in plain.split())


def _house_with(following: list[Item]) -> Figure:
    """Build the house that the parts listed after it describe; without any, the usual door and two windows."""
    counts = {"door": 0, "window": 0, "chimney": 0}
    for item in following:
        if find_drawing(item.thing) == "house":
            break
        part = is_house_part(item.thing)
        if part in counts:
            counts[part] += max(item.count, 1)
    if not counts["door"] and not counts["window"]:
        counts |= {"door": 1, "window": 2}
    return house(counts["door"], counts["window"], counts["chimney"])


def _wear(wearer: Figure, worn: Figure) -> Figure:
    """Put a hat on top of a figure."""
    scale = wearer.width * 0.5 / worn.width
    # Round heads are narrow at the top, so the hat sits a little lower than the highest point.
    left, lift = wearer.width * 0.25, worn.height * scale * 0.9
    hat = [[(left + x * scale, y * scale - lift) for x, y in line] for line in worn.lines]
    return Figure.of([*[list(line) for line in wearer.lines], *hat])


def _place_sky(things: list[_Placed], width: float, height: float) -> None:
    """Spread things over the left, middle and right of the sky; a lone group may use all of it."""
    groups = {side: [t for t in things if t.where == f"sky {side}"] for side in ("left", "middle", "right")}
    used = [side for side in groups if groups[side]]
    for side in used:
        group = groups[side]
        if len(used) == 1 and len(group) > 1:
            start, room = width * 0.06, width * 0.88
        else:
            start, room = {"left": 0.0, "middle": width * 0.35, "right": width * 0.70}[side], width * 0.30
        cell = room / len(group)
        for i, thing in enumerate(group):
            # A sun next to a house is never larger than the whole sky band.
            # Small words still need a visible sun, so sizes differ less in the sky.
            thing.fit(cell * 0.9, height * (0.6 + 0.4 * thing.height))
            thing.x = start + cell * i + (cell - thing.width) / 2
            thing.y = (height - thing.height) * (0.7 if i % 2 and len(group) > 1 else 0.15)


def _place_standing(things: list[_Placed], width: float, top: float, base: float, *, centred: bool) -> None:
    """Stand things next to each other on one line, sized relative to each other."""
    if not things:
        return
    room = base - top
    order = {"left": 0, "middle": 1, "right": 2}
    # Copies of the same kind spread around a middle one look natural; everything else keeps its side.
    things.sort(key=lambda t: order.get(t.where, 1))
    # Sizes are relative: the biggest thing fills the height, whatever word the model chose for it.
    biggest = max(t.height for t in things)
    for thing in things:
        thing.fit(width, room * thing.height / biggest)
    gaps = width * 0.04 * (len(things) - 1)
    total = sum(t.width for t in things)
    if total + gaps > width:
        shrink = (width - gaps) / total
        for thing in things:
            thing.height *= shrink
    space = (width - sum(t.width for t in things)) / (len(things) + 1)
    x = space
    if len(things) == 1 and things[0].where in {"left", "right"}:
        x = space * (0.3 if things[0].where == "left" else 1.7)
    for thing in things:
        thing.x, thing.y = x, base - thing.height
        x += thing.width + space
    if centred:
        tallest = max(t.height for t in things)
        for thing in things:
            thing.y -= (room - tallest) / 2


def _place_row(things: list[_Placed], width: float, top: float, bottom: float) -> None:
    """Spread things in the strip under the water line; a whale gets more of it than a fish."""
    total = sum(t.height for t in things)
    start = 0.0
    for i, thing in enumerate(things):
        cell = width * thing.height / total
        thing.fit(cell * 0.75, (bottom - top) * min(0.8, thing.height + 0.1))
        thing.x = start + (cell - thing.width) / 2
        start += cell
        thing.y = top + (bottom - top - thing.height) * (0.75 if i % 2 else 0.25)


def _surface(
    setting: Setting, standing: list[_Placed], width: float, height: float, base: float, deep: bool
) -> list[Line]:
    """Draw the ground or the water, leaving out what is behind a hull."""
    if setting == "ground":
        return [[(0, base), (width, base)]]
    hulls = [(t.x + t.width * 0.06, t.x + t.width * 0.94) for t in standing if t.name in _AFLOAT]
    lines = _waves(0, width, base, height, hulls)
    if not deep:
        lines += _waves(width * 0.12, width * 0.46, base + height * 0.08, height, [])
        lines += _waves(width * 0.56, width * 0.90, base + height * 0.11, height, [])
    return lines


def _waves(start: float, end: float, y: float, height: float, gaps: list[tuple[float, float]]) -> list[Line]:
    """Return a wavy line from ``start`` to ``end``, interrupted at ``gaps``."""
    length, rise, step = height * 0.11, height * 0.012, height * 0.011
    lines: list[Line] = [[]]
    x = start
    while x <= end:
        if any(left < x < right for left, right in gaps):
            if lines[-1]:
                lines.append([])
        else:
            lines[-1].append((x, y + rise * math.sin(2 * math.pi * (x - start) / length)))
        x += step
    return [line for line in lines if len(line) > 2]


def ink(image: Image.Image) -> np.ndarray:
    """Return where something is drawn on the sheet: everything that differs from its most common colour."""
    pixels = np.asarray(image.convert("RGB")).astype(np.int16)
    sample = pixels[::7, ::7].reshape(-1, 3)
    colours, counts = np.unique(sample, axis=0, return_counts=True)
    return np.asarray(np.abs(pixels - colours[counts.argmax()]).max(axis=2) > 40)


def free_area(image: Image.Image, canvas: Rect) -> Rect:
    """Return the largest empty rectangle of ``canvas``, so that a new drawing does not cover an old one.

    Args:
        image: Capture of ``canvas``.
        canvas: The drawing sheet on the desktop.
    """
    marked = ink(image)
    if not marked.any():
        return canvas
    rows, columns = 36, 64
    cell_h, cell_w = marked.shape[0] / rows, marked.shape[1] / columns
    busy = [
        [
            marked[int(r * cell_h) : int((r + 1) * cell_h), int(c * cell_w) : int((c + 1) * cell_w)].sum() > SPECK_PX
            for c in range(columns)
        ]
        for r in range(rows)
    ]
    if not any(map(any, busy)):
        return canvas
    best, found = 0.0, (0, 0, 0, 0)
    heights = [0] * columns
    for r in range(rows):
        heights = [0 if busy[r][c] else heights[c] + 1 for c in range(columns)]
        for left in range(columns):
            low = heights[left]
            for right in range(left, columns):
                low = min(low, heights[right])
                if not low:
                    break
                w, h = (right - left + 1) * cell_w, low * cell_h
                # Long thin strips are large but useless, so the shorter side counts most.
                worth = min(w, h * 1.8) * min(h, w)
                if worth > best:
                    best, found = worth, (left, r - low + 1, right + 1, r + 1)
    left, top, right, bottom = found
    return Rect(
        canvas.left + math.ceil(left * cell_w),
        canvas.top + math.ceil(top * cell_h),
        canvas.left + int(right * cell_w),
        canvas.top + int(bottom * cell_h),
    )
