"""Watch and click (CR63): keep clicking one target that moves inside an area, or a control that stays put.

Area mode finds the target once by the vision model, inside a region the planner named in the active window's 0..1000
coordinates, then finds it again on every round by its colour and size alone. A click is made only inside the region,
and only while the window around the area has not changed like a dialog or another page, nothing has come over the area,
and the person is still with us. Control mode re-finds one control by name and clicks it only while it stays in place.

The loops return :class:`LoopResult` and raise nothing on an ordinary stop; ``Desktop`` turns them into ``Outcome`` s.
Entry points: :func:`parse_region`, :func:`region_rect`, :class:`Grid`, :func:`grid`, :func:`outside`, :func:`over`,
:func:`colour_at`, :func:`blobs_in`, :class:`LoopResult`, :func:`run_area_loop`, :func:`run_control_loop`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

from openskydive.geometry import Point, Rect
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.repeat import LoopApprover, find_target, normalise_control_name
from openskydive.state import clean
from openskydive.tools import Call

MIN_REGION_PX = 40
MAX_AREA_SECONDS = 120.0
MAX_AREA_CLICKS = 1000
MIN_GAP_S = 0.15
MISS_INTERVAL_S = 0.4
MOVED_PX = 6

# Colour and size tolerance for finding the target again, and the default box around the first point.
COLOUR_TOLERANCE = 28
DEFAULT_BOX_PX = 24
SIZE_LO, SIZE_HI = 0.5, 1.6
MIN_BOX_PX = 6
INSET_PX = 4

# Region guard, after the competitor's region_guard.py: 32 px blocks, greyscale mean difference.
BLOCK = 32
DIFFERS = 26.0
MARGIN = 8
OUTSIDE_SHARE = 0.10
OUTSIDE_SPAN = 0.25
INSIDE_SHARE = 0.30


# --- arguments --------------------------------------------------------------------------------------------------------


def parse_region(text: str) -> tuple[float, float, float, float]:
    """Return ``left, top, right, bottom`` in 0..1000 from ``text``.

    Raises:
        ValueError: when there are not four numbers, out of 0..1000, or left/right or top/bottom in the wrong order.
    """
    parts = [part.strip() for part in re.split(r"[,;]", text) if part.strip()]
    if len(parts) != 4:
        raise ValueError("region must be four numbers: left,top,right,bottom in 0..1000 of the window")
    try:
        left, top, right, bottom = (float(part) for part in parts)
    except ValueError as exc:
        raise ValueError("region must be four numbers: left,top,right,bottom in 0..1000 of the window") from exc
    for value in (left, top, right, bottom):
        if not 0.0 <= value <= 1000.0:
            raise ValueError("region numbers must be between 0 and 1000")
    if left >= right or top >= bottom:
        raise ValueError("region left must be smaller than right, and top smaller than bottom")
    return left, top, right, bottom


def region_rect(window: Rect, parts: tuple[float, float, float, float]) -> Rect:
    """Return the screen rectangle for ``parts`` (0..1000 of the window) inside ``window``."""
    left, top, right, bottom = parts
    return Rect(
        round(window.left + window.width * left / 1000),
        round(window.top + window.height * top / 1000),
        round(window.left + window.width * right / 1000),
        round(window.top + window.height * bottom / 1000),
    )


# --- region guard -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Grid:
    """A picture as greyscale block means of ``BLOCK`` px."""

    columns: int
    rows: int
    means: tuple[float, ...]


def grid(image: Image.Image) -> Grid:
    """Reduce ``image`` to a :class:`Grid` of ``BLOCK`` x ``BLOCK`` blocks."""
    grey = np.asarray(image.convert("L"), dtype=np.float32)
    rows, columns = grey.shape[0] // BLOCK, grey.shape[1] // BLOCK
    if rows == 0 or columns == 0:
        return Grid(0, 0, ())
    means = grey[: rows * BLOCK, : columns * BLOCK].reshape(rows, BLOCK, columns, BLOCK).mean(axis=(1, 3))
    return Grid(columns, rows, tuple(float(value) for value in means.reshape(-1)))


def _changed(before: Grid, after: Grid) -> set[tuple[int, int]] | None:
    if (before.columns, before.rows) != (after.columns, after.rows) or not before.columns:
        return None
    return {
        (i % before.columns, i // before.columns)
        for i, (a, b) in enumerate(zip(before.means, after.means, strict=True))
        if abs(a - b) > DIFFERS
    }


def _blocks(area: Rect, columns: int, rows: int, margin: int = 0) -> set[tuple[int, int]]:
    left = max(0, (area.left - margin) // BLOCK)
    top = max(0, (area.top - margin) // BLOCK)
    right = min(columns, (area.right + margin - 1) // BLOCK + 1)
    bottom = min(rows, (area.bottom + margin - 1) // BLOCK + 1)
    return {(c, r) for c in range(left, right) for r in range(top, bottom)}


def _patches(cells: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
    left, found = set(cells), []
    while left:
        start = left.pop()
        patch, todo = {start}, [start]
        while todo:
            c, r = todo.pop()
            for neighbour in ((c + 1, r), (c - 1, r), (c, r + 1), (c, r - 1)):
                if neighbour in left:
                    left.discard(neighbour)
                    patch.add(neighbour)
                    todo.append(neighbour)
        found.append(patch)
    return found


def outside(reference: Grid, now: Grid, area: Rect) -> str | None:
    """Why the window around ``area`` (window-picture px) is no longer the one agreed to, or ``None``."""
    changed = _changed(reference, now)
    if changed is None:
        return "the window changed size"
    inner = _blocks(area, now.columns, now.rows, MARGIN)
    out = {(c, r) for c in range(now.columns) for r in range(now.rows)} - inner
    moved = changed & out
    if not out:
        return None
    if len(moved) > OUTSIDE_SHARE * len(out):
        return f"{len(moved)} of {len(out)} parts of the window around the area changed (a dialog or another page)"
    for patch in _patches(moved):
        span_x = max(c for c, _ in patch) - min(c for c, _ in patch) + 1
        span_y = max(r for _, r in patch) - min(r for _, r in patch) + 1
        if span_x > OUTSIDE_SPAN * now.columns or span_y > OUTSIDE_SPAN * now.rows:
            return "something wide or tall appeared around the area (a dialog, a bar or another page)"
    return None


def over(before: Grid, now: Grid, area: Rect) -> str | None:
    """Why something seems to have come over ``area`` (window-picture px) since the picture before, or ``None``."""
    changed = _changed(before, now)
    if changed is None:
        return "the window changed size"
    inner = _blocks(area, now.columns, now.rows)
    if not inner:
        return None
    for patch in _patches(changed & inner):
        if len(patch) > INSIDE_SHARE * len(inner):
            return "something appeared over the area (a message or another window)"
    return None


# --- colour and blobs -------------------------------------------------------------------------------------------------


def colour_at(image: Image.Image, local: Point, half: int = 8) -> tuple[int, int, int]:
    """Mean RGB of the square of half-size ``half`` around ``local`` (picture coordinates, origin included)."""
    array = np.asarray(image.convert("RGB"), dtype=np.float32)
    height, width = array.shape[:2]
    x0, y0 = max(0, min(width, local.x - half)), max(0, min(height, local.y - half))
    x1, y1 = max(x0 + 1, min(width, local.x + half)), max(y0 + 1, min(height, local.y + half))
    x1, y1 = min(width, x1), min(height, y1)
    patch = array[y0:y1, x0:x1]
    return tuple(int(round(float(v))) for v in patch.mean(axis=(0, 1))[:3])  # type: ignore[return-value]


def _runs_of(row: np.ndarray) -> list[tuple[int, int]]:
    """Return the ``[start, end)`` runs of True in one boolean row."""
    padded = np.concatenate(([False], row, [False]))
    diff = np.diff(padded.astype(np.int8))
    starts = np.flatnonzero(diff == 1).tolist()
    ends = np.flatnonzero(diff == -1).tolist()
    return list(zip(starts, ends, strict=True))


def blobs_in(
    image: Image.Image,
    colour: tuple[int, int, int],
    size: tuple[int, int],
    origin: Point,
    *,
    tolerance: int = COLOUR_TOLERANCE,
    inside: Rect | None = None,
) -> list[Rect]:
    """Return screen rectangles of blobs of ``colour`` sized like ``size`` in ``image`` (whose top-left is ``origin``).

    ``inside`` (screen pixels), when given, keeps only blobs whose centre lies inside it.
    """
    array = np.asarray(image.convert("RGB"), dtype=np.int16)
    delta = np.abs(array - np.asarray(colour, dtype=np.int16))
    mask = (delta <= tolerance).all(axis=2)
    boxes = _components(mask)
    w, h = size
    found: list[Rect] = []
    for x0, y0, x1, y1 in boxes:
        bw, bh = x1 - x0, y1 - y0
        if bw < MIN_BOX_PX or bh < MIN_BOX_PX:
            continue
        if not (SIZE_LO * w <= bw <= SIZE_HI * w and SIZE_LO * h <= bh <= SIZE_HI * h):
            continue
        rect = Rect(origin.x + x0, origin.y + y0, origin.x + x1, origin.y + y1)
        if inside is not None and not inside.contains(rect.center):
            continue
        found.append(rect)
    return found


def _components(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Bounding boxes of 8-connected components of a boolean mask, with run-length labelling."""
    runs: list[tuple[int, int, int]] = []  # (y, x0, x1)
    parent: list[int] = []

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    previous: list[int] = []
    for y in range(mask.shape[0]):
        row_indices: list[int] = []
        for x0, x1 in _runs_of(mask[y]):
            idx = len(parent)
            parent.append(idx)
            runs.append((y, x0, x1))
            row_indices.append(idx)
        for idx in row_indices:
            _, x0, x1 = runs[idx]
            for prev_idx in previous:
                _, px0, px1 = runs[prev_idx]
                if x0 <= px1 and px0 <= x1:  # 8-connected: touching corners count
                    root_a, root_b = find(idx), find(prev_idx)
                    if root_a != root_b:
                        parent[max(root_a, root_b)] = min(root_a, root_b)
        previous = row_indices
    boxes: dict[int, list[int]] = {}
    for idx, (y, x0, x1) in enumerate(runs):
        root = find(idx)
        box = boxes.get(root)
        if box is None:
            boxes[root] = [x0, y, x1, y + 1]
        else:
            box[0], box[1] = min(box[0], x0), min(box[1], y)
            box[2], box[3] = max(box[2], x1), max(box[3], y + 1)
    return [tuple(box) for box in boxes.values()]  # type: ignore[misc]


