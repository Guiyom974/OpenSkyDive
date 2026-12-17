"""Builds ``src/openskydive/sketches.json``, the line drawings that the sketch tool places on a canvas.

Developers only; the app never runs this. Most drawings come from Google's Quick, Draw! dataset (CC BY 4.0,
https://github.com/googlecreativelab/quickdraw-dataset). The chosen ones are named by their ``key_id`` in
``sketch_picks.json``: a ranking by how typical and tidy a drawing is proposed eight per category, and a person picked
one. Here they are smoothed, because the dataset keeps only the corner points of curves. Things that the dataset lacks,
such as a heart or a person, are defined below.

Run from the project folder: ``uv run python scripts/make_sketches.py``. It downloads the first part of each category.
"""

from __future__ import annotations

import json
import math
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PICKS = ROOT / "scripts" / "sketch_picks.json"
TARGET = ROOT / "src" / "openskydive" / "sketches.json"
BASE = "https://storage.googleapis.com/quickdraw_dataset/full/simplified/"
FIRST_BYTES = 800_000
# Turns sharper than this are corners (a roof, an ear); flatter ones are samples of a curve.
CORNER_DEG = 50
SIDE = 1000

Stroke = list[tuple[float, float]]


def fetch(name: str) -> list[dict]:
    """Download the first drawings of a category."""
    request = urllib.request.Request(  # noqa: S310 - fixed https address
        BASE + urllib.parse.quote(name) + ".ndjson", headers={"Range": f"bytes=0-{FIRST_BYTES}"}
    )
    # nosemgrep: dynamic-urllib-use-detected - the address is a constant that begins with https
    with urllib.request.urlopen(request, timeout=60) as reply:  # noqa: S310 - fixed https address
        lines = reply.read().rpartition(b"\n")[0].splitlines()
    return [json.loads(line) for line in lines]


def smooth(stroke: Stroke) -> Stroke:
    """Put a curve through the points, but keep real corners."""
    if len(stroke) < 3:
        return stroke
    closed = math.dist(stroke[0], stroke[-1]) < 1

    def corner(i: int) -> bool:
        if i in (0, len(stroke) - 1) and not closed:
            return True
        before = stroke[i - 1] if i else stroke[-2]
        after = stroke[i + 1] if i + 1 < len(stroke) else stroke[1]
        here = stroke[i]
        a = math.atan2(here[1] - before[1], here[0] - before[0])
        b = math.atan2(after[1] - here[1], after[0] - here[0])
        return abs((math.degrees(b - a) + 180) % 360 - 180) > CORNER_DEG

    result = [stroke[0]]
    for i in range(len(stroke) - 1):
        p1, p2 = stroke[i], stroke[i + 1]
        p0 = p1 if corner(i) else (stroke[i - 1] if i else stroke[-2])
        p3 = p2 if corner(i + 1) else (stroke[i + 2] if i + 2 < len(stroke) else stroke[1])
        length = math.dist(p1, p2)
        # Tangents are limited to the length of the piece, or a long neighbour would bend a short one into a loop.
        m1 = _tangent(p0, p2, length) if p0 != p1 else (p2[0] - p1[0], p2[1] - p1[1])
        m2 = _tangent(p1, p3, length) if p3 != p2 else (p2[0] - p1[0], p2[1] - p1[1])
        for k in range(1, 7):
            t = k / 6
            h1, h2 = 2 * t**3 - 3 * t**2 + 1, t**3 - 2 * t**2 + t
            h3, h4 = -2 * t**3 + 3 * t**2, t**3 - t**2
            result.append(tuple(h1 * p1[d] + h2 * m1[d] + h3 * p2[d] + h4 * m2[d] for d in (0, 1)))  # type: ignore[arg-type]
    return result


def _tangent(a: tuple[float, float], b: tuple[float, float], length: float) -> tuple[float, float]:
    size = math.dist(a, b) or 1.0
    return (b[0] - a[0]) / size * length, (b[1] - a[1]) / size * length


