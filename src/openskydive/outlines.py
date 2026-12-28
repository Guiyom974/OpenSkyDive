"""Finds the short lines that close an open outline, and the parts that belong to a drawn thing.

Hand-drawn outlines have gaps, and a paint bucket runs out through any of them. :func:`lines_to_close` returns what a
person would add first: the shortest line that shuts the area, or for water and sky, the drawn line extended to both
edges of the sheet. :func:`parts_beside` lists the closed areas that touch a thing, such as the fin of a fish, without
the details inside it, such as its eye. Pure arithmetic on a picture: every proposal is tried out on a copy first, and
whether a part really belongs to the thing is for the second look to say.
"""

from __future__ import annotations

import math
import time
from itertools import combinations

import numpy as np
from PIL import Image, ImageDraw

from openskydive.areas import SAME, Area, Runs, Side, area_at, box_of, grown
from openskydive.geometry import Point, Rect

type Line = tuple[Point, Point]

# A gap up to this wide is found from its two sides, a wider one from the loose ends of the lines beside it.
NARROW = 20
# A gap has free paper this far on both sides of it.
THROUGH = 6
# Radius of the ring that tells a loose end (one line crosses it) from the middle of a line (two crossings).
RING = 10
# A crossing longer than this belongs to a coloured area and not to a line.
THICK = 24
# The new line runs this far into the old ones, so that no hair-thin gap is left where they meet.
OVERLAP = 2
# A line that ends at the edge of the picture goes on this far, because the sheet may be a few pixels larger.
PAST_EDGE = 8
# Proposals are tried on a copy this many times smaller first.
SMALLER = 4
# How many proposals are tried, and for how long; without a result nothing is drawn.
MOST_JOINS, MOST_PAIRED, TIME_S = 25, 10, 3.0
# The surface of water or the horizon: a line this wide on the sheet, and this flat.
WIDE, FLAT = 0.3, 0.2
# An attached part is looked for this far across a line, and has at least this many pixels.
ACROSS, PART_PIXELS, MOST_PARTS = 8, 150, 6
# With more than this share of its border along the thing, a part is a detail inside it: an eye, a door.
SURROUNDED = 0.7


def lines_to_close(image: Image.Image, region: Rect, area: Area, side: Side = "") -> list[Line]:
    """Return the lines to draw so that the open ``area`` becomes closed; empty if none were found.

    Args:
        image: Capture of ``region``.
        region: Desktop rectangle that ``image`` shows: the whole sheet, up to its edges.
        area: The open area, with a place inside the thing that is to be coloured.
        side: "below" or "above" for water, ground or sky, which end at a line across the sheet.
    """
    start = (area.inside.x - region.left, area.inside.y - region.top)
    paper = _paper(image, start)
    if side and (lines := _across(paper, start, side)):
        return _on_desktop(lines, region)
    return _on_desktop(_shut(paper, area.mask, start), region)


def with_lines(image: Image.Image, region: Rect, lines: list[Line], colour: tuple[int, int, int]) -> Image.Image:
    """Return a copy of ``image`` with ``lines`` drawn in, to see what they would do before anything is touched."""
    copy = image.convert("RGB")
    pen = ImageDraw.Draw(copy)
    for start, end in lines:
        pen.line([(p.x - region.left, p.y - region.top) for p in (start, end)], fill=colour, width=3)
    return copy


