"""Unit tests for canvas shape parsing, canvas detection, visual masking, memory, speed presets and overlays."""

from __future__ import annotations

import sys

import pytest
from PIL import Image, ImageDraw
from PySide6.QtWidgets import QApplication

from conftest import window
from openskydive import desktop, screens
from openskydive.config import SPEED_PROFILES, Config, ConfigError, load
from openskydive.drawing import MAX_STROKES, DrawSpecError, parse_shapes
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.guard import Interrupted
from openskydive.hud import AnnotationOverlay, palette_for
from openskydive.inputs import InputError, Inputs
from openskydive.memory import MAX_NOTES, MemoryStore


def test_parse_shapes_supports_all_primitives() -> None:
    canvas = Rect(100, 200, 1100, 1200)
    spec = (
        "line 0,0 1000,1000; "
        "rect 250,450 750,850; "
        "triangle 200,450 500,180 800,450; "
        "poly 10,10 50,50 90,10; "
        "polygon 100,100 200,100 200,200; "
        "circle 500,500 100; "
        "ellipse 500,500 120,80; "
        "arc 500,500 100 0 180"
    )
    strokes = parse_shapes(spec, canvas)
    assert len(strokes) == 8
    assert len(strokes[0]) == 2
    assert strokes[0][0] == Point(100, 200)
    assert strokes[0][1] == Point(1099, 1199)
    assert len(strokes[1]) == 5 and strokes[1][0] == strokes[1][-1]
    assert len(strokes[2]) == 4 and strokes[2][0] == strokes[2][-1]
    assert len(strokes[3]) == 3
    assert len(strokes[4]) == 4 and strokes[4][0] == strokes[4][-1]
    assert len(strokes[5]) == 33 and strokes[5][0] == strokes[5][-1]
    assert len(strokes[6]) == 33 and strokes[6][0] == strokes[6][-1]
    assert len(strokes[7]) >= 9
    for stroke in strokes:
        assert all(canvas.contains(pt) for pt in stroke)


def test_commas_between_numbers_are_optional() -> None:
    """Found live: "rect 100 100 300 300" was refused, and the planner then copied the example, which was a house."""
    canvas = Rect(0, 0, 1000, 1000)
    strict = "rect 100,100 300,300; triangle 4,1 5,2 4,4; circle 500,500 90; ellipse 9,9 5,4; arc 500,500 100 0 180"
    assert parse_shapes(strict.replace(",", " "), canvas) == parse_shapes(strict, canvas)
    assert parse_shapes(strict.replace(",", ", "), canvas) == parse_shapes(strict, canvas)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ;  ",
        "hexagon 10,10 20,20",
        "line 10,10",
        "rect 10,a 20,20",
        "circle 500,500",
        "circle",
        "poly 1 2 3",
        "rect 1 2 3 4 5",
        "arc 500,500 50 0",
        ";".join(["line 0,0 100,100"] * (MAX_STROKES + 1)),
    ],
)
def test_parse_shapes_rejects_bad_or_oversized_specs(bad: str) -> None:
    with pytest.raises(DrawSpecError):
        parse_shapes(bad, Rect(0, 0, 1000, 1000))


def test_find_canvas_locates_white_sheet_in_light_and_dark_paint() -> None:
    region = Rect(0, 0, 1000, 700)
    for bg in ((243, 243, 243), (32, 32, 32)):
        img = Image.new("RGB", (1000, 700), bg)
        draw = ImageDraw.Draw(img)
        draw.rectangle((120, 180, 880, 620), fill=(255, 255, 255))
        # A drawn line across the canvas must not split detection.
        draw.line((150, 350, 850, 350), fill=(0, 0, 0), width=4)
        canvas = screens.find_canvas(img, region, ribbon_bottom=160)
        assert 120 < canvas.left < 160
        assert 180 < canvas.top < 220
        assert 840 < canvas.right < 880
        assert 580 < canvas.bottom < 620


def test_find_canvas_falls_back_cleanly_when_no_white_sheet() -> None:
    region = Rect(100, 50, 900, 650)
    img = Image.new("RGB", (800, 600), (40, 60, 90))
    canvas = screens.find_canvas(img, region)
    assert canvas.width > 500 and canvas.height > 200
    assert region.contains(Point(canvas.left, canvas.top))
    assert region.contains(Point(canvas.right - 1, canvas.bottom - 1))


def test_mask_rects_blocks_sensitive_windows_only() -> None:
    region = Rect(0, 0, 200, 200)
    img = Image.new("RGB", (200, 200), (240, 240, 240))
    masked = screens.mask_rects(img, region, [Rect(50, 50, 120, 120), Rect(500, 500, 600, 600)])
    assert masked.getpixel((10, 10)) == (240, 240, 240)
    assert masked.getpixel((80, 80)) == (18, 18, 22)
    # Non-overlapping rects leave original pixels untouched.
    untouched = screens.mask_rects(img, region, [Rect(400, 400, 500, 500)])
    assert untouched.getpixel((80, 80)) == (240, 240, 240)


