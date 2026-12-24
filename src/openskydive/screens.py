"""Reads the monitor layout and captures pixels. Captures stay in memory; nothing is written to disk."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import io
import math
import os
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

import mss
import numpy as np
from PIL import Image, ImageChops, ImageDraw

from openskydive import win32
from openskydive.geometry import Layout, Monitor, Point, Rect, View
from openskydive.win32 import shcore, user32

# The vision model cuts pictures into 32 pixel squares and points accurately only with 1024 of them or more: on a
# 640 pixel picture its points were off by up to 6% of the width, at this size by 0.5%. Above the upper limit the engine
# would shrink the picture itself; doing it here keeps the conversion exact.
PATCH = 32
MIN_PIXELS = 1024 * PATCH * PATCH
MAX_PIXELS = 1280 * PATCH * PATCH

# Pillow and NumPy let go of the interpreter lock while they work, so plain threads use more cores. Below this many
# source pixels the hand-over costs more than it saves.
PARALLEL_PIXELS = 1_000_000
_PARTS = max(1, min(8, (os.cpu_count() or 1) // 2))
_POOL = ThreadPoolExecutor(_PARTS, thread_name_prefix="pictures")


def read_layout() -> Layout:
    """Return all monitors in physical pixels.

    Raises:
        OSError: if Windows reports no monitor.
    """
    found: list[Monitor] = []

    def visit(handle: int, _dc: int, _rect: object, _data: int) -> bool:
        info = win32.MONITORINFOEXW(cbSize=ctypes.sizeof(win32.MONITORINFOEXW))
        if user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            dpi_x, dpi_y = wt.UINT(96), wt.UINT(96)
            shcore.GetDpiForMonitor(handle, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            found.append(
                Monitor(
                    device=info.szDevice,
                    rect=_rect_of(info.rcMonitor),
                    work=_rect_of(info.rcWork),
                    scale=dpi_x.value / 96,
                    primary=bool(info.dwFlags & win32.MONITORINFOF_PRIMARY),
                )
            )
        return True

    user32.EnumDisplayMonitors(None, None, win32.ENUM_MONITORS_PROC(visit), 0)
    if not found:
        raise OSError("Windows reports no monitor")
    return Layout(tuple(found))


def _rect_of(rect: wt.RECT) -> Rect:
    return Rect(rect.left, rect.top, rect.right, rect.bottom)


def capture(region: Rect) -> Image.Image:
    """Capture ``region`` of the desktop at full resolution."""
    # A capture object is bound to the thread that made it, so one is made per call; it costs about a millisecond.
    with mss.MSS() as grabber:
        shot = grabber.grab({"left": region.left, "top": region.top, "width": region.width, "height": region.height})
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def fit(image: Image.Image, region: Rect) -> tuple[Image.Image, View]:
    """Resize ``image`` of ``region`` to what the vision model needs; return it with the matching coordinate view."""
    pixels = image.width * image.height
    factor = (min(max(pixels, MIN_PIXELS), MAX_PIXELS) / pixels) ** 0.5
    # Whole squares, rounded up for small pictures and down for large ones, so that the engine resizes nothing.
    whole = math.ceil if factor > 1 else math.floor
    size = (
        max(1, whole(image.width * factor / PATCH)) * PATCH,
        max(1, whole(image.height * factor / PATCH)) * PATCH,
    )
    if size != image.size:
        image = resized(image, size)
    return image, View(region, image.width, image.height)


def resized(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Return ``image.resize(size, LANCZOS)``, byte for byte the same, computed on several cores.

    A resize is two passes, one per axis. The width pass treats every row on its own and the height pass every column,
    so each pass may be cut into bands across the other axis without any filter reaching over a cut. Pillow does the
    height pass first when the height shrinks by more than twice as many pixels as the width does (``Resample.c``);
    the same order is needed, because each pass rounds. ``tests/test_parallel_pictures.py`` compares with Pillow, so
    that a new Pillow with another rule is noticed.
    """
    width, height = image.size
    if _PARTS < 2 or width * height < PARALLEL_PIXELS or image.mode not in ("RGB", "L"):
        return image.resize(size, Image.Resampling.LANCZOS)
    shrunk_height, shrunk_width = height - size[1], width - size[0]
    for axis in (1, 0) if shrunk_height > 0 and shrunk_height > shrunk_width * 2 else (0, 1):
        if image.size[axis] != size[axis]:
            image = _one_pass(image, axis, size[axis])
    return image


