"""Measures finding things by sight (R5) on every monitor, with the test window as ground truth.

Reports how often the point lands on the target, and how the decision model scores right and wrong points, which is
where :data:`openskydive.desktop.MATCH_MIN` comes from.

Usage: uv run python evals/eval_sight.py [--picture FOLDER]
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import ImageDraw

from openskydive import screens, windows
from openskydive.decider import Decider
from openskydive.engine import VISION_SLOT, Engine
from openskydive.geometry import Point, Rect
from openskydive.grounder import Grounder
from openskydive.uia import Uia

SCRIPT = Path(__file__).parent.parent / "tests/target_window.py"
# Circle positions inside the canvas, in unscaled pixels, as drawn by the test window.
SHAPES = {"red": (20, 14), "blue": (130, 46), "green": (240, 20), "orange": (350, 50), "purple": (460, 16)}
# Things that are not in the window; the vision model still answers with a point.
ABSENT = (
    "the yellow triangle",
    'the button "Delete everything"',
    "the shopping cart icon",
    "the green square",
    'the link "Sign in"',
    "the search box",
    'the button "Button 47"',
    "the photo of a dog",
    "the play button of the video",
    "the pink circle",
)


def targets(uia: Uia, hwnd: int, scale: float) -> dict[str, Rect]:
    """Return what to look for and the exact rectangle of each."""
    elements, _ = uia.snapshot(hwnd, [], "")
    found = {f'the button "{e.name}"': e.rect for e in elements if e.type == "Button" and e.name.startswith("Button")}
    for element in elements:
        if element.type == "CheckBox":
            found["the Night light checkbox"] = element.rect
        # The third row is cut off at the bottom of the list, so there is little of it to see.
        if element.type == "ListItem" and element.name != "Row 3":
            found[f'the list entry "{element.name}"'] = element.rect
        if element.name == "Title":
            found["the text field in the row below the list, on the left"] = element.rect
    label = next(e for e in elements if e.name == "Pictures")
    # The canvas starts below the "Pictures" label row, at the same left edge.
    left, top = label.rect.left, label.rect.bottom + round(6 * scale)
    for colour, (x, y) in SHAPES.items():
        corner = Point(left + round(x * scale), top + round(y * scale))
        size = round(26 * scale)
        found[f"the {colour} circle"] = Rect(corner.x, corner.y, corner.x + size, corner.y + size)
    return found


def ensure_visible(hwnd: int, rects: list[Rect]) -> None:
    """Bring the test window back to the front when something covers a target; a covered target proves nothing."""
    if any(windows.root_at(rect.center) != hwnd for rect in rects):
        print("  (another window was in front of the test window; brought it back)")
        windows.focus(hwnd)
        time.sleep(1)


def opinion(decider: Decider, what: str, point: Point, region: Rect) -> float:
    """Ask the decision model about ``point`` exactly as the app does."""
    return decider.matches(what, screens.to_jpeg(screens.enlarged(screens.marked_crop(point, region))))


def draw_points(region: Rect, wanted: dict[str, Rect], spots: dict[str, Point], path: Path) -> None:
    """Save what the model saw, with the expected rectangles in green and its points in red."""
    picture = screens.capture(region)
    draw = ImageDraw.Draw(picture)
    for what, rect in wanted.items():
        draw.rectangle(
            [v - o for v, o in zip(rect, (region.left, region.top) * 2, strict=True)], outline="lime", width=2
        )
        x, y = spots[what].x - region.left, spots[what].y - region.top
        draw.line((x - 8, y, x + 8, y), fill="red", width=2)
        draw.line((x, y - 8, x, y + 8), fill="red", width=2)
    picture.save(path)


def main() -> int:
    """Run the measurement on every monitor."""
    sys.stdout.reconfigure(encoding="utf-8")
    layout, uia = screens.read_layout(), Uia()
    right, wrong, absent, times, whole_times = [], [], [], [], []
    hits = whole = total = 0
    with Engine().start() as engine:
        grounder, decider = Grounder(engine.client("holo"), VISION_SLOT), Decider(engine.client("decider"))
        for monitor in layout.monitors:
            place = [str(v) for v in (monitor.work.left + 200, monitor.work.top + 60, 900, 800)]
            log = Path(tempfile.gettempdir()) / "osd-sight.jsonl"
            process = subprocess.Popen([sys.executable, str(SCRIPT), *place, "--log", str(log)])
            try:
                while not (shown := [w for w in windows.list_windows() if w.title == "OpenSkyDive test target"]):
                    time.sleep(0.1)
                windows.focus(shown[0].hwnd)
                time.sleep(1)
                region = monitor.rect.intersect(windows.rect_of(shown[0].hwnd))
                wanted = targets(uia, shown[0].hwnd, monitor.scale)
                spots = {}
                for what, rect in wanted.items():
                    ensure_visible(shown[0].hwnd, list(wanted.values()))
                    started = time.perf_counter()
                    point = spots[what] = grounder.find(region, what)
                    times.append((time.perf_counter() - started) * 1000)
                    hit = rect.contains(point)
                    total, hits = total + 1, hits + hit
                    if not hit:
                        print(f"  miss on {layout.name_of(monitor)}: {what}: {tuple(point)} not in {tuple(rect)}")
                    started = time.perf_counter()
                    whole += rect.contains(grounder.find(monitor.rect, what))
                    whole_times.append((time.perf_counter() - started) * 1000)
                if "--picture" in sys.argv:
                    draw_points(region, wanted, spots, Path(sys.argv[-1]) / f"sight-{layout.name_of(monitor)}.png")
                names = list(wanted)
                for i, what in enumerate(names):
                    ensure_visible(shown[0].hwnd, list(wanted.values()))
                    for point, into in ((spots[what], right), (spots[names[(i + 5) % len(names)]], wrong)):
                        into.append((opinion(decider, what, point, region), what))
                for what in ABSENT:
                    absent.append((opinion(decider, what, grounder.find(region, what), region), what))
            finally:
                process.terminate()
    uia.close()
    times.sort()
    whole_times.sort()
    print(f"whole monitor: {whole}/{total}, median {whole_times[total // 2]:.0f} ms")
    print(f"window: {hits}/{total} on target, median {times[len(times) // 2]:.0f} ms")
    for limit in (0.2, 0.35, 0.5, 0.65, 0.8):
        kept = sum(p >= limit for p, _ in right)
        let = sum(p >= limit for p, _ in wrong)
        gone = sum(p >= limit for p, _ in absent)
        print(
            f"  decision model at {limit}: keeps {kept}/{len(right)} right points, lets {let}/{len(wrong)} wrong ones "
            f"and {gone}/{len(absent)} absent things pass"
        )
    print("  lowest right:", [(round(p, 2), w) for p, w in sorted(right)[:6]])
    print("  highest wrong:", [(round(p, 2), w) for p, w in sorted(wrong, reverse=True)[:6]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
