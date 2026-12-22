"""Round 3, R17: one board of marks that expire on their own, and underline and line shapes.

The board rules are tested without a window: every mark ends by itself, adding a new mark never extends an older one,
the oldest of twelve goes first, recolouring keeps the original expiry, and only the six colours and five styles
exist. The overlay then paints a shared board offscreen in light and dark, and the application hands the same board
to every overlay it makes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from conftest import MAIN, TWO_SCREENS
from openskydive import marks
from openskydive.geometry import Monitor, Rect
from openskydive.marks import MAX_MARKS, Board

BOX = Rect(40, 40, 240, 140)
OTHER = Rect(40, 200, 240, 230)
THIRD = Rect(40, 260, 240, 340)


def _board(now: list[float]) -> Board:
    """A board whose clock the test moves by hand."""
    return Board(clock=lambda: now[0])


def _qt():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    return app


# --- the board -------------------------------------------------------------------------------------------------------


def test_new_mark_does_not_extend_old_mark() -> None:
    """A mark added later never buys an earlier one more time (round 3, R17)."""
    now = [0.0]
    board = _board(now)
    first = board.add(BOX, "box", "First", ttl=8.0)
    now[0] = 5.0
    second = board.add(Rect(50, 20, 70, 40), "circle", "Second", ttl=8.0)
    now[0] = 9.0  # first ended at 8.0, second at 13.0
    assert [mark.id for mark in board.items()] == [second]
    assert not board.remove(first)


def test_expire_drops_only_what_its_own_clock_ended() -> None:
    now = [0.0]
    board = _board(now)
    board.add(BOX, "box", ttl=5.0)
    live = board.add(Rect(50, 50, 90, 90), "circle", ttl=50.0)
    now[0] = 6.0
    board.expire()
    assert [mark.id for mark in board.items()] == [live]
    assert board.remove(live) is True


def test_the_oldest_mark_goes_when_the_board_is_full() -> None:
    now = [0.0]
    board = _board(now)
    ids = [board.add(Rect(index, 0, index + 10, 10), "box", f"m{index}") for index in range(MAX_MARKS + 3)]
    assert len(board.items()) == MAX_MARKS
    assert [mark.id for mark in board.items()] == ids[3:]
    assert board.remove(ids[0]) is False  # dropped the moment the board filled up
    assert board.remove(ids[-1]) is True


def test_recolouring_keeps_the_original_expiry() -> None:
    now = [0.0]
    board = _board(now)
    mark_id = board.add(BOX, "box", "Save", ttl=8.0, color="red")
    now[0] = 5.0
    board.recolor(mark_id, "green")
    assert [mark.color for mark in board.items()] == ["green"]
    now[0] = 9.0  # still ends at 8.0, not 13.0
    assert board.items() == ()


def test_recolouring_an_unknown_mark_changes_nothing() -> None:
    board = Board()
    board.recolor("missing", "green")
    assert board.items() == ()


def test_remove_invalid_and_clear_take_marks_away() -> None:
    now = [0.0]
    board = _board(now)
    board.add(BOX, "box", anchor_id=7)
    go = board.add(Rect(300, 300, 400, 400), "arrow", anchor_id=8)
    assert board.invalidate(7) is True
    assert [mark.id for mark in board.items()] == [go]
    assert board.invalidate(7) is False
    assert board.remove(go) is True
    assert board.remove(go) is False
    board.add(BOX, "line")
    board.clear()
    assert board.items() == ()


def test_only_the_known_styles_colours_and_positive_lifetimes_are_accepted() -> None:
    board = Board()
    with pytest.raises(ValueError, match="style"):
        board.add(BOX, "card")
    with pytest.raises(ValueError, match="color"):
        board.add(BOX, "box", color="orange")
    with pytest.raises(ValueError, match="ttl"):
        board.add(BOX, "box", ttl=0)
    with pytest.raises(ValueError, match="ttl"):
        board.add(BOX, "box", ttl=-1.0)
    with pytest.raises(ValueError, match="color"):
        board.recolor(board.add(BOX, "box"), "orange")


def test_every_style_and_colour_is_accepted() -> None:
    for style in marks.STYLES:
        for color in marks.COLORS:
            board = Board()
            mark_id = board.add(BOX, style, color=color)
            assert [mark.id for mark in board.items()] == [mark_id]


def test_a_label_is_one_clean_line() -> None:
    board = Board()
    board.add(BOX, "box", "  Save   here \n now ")
    assert board.items()[0].label == "Save here now"


# --- the overlay, offscreen ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_the_overlay_paints_box_underline_and_line_offscreen(theme_name: str) -> None:
    from openskydive.hud import AnnotationOverlay, palette_for

    qt = _qt()
    overlay = AnnotationOverlay(palette_for(theme_name))
    board = Board()
    overlay.set_board(board)
    overlay.add_annotation(BOX, "box", "Save", MAIN, milliseconds=60_000)
    overlay.add_annotation(OTHER, "underline", "under", MAIN, milliseconds=60_000)
    overlay.add_annotation(THIRD, "line", "", MAIN, milliseconds=60_000)
    qt.processEvents()
    assert overlay.isVisible()
    assert len(board.items()) == 3
    image = overlay.grab().toImage()
    assert not image.isNull()
    painted = sum(
        1 for y in range(0, image.height(), 3) for x in range(0, image.width(), 3) if image.pixelColor(x, y).alpha() > 0
    )
    assert painted >= 50, "the box, the underline and the line must be visible in light and dark"
    overlay.clear()
    assert not overlay.isVisible()
    assert board.items() == ()


def test_the_tick_hides_the_overlay_when_the_last_mark_ends() -> None:
    from openskydive.hud import AnnotationOverlay, palette_for

    _qt()
    now = [0.0]
    board = _board(now)
    overlay = AnnotationOverlay(palette_for("dark"))
    overlay.set_board(board)
    overlay.add_annotation(BOX, "box", "Save", MAIN, milliseconds=1_000)
    assert overlay.isVisible() and overlay._tick.isActive()
    now[0] = 0.5
    overlay._expire()
    assert overlay.isVisible(), "a mark that is still live keeps the overlay up"
    now[0] = 2.0
    overlay._expire()
    assert not overlay.isVisible()
    assert not overlay._tick.isActive()


def test_numbers_replace_the_marks_on_the_board() -> None:
    from openskydive.hud import AnnotationOverlay, palette_for

    _qt()
    overlay = AnnotationOverlay(palette_for("dark"))
    board = Board()
    overlay.set_board(board)
    overlay.add_annotation(BOX, "box", "Save", MAIN, milliseconds=60_000)
    assert board.items()
    overlay.show_numbers([(1, BOX)], MAIN)
    assert board.items() == ()
    overlay.clear()


def test_an_overlay_without_a_board_keeps_its_own() -> None:
    """A stand-alone overlay (tests, tools) still draws without the application's board (round 3, R17)."""
    from openskydive.hud import AnnotationOverlay, palette_for

    _qt()
    overlay = AnnotationOverlay(palette_for("dark"))
    overlay.add_annotation(BOX, "box", "Save", MAIN, milliseconds=60_000)
    assert overlay._board is not None
    assert len(overlay._board.items()) == 1
    overlay.clear()


