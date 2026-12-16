"""Pictures: the library, the layout, the plan of the model, and the check of what really appeared on the sheet."""

from __future__ import annotations

import json

import pytest
from PIL import Image, ImageDraw

from conftest import element, snapshot, window
from openskydive import composer, desktop, screens
from openskydive.composer import Composer, ComposerError
from openskydive.desktop import Desktop
from openskydive.geometry import Point, Rect
from openskydive.guard import Interrupted
from openskydive.inputs import InputError
from openskydive.policy import Policy
from openskydive.sketch import (
    COLOURS,
    Drawing,
    Figure,
    Item,
    Scene,
    arrange,
    find_drawing,
    free_area,
    house,
    is_house_part,
    library,
    unknown_things,
)
from openskydive.tools import Call

SHEET = Rect(100, 200, 1700, 1100)
BLOB = Figure.of([[(0, 0), (100, 0), (100, 100), (0, 100), (0, 0)]])


def bounds(strokes: list[list[Point]]) -> Rect:
    return desktop.bounds_of(strokes, SHEET)


def exact(strokes: list[list[Point]]) -> Rect:
    """Return the box around ``strokes`` without the margin that :func:`desktop.bounds_of` adds."""
    points = [p for stroke in strokes for p in stroke]
    return Rect(min(p.x for p in points), min(p.y for p in points), max(p.x for p in points), max(p.y for p in points))


def test_every_drawing_is_usable() -> None:
    assert len(library()) > 300
    for name, figure in library().items():
        assert figure.lines, name
        assert all(len(line) >= 2 for line in figure.lines), name


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("sailboat", "sailboat"),
        ("boat", "sailboat"),
        ("a big red car", "car"),
        ("Butterflies", "butterfly"),
        ("snowmen", "snowman"),
        ("house", "house"),
        ("flux capacitor", None),
        ("", None),
        ("1234", None),
    ],
)
def test_things_are_looked_up_but_never_replaced_by_something_else(said: str, name: str | None) -> None:
    assert find_drawing(said) == name


def test_the_sailboat_floats_on_water() -> None:
    """Found live: the model's own coordinates gave a few crossing lines instead of a boat."""
    drawing = arrange(Scene((Item("sailboat", size="large"),), "water"), SHEET)
    assert [p.name for p in drawing.parts] == ["water", "sailboat"]
    water, boat = (bounds(p.strokes) for p in drawing.parts)
    assert boat.height > SHEET.height * 0.5
    assert water.top <= boat.bottom <= water.bottom + 1
    assert drawing.by_colour()["blue"]


@pytest.mark.parametrize("area", [SHEET, Rect(0, 0, 300, 900), Rect(-1900, 0, -1000, 260)])
def test_things_stay_on_the_sheet_and_apart(area: Rect) -> None:
    items = (Item("house", size="large"), Item("tree", 2, "medium", "right"), Item("dog", where="left"), Item("sun"))
    drawing = arrange(Scene(items, "ground"), area)
    assert all(area.contains(p) for stroke in drawing.strokes for p in stroke)
    boxes = [exact(p.strokes) for p in drawing.parts if p.name != "ground"]
    assert len(boxes) == 5
    for i, one in enumerate(boxes):
        for other in boxes[i + 1 :]:
            beside = one.right <= other.left or other.right <= one.left
            assert beside or one.bottom <= other.top or other.bottom <= one.top


def test_a_house_gets_exactly_the_parts_that_were_asked_for() -> None:
    one, two = house(doors=1, windows=2), house(doors=1, windows=3)
    assert len(two.lines) - len(one.lines) == 3  # a window is a frame and two bars
    assert len(house(1, 2, 1).lines) - len(one.lines) == 1
    parts = (Item("door", where="on the thing before"), Item("window", 2, where="on the thing before"))
    drawing = arrange(Scene((Item("house"), *parts)), SHEET)
    assert len(drawing.strokes) == len(one.lines)
    assert not drawing.left_out


def test_house_parts_are_never_placed_beside_the_house() -> None:
    """Found live: "a door in the center" stood as a second door next to the house."""
    parts = (Item("rectangular door", where="middle"), Item("windows", 2, where="right"), Item("sun"))
    drawing = arrange(Scene((Item("house"), *parts)), SHEET)
    assert [p.name for p in drawing.parts] == ["ground", "house", "sun"]
    assert len(drawing.parts[1].strokes) == len(house(doors=1, windows=2).lines)
    assert is_house_part("wallet") is None


