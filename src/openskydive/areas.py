"""Finds the area of one colour that a spot in a drawing lies in, as a paint bucket would fill it.

A vision model points at "the fish"; whether a click there does anything depends on the pixels. On an outline the
bucket recolours only the line, and next to one the hand may miss. :func:`area_at` follows the colour under the spot to
its borders and gives a safe place well inside, close to where the model pointed. Pure arithmetic on a picture.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import Literal

import numpy as np
from PIL import Image

from openskydive.geometry import Point, Rect

# Colours this close together count as one: a sheet is exactly even, but a capture may be off by a step or two.
SAME = 6
# How far from the spot an area is looked for when the spot itself is on a line, in pixels.
REACH = 40
# The place to click keeps this distance from every border where the area is wide enough.
CLEAR = 24
# This far beside an area a change belongs to the soft edge of its outline.
SOFT_EDGE = 4
# An area thinner than this on every side is a line or the soft edge of one.
MIN_CLEAR = 2

Side = Literal["", "above", "below"]


@dataclass(frozen=True)
class Area:
    """One connected area of a colour, in the coordinates of the picture's region."""

    box: Rect
    # A place inside, away from the borders and near the spot that was asked for.
    inside: Point
    # Where the picture belongs to the area, for the size of the region.
    mask: np.ndarray
    # The area reaches the edge of the region on at least two sides, so nothing closes it off.
    open: bool

    @property
    def pixels(self) -> int:
        """Number of pixels in the area."""
        return int(np.count_nonzero(self.mask))


def area_at(image: Image.Image, region: Rect, spot: Point, side: Side = "") -> Area | None:
    """Return the area around ``spot``, or the nearest one if ``spot`` is on a line; ``None`` if there is none.

    Args:
        image: Capture of ``region``.
        region: Desktop rectangle that ``image`` shows.
        spot: Desktop point the vision model gave.
        side: For a spot on a line, on which side the thing lies: water is below the line of its waves.
    """
    if not region.contains(spot):
        return None
    pixels = np.asarray(image if image.mode == "RGB" else image.convert("RGB")).astype(np.int16)
    for x, y in _starts(spot.x - region.left, spot.y - region.top, region.width, region.height, side):
        mask = _connected(np.abs(pixels - pixels[y, x]).max(axis=2) <= SAME, x, y)
        found = _place_inside(mask, x, y)
        if found is None:
            continue
        left, top, right, bottom = box_of(mask)
        edges = (left == 0) + (top == 0) + (right == region.width) + (bottom == region.height)
        return Area(
            Rect(region.left + left, region.top + top, region.left + right, region.top + bottom),
            Point(region.left + found[0], region.top + found[1]),
            mask,
            edges >= 2,
        )
    return None


def _starts(x: int, y: int, width: int, height: int, side: Side) -> list[tuple[int, int]]:
    """Return where to begin: the spot itself, or places on the wanted side first, then further and further around."""
    steps = range(4, REACH + 1, 4)
    ways = {"below": [(0, 1)], "above": [(0, -1)], "": []}[side]
    around = [(0, 1), (0, -1), (1, 0), (-1, 0)]
    # A named side counts even when the spot is beside the line: the model aims at the line, give or take some pixels.
    places = [(x + dx * REACH, y + dy * REACH) for dx, dy in ways]
    places += [(x, y)] + [(x + dx * step, y + dy * step) for step in steps for dx, dy in around]
    return [(px, py) for px, py in places if 0 <= px < width and 0 <= py < height]


class Runs:
    """A mask as runs of set pixels per row, to follow what is connected.

    Whole runs are many times faster than single pixels in Python.
    """

    def __init__(self, mask: np.ndarray, *, corners: bool = False) -> None:
        """Split ``mask`` into runs; with ``corners``, pixels that touch only at a corner count as connected too."""
        self._height, self._width = mask.shape
        padded = np.zeros((self._height, self._width + 2), dtype=np.int8)
        padded[:, 1:-1] = mask
        change = np.diff(padded, axis=1)
        rows, begins = np.nonzero(change == 1)
        self._row: list[int] = rows.tolist()
        self._begin: list[int] = begins.tolist()
        self._end: list[int] = np.nonzero(change == -1)[1].tolist()
        self._first: list[int] = np.searchsorted(rows, np.arange(self._height + 1)).tolist()
        self._reach = 1 if corners else 0

    def __len__(self) -> int:
        """Return the number of runs."""
        return len(self._row)

    def at(self, x: int, y: int) -> int | None:
        """Return the run that holds (``x``, ``y``), or ``None`` if that pixel is not set."""
        run = bisect_right(self._begin, x, self._first[y], self._first[y + 1]) - 1
        return run if run >= self._first[y] and x < self._end[run] else None

    def spread(self, start: int, *, edges: int = 5) -> set[int]:
        """Return all runs connected with ``start``; stop early once they touch ``edges`` edges of the mask."""
        taken, waiting, touched = {start}, [start], set[str]()
        while waiting:
            run = waiting.pop()
            touched |= self._edges(run)
            if len(touched) >= edges:
                break
            low, high = self._begin[run] - self._reach, self._end[run] + self._reach
            for other in (self._row[run] - 1, self._row[run] + 1):
                if not 0 <= other < self._height:
                    continue
                stop = self._first[other + 1]
                index = max(self._first[other], bisect_right(self._begin, low, self._first[other], stop) - 1)
                while index < stop and self._begin[index] < high:
                    if self._end[index] > low and index not in taken:
                        taken.add(index)
                        waiting.append(index)
                    index += 1
        return taken

    def edges(self, runs: set[int]) -> set[str]:
        """Return which edges of the mask ``runs`` touch: "left", "right", "top" and "bottom"."""
        return set[str]().union(*(self._edges(run) for run in runs))

    def mask(self, runs: set[int]) -> np.ndarray:
        """Return the pixels of ``runs`` as a mask."""
        mask = np.zeros((self._height, self._width), dtype=bool)
        for run in runs:
            mask[self._row[run], self._begin[run] : self._end[run]] = True
        return mask

    def _edges(self, run: int) -> set[str]:
        found = {"left"} if self._begin[run] == 0 else set[str]()
        if self._end[run] == self._width:
            found.add("right")
        if self._row[run] == 0:
            found.add("top")
        if self._row[run] == self._height - 1:
            found.add("bottom")
        return found