# --- the application ------------------------------------------------------------------------------------------------


def test_the_application_gives_every_overlay_the_same_board() -> None:
    from openskydive.app import App
    from openskydive.hud import palette_for

    _qt()
    app = object.__new__(App)
    app._overlays = {}
    app._palette = palette_for("dark")
    first = app._overlay_on(MAIN)
    assert app._overlay_on(MAIN) is first
    assert first._board is app._mark_board()
    assert app._mark_board() is app._mark_board()
    left = Monitor("DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False)
    second = app._overlay_on(left)
    assert second is not first
    assert second._board is app._mark_board(), "one board for the whole application, not one per monitor"
    first.clear()
    second.clear()


def test_clearing_the_overlays_empties_the_shared_board() -> None:
    from openskydive.app import App
    from openskydive.hud import palette_for

    _qt()
    app = object.__new__(App)
    app._overlays = {}
    app._palette = palette_for("dark")
    app.session = SimpleNamespace(recent=SimpleNamespace(hide=lambda: None))  # type: ignore[assignment]
    overlay = app._overlay_on(MAIN)
    overlay.add_annotation(BOX, "box", "Save", MAIN, milliseconds=60_000)
    assert app._mark_board().items()
    app._clear_overlays()
    assert app._mark_board().items() == ()
    assert not overlay.isVisible()


def test_annotate_maps_every_style_onto_the_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import app as app_module
    from openskydive.app import App

    app = object.__new__(App)
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda run: run()))  # type: ignore[assignment]
    seen: list[str] = []
    overlay = SimpleNamespace(add_annotation=lambda _rect, style, _label, _monitor, _ms: seen.append(style))
    app._overlay_on = lambda _monitor: overlay  # type: ignore[method-assign]
    monkeypatch.setattr(app_module, "screens", SimpleNamespace(read_layout=lambda: TWO_SCREENS))
    for style in ("circle", "arrow", "underline", "line", "box", "triangle"):
        app.annotate(BOX, style, "x")
    assert seen == ["circle", "arrow", "underline", "line", "box", "box"]