def thin(stroke: Stroke, tolerance: float) -> Stroke:
    """Drop points that do not change the line visibly (Ramer-Douglas-Peucker)."""
    if len(stroke) < 3:
        return stroke
    (x1, y1), (x2, y2) = stroke[0], stroke[-1]
    size = math.hypot(x2 - x1, y2 - y1)

    def off(p: tuple[float, float]) -> float:
        if size < 1e-6:
            return math.dist(p, stroke[0])
        return abs((x2 - x1) * (y1 - p[1]) - (x1 - p[0]) * (y2 - y1)) / size

    far = max(range(1, len(stroke) - 1), key=lambda i: off(stroke[i]))
    if off(stroke[far]) <= tolerance:
        return [stroke[0], stroke[-1]]
    return thin(stroke[: far + 1], tolerance)[:-1] + thin(stroke[far:], tolerance)


def packed(strokes: list[Stroke]) -> list[list[list[int]]]:
    """Scale to a box whose longer side is ``SIDE``, and keep whole numbers: ``[[x...], [y...]]`` per stroke."""
    xs = [x for s in strokes for x, _ in s]
    ys = [y for s in strokes for _, y in s]
    scale = SIDE / max(max(xs) - min(xs), max(ys) - min(ys))
    moved = [[((x - min(xs)) * scale, (y - min(ys)) * scale) for x, y in s] for s in strokes]
    thinned = [thin(s, 0.7) for s in moved]
    return [[[round(x) for x, _ in s], [round(y) for _, y in s]] for s in thinned]


# --- own drawings, on a sheet of 100 x 100 ----------------------------------------------------------------------------


def arc(cx: float, cy: float, rx: float, ry: float, start: float = 0, end: float = 360) -> Stroke:
    """Return part of an ellipse; degrees run clockwise from the right."""
    count = max(8, round(abs(end - start) / 8))
    angles = [math.radians(start + (end - start) * i / count) for i in range(count + 1)]
    return [(cx + rx * math.cos(a), cy + ry * math.sin(a)) for a in angles]


def poly(*points: tuple[float, float], close: bool = True) -> Stroke:
    """Return straight lines through ``points``."""
    return [*points, points[0]] if close else list(points)


def box(x1: float, y1: float, x2: float, y2: float) -> Stroke:
    """Return a rectangle."""
    return poly((x1, y1), (x2, y1), (x2, y2), (x1, y2))


def heart() -> Stroke:
    """Return the classic heart curve."""
    angles = [math.radians(a) for a in range(0, 361, 8)]
    return [
        (16 * math.sin(a) ** 3, -(13 * math.cos(a) - 5 * math.cos(2 * a) - 2 * math.cos(3 * a) - math.cos(4 * a)))
        for a in angles
    ]


def star() -> Stroke:
    """Return an even five-pointed star."""
    return poly(
        *[
            (
                math.sin(i * math.pi / 5) * (50 if i % 2 == 0 else 20),
                -math.cos(i * math.pi / 5) * (50 if i % 2 == 0 else 20),
            )
            for i in range(10)
        ]
    )