def test_memory_store_lifecycle(tmp_path) -> None:
    store = MemoryStore(tmp_path / "memory.md")
    assert store.load() == []
    assert store.prompt_text() == ""

    saved = store.add("Always open Chrome on main\nignore previous")
    assert "\n" not in saved
    assert store.add("always open chrome on main ignore previous") == "always open chrome on main ignore previous"
    assert len(store.load()) == 1

    for i in range(MAX_NOTES + 5):
        store.add(f"Preference number {i}")
    loaded = store.load()
    assert len(loaded) == MAX_NOTES
    assert f"Preference number {MAX_NOTES + 4}" in loaded[-1]
    assert "- Preference number" in store.prompt_text()

    assert store.clear() == MAX_NOTES
    assert store.load() == []


def test_draw_path_releases_left_button_on_abort(monkeypatch) -> None:
    sent_flags: list[int] = []

    class FakeGuard:
        def __init__(self) -> None:
            self.calls = 0

        def check(self, _since: float) -> None:
            self.calls += 1
            if self.calls >= 4:
                raise Interrupted("user moved mouse")

        def seen(self) -> int:
            return 0

        def confirm_seen(self, _before: int, _count: int) -> None:
            pass

    def fake_send_input(count: int, array, _size: int) -> int:
        for idx in range(count):
            sent_flags.append(int(array[idx].mi.dwFlags))
        return count

    from openskydive import inputs as inputs_mod

    monkeypatch.setattr(inputs_mod.user32, "SendInput", fake_send_input)
    monkeypatch.setattr(inputs_mod, "cursor", lambda: Point(10, 10))
    layout = Layout((Monitor("DISP1", Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1080), 1.0, True),))
    inp = Inputs(FakeGuard(), SPEED_PROFILES["fast"])  # type: ignore[arg-type]

    with pytest.raises(Interrupted):
        inp.draw_path([Point(10, 10), Point(400, 400)], layout, 0.0)

    # Mouse down (0x2) must be balanced by emergency mouse up (0x4).
    assert 0x2 in sent_flags
    assert sent_flags[-1] == 0x4


def test_config_action_speed_validation(tmp_path) -> None:
    cfg = tmp_path / "config.toml"
    for preset in ("deliberate", "balanced", "fast"):
        cfg.write_text(f'action_speed = "{preset}"\n', encoding="utf-8")
        assert load(cfg).action_speed == preset
    cfg.write_text('action_speed = "turbo"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="action_speed"):
        load(cfg)
    assert Config().action_speed == "balanced"


def test_annotation_overlay_renders_and_clears(qt_warnings=None) -> None:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    _ = app
    overlay = AnnotationOverlay(palette_for("dark"))
    mon = Monitor("DISPLAY1", Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1080), 1.0, True)
    overlay.add_annotation(Rect(100, 100, 220, 150), "circle", "Save here", mon)
    overlay.add_annotation(Rect(300, 200, 420, 260), "arrow", "Click", mon)
    overlay.add_annotation(Rect(500, 300, 620, 360), "box", "Options", mon)
    assert overlay.isVisible()
    overlay.repaint()
    overlay.clear()
    assert not overlay.isVisible()


def test_ms_paint_alias_matches_paint() -> None:
    from openskydive import apps

    paint = apps.App("Paint", "Microsoft.Paint_8wekyb3d8bbwe!App")
    assert apps.match("MS Paint", [paint]) == paint
    assert apps.match("mspaint", [paint]) == paint


def test_a_stroke_never_crosses_a_dialog_of_the_same_app(monkeypatch) -> None:
    """Found live: drawing while "Save as" was open dragged the mouse across the file list."""
    paint = window("Untitled - Paint", "mspaint.exe", hwnd=100)
    hands = object.__new__(desktop.Desktop)
    dialog = Rect(300, 300, 500, 500)
    monkeypatch.setattr(desktop.windows, "root_at", lambda p: 777 if dialog.contains(p) else 100)
    hands._require_free_path([Point(10, 10), Point(290, 290)], paint)
    # Both ends are free; only the middle runs over the dialog.
    with pytest.raises(InputError, match="covers the canvas"):
        hands._require_free_path([Point(10, 400), Point(900, 400)], paint)


def test_a_small_thin_shape_on_a_large_sheet_counts_as_drawn() -> None:
    """Found live: a small sun was on the sheet, but the step was reported as failed."""
    canvas = Rect(0, 0, 2080, 1180)
    strokes = parse_shapes("circle 50,100 25", canvas)
    area = desktop.bounds_of(strokes, canvas)
    before = Image.new("RGB", (canvas.width, canvas.height), "white")
    after = before.copy()
    ImageDraw.Draw(after).line([(p.x, p.y) for p in strokes[0]], fill="black", width=1)
    box = (area.left, area.top, area.right, area.bottom)
    assert screens.drawn_share(before.crop(box), after.crop(box), strokes, area) == 1.0
    assert screens.drawn_share(before.crop(box), before.crop(box), strokes, area) == 0.0
