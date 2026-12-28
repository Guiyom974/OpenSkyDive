"""Colouring a drawn thing (work item 009), after a live report: the app chose colours but never clicked the drawing.

The drawing copies the reported one: a thin fish outline with an eye, under a line of waves that ends before the edges.
"""

from __future__ import annotations

import math

import pytest
from PIL import Image, ImageDraw

from conftest import element, snapshot, window
from openskydive import desktop, screens, tips
from openskydive.areas import area_at, filled_share
from openskydive.geometry import Point, Rect
from openskydive.outlines import parts_beside
from openskydive.policy import Policy
from openskydive.quick import quick_call
from openskydive.state import Element, Snapshot
from openskydive.tools import FILL_COLOURS, TOOLS, Call
from test_safety_parity import Asker, FixedGrounder, RecordingInputs, fake_desktop

SHEET = Rect(0, 0, 900, 700)
PAINT = window("Untitled - Paint", "mspaint.exe")
BODY, EYE, ON_WAVE = Point(450, 400), Point(300, 380), Point(450, 100)
YELLOW, BLUE = (255, 242, 0), (0, 162, 232)


def fish() -> Image.Image:
    """Draw the reported picture."""
    image = Image.new("RGB", (900, 700), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((200, 250, 700, 550), outline=BLUE, width=2)
    draw.ellipse((285, 365, 315, 395), outline=BLUE, width=2)
    draw.line([(x, 100 + round(6 * math.sin(x / 12))) for x in range(40, 860, 2)], fill=BLUE, width=2)
    return image


class Paper:
    """A sheet that is filled like Paint does it when it is clicked, with the colour and tool chosen in ``Ribbon``."""

    def __init__(self, ribbon: Ribbon) -> None:
        self.image, self.ribbon = fish(), ribbon
        self.history: list[Image.Image] = []
        self.pen_width = 4

    def capture(self, region: Rect) -> Image.Image:
        return self.image.crop(region)

    def click(self, point: Point) -> None:
        if self.ribbon.tool == "Fill":
            self.history.append(self.image.copy())
            ImageDraw.floodfill(self.image, point, YELLOW if self.ribbon.colour == "Yellow" else BLUE)

    def line(self, points: tuple[Point, ...]) -> None:
        assert self.ribbon.tool == "Brushes", "dragging with another tool would not draw"
        assert SHEET.contains(points[0]), "pressing outside the sheet takes hold of its frame"
        self.history.append(self.image.copy())
        colour = YELLOW if self.ribbon.colour == "Yellow" else BLUE
        ImageDraw.Draw(self.image).line(list(points), fill=colour, width=self.pen_width)

    def undo(self) -> None:
        self.image = self.history.pop()


class Ribbon:
    """Paint's toolbar as accessibility reports it."""

    def __init__(self, *, takes: bool = True, bucket: str = "Fill", pens: bool = True) -> None:
        self.pens = pens
        self.tool, self.colour, self.takes, self.bucket = "Pencil", "Black", takes, bucket

    def snapshot(self, _hwnd: int, _popups: list[int], _goal: str) -> tuple[list[Element], bool]:
        def item(number: int, kind: str, name: str, on: bool | None = None) -> Element:
            return Element(number, kind, name, Rect(number * 10, 0, number * 10 + 8, 8), PAINT.hwnd, on=on)

        swatches = [item(9 + i, "ListItem", n) for i, n in enumerate(("Yellow", "Turquoise", "Blue-gray"))]
        return [
            item(1, "MenuItem", "Fill"),
            item(2, "Button", self.bucket, self.tool == "Fill"),
            item(3, "Button", f"Color 1: {self.colour}"),
            *([item(4, "Button", "Brushes", self.tool == "Brushes")] if self.pens else []),
            *swatches,
        ], False

    def at_point(self, _point: Point, _hwnd: int) -> None:
        return None


class Judge:
    """A second look with a fixed opinion; notes the size of the pictures it was shown."""

    def __init__(self, *scores: float) -> None:
        self.scores, self.asked = list(scores), 0

    def matches(self, _what: str, _picture: bytes) -> float:
        self.asked += 1
        return self.scores.pop(0) if len(self.scores) > 1 else self.scores[0]


def painter(monkeypatch: pytest.MonkeyPatch, at: Point, judge: Judge | None = None, ribbon: Ribbon | None = None):
    """Return hands in front of the drawing, the sheet, and the clicks that went to it."""
    ribbon = ribbon or Ribbon()
    paper = Paper(ribbon)
    monkeypatch.setattr(desktop.screens, "capture", paper.capture)
    monkeypatch.setattr(desktop.win32, "capture_blocked", lambda _hwnd: False)
    monkeypatch.setattr(desktop, "BRUSH_READY_S", 0.0)
    monkeypatch.setattr(desktop, "FILL_WAIT_S", 0.3)
    hands = fake_desktop(Policy("color the fish yellow"), Asker(), grounder=FixedGrounder(at), uia=None)

    class Hand(RecordingInputs):
        def click(self, point: Point, kind: str, layout: object, since: float) -> None:
            super().click(point, kind, layout, since)
            paper.click(point)

        def draw_path(self, points: tuple[Point, ...], _layout: object, _since: float) -> None:
            self.events.append(("input", "line"))
            paper.line(points)

        def press(self, chord: object, hwnd: int, since: float) -> None:
            super().press(chord, hwnd, since)
            paper.undo()

    def choose(chosen: Element, *_args: object) -> None:
        if ribbon.takes and chosen.type == "Button":
            ribbon.tool = "Brushes" if chosen.name == "Brushes" else "Fill"
        elif ribbon.takes:
            ribbon.colour = chosen.name

    hands._inputs = Hand()
    hands._uia = ribbon
    hands._decider = judge
    hands._sheet_rect = lambda _seen, _window: SHEET
    hands._require_free_path = lambda _stroke, _window: None
    hands._require_same_window = lambda _window: None
    hands._click_at = choose
    return hands, paper


def fill(hands, what: str, colour: str = "yellow"):
    return hands.perform(Call("fill", {"what": what, "colour": colour}), snapshot(active=PAINT), "")


# --- the area under a spot --------------------------------------------------------------------------------------------


def test_the_area_is_what_a_bucket_fills_and_the_place_is_clear_of_lines() -> None:
    image = fish()
    area = area_at(image, SHEET, BODY)
    after = image.copy()
    ImageDraw.floodfill(after, BODY, YELLOW)
    changed = sum(a != b for a, b in zip(image.get_flattened_data(), after.get_flattened_data(), strict=True))
    assert area is not None and area.pixels == changed and not area.open
    assert area.inside == BODY
    assert filled_share(image, after, area) == 1.0
    assert filled_share(image, image, area) == 0.0


@pytest.mark.parametrize("on_line", [Point(200, 400), Point(201, 400), Point(450, 250), Point(450, 549)])
def test_a_spot_on_an_outline_is_moved_into_an_area(on_line: Point) -> None:
    image = fish()
    area = area_at(image, SHEET, on_line)
    assert area is not None
    around = image.crop((area.inside.x - 6, area.inside.y - 6, area.inside.x + 7, area.inside.y + 7))
    assert around.getcolors() == [(169, (255, 255, 255))]


def test_water_is_below_its_line_and_sky_above_it() -> None:
    below, above = area_at(fish(), SHEET, ON_WAVE, "below"), area_at(fish(), SHEET, ON_WAVE, "above")
    assert below is not None and above is not None
    assert below.inside.y > 110 and above.inside.y < 90


def test_an_area_keeps_an_offset_region_and_a_spot_outside_gives_none() -> None:
    region = Rect(-900, 100, 0, 800)
    area = area_at(fish(), region, Point(BODY.x - 900, BODY.y + 100))
    assert area is not None and region.contains(area.inside) and area.box.left == 202 - 900
    assert area_at(fish(), region, BODY) is None


def test_corners_do_not_connect_areas() -> None:
    image = Image.new("RGB", (100, 100), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((10, 10, 39, 39), fill="white")
    draw.rectangle((40, 40, 69, 69), fill="white")
    area = area_at(image, Rect(0, 0, 100, 100), Point(25, 25))
    assert area is not None and area.box == Rect(10, 10, 40, 40)


# --- the fill action --------------------------------------------------------------------------------------------------


def test_the_reported_task_colours_the_fish_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98))
    outcome = fill(hands, "the fish")
    assert (outcome.status, outcome.text, outcome.note) == ("ok", "the fish is yellow now", "")
    assert len(hands._inputs.clicks) == 1
    assert paper.image.getpixel(BODY) == YELLOW
    assert paper.image.getpixel(EYE) == paper.image.getpixel((20, 20)) == (255, 255, 255)