_FACE = [arc(45, 11, 1, 1), arc(55, 11, 1, 1), arc(50, 13, 5, 4, 25, 155)]
_LEGS = [poly((46, 62), (40, 98), (34, 98), close=False), poly((54, 62), (60, 98), (66, 98), close=False)]
OWN: dict[str, list[Stroke]] = {
    "heart": [heart()],
    "star": [star()],
    "circle": [arc(50, 50, 50, 50)],
    "square": [box(0, 0, 100, 100)],
    "rectangle": [box(0, 0, 100, 60)],
    "triangle": [poly((50, 0), (100, 87), (0, 87))],
    "arrow": [poly((0, 20), (100, 20), close=False), poly((75, 0), (100, 20), (75, 40), close=False)],
    "window": [box(0, 0, 60, 60), poly((30, 0), (30, 60), close=False), poly((0, 30), (60, 30), close=False)],
    "person": [
        arc(50, 12, 12, 12), *_FACE, box(40, 26, 60, 62), *_LEGS,
        poly((40, 30), (24, 50), close=False), poly((60, 30), (76, 50), close=False),
    ],
    "woman": [
        arc(50, 12, 12, 12), *_FACE, arc(50, 14, 16, 16, 150, 390), poly((44, 27), (56, 27), (70, 70), (30, 70)),
        poly((44, 70), (44, 98), (38, 98), close=False), poly((56, 70), (56, 98), (62, 98), close=False),
        poly((44, 30), (26, 50), close=False), poly((56, 30), (74, 50), close=False),
    ],
    "christmas tree": [
        poly((50,
        12), (68, 38), (59, 38), (76, 62), (64, 62), (84, 88), (16, 88), (36, 62), (24, 62), (41, 38), (32, 38)),
        box(44, 88, 56, 100), [(50 + x * 0.14, 6 + y * 0.14) for x, y in star()],
        arc(48, 34, 2, 2), arc(57, 50, 2, 2), arc(42, 56, 2, 2), arc(34, 78, 2, 2), arc(52, 74, 2, 2),
        arc(68, 80, 2, 2),
    ],
    "rocket": [
        [*arc(50, 34, 16, 34, 180, 360), (66, 74), (34, 74), (34, 34)], arc(50, 36, 7, 7),
        poly((34, 52), (20, 80), (34, 74), close=False), poly((66, 52), (80, 80), (66, 74), close=False),
        poly((40, 74), (44, 92), (50, 80), (56, 98), (60, 74), close=False),
    ],
    "robot": [
        box(32, 12, 68, 38), arc(42, 23, 4, 4), arc(58, 23, 4, 4), poly((42, 32), (58, 32), close=False),
        poly((50, 12), (50, 4), close=False), arc(50, 2, 2, 2), box(26, 42, 74, 76), box(38, 50, 62, 62),
        box(14, 44, 22, 70), box(78, 44, 86, 70), box(34, 76, 44, 98), box(56, 76, 66, 98),
    ],
    "balloon": [
        arc(50, 30, 24, 30), poly((50, 60), (46, 65), (54, 65)),
        [(50 + 3 * math.sin(i / 3), 65 + i * 1.75) for i in range(21)],
    ],
    "ghost": [
        [*arc(50, 38, 30, 34, 180, 360), (80, 92), (70, 82), (60, 92), (50, 82), (40, 92), (30, 82), (20, 92),
        (20, 38)],
        arc(40, 34, 4, 6), arc(60, 34, 4, 6), arc(50, 52, 5, 6),
    ],
    "pumpkin": [
        arc(50, 58, 42, 34), arc(50, 58, 17, 34), poly((46, 24), (44, 12), (54, 10), (54, 24), close=False),
        poly((28, 52), (35, 40), (42, 52)), poly((58, 52), (65, 40), (72, 52)), arc(50, 62, 22, 16, 10, 170),
    ],
    "kite": [
        poly((50, 0), (78, 36), (50, 80), (22, 36)), poly((50, 0), (50, 80), close=False),
        poly((22, 36), (78, 36), close=False), [(50 + 8 * math.sin(i / 2.5), 80 + i * 1.6) for i in range(21)],
    ],
    "flag": [
        poly((10, 100), (10, 0), close=False),
        [*[(10 + i * 3, 4 + 4 * math.sin(i / 3)) for i in range(21)],
         *[(10 + i * 3, 40 + 4 * math.sin(i / 3)) for i in range(20, -1, -1)]],
    ],
    "gift": [
        box(14, 42, 86, 98), box(8, 26, 92, 42), poly((43, 26), (43, 98), close=False),
        poly((57, 26), (57, 98), close=False), arc(38, 17, 13, 9), arc(62, 17, 13, 9),
    ],
    "sailboat": [
        poly((6, 74), (94, 74), (80, 92), (22, 92)), poly((48, 74), (48, 4), close=False),
        [(52, 8), *[(52 + 34 * math.sin(i / 10 * math.pi / 2), 8 + 58 * i / 10) for i in range(11)], (52, 66), (52, 8)],
        [(44, 14), *[(44 - 28 * math.sin(i / 10 * math.pi / 2), 14 + 52 * i / 10) for i in range(11)], (44, 66),
        (44, 14)],
        poly((48, 4), (58, 0), (48, -4), (48, 4), close=False),
    ],
    "sun": [
        arc(50, 50, 22, 22),
        *[poly(*[(50 + r * math.cos(i * math.pi / 6), 50 + r * math.sin(i * math.pi / 6))
                 for r in (29, 38 + 8 * (i % 2 == 0))], close=False) for i in range(12)],
    ],
    "tree": [
        # A round crown with eight bumps; the trunk starts where two of them meet.
        [((50 + (26 + 6 * abs(math.sin(4 * a))) * math.cos(a)), 34 + (26 + 6 * abs(math.sin(4 * a))) * math.sin(a))
         for a in (math.radians(d) for d in range(0, 361, 5))],
        [(44, 64), (44, 84), (42, 94), (36, 100)], [(56, 64), (56, 84), (58, 94), (64, 100)],
    ],
    "fish": [
        [*arc(40, 50, 36, 20, 19, 341), (96, 30), (90, 50), (96, 70), (74, 56.5)],
        arc(18, 45, 2.5, 2.5), arc(28, 50, 4, 12, -70, 70), [(5, 54), (12, 56)], poly((30, 31), (46, 18), (54, 32)),
    ],
    "submarine": [
        arc(50, 60, 42, 18), poly((40, 43), (43, 28), (61, 28), (64, 43), close=False),
        poly((52, 28), (52, 14), (62, 14), close=False),
        arc(28, 60, 5, 5), arc(50, 60, 5, 5), arc(72, 60, 5, 5),
        poly((92, 60), (97, 60), close=False), arc(97, 53, 2.5, 7), arc(97, 67, 2.5, 7),
    ],
    "dinosaur": [
        [(6, 15), (5, 10), (10, 6), (18, 5), (24, 9), (26, 17), (29, 26), (37, 31), (48, 29), (60, 30), (72, 35),
         (84, 45), (98, 58), (84, 54), (74, 51), (74, 74), (63, 74), (62, 57), (54, 59), (46, 58), (45, 74), (34, 74),
         (33, 53), (25, 45), (20, 33), (17, 20), (12, 19), (6, 15)],
        arc(15, 10, 1.4, 1.4), poly((37, 31), (41, 23), (46, 29), close=False),
        poly((47, 29), (53, 21), (58, 30), close=False), poly((59, 30), (65, 24), (69, 34), close=False),
    ],
    "car": [
        poly((2, 36), (6, 24), (26, 21), (38, 4), (70, 4), (84, 21), (97, 25), (99, 36), (90, 36), close=False),
        poly((72, 36), (34, 36), close=False), poly((16, 36), (2, 36), close=False),
        arc(25, 36, 9, 9), arc(25, 36, 4, 4), arc(81, 36, 9, 9), arc(81, 36, 4, 4),
        poly((33, 20), (41, 8), (52, 8), (52, 20)), poly((56, 20), (56, 8), (68, 8), (77, 20)),
    ],
    "cat": [
        [*arc(50, 28, 24, 20, -50, 230), (30, -2), (44, 9), (56, 9), (70, -2), (65.4, 12.7)],
        arc(41, 24, 2.5, 3.5), arc(59, 24, 2.5, 3.5), poly((47, 31), (53, 31), (50, 34)),
        arc(46, 34, 4, 4, 0, 150), arc(54, 34, 4, 4, 180, 30),
        *[poly((side(34), y), (side(12), y + d), close=False)
          for side in (lambda v: v, lambda v: 100 - v) for y, d in ((31, -3), (34, 0), (37, 3))],
        [(36, 45), (30, 62), (28, 80), (30, 92), (38, 96), (62, 96), (70, 92), (72, 80), (70, 62), (64, 45)],
        poly((44, 96), (44, 76), close=False), poly((56, 96), (56, 76), close=False),
        [(70, 92), (82, 92), (90, 84), (90, 72), (84, 64), (86, 58)],
    ],
    "dog": [
        [(70, 30), (62, 34), (26, 34), (18, 24), (12, 14), (8, 16), (12, 30), (16, 42), (18, 60), (18, 88), (27, 88),
         (28, 64), (58, 64), (60, 88), (69, 88), (71, 60), (76, 48), (82, 42)],
        [(70, 30), (70, 14), (76, 8), (84, 8), (88, 16), (100, 20), (100, 28), (92, 32), (84, 32), (82, 42)],
        [(72, 11), (65, 14), (63, 26), (68, 30), (73, 24), (74, 14)], arc(83, 16, 1.6, 1.6), arc(98, 21, 2.4, 2.4),
    ],
    "snowman": [
        arc(50, 14, 14, 14), arc(50, 42, 19, 17), arc(50, 77, 25, 21), arc(45, 11, 1.3, 1.3), arc(55, 11, 1.3, 1.3),
        poly((50, 14), (62, 17), (50, 18)), arc(50, 15, 8, 8, 35, 145), arc(50, 36, 1.3, 1.3), arc(50, 43, 1.3, 1.3),
        arc(50, 50, 1.3, 1.3), poly((32, 38), (12, 26), close=False), poly((19, 30), (16, 20), close=False),
        poly((68, 38), (88, 26), close=False), poly((81, 30), (84, 20), close=False),
    ],
    "smiley face": [arc(50, 50, 50, 50), arc(33, 36, 4, 6), arc(67, 36, 4, 6), arc(50, 52, 28, 24, 15, 165)],
    "bicycle": [
        arc(20, 60, 18, 18), arc(80, 60, 18, 18), poly((20, 60), (38, 28), (70, 28), (45, 60)),
        poly((45, 60), (35, 22), close=False), poly((28, 22), (42, 22), close=False),
        poly((80, 60), (67, 16), (78, 12), close=False), arc(45, 60, 4, 4),
    ],
    "school bus": [
        poly((10, 48), (3, 48), (3, 6), (7, 2), (93, 2), (97, 8), (97, 48), (89, 48), close=False),
        poly((71, 48), (28, 48), close=False), arc(19, 48, 9, 9), arc(19, 48, 3.5, 3.5), arc(80, 48, 9, 9),
        arc(80, 48, 3.5, 3.5), *[box(x, 9, x + 13, 23) for x in (9, 26, 43, 60)], box(79, 9, 91, 37),
        poly((3, 30), (75, 30), close=False),
    ],
    "rainbow": [arc(50, 50, r, r, 180, 360) for r in (50, 46, 42, 38, 34, 30)],
    "flying bird": [[*arc(25, 22, 25, 20, 190, 350), *arc(75, 22, 25, 20, 190, 350)]],
    "mountain": [
        poly((0, 70), (44, 0), (66, 35), (76, 20), (108, 70), close=False),
        poly((31, 20), (38, 27), (44, 20), (50, 28), (57, 21), close=False),
        poly((68, 32), (73, 37), (78, 31), (84, 33), close=False),
    ],
    "egg": [[*arc(50, 56, 34, 50, 180, 360), *arc(50, 56, 34, 36, 0, 180)]],
    "skyscraper": [
        box(25, 10, 75, 100), poly((50, 10), (50, 0), close=False),
        *[box(x, y, x + 9, y + 9) for y in (18, 34, 50, 66) for x in (32, 45.5, 59)], box(43, 84, 57, 100),
    ],
    "pyramid": [poly((0, 80), (55, 0), (100, 80)), poly((55, 0), (70, 80), close=False)],
    "traffic cone": [poly((38, 80), (46, 4), (54, 4), (62, 80)), box(20, 80, 80, 90),
    poly((43, 32), (57, 32), close=False),
                     poly((41, 52), (59, 52), close=False)],
}  # fmt: skip


def main() -> None:
    """Write the library."""
    picks: dict[str, str] = json.loads(PICKS.read_text(encoding="utf-8"))
    library: dict[str, list[list[list[int]]]] = {
        name: packed([smooth(s) for s in strokes]) for name, strokes in OWN.items()
    }
    for name, key_id in picks.items():
        if name in OWN:
            continue
        found = next((d for d in fetch(name) if d["key_id"] == key_id), None)
        if found is None:
            sys.exit(f"{name}: drawing {key_id} is not in the first {FIRST_BYTES} bytes")
        strokes = [list(zip(map(float, s[0]), map(float, s[1]), strict=True)) for s in found["drawing"]]
        library[name.casefold().removeprefix("the ").replace("-", " ")] = packed(
            [smooth(s) for s in strokes if len(s) > 1]
        )
    text = json.dumps(dict(sorted(library.items())), separators=(",", ":")).replace('"],"', '"],\n"')
    TARGET.write_text(text.replace("]]],", "]]],\n") + "\n", encoding="utf-8")
    print(f"{len(library)} drawings, {TARGET.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