@pytest.mark.parametrize(
    ("goal", "what", "used"),
    [
        ("draw a cat next to a tree", "a cat next to a tree with ornaments and a star", "goal"),
        ("draw a cat, then open Notepad", "a cat", "what"),
        ("dessine un chat", "a cat", "what"),
        ("yes", "a cat", "what"),
    ],
)
def test_the_picture_is_planned_from_the_users_words(goal: str, what: str, used: str) -> None:
    assert desktop._picture_request(goal, what) == {"goal": goal, "what": what}[used]


def test_boats_float_and_a_big_whale_is_big() -> None:
    """Found with unseen requests: sailboats in the sky, and a whale as small as the fish next to it."""
    items = (Item("lighthouse"), Item("sailboat", 2, "small", "sky left"))
    parts = arrange(Scene(items, "water"), SHEET).parts
    boats = [exact(p.strokes) for p in parts if p.name == "sailboat"]
    assert all(b.bottom > SHEET.top + SHEET.height * 0.7 for b in boats)
    whale, *fish = arrange(Scene((Item("whale", size="large"), Item("fish", 3, "small")), "water"), SHEET).parts[1:]
    assert all(exact(whale.strokes).width > 2 * exact(f.strokes).width for f in fish)


def test_what_cannot_be_drawn_is_named() -> None:
    drawing = arrange(Scene((Item("cat"), Item("flux capacitor", where="right"))), SHEET)
    assert drawing.left_out == ["flux capacitor"]
    assert [p.name for p in drawing.parts] == ["cat"]
    assert arrange(Scene((Item("flux capacitor"),)), SHEET, {"flux capacitor": BLOB}).left_out == []


def test_water_and_parts_are_never_invented() -> None:
    """Found live: "a sailboat on the water" ended with "I had no template for water, so I improvised it"."""
    hat = Item("gizmo", where="on the thing before")
    scene = Scene((Item("sailboat"), Item("Water"), Item("grass"), Item("window"), hat, Item("dodo"), Item("dodo")))
    assert unknown_things(scene) == ["dodo"]


def test_a_counted_thing_is_drawn_once_even_if_listed_again() -> None:
    """Found with unseen requests: "two cats" was listed twice with a count of two, which gave four."""
    scene = Scene((Item("cat", 2, where="left"), Item("cat", 2, where="right")))
    assert len(arrange(scene, SHEET).parts) == 2
    # One on each side is a real request, though.
    assert len([p for p in arrange(Scene((Item("tree", where="left"), Item("tree", where="right"))), SHEET).parts]) == 2


def test_no_request_can_make_a_drawing_endless() -> None:
    scene = Scene(tuple(Item(name, 10**6) for name in ("cat", "dog", "car", "tree", "bus", "bee")))
    assert len(arrange(scene, SHEET).parts) <= 25


def test_a_new_drawing_avoids_the_old_one() -> None:
    image = Image.new("RGB", (SHEET.width, SHEET.height), "white")
    assert free_area(image, SHEET) == SHEET
    ImageDraw.Draw(image).ellipse((50, 50, 700, 850), outline="black", width=3)
    free = free_area(image, SHEET)
    assert free.left >= SHEET.left + 700
    assert free.right <= SHEET.right


def test_a_speck_does_not_push_a_drawing_aside() -> None:
    image = Image.new("RGB", (SHEET.width, SHEET.height), "white")
    ImageDraw.Draw(image).ellipse((800, 450, 803, 453), fill="black")
    assert free_area(image, SHEET) == SHEET


@pytest.mark.parametrize(
    ("tools", "clicked"),
    [
        ({"Brushes": False, "Pencil": False, "Select": True}, ["Brushes"]),
        ({"Brushes": False, "Pencil": True}, []),
        ({"Brushes": True, "Pencil": False}, []),
        ({}, []),
    ],
)
def test_dragging_never_selects_instead_of_drawing(monkeypatch, tools: dict[str, bool], clicked: list[str]) -> None:
    """Found live: after Ctrl+A a circle only left a selection frame, and the next one avoided that frame."""
    hands = object.__new__(Desktop)
    buttons = tuple(element(name=name, id=i, selected=on) for i, (name, on) in enumerate(tools.items(), 1))
    hands._uia = type("Uia", (), {"snapshot": lambda *_: (buttons, len(buttons))})()
    pressed: list[str] = []
    monkeypatch.setattr(hands, "_click_at", lambda e, *_: pressed.append(e.name), raising=False)
    hands._take_brush(window("Untitled - Paint", "mspaint.exe"), 0.0)
    assert pressed == clicked