def parts_beside(image: Image.Image, region: Rect, area: Area) -> list[Area]:
    """Return the closed areas of the same colour as ``area`` that touch it, or touch another such part.

    Not among them are details that one of these areas surrounds, and everything that is open.
    """
    paper = _paper(image, (area.inside.x - region.left, area.inside.y - region.top))
    runs = Runs(paper)
    found: list[Area] = []
    seen = area.mask.copy()
    waiting = [area.mask]
    while waiting and len(found) < MOST_PARTS:
        beside = waiting.pop(0)
        near, beside_it = grown(beside, ACROSS) & paper & ~seen, grown(beside, 2)
        while near.any() and len(found) < MOST_PARTS:
            y, x = np.unravel_index(int(np.argmax(near)), near.shape)
            start = runs.at(int(x), int(y))
            if start is None:  # cannot happen: every pixel of "near" is paper
                break
            taken = runs.spread(start)
            mask = runs.mask(taken)
            seen |= mask
            near &= ~mask
            if len(runs.edges(taken)) >= 2 or int(np.count_nonzero(mask)) < PART_PIXELS:
                continue
            border = grown(mask, ACROSS) & ~grown(mask, ACROSS - 1)
            if np.count_nonzero(border & beside_it) > SURROUNDED * np.count_nonzero(border):
                continue
            box = box_of(mask)
            middle = Point(region.left + (box.left + box.right) // 2, region.top + (box.top + box.bottom) // 2)
            part = _area_of(image, region, mask, middle)
            if part is not None:
                found.append(part)
                waiting.append(mask)
    return found


def _area_of(image: Image.Image, region: Rect, mask: np.ndarray, near: Point) -> Area | None:
    """Return the area that ``mask`` covers, with a place inside it close to ``near``."""
    ys, xs = np.nonzero(mask)
    best = int(np.argmin((xs + region.left - near.x) ** 2 + (ys + region.top - near.y) ** 2))
    part = area_at(image, region, Point(int(xs[best]) + region.left, int(ys[best]) + region.top))
    # From a pixel on the border the search may have ended in the area next door.
    return part if part is not None and mask[part.inside.y - region.top, part.inside.x - region.left] else None


def _paper(image: Image.Image, start: tuple[int, int]) -> np.ndarray:
    """Return where ``image`` has the colour of ``start``; everything else is a line or another colour."""
    pixels = np.asarray(image.convert("RGB")).astype(np.int16)
    same: np.ndarray = np.abs(pixels - pixels[start[1], start[0]]).max(axis=2) <= SAME
    return same


def _on_desktop(lines: list[Line], region: Rect) -> list[Line]:
    """Move ``lines`` from the picture to the desktop, a little longer than the gaps they close."""

    def longer(spot: Point, other: Point) -> Point:
        length = math.dist(spot, other) or 1.0
        by = PAST_EDGE if spot.x in (0, region.width - 1) else OVERLAP
        x, y = spot.x + (spot.x - other.x) / length * by, spot.y + (spot.y - other.y) / length * by
        return Point(region.left + round(x), region.top + round(y))

    return [(longer(start, end), longer(end, start)) for start, end in lines]


# --- closing an outline -----------------------------------------------------------------------------------------------


def _shut(paper: np.ndarray, open_area: np.ndarray, start: tuple[int, int]) -> list[Line]:
    """Return the fewest and shortest joins that shut the area around ``start``."""
    joins = _joins(paper, open_area)
    deadline = time.monotonic() + TIME_S
    # In the small copy lines only get thicker, so what stays open there is open in the picture as well.
    small = _smaller(paper)
    small_start = (start[0] // SMALLER, start[1] // SMALLER)
    # Gaps thinner than one of its pixels are gone in it; then it tells nothing.
    useful = small[small_start[1], small_start[0]] and not _closed(small, small_start, ())

    def shuts(lines: tuple[Line, ...]) -> bool:
        if time.monotonic() > deadline:
            return False
        if useful:
            tiny = tuple(
                (Point(a.x // SMALLER, a.y // SMALLER), Point(b.x // SMALLER, b.y // SMALLER)) for a, b in lines
            )
            if not _closed(small, small_start, tiny):
                return False
        return _closed(paper, start, lines)

    for join in joins:
        if shuts((join,)):
            return [join]
    for pair in sorted(combinations(joins[:MOST_PAIRED], 2), key=lambda two: sum(math.dist(*line) for line in two)):
        if shuts(pair):
            return list(pair)
    # Many gaps: take every join, then leave out each one that is not needed, the longest first.
    if not shuts(tuple(joins)):
        return []
    kept = list(joins)
    for join in reversed(joins):
        fewer = [other for other in kept if other != join]
        if shuts(tuple(fewer)):
            kept = fewer
    return kept if time.monotonic() < deadline else []


def _closed(paper: np.ndarray, start: tuple[int, int], lines: tuple[Line, ...]) -> bool:
    """Return whether the area around ``start`` is shut off from the edges once ``lines`` are drawn."""
    sheet = Image.fromarray(paper.astype(np.uint8) * 255)
    pen = ImageDraw.Draw(sheet)
    for line in lines:
        pen.line(list(line), fill=0, width=3)
    runs = Runs(np.asarray(sheet) > 0)
    first = runs.at(*start)
    return first is not None and len(runs.edges(runs.spread(first, edges=2))) < 2


def _smaller(paper: np.ndarray) -> np.ndarray:
    """Return ``paper`` at a fraction of its size; a pixel is paper only if all of its pixels were."""
    height, width = (size // SMALLER * SMALLER for size in paper.shape)
    blocks = paper[:height, :width].reshape(height // SMALLER, SMALLER, width // SMALLER, SMALLER)
    small: np.ndarray = blocks.all(axis=(1, 3))
    return small


def _joins(paper: np.ndarray, open_area: np.ndarray) -> list[Line]:
    """Return places where a short line could close a gap of ``open_area``, the shortest first."""
    ends = _loose_ends(paper)
    ink = np.column_stack(np.nonzero(~paper)[::-1])
    wide: list[Line] = [(a, b) for a, b in combinations([end for end, _way in ends], 2)]
    for end, way in ends:
        # A line may also stop short of the middle of another one: go on from its end until something is met.
        apart = ink - np.array(end)
        length = np.hypot(apart[:, 0], apart[:, 1])
        ahead = (length > RING) & (apart @ np.array(way) > 0.7 * length)
        if ahead.any():
            hit = ink[ahead][int(np.argmin(length[ahead]))]
            wide.append((end, Point(int(hit[0]), int(hit[1]))))
    # Narrow places are many, for example in every sharp corner, so they must not push out the loose ends.
    chosen = _different(_narrow_places(paper, open_area)) + _different(wide)
    return sorted(chosen, key=lambda two: math.dist(*two))


def _different(lines: list[Line]) -> list[Line]:
    """Return the shortest ``MOST_JOINS`` of ``lines``, without those that nearly repeat another one."""
    chosen: list[Line] = []
    for a, b in sorted(lines, key=lambda two: math.dist(*two)):
        if len(chosen) >= MOST_JOINS:
            break
        if all(min(math.dist(a, c) + math.dist(b, d), math.dist(b, c) + math.dist(a, d)) >= RING for c, d in chosen):
            chosen.append((a, b))
    return chosen


def _narrow_places(paper: np.ndarray, open_area: np.ndarray) -> list[Line]:
    """Return the shortest crossings of places where two lines come within ``NARROW`` pixels of each other."""
    height, width = paper.shape
    found: list[tuple[int, int, int, int, int]] = []
    ink_y, ink_x = np.nonzero(~paper)
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        # From every line pixel that has paper next to it, go on until a line comes again.
        x, y = ink_x, ink_y
        for step in range(1, NARROW + 1):
            to_x, to_y = x + dx * step, y + dy * step
            inside = (to_x >= 0) & (to_x < width) & (to_y >= 0) & (to_y < height)
            x, y, to_x, to_y = x[inside], y[inside], to_x[inside], to_y[inside]
            free = paper[to_y, to_x]
            if step > 1:
                hit = ~free
                middle_x, middle_y = x[hit] + dx * step // 2, y[hit] + dy * step // 2
                hit[hit] = open_area[middle_y, middle_x] & _passable(paper, middle_x, middle_y, -dy, dx)
                found.extend(
                    (step, int(a), int(b), int(c), int(d))
                    for a, b, c, d in zip(x[hit], y[hit], to_x[hit], to_y[hit], strict=True)
                )
            x, y = x[free], y[free]
    lines: list[Line] = []
    taken = np.zeros((height // RING + 1, width // RING + 1), dtype=bool)
    for _step, a, b, c, d in sorted(found):
        # One crossing for each small square of the sheet; the shortest comes first.
        square = ((b + d) // 2 // RING, (a + c) // 2 // RING)
        if not taken[square]:
            taken[square] = True
            lines.append((Point(a, b), Point(c, d)))
    return lines


def _passable(paper: np.ndarray, x: np.ndarray, y: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """Return for each spot whether paper goes on from it both ways along (``dx``, ``dy``).

    That tells a gap from the steps of a slanted line and from the corner where two lines meet.
    """
    height, width = paper.shape
    free = np.ones(x.size, dtype=bool)
    for step in (*range(-THROUGH, 0), *range(1, THROUGH + 1)):
        to_x, to_y = np.clip(x + dx * step, 0, width - 1), np.clip(y + dy * step, 0, height - 1)
        free &= paper[to_y, to_x]
    return free


def _loose_ends(paper: np.ndarray) -> list[tuple[Point, tuple[float, float]]]:
    """Return where lines end, each with the direction in which the line was going."""
    ink = np.pad(~paper, RING)
    ys, xs = np.nonzero(ink & grown(~ink, 1))
    side = range(-RING, RING)
    ring = np.array(
        [(k, -RING) for k in side]
        + [(RING, k) for k in side]
        + [(-k, RING) for k in side]
        + [(-RING, -k) for k in side]
    )
    if not xs.size:
        return []
    hits = ink[ys[:, None] + ring[:, 1], xs[:, None] + ring[:, 0]]
    crossings = np.count_nonzero(hits & ~np.roll(hits, 1, axis=1), axis=1)
    count = hits.sum(axis=1)
    ends = np.flatnonzero((crossings == 1) & (count <= THICK))
    back = (hits[ends] @ ring) / count[ends, None]
    spots = np.column_stack((xs[ends], ys[ends]))
    # Of all pixels near one end, the last one counts: the one whose line lies farthest behind it.
    order = np.argsort(-np.hypot(back[:, 0], back[:, 1]))
    found: list[tuple[Point, tuple[float, float]]] = []
    for index in order:
        x, y = int(spots[index, 0]) - RING, int(spots[index, 1]) - RING
        if all(math.dist((x, y), end) > 1.5 * RING for end, _way in found):
            length = math.hypot(*back[index]) or 1.0
            found.append((Point(x, y), (-float(back[index, 0]) / length, -float(back[index, 1]) / length)))
    return found


# --- water, ground and sky --------------------------------------------------------------------------------------------


def _across(paper: np.ndarray, start: tuple[int, int], side: Side) -> list[Line]:
    """Return the lines that extend the surface of the water, or the horizon, to both edges of the sheet."""
    height, width = paper.shape
    runs = Runs(~paper, corners=True)
    flat: list[tuple[Rect, np.ndarray]] = []
    seen: set[int] = set()
    for run in range(len(runs)):
        if run in seen:
            continue
        taken = runs.spread(run)
        seen |= taken
        if len(taken) < 2:
            continue
        mask = runs.mask(taken)
        box = box_of(mask)
        beyond = box.top <= start[1] if side == "below" else box.bottom >= start[1]
        if beyond and box.height <= max(FLAT * box.width, 2 * RING):
            flat.append((box, mask))
    if not flat:
        return []
    main = max(flat, key=lambda one: one[0].width)[0]
    # A surface drawn in several strokes: the pieces at the same height belong together.
    pieces = sorted(
        (one for one in flat if one[0].top < main.bottom + RING and one[0].bottom > main.top - RING),
        key=lambda one: one[0].left,
    )
    if sum(box.width for box, _mask in pieces) < WIDE * width:
        return []
    lines: list[Line] = []
    last: Point | None = None
    for box, mask in pieces:
        left = Point(box.left, int(np.flatnonzero(mask[:, box.left])[0]))
        right = Point(box.right - 1, int(np.flatnonzero(mask[:, box.right - 1])[0]))
        if last is None and left.x > 0:
            # Away from the drawing: outside the sheet, pressing the button would take hold of its frame.
            lines.append((left, Point(0, left.y)))
        elif last is not None and left.x > last.x:
            lines.append((last, left))
        if last is None or right.x > last.x:
            last = right
    if last is not None and last.x < width - 1:
        lines.append((last, Point(width - 1, last.y)))
    sheet = Image.fromarray(paper.astype(np.uint8) * 255)
    pen = ImageDraw.Draw(sheet)
    for line in lines:
        pen.line(list(line), fill=0, width=3)
    after = Runs(np.asarray(sheet) > 0)
    first = after.at(*start)
    if first is None:
        return []
    beyond_it = "top" if side == "below" else "bottom"
    return lines if beyond_it not in after.edges(after.spread(first)) else []