# --- results and loops ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LoopResult:
    """How a watch loop ended: clicks made, the kind of stop, and a sentence for the person."""

    count: int
    reason: str
    detail: str


@dataclass
class AreaHooks:
    """What the area loop needs from its owner (the desktop, or a fake in tests)."""

    capture_region: Callable[[], tuple[Rect, Image.Image]]
    """Screen rectangle of the region and a fresh picture of it."""
    window_shot: Callable[[], tuple[Rect, Image.Image]]
    """Screen rectangle covered by the window capture and the window capture itself."""
    click: Callable[[Point], None]
    """Click one screen point; may raise ``Interrupted`` or ``Stopped``."""
    foreground: Callable[[], int]
    """Handle of the window in front now."""
    check_running: Callable[[], None]
    clock: Callable[[], float]
    sleep: Callable[[float], None]


def run_area_loop(
    hooks: AreaHooks,
    area: Rect,
    first_point: Point,
    hwnd: int,
    what: str,
    *,
    max_seconds: float = 30.0,
    max_clicks: int = 300,
    colour: tuple[int, int, int] | None = None,
    box_size: tuple[int, int] = (DEFAULT_BOX_PX, DEFAULT_BOX_PX),
    misses_needed: int = 2,
) -> LoopResult:
    """Click ``what`` wherever it shows inside ``area`` until it is gone, the surroundings change, or a limit holds.

    ``first_point`` is where the vision model saw the target on its first look (the first click goes there); when
    ``colour`` is not given it is read from the first capture around that point. The region guard watches the window
    around ``area`` from the very first window picture on.
    """
    deadline = hooks.clock() + max(0.5, max_seconds)
    limit = min(MAX_AREA_CLICKS, max(1, max_clicks))
    shot_rect, win_img = hooks.window_shot()
    reference = grid(win_img)
    previous = reference
    region_rect_now, region_img = hooks.capture_region()
    local_first = Point(first_point.x - region_rect_now.left, first_point.y - region_rect_now.top)
    tint = colour or colour_at(region_img, local_first)
    count, misses = 0, 0
    last_point = first_point
    last_click_at = -1e9
    local_area = Rect(
        area.left - shot_rect.left, area.top - shot_rect.top, area.right - shot_rect.left, area.bottom - shot_rect.top
    )
    while True:
        try:
            hooks.check_running()
        except Stopped:
            return LoopResult(count, "stopped", "stopped by you")
        except GuardDead as exc:
            return LoopResult(count, "failed", f"the guard stopped: {exc}")
        if count >= limit:
            return LoopResult(count, "count", f"reached the limit of {limit} clicks")
        if hooks.clock() >= deadline:
            return LoopResult(count, "time", f"reached the time limit of {max_seconds:.0f} seconds")
        if count and hooks.foreground() != hwnd:
            return LoopResult(count, "front", "another window came to the front")

        shot_rect, win_img = hooks.window_shot()
        now_window = grid(win_img)
        local_area = Rect(
            area.left - shot_rect.left,
            area.top - shot_rect.top,
            area.right - shot_rect.left,
            area.bottom - shot_rect.top,
        )
        if why := outside(reference, now_window, local_area):
            return LoopResult(count, "outside", why)
        if why := over(previous, now_window, local_area):
            return LoopResult(count, "over", why)
        previous = now_window

        if count == 0:
            point = first_point
        else:
            region_rect_now, region_img = hooks.capture_region()
            candidates = blobs_in(
                region_img,
                tint,
                box_size,
                Point(region_rect_now.left, region_rect_now.top),
                inside=area,
            )
            # Never click the very same spot twice in a row when it has not moved at all and was just clicked: it may
            # still be on screen because the click had no effect, which is fine, so no special rule for it.
            if not candidates:
                misses += 1
                if misses >= misses_needed:
                    return LoopResult(count, "gone", f'"{clean(what, 50)}" no longer shows in the area')
                hooks.sleep(MISS_INTERVAL_S)
                continue
            misses = 0
            nearest = min(candidates, key=lambda r: (r.center.x - last_point.x) ** 2 + (r.center.y - last_point.y) ** 2)
            point = nearest.center

        inset = area
        point = Point(
            min(max(point.x, inset.left + INSET_PX), inset.right - INSET_PX - 1),
            min(max(point.y, inset.top + INSET_PX), inset.bottom - INSET_PX - 1),
        )
        wait = MIN_GAP_S - (hooks.clock() - last_click_at)
        if wait > 0:
            hooks.sleep(wait)
        try:
            hooks.click(point)
        except Interrupted:
            return LoopResult(count, "user", "you used the mouse or keyboard")
        except Stopped:
            return LoopResult(count, "stopped", "stopped by you")
        count += 1
        last_point, last_click_at = point, hooks.clock()


