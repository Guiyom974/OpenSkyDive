"""Parses compact geometric shape specifications into physical desktop strokes.

Models output normalized coordinates ``0..1000`` within an identified canvas rectangle. Keeping the stroke grammar
declarative allows a local model to draw multi-part scenes in one or two planner turns instead of burning a turn per
line segment.
"""

from __future__ import annotations

import math
import re

from openskydive.geometry import Point, Rect

MAX_STROKES = 40
MAX_POINTS_PER_STROKE = 200
CIRCLE_SEGMENTS = 32

# Small models copy an example literally, so it must not look like a picture somebody could have asked for.
_SYNTAX_HINT = "use ';' between shapes and 'x,y' for points, for example: 'line 100,100 900,100; circle 500,600 150'"
# How many numbers a shape takes; the others take any even number.
_NUMBERS = {"line": 4, "rect": 4, "triangle": 6, "circle": 3, "ellipse": 4, "arc": 5}


class DrawSpecError(ValueError):
    """The drawing specification could not be parsed or exceeded safe bounds."""


def _clamp(value: float, low: float = 0.0, high: float = 1000.0) -> float:
    return min(max(value, low), high)


def _to_point(nx: float, ny: float, canvas: Rect) -> Point:
    if canvas.width < 2 or canvas.height < 2:
        raise DrawSpecError("the canvas area is too small to draw on")
    cx, cy = _clamp(nx), _clamp(ny)
    px = round(canvas.left + (cx / 1000.0) * (canvas.width - 1))
    py = round(canvas.top + (cy / 1000.0) * (canvas.height - 1))
    return Point(
        min(max(px, canvas.left), canvas.right - 1),
        min(max(py, canvas.top), canvas.bottom - 1),
    )


def _pair(token: str) -> tuple[float, float]:
    parts = token.split(",")
    if len(parts) != 2:
        raise DrawSpecError(f'expected "x,y" coordinate pair, got "{token}"; {_SYNTAX_HINT}')
    try:
        x, y = float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise DrawSpecError(f'non-numeric coordinate "{token}"; {_SYNTAX_HINT}') from exc
    if not (math.isfinite(x) and math.isfinite(y)):
        raise DrawSpecError(f'invalid coordinate "{token}"; {_SYNTAX_HINT}')
    return x, y


def _number(token: str) -> float:
    try:
        value = float(token)
    except ValueError as exc:
        raise DrawSpecError(f'expected a number, got "{token}"; {_SYNTAX_HINT}') from exc
    if not math.isfinite(value):
        raise DrawSpecError(f'invalid number "{token}"; {_SYNTAX_HINT}')
    return value


def _ellipse_points(
    cx: float, cy: float, rx_px: float, ry_px: float, canvas: Rect, start_deg: float, end_deg: float, *, close: bool
) -> list[Point]:
    center = _to_point(cx, cy, canvas)
    span = abs(end_deg - start_deg)
    segments = CIRCLE_SEGMENTS if close else max(8, min(MAX_POINTS_PER_STROKE - 1, math.ceil(span / 10.0)))
    points: list[Point] = []
    for index in range(segments + 1):
        if close and index == segments:
            points.append(points[0])
            break
        angle = math.radians(start_deg + (end_deg - start_deg) * (index / segments))
        px = round(center.x + rx_px * math.cos(angle))
        py = round(center.y + ry_px * math.sin(angle))
        points.append(
            Point(
                min(max(px, canvas.left), canvas.right - 1),
                min(max(py, canvas.top), canvas.bottom - 1),
            )
        )
    return points


def _arguments(cmd: str, text: str) -> list[str]:
    """Split the numbers of a shape into points and single values, whether they are separated by commas or spaces."""
    flat = [t for t in re.split(r"[\s,]+", text) if t]
    paired = {"circle": 2, "arc": 2}.get(cmd, len(flat))
    if len(flat) != _NUMBERS.get(cmd, len(flat)) or paired % 2:
        return text.split()
    return [f"{x},{y}" for x, y in zip(flat[:paired:2], flat[1:paired:2], strict=True)] + flat[paired:]