def _one_pass(image: Image.Image, axis: int, length: int) -> Image.Image:
    """Resize ``image`` along one axis (0 = width) in bands that run along that axis."""
    across = image.size[1 - axis]
    step = -(-across // _PARTS)
    starts = range(0, across, step)

    def band(start: int) -> Image.Image:
        stop = min(across, start + step)
        box = (0, start, image.width, stop) if axis == 0 else (start, 0, stop, image.height)
        shape = (length, stop - start) if axis == 0 else (stop - start, length)
        return image.crop(box).resize(shape, Image.Resampling.LANCZOS)

    whole = Image.new(image.mode, (length, across) if axis == 0 else (across, length))
    for start, part in zip(starts, _POOL.map(band, starts), strict=True):
        whole.paste(part, (0, start) if axis == 0 else (start, 0))
    return whole


def _both[T](work: Callable[[Image.Image], T], first: Image.Image, second: Image.Image) -> tuple[T, T]:
    """Return ``work`` of two pictures, done side by side when they are large."""
    if _PARTS < 2 or first.width * first.height < PARALLEL_PIXELS:
        return work(first), work(second)
    other = _POOL.submit(work, second)
    return work(first), other.result()


def to_jpeg(image: Image.Image, quality: int = 90) -> bytes:
    """Encode ``image`` for a model server."""
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


def enlarged(image: Image.Image, factor: int = 2) -> Image.Image:
    """Return ``image`` enlarged, which helps the decision model read small text."""
    return image.resize((image.width * factor, image.height * factor), Image.Resampling.LANCZOS)


def mask_rects(image: Image.Image, region: Rect, blocked: Sequence[Rect]) -> Image.Image:
    """Cover any overlap between ``region`` and ``blocked`` rectangles with solid dark blocks before vision sees it."""
    if not blocked:
        return image
    overlaps = [region.intersect(r) for r in blocked]
    overlaps = [r for r in overlaps if r.area > 0]
    if not overlaps:
        return image
    masked = image.copy()
    draw = ImageDraw.Draw(masked)
    for overlap in overlaps:
        box = (
            overlap.left - region.left,
            overlap.top - region.top,
            overlap.right - region.left,
            overlap.bottom - region.top,
        )
        draw.rectangle(box, fill=(18, 18, 22))
    return masked


def _longest_run(flags: np.ndarray, max_gap: int = 16) -> tuple[int, int] | None:
    """Return ``(start, end)`` of the longest mostly-True slice, bridging gaps up to ``max_gap``."""
    indices = np.flatnonzero(flags)
    if indices.size == 0:
        return None
    best_start = cur_start = int(indices[0])
    best_end = cur_end = int(indices[0]) + 1
    for idx_val in indices[1:]:
        idx = int(idx_val)
        if idx - cur_end <= max_gap:
            cur_end = idx + 1
        else:
            if cur_end - cur_start > best_end - best_start:
                best_start, best_end = cur_start, cur_end
            cur_start, cur_end = idx, idx + 1
    if cur_end - cur_start > best_end - best_start:
        best_start, best_end = cur_start, cur_end
    return best_start, best_end


def find_canvas(image: Image.Image, region: Rect, ribbon_bottom: int | None = None) -> Rect:
    """Locate the white drawing canvas inside ``region`` (for apps like MS Paint), with a safe inset fallback.

    Args:
        image: Capture of ``region``.
        region: Desktop pixel rectangle corresponding to ``image``.
        ribbon_bottom: Optional desktop Y coordinate just below the ribbon/toolbar.

    Returns:
        Desktop pixel rectangle safely inset inside the drawing sheet.
    """
    h, w = image.height, image.width
    if w < 80 or h < 80:
        return region
    if ribbon_bottom is not None:
        local_top = ribbon_bottom - region.top
        y_top = local_top if int(0.12 * h) <= local_top <= int(0.45 * h) else int(0.24 * h)
    else:
        y_top = int(0.24 * h)
    y_bot = max(y_top + 40, h - 44)
    if y_bot > h:
        y_bot = h

    rgb = np.asarray(image)
    strip = rgb[y_top:y_bot, :, :]
    white = (strip[:, :, 0] >= 250) & (strip[:, :, 1] >= 250) & (strip[:, :, 2] >= 250)
    row_run = _longest_run(white.mean(axis=1) >= 0.25)
    if row_run is not None:
        r0, r1 = row_run
        col_run = _longest_run(white[r0:r1, :].mean(axis=0) >= 0.25)
        if col_run is not None:
            c0, c1 = col_run
            sheet_w, sheet_h = c1 - c0, r1 - r0
            if sheet_w >= int(0.20 * w) and sheet_h >= int(0.20 * h):
                pad = min(16, sheet_w // 10, sheet_h // 10)
                return Rect(
                    region.left + c0 + pad,
                    region.top + y_top + r0 + pad,
                    region.left + c1 - pad,
                    region.top + y_top + r1 - pad,
                )

    pad_x = max(24, int(0.05 * w))
    return Rect(
        region.left + pad_x,
        region.top + y_top + 12,
        region.right - pad_x,
        max(region.top + y_top + 40, region.top + y_bot - 12),
    )


def marked_crop(point: Point, bounds: Rect, size: int = 420, mask: Sequence[Rect] = ()) -> Image.Image:
    """Capture the surroundings of ``point`` with a magenta square around it, for a person or the decider to check.

    Of 48 markers, sizes and questions tried, this square told right from wrong spots best; a red ring did worse
    and was taken for red things on the screen (evals/eval_sight.py).
    """
    region = bounds.around(point, size, size)
    image = mask_rects(capture(region), region, mask)
    x, y = point.x - region.left, point.y - region.top
    draw = ImageDraw.Draw(image)
    for half, width, colour in ((31, 5, "white"), (30, 3, "magenta")):
        draw.rectangle((x - half, y - half, x + half, y + half), outline=colour, width=width)
    return image


def drawn_share(before: Image.Image, after: Image.Image, strokes: Sequence[Sequence[Point]], region: Rect) -> float:
    """Return which share of the planned strokes really appeared between two captures of ``region``.

    A change alone proves little: a stray mark is one, too. So every planned line is followed, and points count only
    where something changed next to them. Where a line runs over older ink, nothing has to change.
    """
    old, new = np.asarray(before.convert("RGB")), np.asarray(after.convert("RGB"))
    # One number per colour: finding the most common one that way is many times faster than comparing rows of three.
    sample = old[::7, ::7].reshape(-1, 3).astype(np.uint32)
    colours, counts = np.unique(sample[:, 0] << 16 | sample[:, 1] << 8 | sample[:, 2], return_counts=True)
    common = int(colours[counts.argmax()])
    paper = np.array([common >> 16, common >> 8 & 255, common & 255], dtype=np.uint8)
    xs: list[int] = []
    ys: list[int] = []
    for stroke in strokes:
        for start, end in zip(stroke, stroke[1:], strict=False):
            parts = max(1, max(abs(end.x - start.x), abs(end.y - start.y)) // 6)
            for index in range(parts):
                x = start.x + (end.x - start.x) * index // parts - region.left
                y = start.y + (end.y - start.y) * index // parts - region.top
                if 0 <= x < region.width and 0 <= y < region.height:
                    xs.append(x)
                    ys.append(y)
    if not xs:
        return 0.0
    columns, rows = np.array(xs), np.array(ys)
    near = _any_around(_differs(new, old), columns, rows)
    occupied = _any_around(_differs(old, paper), columns, rows)
    total = int(np.count_nonzero(near | ~occupied))
    return int(np.count_nonzero(near)) / total if total else 0.0


def _differs(pixels: np.ndarray, other: np.ndarray) -> np.ndarray:
    """Return where any colour channel of 8-bit ``pixels`` is more than 40 away from ``other``."""
    # The larger minus the smaller stays within 8 bits, so nothing has to be widened first.
    apart = np.maximum(pixels, other) - np.minimum(pixels, other) > 40
    return np.asarray(apart[:, :, 0] | apart[:, :, 1] | apart[:, :, 2])


def _any_around(flags: np.ndarray, columns: np.ndarray, rows: np.ndarray, reach: int = 4) -> np.ndarray:
    """Return for each point whether ``flags`` is set within ``reach`` pixels of it, in any direction.

    Running totals answer that with four lookups per point, instead of a filter over the whole picture.
    """
    height, width = flags.shape
    totals = np.zeros((height + 1, width + 1), dtype=np.int32)
    np.cumsum(np.cumsum(flags, axis=0, dtype=np.int32), axis=1, out=totals[1:, 1:])
    top, bottom = np.maximum(rows - reach, 0), np.minimum(rows + reach + 1, height)
    left, right = np.maximum(columns - reach, 0), np.minimum(columns + reach + 1, width)
    inside = totals[bottom, right] - totals[top, right] - totals[bottom, left] + totals[top, left]
    return np.asarray(inside > 0)


def changed_fraction(before: Image.Image, after: Image.Image) -> float:
    """Return which share of the pixels differs noticeably between two captures of the same region."""
    if before.size != after.size:
        return 1.0
    small = (max(1, before.width // 4), max(1, before.height // 4))
    difference = ImageChops.difference(*_both(lambda picture: picture.convert("L").resize(small), before, after))
    histogram = difference.histogram()
    return sum(histogram[16:]) / (small[0] * small[1])


def scroll_direction(before: Image.Image, after: Image.Image) -> str:
    """Return which way the content moved between two captures of the same region (R3).

    Returns:
        ``"up"`` or ``"down"`` when the content clearly moved that way on screen, ``"none"`` when it stayed put, and
        ``"unknown"`` when the two pictures do not look like the same page shifted (a new page, a nearly blank one).
        Content that scrolled down moves up on screen, so ``"down"`` means later rows match earlier rows.
    """
    if before.size != after.size or before.width < 8 or before.height < 16:
        return "unknown"
    height, width = before.height, before.width
    # Evenly spaced columns, so a fixed sidebar that never scrolls does not drown the moving content.
    columns = [x for x in range(width // 12, width - width // 12, max(1, width // 10))][:9]
    # Only these columns are ever compared, so only they are kept and turned into numbers to calculate with.
    a, b = _both(lambda picture: np.asarray(picture.convert("L"))[:, columns].astype(np.float32), before, after)
    if not columns or float(a.std()) + float(b.std()) < 4.0:
        return "unknown"
    stride = max(1, height // 160)
    limit = max(4, height // 2)

    def cost(shift: int) -> float | None:
        top, bottom = max(0, -shift), min(height, height - shift)
        if bottom - top < height // 4:
            return None
        return float(np.mean(np.abs(a[top:bottom:stride] - b[top + shift : bottom + shift : stride])))

    zero = cost(0)
    if zero is None:
        return "unknown"
    best_shift, best = 0, zero
    for shift in range(-limit, limit + 1, 2):
        value = cost(shift)
        if value is not None and value < best:
            best_shift, best = shift, value
    if abs(best_shift) <= 2:
        return "none"
    if best > zero * 0.85 or best > 25.0:
        return "unknown"
    return "down" if best_shift > 0 else "up"