def reply_with(monkeypatch, reply: object) -> Composer:
    text = reply if isinstance(reply, str) else json.dumps(reply)
    monkeypatch.setattr(composer, "chat", lambda *_args: text)
    return Composer(client=None)


def test_a_plan_is_read(monkeypatch) -> None:
    item = {"thing": "cat", "count": 2, "size": "small", "where": "left", "colour": "grey"}
    scene = reply_with(monkeypatch, {"items": [item], "setting": "none"}).plan("two small grey cats")
    assert scene == Scene((Item("cat", 2, "small", "left", "grey"),))


@pytest.mark.parametrize(
    "reply",
    [
        "no json",
        [],
        {},
        {"items": [], "setting": "none"},
        {"items": [{"thing": "cat", "price": 3}], "setting": "none"},
        {"items": [{"thing": "cat", "size": "endless"}], "setting": "none"},
        {"items": [{"thing": "cat"}], "setting": "lava"},
    ],
)
def test_an_unusable_plan_is_an_error(monkeypatch, reply: object) -> None:
    with pytest.raises(ComposerError):
        reply_with(monkeypatch, reply).plan("a cat")


def test_an_invented_drawing_survives_a_malformed_shape(monkeypatch) -> None:
    shapes = ["circle 500,300 200", "rect 12,", "line 500,500 500,900"]
    assert len(reply_with(monkeypatch, {"shapes": shapes}).invent("lollipop").lines) == 2
    with pytest.raises(ComposerError):
        reply_with(monkeypatch, {"shapes": ["nonsense"]}).invent("lollipop")


def paper(strokes: list[list[Point]], colour: str = "black") -> Image.Image:
    image = Image.new("RGB", (SHEET.width, SHEET.height), "white")
    pen = ImageDraw.Draw(image)
    for stroke in strokes:
        pen.line([(p.x - SHEET.left, p.y - SHEET.top) for p in stroke], fill=colour, width=3)
    return image


def test_only_lines_that_really_appeared_count() -> None:
    strokes = arrange(Scene((Item("house"),)), SHEET).strokes
    blank = paper([])
    assert screens.drawn_share(blank, paper(strokes), strokes, SHEET) == 1.0
    # White lines on a white sheet once passed for a finished house.
    assert screens.drawn_share(blank, paper(strokes, "white"), strokes, SHEET) == 0.0
    half = screens.drawn_share(blank, paper(strokes[:1]), strokes, SHEET)
    assert 0.05 < half < desktop.DRAWN_MIN
    stray = paper([[Point(150, 250), Point(170, 250)]])
    assert screens.drawn_share(blank, stray, strokes, SHEET) < 0.05


def test_the_verdict_follows_the_share() -> None:
    assert desktop._drawn(0.99, "drew a cat", "note").status == "ok"
    assert "nothing changed" in desktop._drawn(0.0, "drew a cat").text
    partly = desktop._drawn(0.6, "drew a cat")
    assert (partly.status, "60%" in partly.text) == ("failed", True)


class PretendInputs:
    """Draws on a picture instead of the screen; may be interrupted before a given stroke."""

    def __init__(self, interrupt_at: int = -1) -> None:
        self.strokes: list[list[Point]] = []
        self.calls, self.interrupt_at = 0, interrupt_at

    def draw_path(self, points, _layout, _since) -> None:
        self.calls += 1
        if self.calls == self.interrupt_at:
            raise Interrupted
        self.strokes.append(list(points))


class PretendComposer:
    """Returns a fixed plan and a square for everything unknown."""

    def __init__(self, *items: Item) -> None:
        self.items = items

    def plan(self, _request: str) -> Scene:
        return Scene(self.items)

    def invent(self, _thing: str) -> Figure:
        return BLOB