def test_water_ends_at_its_line_although_that_stops_short_of_the_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, ON_WAVE, Judge(0.97))
    outcome = fill(hands, "the water", "blue")
    assert outcome.status == "ok" and "2 lines" in outcome.note and "spread" not in outcome.note
    assert paper.image.getpixel((450, 30)) == (255, 255, 255)
    assert paper.image.getpixel((5, 690)) == paper.image.getpixel((895, 690)) == BLUE
    assert hands._uia.colour == "Turquoise"
    assert hands._inputs.clicks[0].y > 110
    assert paper.image.getpixel(BODY) == (255, 255, 255)


def test_nothing_is_said_about_an_open_background(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, _paper = painter(monkeypatch, Point(800, 600), Judge(0.9))
    assert fill(hands, "the background", "blue").note == ""


@pytest.mark.parametrize(
    ("judge", "ribbon", "says"),
    [
        (Judge(0.1), Ribbon(), "could not find"),
        (Judge(0.9), Ribbon(takes=False), "did not take the colour"),
        (Judge(0.9), Ribbon(bucket="Shape fill"), "could not find the Fill tool"),
    ],
)
def test_the_drawing_is_not_touched_when_something_is_wrong(monkeypatch, judge, ribbon, says: str) -> None:
    hands, paper = painter(monkeypatch, BODY, judge, ribbon)
    outcome = fill(hands, "the fish")
    assert outcome.status == "failed" and says in outcome.text
    assert hands._inputs.clicks == [] and paper.image.tobytes() == fish().tobytes()


def test_a_colour_that_is_not_in_paint_fills_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, _paper = painter(monkeypatch, BODY, Judge(0.9))
    assert "could not find the colour purple" in fill(hands, "the fish", "purple").text
    assert hands._inputs.clicks == []


def test_a_fill_that_shows_nothing_is_not_called_done(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.9))
    paper.click = lambda _point: None
    assert fill(hands, "the fish").status == "failed"


