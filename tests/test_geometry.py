"""Coordinate maths, checked against this laptop's real layout and against harder ones."""

import itertools

import pytest

from openskydive.geometry import Layout, Monitor, Point, Rect, View

MAIN = Monitor("\\\\.\\DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True)
LEFT = Monitor("\\\\.\\DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False)
REAL = Layout((LEFT, MAIN))
# A monitor above the primary plus a portrait one to the right, with a gap nobody owns.
ODD = Layout(
    (
        MAIN,
        Monitor("\\\\.\\DISPLAY2", Rect(300, -1440, 2860, 0), Rect(300, -1440, 2860, 0), 1.25, False),
        Monitor("\\\\.\\DISPLAY3", Rect(2560, 200, 3640, 2120), Rect(2560, 200, 3640, 2120), 1.0, False),
    )
)


def test_virtual_bounds_include_negative_origin():
    assert REAL.bounds == Rect(-1920, 0, 2560, 1600)
    assert ODD.bounds == Rect(0, -1440, 3640, 2120)


def test_screen_names_describe_positions():
    assert REAL.name_of(LEFT) == "left"
    assert REAL.name_of(MAIN) == "main"
    assert [ODD.name_of(m) for m in ODD.monitors] == ["main", "above", "right"]


@pytest.mark.parametrize("word", ["left", "Left", "the left screen", "external", "second", "other"])
def test_find_screen_by_spoken_name_left(word):
    assert REAL.find(word) is LEFT


@pytest.mark.parametrize("word", ["main", "laptop", "primary", "the laptop screen", "right"])
def test_find_screen_by_spoken_name_main(word):
    # "right" is the main screen here: it is the right-hand one of two.
    assert REAL.find(word) is MAIN


def test_find_unknown_screen_returns_none():
    assert REAL.find("upstairs") is None


def test_point_in_dead_area_belongs_to_no_monitor():
    # Below the shorter left monitor but inside the virtual desktop's bounding box.
    assert REAL.monitor_at(Point(-500, 1300)) is None
    assert REAL.monitor_at(Point(-500, 1079)) is LEFT
    assert REAL.monitor_at(Point(0, 0)) is MAIN
    assert REAL.monitor_at(Point(-1, 0)) is LEFT


def test_maximized_window_belongs_to_the_monitor_it_covers():
    # Measured: a maximized window overhangs by 8 px into the neighbouring monitor.
    assert REAL.monitor_of(Rect(-1928, -8, 8, 1040)) is LEFT


def test_monitor_of_offscreen_rect_is_none():
    assert REAL.monitor_of(Rect(-32000, -32000, -31840, -31972)) is None  # where Windows parks minimized windows


def test_click_point_is_clipped_to_the_monitor():
    assert REAL.click_point(Rect(-1928, -8, 8, 1040)) == Point(-960, 520)


def test_click_point_of_rect_across_the_seam_uses_the_larger_part():
    point = REAL.click_point(Rect(-100, 100, 900, 200))
    assert point == Point(450, 150)
    assert REAL.monitor_at(point) is MAIN


def test_click_point_in_dead_area_is_none():
    assert REAL.click_point(Rect(-800, 1200, -700, 1250)) is None
    assert REAL.click_point(Rect(10, 10, 10, 10)) is None


@pytest.mark.parametrize("layout", [REAL, ODD])
def test_absolute_coordinates_round_trip_within_one_pixel(layout):
    vw, vh = layout.bounds.width, layout.bounds.height
    for m in layout.monitors:
        r = m.rect
        xs = (r.left, r.left + 1, (r.left + r.right) // 2, r.right - 1)
        ys = (r.top, r.top + 1, (r.top + r.bottom) // 2, r.bottom - 1)
        for x, y in itertools.product(xs, ys):
            nx, ny = layout.to_absolute(Point(x, y))
            assert 0 <= nx <= 65535
            assert 0 <= ny <= 65535
            # How Windows maps normalised values back to pixels over the virtual desktop.
            assert nx * vw // 65536 + layout.bounds.left == x
            assert ny * vh // 65536 + layout.bounds.top == y


def test_view_maps_model_output_to_the_desktop():
    view = View(region=LEFT.rect, image_width=1920, image_height=1080)
    assert view.to_desktop(0, 0) == Point(-1920, 0)
    assert view.to_desktop(500, 500) == Point(-960, 540)
    assert view.to_desktop(1000, 1000) == Point(-1, 1079)  # clamped to the last pixel, not the next monitor


def test_view_undoes_downscaling():
    # The 2560x1600 panel sent to a model as 1280x800 must still map to panel pixels.
    view = View(region=MAIN.rect, image_width=1280, image_height=800)
    assert view.to_desktop(500, 250) == Point(1280, 400)


def test_zoom_region_stays_on_the_monitor():
    region = LEFT.rect.around(Point(-5, 1075), 640, 400)
    assert region == Rect(-640, 680, 0, 1080)
    assert LEFT.rect.around(Point(-960, 540), 5000, 5000) == LEFT.rect


def test_rect_to_image_pixels_inverts_the_view():
    view = View(region=Rect(-640, 680, 0, 1080), image_width=1280, image_height=800)
    assert view.to_image(Point(-320, 880)) == (640, 400)


def test_rect_basics():
    r = Rect(0, 0, 10, 20)
    assert (r.width, r.height, r.area) == (10, 20, 200)
    assert r.contains(Point(9, 19))
    assert not r.contains(Point(10, 19))
    assert Rect(5, 5, 1, 1).area == 0
    assert r.intersect(Rect(20, 20, 30, 30)).area == 0


def test_probe_points_start_in_the_middle_and_stay_inside():
    for rect in (Rect(0, 0, 100, 30), Rect(-1920, 5, -1919, 6), Rect(-50, -50, 50, 50)):
        points = rect.probe_points()
        assert points[0] == Point(rect.left + rect.width // 2, rect.top + rect.height // 2)
        assert all(rect.contains(p) for p in points)
