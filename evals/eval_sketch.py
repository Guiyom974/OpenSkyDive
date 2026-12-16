"""Checks planned pictures without touching the mouse: right things, right number, nothing missing, no overlaps.

Writes a contact sheet, because only a person can say whether a drawing looks good. Run from the project folder:
``uv run python evals/eval_sketch.py --set dev --out data/sketch-dev.png``. Needs the models.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from openskydive.composer import Composer, ComposerError
from openskydive.engine import HOLO, VISION_SLOT, Engine
from openskydive.geometry import Rect
from openskydive.sketch import Drawing, Figure, Scene, arrange, unknown_things

HERE = Path(__file__).resolve().parent
SHEET = Rect(0, 0, 1280, 720)
INKS = {
    "grey": "#7f7f7f", "brown": "#8b5a2b", "red": "#d92b2b", "orange": "#f08020", "yellow": "#d8a800",
    "green": "#22963c", "blue": "#1f78c8", "purple": "#7a3fa0", "pink": "#e06a98",
}  # fmt: skip


def compose(composer: Composer, request: str) -> tuple[Scene, Drawing]:
    """Plan and lay out one picture the way the app does."""
    scene = composer.plan(request)
    extra: dict[str, Figure] = {}
    for thing in unknown_things(scene):
        with contextlib.suppress(ComposerError):  # then the drawing lists it as left out
            extra[thing] = composer.invent(thing)
    return scene, arrange(scene, SHEET, extra)


def problems(scene: Scene, drawing: Drawing, want: dict[str, int], parts: dict[str, int]) -> list[str]:
    """Compare a drawing with what was asked for."""
    # Either name is right for things that have two drawings.
    found = Counter({"birthday cake": "cake", "bus": "school bus"}.get(p.name, p.name) for p in drawing.parts)
    wrong = [f"{name}: {found[name]} instead of {count}" for name, count in want.items() if found[name] != count]
    wrong += [f"extra {name}" for name in found if name not in want and name not in {"ground", "water"}]
    planned = Counter[str]()
    for item in scene.items:
        planned[item.thing.casefold()] += item.count
    wrong += [f"{part}: {planned[part]} instead of {n}" for part, n in parts.items() if planned[part] != n]
    boxes = []
    for part in drawing.parts:
        if part.name not in {"ground", "water"}:
            xs, ys = [p.x for s in part.strokes for p in s], [p.y for s in part.strokes for p in s]
            boxes.append((part.name, Rect(min(xs), min(ys), max(xs), max(ys))))
    for i, (name, rect) in enumerate(boxes):
        for other, rect2 in boxes[i + 1 :]:
            if rect.intersect(rect2).area > 0:
                wrong.append(f"{name} overlaps {other}")
    return wrong


def picture(drawing: Drawing) -> Image.Image:
    """Render a drawing."""
    image = Image.new("RGB", (SHEET.width, SHEET.height), "white")
    pen = ImageDraw.Draw(image)
    for colour, strokes in drawing.by_colour().items():
        for stroke in strokes:
            pen.line([(p.x, p.y) for p in stroke], fill=INKS.get(colour, "black"), width=4, joint="curve")
    return image


def main() -> None:
    """Run one set of requests."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", default="dev")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    cases = json.loads((HERE / "sketch_cases.json").read_text(encoding="utf-8"))[args.set]
    font = ImageFont.truetype("arial.ttf", 20)
    cell_w, cell_h, columns = 480, 310, 4
    sheet = Image.new("RGB", (columns * cell_w, -(-len(cases) // columns) * cell_h), "#d8d8d8")
    passed = 0
    with Engine() as engine:
        engine.start((HOLO,))
        composer = Composer(engine.client("holo"), VISION_SLOT)  # type: ignore[arg-type]
        for number, case in enumerate(cases):
            started = time.perf_counter()
            try:
                scene, drawing = compose(composer, case["request"])
                wrong = problems(scene, drawing, case["want"], case.get("parts", {}))
                image = picture(drawing)
            except ComposerError as exc:
                wrong, image = [str(exc)], Image.new("RGB", (SHEET.width, SHEET.height), "white")
            passed += not wrong
            x, y = number % columns * cell_w, number // columns * cell_h
            sheet.paste(image.resize((cell_w - 8, 265), Image.Resampling.LANCZOS), (x + 4, y + 36))
            ImageDraw.Draw(sheet).text(
                (x + 8, y + 8), case["request"][:52], fill="black" if not wrong else "red", font=font
            )
            took = (time.perf_counter() - started) * 1000
            print(f"{'ok ' if not wrong else 'BAD'} {took:5.0f} ms  {case['request']}  {'; '.join(wrong)}", flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(args.out)
    print(f"{passed}/{len(cases)} as asked, pictures in {args.out}")


if __name__ == "__main__":
    main()