def painter(monkeypatch, *items: Item, interrupt_at: int = -1, before: Image.Image | None = None) -> Desktop:
    """Build a desktop whose screen is a picture."""
    hands = object.__new__(Desktop)
    hands._inputs = PretendInputs(interrupt_at)
    hands._composer = PretendComposer(*items)
    hands._policy = Policy("draw it")
    hands._ui = type("Ui", (), {"highlight": lambda *_: None, "waiting": lambda *_: None})()
    hands._guard = type("Guard", (), {"wait_idle": lambda *_, **__: 0.0})()
    hands.pens = []
    monkeypatch.setattr(hands, "_pen_buttons", lambda _window: [], raising=False)
    monkeypatch.setattr(hands, "_take_brush", lambda *_: None, raising=False)
    monkeypatch.setattr(hands, "_approve", lambda _verdict: None, raising=False)
    monkeypatch.setattr(hands, "_ready", lambda _window: 0.0, raising=False)
    monkeypatch.setattr(hands, "_canvas_rect", lambda *_: SHEET, raising=False)
    monkeypatch.setattr(hands, "observe", lambda *_, **__: None, raising=False)
    monkeypatch.setattr(hands, "_require_free_path", lambda *_: None, raising=False)
    monkeypatch.setattr(hands, "_take_pen", lambda colour, *_: hands.pens.append(colour), raising=False)

    def capture(region: Rect) -> Image.Image:
        image = paper(hands._inputs.strokes) if hands._inputs.strokes or before is None else before
        left, top = region.left - SHEET.left, region.top - SHEET.top
        return image.crop((left, top, left + region.width, top + region.height))

    monkeypatch.setattr(desktop.screens, "capture", capture)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: None)
    return hands


def sketch(hands: Desktop):
    seen = snapshot(element(), active=window("Untitled - Paint", "mspaint.exe"))
    return hands._do_sketch(Call("sketch", {"what": "it"}), seen, "draw it")


def test_a_sketch_uses_the_colours_and_leaves_a_black_pen(monkeypatch) -> None:
    hands = painter(monkeypatch, Item("cat"), Item("sun", where="sky right", colour="yellow"))
    outcome = sketch(hands)
    assert (outcome.status, outcome.note) == ("ok", "")
    assert hands.pens == ["black", "green", "yellow", "black"]


def test_after_a_takeover_the_same_picture_goes_on(monkeypatch) -> None:
    """Planning again would put a second complete picture next to the unfinished one."""
    undisturbed = painter(monkeypatch, Item("cat"))
    sketch(undisturbed)
    expected = undisturbed._inputs.strokes
    hands = painter(monkeypatch, Item("cat"), interrupt_at=3)
    assert sketch(hands).status == "ok"
    assert hands._inputs.strokes == expected
    assert hands.pens == ["black", "black", "black"]  # chosen again after the pause, then put back


def test_the_user_hears_what_is_improvised_or_missing(monkeypatch) -> None:
    outcome = sketch(painter(monkeypatch, Item("flux capacitor")))
    assert outcome.status == "ok"
    assert "flux capacitor" in outcome.note
    assert "improvised" in outcome.text


def test_a_full_sheet_is_not_drawn_over(monkeypatch) -> None:
    full = paper([[Point(x, 200), Point(x, 1099)] for x in range(100, 1700, 60)])
    hands = painter(monkeypatch, Item("cat"), before=full)
    outcome = sketch(hands)
    assert (outcome.status, "no room" in outcome.text) == ("failed", True)
    assert not hands._inputs.strokes


def test_without_the_model_there_is_no_sketch(monkeypatch) -> None:
    hands = painter(monkeypatch, Item("cat"))
    hands._composer = None
    assert sketch(hands).status == "failed"


def test_a_colour_that_cannot_be_chosen_does_not_stop_the_picture(monkeypatch) -> None:
    """Found live: the app's own bar covered the green button, so a half house stayed and a second one was begun."""
    hands = painter(monkeypatch, Item("cat"), Item("tree", where="right", colour="green"))
    monkeypatch.delattr(hands, "_take_pen")

    def blocked(*_args) -> None:
        raise InputError("covered")

    monkeypatch.setattr(hands, "_choose_pen", blocked, raising=False)
    outcome = sketch(hands)
    assert (outcome.status, outcome.note) == ("ok", "I could not choose every colour.")


def test_the_bar_is_told_to_keep_the_colours_free(monkeypatch) -> None:
    hands = painter(monkeypatch, Item("cat"))
    shown = []
    hands._ui = type("Ui", (), {"highlight": lambda _self, *rects: shown.append(rects)})()
    monkeypatch.setattr(hands, "_pen_buttons", lambda _window: [Rect(1, 2, 3, 4)])
    sketch(hands)
    assert all(rects[1:] == (Rect(1, 2, 3, 4),) for rects in shown)
    assert all(shown[-1][0].contains(p) for stroke in hands._inputs.strokes for p in stroke)


def test_every_colour_has_a_pen_in_paint() -> None:
    assert set(desktop._PAINT_COLOURS) == set(COLOURS)


def test_an_empty_drawing_has_no_strokes() -> None:
    assert Drawing().strokes == []
    assert arrange(Scene((Item("flux capacitor"),)), SHEET).strokes == []