def test_fill_outside_paint_and_on_a_blocked_window_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, _paper = painter(monkeypatch, BODY, Judge(0.9))
    call = Call("fill", {"what": "the fish", "colour": "yellow"})
    other = hands.perform(call, snapshot(active=window("Notes", "notepad.exe")), "")
    assert other.status == "failed" and "only in Paint" in other.text
    blocked = window("My bank - Paint", "mspaint.exe")
    hands._policy = Policy("color the fish yellow", ("bank",))
    assert hands.perform(call, snapshot(active=blocked), "").refused
    assert hands._inputs.clicks == []


def test_every_colour_has_a_swatch() -> None:
    assert set(desktop._FILL_SWATCHES) == set(FILL_COLOURS)
    assert "fill(" in tips.tip_for("mspaint.exe") and "Undo" in tips.tip_for("mspaint.exe")
    assert set(TOOLS["fill"].args) == {"what", "colour"}


@pytest.mark.parametrize("number", [2, 9])
def test_colouring_by_hand_is_pointed_to_fill_twice(monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    hands, _paper = painter(monkeypatch, BODY, Judge(0.98))
    seen = snapshot(*Ribbon().snapshot(0, [], "")[0], active=PAINT)
    hands._recheck = lambda chosen, _seen, **_more: chosen
    chosen = next(e for e in seen.elements if e.id == number)
    goal = "Paint the fish yellow and close the gaps"
    first = hands.perform(Call("click", {"element": number, "kind": "left"}), seen, goal)
    assert first.status == "failed" and "fill(what, colour)" in first.text
    assert hands._inputs.clicks == []
    assert hands._fill_is_meant(chosen, PAINT, goal)
    assert not hands._fill_is_meant(chosen, PAINT, goal)
    assert hands._fill_is_meant(chosen, PAINT, "color the roof red")


@pytest.mark.parametrize(
    ("goal", "exe"),
    [
        ("draw a line with the brush in yellow", "mspaint.exe"),
        ("click the fill button", "mspaint.exe"),
        ("select the yellow colour", "mspaint.exe"),
        ("save the picture", "mspaint.exe"),
        ("paint the fish yellow", "other.exe"),
    ],
)
def test_other_clicks_on_the_ribbon_go_through(monkeypatch: pytest.MonkeyPatch, goal: str, exe: str) -> None:
    hands, _paper = painter(monkeypatch, BODY)
    for chosen in Ribbon().snapshot(0, [], "")[0]:
        assert not hands._fill_is_meant(chosen, window("Untitled", exe), goal)


# --- open outlines and attached parts ---------------------------------------------------------------------------------

WHITE = (255, 255, 255)
CORNER = (20, 650)


def rubbed(paper: Paper, *boxes: tuple[int, int, int, int]) -> None:
    """Rub gaps into the drawing."""
    for box in boxes:
        ImageDraw.Draw(paper.image).rectangle(box, fill="white")


@pytest.mark.parametrize(
    "gaps",
    [
        [(440, 540, 446, 560)],
        [(400, 530, 500, 560)],
        [(195, 360, 215, 440)],
        [(440, 540, 446, 560), (195, 380, 215, 420), (600, 240, 640, 310)],
    ],
)
def test_gaps_in_the_outline_are_closed_first(monkeypatch: pytest.MonkeyPatch, gaps) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98))
    rubbed(paper, *gaps)
    outcome = fill(hands, "the fish")
    assert outcome.status == "ok" and f"{len(gaps)} line" in outcome.note
    assert hands._inputs.events.count(("input", "line")) == len(gaps)
    assert paper.image.getpixel(BODY) == YELLOW
    assert paper.image.getpixel(CORNER) == paper.image.getpixel(EYE) == WHITE