@dataclass
class _Round:
    name: list[str]
    type: str
    rect: Rect


def run_control_loop(
    hands: Any,
    watch: Any,
    ui: Any,
    what: str,
    goal: str,
    *,
    max_seconds: float = 30.0,
    max_clicks: int = 300,
    interval_s: float = MIN_GAP_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> LoopResult:
    """Keep clicking ``what`` while it stays the same control in the same place (control mode of watch_and_click).

    One ordinary approval covers the rounds through ``repeat.LoopApprover``; strict and lasting questions ask again.
    ``hands`` is the desktop (or a desk that swaps its policy per round); ``hands._ui`` is used only for this loop.
    """
    limit = min(MAX_AREA_CLICKS, max(1, max_clicks))
    deadline = clock() + max(0.5, max_seconds)
    approver = LoopApprover(ui)
    saved_ui = getattr(hands, "_ui", None)
    swapped = saved_ui is not None
    if swapped:
        hands._ui = approver
    first: _Round | None = None
    count = 0
    try:
        while True:
            try:
                watch.check_running()
            except Stopped:
                return LoopResult(count, "stopped", "stopped by you")
            except GuardDead as exc:
                return LoopResult(count, "failed", f"the guard stopped: {exc}")
            if count >= limit:
                return LoopResult(count, "count", f"reached the limit of {limit} clicks")
            if clock() >= deadline:
                return LoopResult(count, "time", f"reached the time limit of {max_seconds:.0f} seconds")
            seen = hands.observe(goal)
            target = find_target(what, seen)
            if target is None:
                text = f'"{clean(what, 50)}" is not on the screen' if not count else f'"{clean(what, 50)}" is gone'
                return LoopResult(count, "gone", text)
            here = _Round(normalise_control_name(target.name), target.type, target.rect)
            if first is None:
                first = here
            elif (
                here.type != first.type
                or here.name != first.name
                or max(abs(here.rect.left - first.rect.left), abs(here.rect.top - first.rect.top)) > MOVED_PX
            ):
                return LoopResult(count, "moved", f'"{clean(target.name, 50)}" moved or changed')
            hwnd = seen.active.hwnd if seen.active else 0
            approver.begin_round("click", target.name, hwnd, seen.active.title if seen.active else "")
            try:
                outcome = hands.perform(Call("click", {"element": target.id, "kind": "left"}), seen, goal)
            except Interrupted:
                return LoopResult(count, "user", "you used the mouse or keyboard")
            except Stopped:
                return LoopResult(count, "stopped", "stopped by you")
            except GuardDead as exc:
                return LoopResult(count, "failed", f"the guard stopped: {exc}")
            if outcome.requires_review:
                return LoopResult(count, "review", outcome.text)
            if outcome.limit:
                return LoopResult(count, "limit", outcome.limit)
            if outcome.refused:
                return LoopResult(count, "refused", outcome.text)
            if outcome.status == "declined":
                return LoopResult(count, "declined", outcome.text)
            if outcome.status == "failed":
                return LoopResult(count, "failed", outcome.text)
            count += 1
            if count < limit and clock() < deadline:
                remaining = interval_s
                while remaining > 0:
                    watch.check_running()
                    step = min(0.05, remaining)
                    sleep(step)
                    remaining -= step
    finally:
        if swapped:
            hands._ui = saved_ui
