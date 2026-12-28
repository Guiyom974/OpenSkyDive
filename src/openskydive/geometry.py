"""Points, rectangles, monitors and the conversions between them. Pure maths, no Windows calls.

There is exactly one coordinate system in OpenSkyDive: physical pixels of the virtual desktop, where the primary monitor
starts at (0, 0) and monitors to its left or above have negative coordinates. It holds because the process is
per-monitor DPI aware (see :mod:`openskydive.dpi`). Model output is converted once, by :class:`View`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NamedTuple


class Point(NamedTuple):
    """A pixel on the virtual desktop."""

    x: int
    y: int


class Rect(NamedTuple):
    """A rectangle in desktop pixels; ``right`` and ``bottom`` are exclusive."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        """Width in pixels, never negative."""
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        """Height in pixels, never negative."""
        return max(0, self.bottom - self.top)

    @property
    def area(self) -> int:
        """Number of pixels covered."""
        return self.width * self.height

    @property
    def center(self) -> Point:
        """The middle pixel."""
        return Point((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def contains(self, point: Point) -> bool:
        """Return whether ``point`` is one of this rectangle's pixels."""
        return self.left <= point.x < self.right and self.top <= point.y < self.bottom

    def intersect(self, other: Rect) -> Rect:
        """Return the overlap with ``other``; its area is 0 when there is none."""
        return Rect(
            max(self.left, other.left),
            max(self.top, other.top),
            min(self.right, other.right),
            min(self.bottom, other.bottom),
        )

    def union(self, other: Rect) -> Rect:
        """Return the smallest rectangle that holds both."""
        return Rect(
            min(self.left, other.left),
            min(self.top, other.top),
            max(self.right, other.right),
            max(self.bottom, other.bottom),
        )

    def probe_points(self) -> list[Point]:
        """Return the middle and then eight points around it, to look for a spot that is not covered."""
        xs = (self.left + self.width // 2, self.left + self.width // 6, self.left + self.width * 5 // 6)
        ys = (self.top + self.height // 2, self.top + self.height // 6, self.top + self.height * 5 // 6)
        return [Point(x, y) for x in xs for y in ys]

    def around(self, point: Point, width: int, height: int) -> Rect:
        """Return a ``width`` x ``height`` region centred on ``point``, shifted to stay inside this rectangle."""
        width, height = min(width, self.width), min(height, self.height)
        left = min(max(point.x - width // 2, self.left), self.right - width)
        top = min(max(point.y - height // 2, self.top), self.bottom - height)
        return Rect(left, top, left + width, top + height)


@dataclass(frozen=True)
class Monitor:
    """One physical display."""

    device: str
    rect: Rect
    work: Rect
    scale: float
    primary: bool


@dataclass(frozen=True)
class Layout:
    """All monitors at one moment."""

    monitors: tuple[Monitor, ...]

    @property
    def main(self) -> Monitor:
        """The primary monitor."""
        return next((m for m in self.monitors if m.primary), self.monitors[0])

    @property
    def bounds(self) -> Rect:
        """The virtual desktop: the box around all monitors, which may include areas no monitor shows."""
        rects = [m.rect for m in self.monitors]
        return Rect(
            min(r.left for r in rects),
            min(r.top for r in rects),
            max(r.right for r in rects),
            max(r.bottom for r in rects),
        )

    def name_of(self, monitor: Monitor) -> str:
        """Return a spoken-style name: ``main``, or where the monitor sits relative to the main one."""
        if monitor.primary:
            return "main"
        main, rect = self.main.rect, monitor.rect
        if rect.right <= main.left:
            side = "left"
        elif rect.left >= main.right:
            side = "right"
        else:
            side = "above" if rect.bottom <= main.top else "below"
        same_side = [m for m in self.monitors if not m.primary and self._side(m) == self._side(monitor)]
        return side if len(same_side) == 1 else f"{side} {same_side.index(monitor) + 1}"

    def _side(self, monitor: Monitor) -> tuple[bool, bool]:
        main, rect = self.main.rect, monitor.rect
        return rect.right <= main.left, rect.left >= main.right

    def find(self, words: str) -> Monitor | None:
        """Find the monitor a person means by, for example, "left", "the laptop screen" or "the other one"."""
        spoken = set(re.findall(r"[a-z0-9]+", words.lower()))
        for monitor in self.monitors:
            if set(self.name_of(monitor).split()) <= spoken:
                return monitor
        if spoken & {"laptop", "primary", "main", "built"}:
            return self.main
        others = [m for m in self.monitors if not m.primary]
        if len(others) == 1:
            if spoken & {"external", "second", "secondary", "other"}:
                return others[0]
            # With two screens side by side, the one that is not "left" is "right", and the reverse.
            opposite = {"left": "right", "right": "left", "above": "below", "below": "above"}
            if opposite.get(self.name_of(others[0]), "") in spoken:
                return self.main
        return None

    def monitor_at(self, point: Point) -> Monitor | None:
        """Return the monitor showing ``point``, or ``None`` for areas no monitor covers."""
        return next((m for m in self.monitors if m.rect.contains(point)), None)

    def monitor_of(self, rect: Rect) -> Monitor | None:
        """Return the monitor showing the largest part of ``rect``.

        The top-left corner is not enough: maximized windows overhang into the neighbouring monitor.
        """
        best = max(self.monitors, key=lambda m: m.rect.intersect(rect).area)
        return best if best.rect.intersect(rect).area else None

    def visible_part(self, rect: Rect) -> Rect | None:
        """Return the largest part of ``rect`` on one monitor, or ``None`` if nothing of it is visible."""
        monitor = self.monitor_of(rect)
        return monitor.rect.intersect(rect) if monitor else None

    def click_point(self, rect: Rect) -> Point | None:
        """Return the centre of the largest visible part of ``rect``, or ``None`` if nothing of it is visible."""
        part = self.visible_part(rect)
        return part.center if part else None

    def to_absolute(self, point: Point) -> tuple[int, int]:
        """Convert to the 0..65535 range ``SendInput`` uses across the whole virtual desktop.

        Rounds up, because Windows rounds down when it converts back; otherwise clicks land one pixel short.
        """
        box = self.bounds
        return (
            -(-(point.x - box.left) * 65536 // box.width),
            -(-(point.y - box.top) * 65536 // box.height),
        )


@dataclass(frozen=True)
class View:
    """A captured region and the size of the picture a model saw of it."""

    region: Rect
    image_width: int
    image_height: int

    def to_desktop(self, x: float, y: float, full_scale: float = 1000.0) -> Point:
        """Convert a model coordinate (0..``full_scale`` of the picture) to a desktop pixel inside the region."""
        return Point(
            min(self.region.left + int(x / full_scale * self.region.width), self.region.right - 1),
            min(self.region.top + int(y / full_scale * self.region.height), self.region.bottom - 1),
        )

    def to_image(self, point: Point) -> tuple[int, int]:
        """Convert a desktop pixel to a pixel of the picture."""
        return (
            (point.x - self.region.left) * self.image_width // self.region.width,
            (point.y - self.region.top) * self.image_height // self.region.height,
        )
