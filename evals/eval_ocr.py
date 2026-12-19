"""Measures CR15 local OCR accuracy on a 20-target synthetic canvas test page (and optionally vs Holo by sight).

``--check`` renders an offscreen 20-target canvas image at 1080p, runs local Windows OCR, verifies every click
resolves inside its target word's bounding box within 400 ms, and reports accuracy without touching the real desktop.
``--vision`` compares accuracy and latency against Holo3.1-4B ``Grounder.find`` when models are running.

Usage: uv run python evals/eval_ocr.py [--check] [--vision]
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from openskydive.geometry import Rect
from openskydive.ocr import Ocr, word_matches

LABELS: tuple[str, ...] = (
    "Dashboard",
    "Projects",
    "Exports",
    "Settings",
    "Archive",
    "Publish",
    "Duplicate",
    "Refresh",
    "Download",
    "Filters",
    "Calendar",
    "History",
    "Preview",
    "Comment",
    "Rename",
    "Delete",
    "Profile",
    "Billing",
    "Shortcuts",
    "Signout",
)


def render_canvas_page(size: tuple[int, int] = (1920, 1080)) -> tuple[Image.Image, dict[str, Rect]]:
    """Render 20 labelled canvas buttons onto a 1080p synthetic image and return their true bounding boxes."""
    image = Image.new("RGB", size, (246, 247, 250))
    draw = ImageDraw.Draw(image)
    font_path = Path("C:/Windows/Fonts/segoeuib.ttf")
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont = (
        ImageFont.truetype(str(font_path), 24) if font_path.is_file() else ImageFont.load_default()
    )
    truth: dict[str, Rect] = {}
    cols, start_x, start_y, col_w, row_h = 4, 120, 140, 420, 170
    for idx, label in enumerate(LABELS):
        col, row = idx % cols, idx // cols
        x0 = start_x + col * col_w
        y0 = start_y + row * row_h
        box = Rect(x0, y0, x0 + 260, y0 + 68)
        draw.rounded_rectangle(box, radius=10, fill=(230, 234, 242), outline=(140, 148, 165), width=2)
        draw.text((x0 + 36, y0 + 18), label, fill=(20, 24, 32), font=font)
        truth[label] = box
    return image, truth


def evaluate_ocr() -> tuple[int, int, float]:
    """Run local Windows OCR on the 20-target canvas and return ``(hits, total, elapsed_ms)``."""
    image, truth = render_canvas_page()
    region = Rect(0, 0, image.width, image.height)
    ocr = Ocr()
    try:
        _ = ocr.available_languages()
        started = time.perf_counter()
        result = ocr.read_image(image, region)
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        ocr.close()

    hits = 0
    for label, expected_box in truth.items():
        matched = [w for w in result.words if word_matches(label, w.text, allow_fuzzy=True)]
        if len(matched) == 1 and expected_box.contains(matched[0].rect.center):
            hits += 1
    return hits, len(truth), elapsed_ms


def main() -> int:
    """Run the 20-click OCR evaluation (and optional Holo vision comparison)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="run offline 20-click Windows OCR evaluation only")
    parser.add_argument("--vision", action="store_true", help="also compare against Holo3.1-4B sight")
    args = parser.parse_args()

    hits, total, elapsed_ms = evaluate_ocr()
    print(f"ocr: {hits}/{total} targets clicked inside box in {elapsed_ms:.1f} ms")
    if args.check or not args.vision:
        return 0 if hits == total and elapsed_ms < 400.0 else 1

    from openskydive.engine import HOLO, VISION_SLOT, Engine
    from openskydive.grounder import Grounder

    image, truth = render_canvas_page()
    region = Rect(0, 0, image.width, image.height)
    with Engine().start((HOLO,)) as engine:
        grounder = Grounder(engine.client("holo"), VISION_SLOT)
        vision_hits = 0
        started = time.perf_counter()
        for label, expected_box in truth.items():
            # Evaluate on the synthetic image without touching the desktop.
            from openskydive import grounder as grounder_mod

            orig_capture = grounder_mod.capture
            grounder_mod.capture = lambda _r: image
            try:
                pt = grounder.find(region, f'the "{label}" button')
            finally:
                grounder_mod.capture = orig_capture
            vision_hits += int(expected_box.contains(pt))
        vision_ms = (time.perf_counter() - started) * 1000
    print(f"holo-vision: {vision_hits}/{total} targets inside box in {vision_ms:.0f} ms total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