def _connected(same: np.ndarray, x: int, y: int) -> np.ndarray:
    """Return the part of ``same`` that is connected with (``x``, ``y``) over edges, not corners."""
    runs = Runs(same)
    start = runs.at(x, y)
    return runs.mask(runs.spread(start)) if start is not None else np.zeros(same.shape, dtype=bool)


def box_of(mask: np.ndarray) -> Rect:
    """Return the smallest rectangle around the set pixels of ``mask``, which must have some."""
    rows, columns = np.flatnonzero(mask.any(axis=1)), np.flatnonzero(mask.any(axis=0))
    return Rect(int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1)


def grown(mask: np.ndarray, by: int) -> np.ndarray:
    """Return ``mask`` widened by ``by`` pixels in every direction, corners included."""
    wide = np.zeros(mask.shape, dtype=bool)
    if not mask.any():
        return wide
    # Only the surroundings of what is set can change, which is little of a sheet for most shapes.
    box = box_of(mask)
    part = np.s_[max(0, box.top - by) : box.bottom + by, max(0, box.left - by) : box.right + by]
    result = mask[part]
    for axis in (0, 1):
        total = np.cumsum(np.insert(result, 0, False, axis=axis), axis=axis, dtype=np.int32)
        size = result.shape[axis]
        high = np.minimum(np.arange(size) + by + 1, size)
        low = np.maximum(np.arange(size) - by, 0)
        result = np.take(total, high, axis=axis) > np.take(total, low, axis=axis)
    wide[part] = result
    return wide


def _place_inside(mask: np.ndarray, x: int, y: int) -> tuple[int, int] | None:
    """Return the pixel of ``mask`` nearest to (``x``, ``y``) that keeps clear of its borders; ``None`` for a line."""
    # Running totals tell with four lookups whether the whole square around a pixel belongs to the area.
    height, width = mask.shape
    totals = np.zeros((height + 1, width + 1), dtype=np.int32)
    np.cumsum(np.cumsum(mask, axis=0, dtype=np.int32), axis=1, out=totals[1:, 1:])
    for clear in (CLEAR, CLEAR // 2, CLEAR // 4, MIN_CLEAR):
        size = 2 * clear + 1
        if size > height or size > width:
            continue
        full = totals[size:, size:] - totals[:-size, size:] - totals[size:, :-size] + totals[:-size, :-size]
        ys, xs = np.nonzero(full == size * size)
        if xs.size:
            best = int(np.argmin((xs + clear - x) ** 2 + (ys + clear - y) ** 2))
            return int(xs[best]) + clear, int(ys[best]) + clear
    return None


def filled_share(before: Image.Image, after: Image.Image, area: Area) -> float:
    """Return which share of ``area`` has one new colour in ``after``."""
    old = np.asarray(before.convert("RGB")).astype(np.int16)[area.mask]
    new = np.asarray(after.convert("RGB")).astype(np.int16)[area.mask]
    colour = np.median(new, axis=0)
    turned = (np.abs(new - colour).max(axis=1) <= SAME) & (np.abs(new - old).max(axis=1) > SAME)
    return float(turned.mean()) if turned.size else 0.0


def spilled_share(before: Image.Image, after: Image.Image, area: Area) -> float:
    """Return how much changed outside ``area``, measured in areas: 0.0 for a clean fill, 1.0 for as much again."""
    old, new = (np.asarray(image.convert("RGB")).astype(np.int16) for image in (before, after))
    changed = np.abs(new - old).max(axis=2) > SAME
    # The soft edge of the outline may take on some of the colour.
    return float(np.count_nonzero(changed & ~grown(area.mask, SOFT_EDGE)) / area.pixels)
