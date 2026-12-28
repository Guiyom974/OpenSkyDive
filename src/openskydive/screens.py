"""Reads the monitor layout and captures pixels. Captures stay in memory; nothing is written to disk."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import io
import logging
import math
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

import mss
import numpy as np
from mss.exception import ScreenShotError
from PIL import Image, ImageChops, ImageDraw

from openskydive import win32
from openskydive.geometry import Layout, Monitor, Point, Rect, View
from openskydive.win32 import shcore, user32

log = logging.getLogger(__name__)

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
_POOL: ThreadPoolExecutor | None = None
_POOL_LOCK = threading.Lock()
_GRABBER_LOCAL = threading.local()


def _pool() -> ThreadPoolExecutor:
    """Return the shared image-processing thread pool, created lazily on first large operation (CR53)."""
    global _POOL  # noqa: PLW0603 - one lazy worker pool per process
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = ThreadPoolExecutor(_PARTS, thread_name_prefix="pictures")
    return _POOL


class _GrabberHolder:
    """Owns one thread-local ``mss.MSS`` instance and closes its Win32 GDI handles on thread teardown (CR54)."""

    __slots__ = ("mss",)

    def __init__(self) -> None:
        self.mss: mss.base.MSSBase | None = mss.MSS()

    def close(self) -> None:
        """Release underlying Win32 DC/DIB handles idempotently."""
        inst, self.mss = self.mss, None
        if inst is not None:
            try:
                inst.close()
            except Exception as exc:  # noqa: BLE001 - best-effort cleanup of GDI handles on thread exit
                log.debug("mss grabber close ignored: %s", exc)

    def __del__(self) -> None:
        self.close()


def _grabber() -> mss.base.MSSBase:
    """Return a thread-local MSS grabber so captures avoid re-creating GDI DCs on every call (CR54)."""
    holder: _GrabberHolder | None = getattr(_GRABBER_LOCAL, "holder", None)
    if holder is None or holder.mss is None:
        holder = _GrabberHolder()
        _GRABBER_LOCAL.holder = holder
    assert holder.mss is not None  # noqa: S101 - just created
    return holder.mss


class RawCapture:
    """Raw BGRA desktop capture that defers ``BGRX -> RGB`` Pillow conversion until pixels are actually read (CR54)."""

    __slots__ = ("_bgra", "_image", "size")

    def __init__(self, size: tuple[int, int], bgra: bytes) -> None:
        """Keep raw ``bgra`` bytes and ``size`` without copying into a PIL image yet."""
        self.size = size
        self._bgra = bgra
        self._image: Image.Image | None = None

    @property
    def image(self) -> Image.Image:
        """Convert to an RGB :class:`PIL.Image.Image` on first access and cache it."""
        if self._image is None:
            self._image = Image.frombytes("RGB", self.size, self._bgra, "raw", "BGRX")
        return self._image


def capture_raw(region: Rect) -> RawCapture:
    """Capture ``region`` as raw BGRA bytes without eager RGB conversion (CR54)."""
    box = {"left": region.left, "top": region.top, "width": region.width, "height": region.height}
    try:
        shot = _grabber().grab(box)
    except (ScreenShotError, OSError, AttributeError):
        # A display change or stale DC invalidates the thread-local grabber; recreate once cleanly.
        old: _GrabberHolder | None = getattr(_GRABBER_LOCAL, "holder", None)
        _GRABBER_LOCAL.holder = None
        if old is not None:
            old.close()
        shot = _grabber().grab(box)
    return RawCapture(shot.size, shot.bgra)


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
    return capture_raw(region).image


_REAL_CAPTURE = capture


def capture_lazy(region: Rect) -> RawCapture | Image.Image:
    """Return a lazy :class:`RawCapture` in production, or call monkeypatched :func:`capture` in tests (CR54)."""
    if capture is _REAL_CAPTURE:
        return capture_raw(region)
    return capture(region)


def to_image(shot: RawCapture | Image.Image) -> Image.Image:
    """Return a PIL image from either a lazy :class:`RawCapture` or an already-converted :class:`PIL.Image.Image`."""
    return shot.image if isinstance(shot, RawCapture) else shot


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
    for start, part in zip(starts, _pool().map(band, starts), strict=True):
        whole.paste(part, (0, start) if axis == 0 else (start, 0))
    return whole


def _both[T](work: Callable[[Image.Image], T], first: Image.Image, second: Image.Image) -> tuple[T, T]:
    """Return ``work`` of two pictures, done side by side when they are large."""
    if _PARTS < 2 or first.width * first.height < PARALLEL_PIXELS:
        return work(first), work(second)
    other = _pool().submit(work, second)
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


# Pixels at each edge of a sheet that may belong to its frame.
SHEET_FRAME = 3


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


def find_sheet(image: Image.Image, region: Rect, ribbon_bottom: int | None = None) -> Rect | None:
    """Return the whole sheet of a paint app inside ``region``, or ``None`` if there is no margin around it.

    :func:`find_canvas` looks for white, so once the water is blue it takes the white fish for the sheet. This looks for
    what does not have the colour of the margin instead. A few pixels at the edges are left out, as they belong to the
    frame.
    """
    pixels = np.asarray(image.convert("RGB")).astype(np.int16)
    height, width = pixels.shape[:2]
    top = max(0, ribbon_bottom - region.top) if ribbon_bottom is not None else int(0.24 * height)
    if width < 80 or height - top < 80:
        return None
    work = pixels[top:]
    side = max(4, width // 100)
    margin = np.concatenate((work[:, :side].reshape(-1, 3), work[:, -side:].reshape(-1, 3)))
    colours, counts = np.unique(margin, axis=0, return_counts=True)
    drawn = np.abs(work - colours[int(np.argmax(counts))]).max(axis=2) > 6
    columns = _longest_run(drawn.mean(axis=0) >= 0.5, max_gap=2)
    if columns is None or columns[0] == 0 or columns[1] == width:
        return None
    rows = _longest_run(drawn[:, columns[0] : columns[1]].mean(axis=1) >= 0.95, max_gap=2)
    if rows is None or columns[1] - columns[0] < 0.2 * width or rows[1] - rows[0] < 0.2 * (height - top):
        return None
    return Rect(
        region.left + columns[0] + SHEET_FRAME,
        region.top + top + rows[0] + SHEET_FRAME,
        region.left + columns[1] - SHEET_FRAME,
        region.top + top + rows[1] - SHEET_FRAME,
    )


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


def marked_view(
    point: Point, around: Rect, bounds: Rect, mask: Sequence[Rect] = (), *, margin: int = 120, longest: int = 640
) -> Image.Image:
    """Return a picture of all of ``around`` with the magenta square of :func:`marked_crop` at ``point``.

    A close look at the middle of something large shows nothing but its colour: at the right spot inside a drawn fish
    the decision model gave 0.29, and 0.98 once it saw the whole fish. The square is drawn after shrinking, so that it
    always looks the same to the model.
    """
    region = bounds.intersect(
        Rect(around.left - margin, around.top - margin, around.right + margin, around.bottom + margin)
    )
    image = mask_rects(capture(region), region, mask)
    factor = min(1.0, longest / max(region.width, region.height))
    if factor < 1.0:
        size = (max(1, round(region.width * factor)), max(1, round(region.height * factor)))
        image = image.resize(size, Image.Resampling.LANCZOS)
    x, y = round((point.x - region.left) * factor), round((point.y - region.top) * factor)
    draw = ImageDraw.Draw(image)
    for half, width, colour in ((31, 5, "white"), (30, 3, "magenta")):
        draw.rectangle((x - half, y - half, x + half, y + half), outline=colour, width=width)
    return image


def is_plain(point: Point, bounds: Rect, half: int = 30) -> bool:
    """Return whether there is only one colour around ``point``, so that a close look cannot tell what it belongs to."""
    region = bounds.intersect(Rect(point.x - half, point.y - half, point.x + half, point.y + half))
    pixels = np.asarray(capture(region))
    return bool((pixels.max(axis=(0, 1)).astype(np.int16) - pixels.min(axis=(0, 1)) <= 6).all())


def drawn_share(before: Image.Image, after: Image.Image, strokes: Sequence[Sequence[Point]], region: Rect) -> float:
    """Return which share of the planned strokes really appeared between two captures of ``region``.

    A change alone proves little: a stray mark is one, too. So every planned line is followed, and points count only
    where something changed next to them. Where a line runs over older ink, nothing has to change.
    """
    old = np.asarray(before if before.mode == "RGB" else before.convert("RGB"))
    new = np.asarray(after if after.mode == "RGB" else after.convert("RGB"))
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
    height, width = old.shape[:2]
    reach = 4
    # Restrict diffing and integral-image sums to the tight padded bounding box of the planned stroke points (CR53).
    x0, x1 = max(0, int(columns.min()) - reach), min(width, int(columns.max()) + reach + 1)
    y0, y1 = max(0, int(rows.min()) - reach), min(height, int(rows.max()) + reach + 1)
    near = _any_around(_differs(new[y0:y1, x0:x1], old[y0:y1, x0:x1]), columns - x0, rows - y0, reach)
    near_count = int(np.count_nonzero(near))
    if near_count == len(near):
        return 1.0
    # Only points where nothing changed need the paper-occupancy check to distinguish ink-over-ink from misses (CR53).
    miss_cols, miss_rows = columns[~near], rows[~near]
    mx0, mx1 = max(0, int(miss_cols.min()) - reach), min(width, int(miss_cols.max()) + reach + 1)
    my0, my1 = max(0, int(miss_rows.min()) - reach), min(height, int(miss_rows.max()) + reach + 1)
    # One number per colour: finding the most common one that way is many times faster than comparing rows of three.
    sample = old[::7, ::7].reshape(-1, 3).astype(np.uint32)
    colours, counts = np.unique(sample[:, 0] << 16 | sample[:, 1] << 8 | sample[:, 2], return_counts=True)
    common = int(colours[counts.argmax()])
    paper = np.array([common >> 16, common >> 8 & 255, common & 255], dtype=np.uint8)
    miss_occupied = _any_around(_differs(old[my0:my1, mx0:mx1], paper), miss_cols - mx0, miss_rows - my0, reach)
    total = near_count + int(np.count_nonzero(~miss_occupied))
    return near_count / total if total else 0.0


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


def _shrink_gray(picture: Image.Image, small: tuple[int, int]) -> Image.Image:
    """Return ``picture.convert("L").resize(small)`` (exact BICUBIC), parallelized across bands when large (CR53)."""
    width, height = picture.size
    if _PARTS < 2 or width * height < PARALLEL_PIXELS:
        return picture.convert("L").resize(small)
    # Pillow's 2-pass BICUBIC does width first unless height shrinks >2x more than width; small is 1/4 on both axes.
    if height - small[1] > (width - small[0]) * 2:
        return picture.convert("L").resize(small)
    bands = max(2, _PARTS // 2)
    step = -(-height // bands)
    starts = range(0, height, step)

    def strip(start: int) -> Image.Image:
        stop = min(height, start + step)
        part = picture.crop((0, start, width, stop)).convert("L")
        return part.resize((small[0], stop - start), Image.Resampling.BICUBIC)

    wide = Image.new("L", (small[0], height))
    for start, part in zip(starts, _pool().map(strip, starts), strict=True):
        wide.paste(part, (0, start))
    return wide.resize(small, Image.Resampling.BICUBIC)


def changed_fraction(before: Image.Image, after: Image.Image) -> float:
    """Return which share of the pixels differs noticeably between two captures of the same region."""
    if before.size != after.size:
        return 1.0
    small = (max(1, before.width // 4), max(1, before.height // 4))
    # Never nest _both() around _shrink_gray(): both share _pool(), which would deadlock under concurrent callers.
    difference = ImageChops.difference(_shrink_gray(before, small), _shrink_gray(after, small))
    histogram = difference.histogram()
    return sum(histogram[16:]) / (small[0] * small[1])


def _sample_columns(picture: Image.Image, columns: Sequence[int]) -> np.ndarray:
    """Extract only ``columns`` as grayscale float32 without converting the whole frame (CR53)."""
    height = picture.height
    if picture.mode == "L":
        return np.asarray(picture)[:, columns].astype(np.float32)
    strips = [np.asarray(picture.crop((x, 0, x + 1, height)).convert("L"), dtype=np.float32)[:, 0] for x in columns]
    return np.column_stack(strips)


def _best_shift_cost(
    a: np.ndarray, b: np.ndarray, height: int, stride: int, limit: int
) -> tuple[int, float, float] | None:
    """Evaluate all candidate scroll shifts in vectorized NumPy over residue classes (CR53)."""
    min_span = height // 4
    cols = a.shape[1]
    a0 = a[0::stride]
    b0 = b[0::stride]
    zero_count = (height + stride - 1) // stride
    if height < min_span or zero_count == 0:
        return None
    zero = float(np.mean(np.abs(a0[:zero_count] - b0[:zero_count])))

    shifts_list = [
        shift for shift in range(-limit, limit + 1, 2) if min(height, height - shift) - max(0, -shift) >= min_span
    ]
    if not shifts_list:
        return None
    costs = np.full(len(shifts_list), np.inf, dtype=np.float64)

    # Group by (sign, residue mod stride) so every shift in a group shares one strided base array.
    pos_groups: dict[int, list[tuple[int, int, int]]] = {}
    neg_groups: dict[int, list[tuple[int, int, int]]] = {}
    for pos, shift in enumerate(shifts_list):
        if shift >= 0:
            count = (height - shift + stride - 1) // stride
            pos_groups.setdefault(shift % stride, []).append((pos, shift // stride, count))
        else:
            s = -shift
            count = (height - s + stride - 1) // stride
            neg_groups.setdefault(s % stride, []).append((pos, s // stride, count))

    def eval_group(base: np.ndarray, shifted_src: np.ndarray, entries: list[tuple[int, int, int]]) -> None:
        positions = np.array([e[0] for e in entries], dtype=np.intp)
        qs = np.array([e[1] for e in entries], dtype=np.intp)
        counts = np.array([e[2] for e in entries], dtype=np.intp)
        max_c = int(counts.max())
        rows = np.arange(max_c, dtype=np.intp)[None, :]
        mask = rows < counts[:, None]
        src_idx = np.minimum(qs[:, None] + rows, len(shifted_src) - 1)
        # Sum float32 diffs per row then divide by exact sample count (matches np.mean over each slice).
        per_row = np.abs(base[:max_c][None, :, :] - shifted_src[src_idx]).sum(axis=2, dtype=np.float64)
        totals = np.where(mask, per_row, 0.0).sum(axis=1)
        costs[positions] = totals / (counts * cols)

    for r, entries in neg_groups.items():
        eval_group(b0, a[r::stride], entries)
    for r, entries in pos_groups.items():
        eval_group(a0, b[r::stride], entries)

    best_idx = int(np.argmin(costs))
    best_val = float(costs[best_idx])
    if best_val < zero:
        return shifts_list[best_idx], best_val, zero
    return 0, zero, zero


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
    if not columns:
        return "unknown"
    # Crop and grayscale only the 9 target columns (~284x fewer pixels on 2560x1600, exact ITU-R 601-2, CR53).
    a, b = _both(lambda picture: _sample_columns(picture, columns), before, after)
    if float(a.std()) + float(b.std()) < 4.0:
        return "unknown"
    stride = max(1, height // 160)
    limit = max(4, height // 2)
    found = _best_shift_cost(a, b, height, stride, limit)
    if found is None:
        return "unknown"
    best_shift, best, zero = found
    if abs(best_shift) <= 2:
        return "none"
    if best > zero * 0.85 or best > 25.0:
        return "unknown"
    # Scrolling down moves content up on screen, so before[y] matches after[y - k] (negative shift).
    return "down" if best_shift < 0 else "up"