def test_an_outline_that_is_mostly_missing_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, Point(450, 620), Judge(0.98))
    paper.image = Image.new("RGB", (900, 700), "white")
    ImageDraw.Draw(paper.image).line((200, 300, 700, 300), fill=BLUE, width=2)
    before = paper.image.tobytes()
    outcome = fill(hands, "the fish")
    assert outcome.status == "failed" and "is open" in outcome.text
    assert paper.image.tobytes() == before and hands._inputs.events == []


def test_nothing_is_drawn_when_the_second_look_says_no(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.1))
    rubbed(paper, (400, 530, 500, 560))
    before = paper.image.tobytes()
    assert fill(hands, "the dog").status == "failed"
    assert paper.image.tobytes() == before


def test_nothing_is_dragged_without_a_pen(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98), Ribbon(pens=False))
    rubbed(paper, (400, 530, 500, 560))
    assert "find a pen" in fill(hands, "the fish").text
    assert hands._inputs.events == []


def test_lines_that_do_not_help_are_taken_back(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98))
    rubbed(paper, (400, 530, 500, 560))
    before = paper.image.tobytes()
    draw = paper.line
    # The pen skips: only the first half of the line appears.
    paper.line = lambda points: draw((points[0], Point(*(sum(axis) // 2 for axis in zip(*points, strict=True)))))
    outcome = fill(hands, "the fish")
    assert outcome.status == "failed" and "took them back" in outcome.text
    assert paper.image.tobytes() == before


def test_colour_that_runs_out_is_taken_back(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98))
    before = paper.image.tobytes()

    def leak(_point: Point) -> None:
        paper.history.append(paper.image.copy())
        paper.image = Image.new("RGB", (900, 700), YELLOW)

    paper.click = leak
    outcome = fill(hands, "the fish")
    assert outcome.status == "failed" and "ran out" in outcome.text
    assert paper.image.tobytes() == before


FIN = Point(450, 215)


def finned(paper: Paper) -> None:
    ImageDraw.Draw(paper.image).polygon([(400, 253), (450, 170), (500, 253)], outline=BLUE, width=2)


@pytest.mark.parametrize(("score", "colour"), [(0.89, YELLOW), (0.71, WHITE), (0.004, WHITE)])
def test_an_attached_part_is_coloured_only_on_a_clear_yes(monkeypatch, score: float, colour) -> None:
    hands, paper = painter(monkeypatch, BODY, Judge(0.98, score))
    finned(paper)
    outcome = fill(hands, "the fish")
    assert outcome.status == "ok" and ("attached" in outcome.note) == (colour == YELLOW)
    assert paper.image.getpixel(BODY) == YELLOW and paper.image.getpixel(FIN) == colour
    assert paper.image.getpixel(EYE) == paper.image.getpixel(CORNER) == WHITE


def test_without_a_second_look_no_part_is_added(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, BODY)
    finned(paper)
    assert fill(hands, "the fish").status == "ok"
    assert paper.image.getpixel(FIN) == WHITE


def test_starting_at_the_fin_reaches_the_body_but_not_the_eye() -> None:
    paper = Paper(Ribbon())
    finned(paper)
    start = area_at(paper.image, SHEET, FIN)
    assert start is not None
    assert any(part.mask[BODY.y, BODY.x] for part in parts_beside(paper.image, SHEET, start))
    assert not any(part.mask[EYE.y, EYE.x] for part in parts_beside(paper.image, SHEET, start))


def test_water_and_sky_take_the_same_line(monkeypatch: pytest.MonkeyPatch) -> None:
    hands, paper = painter(monkeypatch, ON_WAVE, Judge(0.97))
    assert fill(hands, "the sky", "blue").status == "ok"
    assert paper.image.getpixel((450, 30)) == BLUE and paper.image.getpixel((450, 200)) == WHITE


@pytest.mark.parametrize("margin", [(31, 31, 31), (240, 243, 249)])
@pytest.mark.parametrize("painted", [False, True])
def test_the_whole_sheet_is_found_even_when_it_is_coloured(margin, painted: bool) -> None:
    screen = Image.new("RGB", (1200, 1000), margin)
    sheet = fish()
    if painted:
        ImageDraw.floodfill(sheet, CORNER, BLUE)
    screen.paste(sheet, (150, 200))
    found = screens.find_sheet(screen, Rect(100, 50, 1300, 1050), 230)
    assert found == Rect(253, 253, 1147, 947)


def test_a_sheet_without_a_margin_is_not_guessed() -> None:
    assert screens.find_sheet(Image.new("RGB", (1200, 1000), "white"), Rect(0, 0, 1200, 1000), 180) is None
    assert screens.find_sheet(Image.new("RGB", (50, 50), "white"), Rect(0, 0, 50, 50)) is None


# --- the second look of a sight click ---------------------------------------------------------------------------------


def sight(hands, what: str):
    return hands.perform(Call("click_by_sight", {"what": what}), snapshot(active=PAINT), "")


def test_the_blank_middle_of_a_large_thing_is_judged_with_the_whole_thing_in_view(monkeypatch) -> None:
    judge = Judge(0.29, 0.98)
    hands, _paper = painter(monkeypatch, BODY, judge)
    assert sight(hands, "the fish").status == "ok"
    assert judge.asked == 2 and hands._inputs.clicks == [BODY]


def test_a_second_no_still_stops_the_click(monkeypatch: pytest.MonkeyPatch) -> None:
    judge = Judge(0.29, 0.07)
    hands, _paper = painter(monkeypatch, BODY, judge)
    assert "could not find" in sight(hands, "the water").text
    assert judge.asked == 2 and hands._inputs.clicks == []


@pytest.mark.parametrize("at", [EYE._replace(x=286), Point(800, 600)])
def test_the_close_look_stands_where_it_shows_something_or_nothing_encloses_the_spot(monkeypatch, at: Point) -> None:
    judge = Judge(0.2, 0.99)
    hands, _paper = painter(monkeypatch, at, judge)
    assert sight(hands, "the eye").status == "failed"
    assert judge.asked == 1 and hands._inputs.clicks == []


def test_the_wide_view_covers_what_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screens, "capture", lambda region: fish().crop(region))
    view = screens.marked_view(BODY, Rect(200, 250, 700, 550), SHEET, [Rect(600, 300, 700, 500)])
    assert max(view.size) == 640
    factor = 640 / 740
    assert view.getpixel((round((650 - 80) * factor), round((400 - 130) * factor))) == (18, 18, 22)


# --- plain commands ---------------------------------------------------------------------------------------------------


def said(request: str, exe: str = "mspaint.exe"):
    seen = snapshot(element(), active=window("Untitled - Paint", exe))
    found = quick_call(request, seen, lambda _name: False)
    return found and (found.call.tool, found.call.args)


@pytest.mark.parametrize(
    ("request_words", "what", "colour"),
    [
        ("Color the fish yellow.", "the fish", "yellow"),
        ("please colour the fish in yellow", "the fish", "yellow"),
        ("fill the water with blue", "the water", "blue"),
        ("fill in the roof with dark red", "the roof", "dark red"),
        ("paint the door light blue", "the door", "light blue"),
        ("make the background grey", "the background", "gray"),
        ("color the fish with the color yellow", "the fish", "yellow"),
        ("I want the fish to be yellow", "the fish", "yellow"),
        ("I want the fish yellow", "the fish", "yellow"),
        ("I'd like the fish to be light blue", "the fish", "light blue"),
        ("the fish should be yellow", "the fish", "yellow"),
        ("turn the fish yellow", "the fish", "yellow"),
        ("paint the fish yellow and close the gaps", "the fish", "yellow"),
        ("paint the fish yellow, draw extra lines if they are needed", "the fish", "yellow"),
        ("I want you to color the fish yellow", "the fish", "yellow"),
    ],
)
def test_a_plain_colouring_command_needs_no_planner(request_words: str, what: str, colour: str) -> None:
    assert said(request_words) == ("fill", {"what": what, "colour": colour})


@pytest.mark.parametrize(
    "request_words",
    [
        "color the fish yellow and the water blue",
        "color the fish yellow, the water blue",
        "color the fish but not the eye yellow",
        "paint a car red",
        "draw a yellow fish",
        "color it yellow",
        "make the brush yellow",
        "color the fish yellow and draw a red boat",
        "color the fish yellow and draw lines if needed, then save it",
        "I want the text to be red",
        "the fish is yellow",
        "I want a yellow fish",
        "I want the fish to be yellow and big",
        "color the fish",
    ],
)
def test_anything_more_is_planned(request_words: str) -> None:
    assert said(request_words) is None


def test_colouring_elsewhere_is_planned() -> None:
    assert said("color the cell yellow", "excel.exe") is None


# --- the recorder in front --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hidden", "words", "expected"),
    [(True, "color the fish yellow", 2), (False, "color the fish yellow", 1), (True, "close the snipping tool", 1)],
)
def test_the_recorded_window_is_used_while_the_recorder_has_the_keyboard(monkeypatch, hidden, words, expected) -> None:
    recorder = window("Snipping Tool", "SnippingTool.exe", hwnd=1)
    listed = [recorder, window("Untitled - Paint", "mspaint.exe", hwnd=2)]
    monkeypatch.setattr(desktop.windows, "foreground", lambda _pids: 1)
    monkeypatch.setattr(desktop.win32, "capture_blocked", lambda _hwnd: hidden)
    hands = fake_desktop(Policy(words), Asker())
    _listed, active = hands._resolve_active(Snapshot.__new__(Snapshot), listed, None)  # layout is unused without scope
    assert active is not None and active.hwnd == expected