def _parse_command(raw: str, canvas: Rect) -> list[Point]:
    tokens = raw.split(maxsplit=1)
    cmd = tokens[0].casefold()
    args = _arguments(cmd, tokens[1]) if len(tokens) > 1 else []

    if cmd == "line":
        if len(args) != 2:
            raise DrawSpecError(f'line needs 2 points ("line x1,y1 x2,y2"); {_SYNTAX_HINT}')
        return [_to_point(*_pair(t), canvas) for t in args]

    if cmd == "rect":
        if len(args) != 2:
            raise DrawSpecError(f'rect needs 2 corners ("rect x1,y1 x2,y2"); {_SYNTAX_HINT}')
        x1, y1 = _pair(args[0])
        x2, y2 = _pair(args[1])
        return [
            _to_point(x1, y1, canvas),
            _to_point(x2, y1, canvas),
            _to_point(x2, y2, canvas),
            _to_point(x1, y2, canvas),
            _to_point(x1, y1, canvas),
        ]

    if cmd == "triangle":
        if len(args) != 3:
            raise DrawSpecError(f'triangle needs 3 points ("triangle x1,y1 x2,y2 x3,y3"); {_SYNTAX_HINT}')
        pts = [_to_point(*_pair(t), canvas) for t in args]
        return [*pts, pts[0]]

    if cmd in {"poly", "polygon"}:
        if len(args) < 2 or (cmd == "polygon" and len(args) < 3):
            raise DrawSpecError(f"{cmd} needs more points; {_SYNTAX_HINT}")
        pts = [_to_point(*_pair(t), canvas) for t in args]
        return [*pts, pts[0]] if cmd == "polygon" else pts

    if cmd == "circle":
        if len(args) != 2:
            raise DrawSpecError(f'circle needs center and radius ("circle cx,cy r"); {_SYNTAX_HINT}')
        cx, cy = _pair(args[0])
        radius = abs(_number(args[1]))
        radius_px = (_clamp(radius, 1.0, 1000.0) / 1000.0) * min(canvas.width, canvas.height)
        return _ellipse_points(cx, cy, radius_px, radius_px, canvas, 0.0, 360.0, close=True)

    if cmd == "ellipse":
        if len(args) != 2:
            raise DrawSpecError(f'ellipse needs center and radii ("ellipse cx,cy rx,ry"); {_SYNTAX_HINT}')
        cx, cy = _pair(args[0])
        rx, ry = _pair(args[1])
        rx_px = (_clamp(abs(rx), 1.0, 1000.0) / 1000.0) * canvas.width
        ry_px = (_clamp(abs(ry), 1.0, 1000.0) / 1000.0) * canvas.height
        return _ellipse_points(cx, cy, rx_px, ry_px, canvas, 0.0, 360.0, close=True)

    if cmd == "arc":
        if len(args) != 4:
            raise DrawSpecError(f'arc needs center, radius and angles ("arc cx,cy r start end"); {_SYNTAX_HINT}')
        cx, cy = _pair(args[0])
        radius = abs(_number(args[1]))
        start_deg = _number(args[2])
        end_deg = _number(args[3])
        radius_px = (_clamp(radius, 1.0, 1000.0) / 1000.0) * min(canvas.width, canvas.height)
        return _ellipse_points(cx, cy, radius_px, radius_px, canvas, start_deg, end_deg, close=False)

    raise DrawSpecError(f'unknown shape "{tokens[0]}"; {_SYNTAX_HINT}')


def parse_shapes(spec: str, canvas: Rect) -> list[list[Point]]:
    """Parse a semicolon/newline-separated shape list into desktop pixel strokes within ``canvas``.

    Supported shapes (all normalized ``0..1000`` coordinates):
    ``line x1,y1 x2,y2``, ``rect x1,y1 x2,y2``, ``triangle x1,y1 x2,y2 x3,y3``,
    ``poly x1,y1 x2,y2 ...``, ``polygon x1,y1 x2,y2 x3,y3 ...``,
    ``circle cx,cy r``, ``ellipse cx,cy rx,ry``, ``arc cx,cy r start_deg end_deg``.

    Args:
        spec: Shape specification string.
        canvas: Physical pixel bounding rectangle of the target drawing canvas.

    Returns:
        List of strokes, each a non-empty list of pixel :class:`Point` values.

    Raises:
        DrawSpecError: If ``spec`` is empty, malformed, or exceeds stroke/point caps.
    """
    parts = [part.strip() for part in re.split(r"[;\n]+", spec) if part.strip()]
    if not parts:
        raise DrawSpecError(f"no shapes provided; {_SYNTAX_HINT}")
    if len(parts) > MAX_STROKES:
        raise DrawSpecError(f"too many shapes ({len(parts)}, limit is {MAX_STROKES}); split across turns")

    strokes: list[list[Point]] = []
    for part in parts:
        points = _parse_command(part, canvas)
        if len(points) > MAX_POINTS_PER_STROKE:
            raise DrawSpecError(f'shape "{part[:40]}" exceeds {MAX_POINTS_PER_STROKE} points')
        strokes.append(points)
    return strokes
