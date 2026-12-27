"""Local offline text recognition via ``Windows.Media.Ocr`` (CR15).

Wraps WinRT OCR behind a small backend interface so logic is unit-testable with fakes. Captures stay in memory,
blocked windows are never read, and per-window results are cached until a downscaled grayscale thumbnail changes.

Entry points: :class:`Ocr`, :func:`available_languages`, :func:`map_box`, :func:`phrase_clusters`,
:func:`word_matches`, :func:`words_match`, :func:`text_contains`, and :func:`is_password_label`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import queue
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from PIL import Image, ImageChops

from openskydive import screens
from openskydive.geometry import Rect
from openskydive.language import fold
from openskydive.state import clean, secret_name, word_list

log = logging.getLogger(__name__)
T = TypeVar("T")

# Windows without at least this many visible named UI Automation controls fall back to local OCR.
OCR_MIN_CONTROLS = 6
# Fine enough (3x3 px blocks at 1080p, 6x6 at 4K) to catch single-word UI changes while ignoring a blinking caret.
THUMBNAIL_SIZE = (640, 360)
THUMBNAIL_DIFF_MIN = 8
THUMBNAIL_CHANGED_PIXELS = 10
FUZZY_MIN_WORD_LEN = 5
OCR_TIMEOUT_S = 2.5

_PASSWORD_LABEL_RE = re.compile(r"\b(?:password|mot\s+de\s+passe|pin)\b", re.IGNORECASE)


class OcrError(RuntimeError):
    """Windows OCR could not read text from the image."""


class OcrUnavailableError(OcrError):
    """The ``winrt`` packages or Windows OCR language packs are unavailable."""


@dataclass(frozen=True)
class OcrLanguage:
    """An installed Windows OCR language pack."""

    tag: str
    name: str


@dataclass(frozen=True)
class OcrWord:
    """One recognized word and its bounding box in desktop physical pixels."""

    text: str
    rect: Rect


@dataclass(frozen=True)
class OcrLine:
    """One recognized line of words and its bounding box in desktop physical pixels."""

    text: str
    words: tuple[OcrWord, ...]
    rect: Rect


@dataclass(frozen=True)
class OcrResult:
    """Recognized text, lines, and words for one window or region."""

    text: str
    lines: tuple[OcrLine, ...]
    words: tuple[OcrWord, ...]
    language: str = ""


class OcrBackend(Protocol):
    """Minimal interface over the Windows OCR engine so tests can replace it with fakes."""

    def available_languages(self) -> list[OcrLanguage]:
        """Return installed Windows OCR languages."""

    def recognize(self, image: Image.Image, region: Rect, lang: str = "") -> OcrResult:
        """Recognize text in ``image`` representing ``region`` in desktop pixels."""


def map_box(x: float, y: float, width: float, height: float, region: Rect, image_size: tuple[int, int]) -> Rect:
    """Map an image-space bounding box to physical desktop coordinates inside ``region``."""
    img_w, img_h = image_size
    if img_w <= 0 or img_h <= 0 or region.width <= 0 or region.height <= 0:
        return Rect(region.left, region.top, region.left + 1, region.top + 1)
    scale_x = region.width / img_w
    scale_y = region.height / img_h
    left = region.left + round(x * scale_x)
    top = region.top + round(y * scale_y)
    right = max(left + 1, region.left + round((x + width) * scale_x))
    bottom = max(top + 1, region.top + round((y + height) * scale_y))
    return Rect(left, top, right, bottom)


def thumbnail_of(image: Image.Image) -> bytes:
    """Return a compact 640x360 box-downscaled grayscale thumbnail for change detection."""
    return image.convert("L").resize(THUMBNAIL_SIZE, Image.Resampling.BOX).tobytes()


def thumbnail_changed(before: bytes, after: bytes) -> bool:
    """Return whether two thumbnails differ enough to warrant running OCR again."""
    if len(before) != len(after):
        return True
    if not before:
        return False
    img_a = Image.frombytes("L", THUMBNAIL_SIZE, before)
    img_b = Image.frombytes("L", THUMBNAIL_SIZE, after)
    histogram = ImageChops.difference(img_a, img_b).histogram()
    return sum(histogram[THUMBNAIL_DIFF_MIN:]) >= THUMBNAIL_CHANGED_PIXELS


def phrase_clusters(lines: Sequence[OcrLine], words: Sequence[OcrWord] = ()) -> list[tuple[OcrWord, str]]:
    """Pair each OCR word with the contiguous phrase on its line (e.g. "Mot de passe", "Don't save").

    Separate buttons on the same row are split when the horizontal gap exceeds 1.8x line height so risk or password
    labels do not bleed onto unrelated neighbouring controls.
    """
    paired: list[tuple[OcrWord, str]] = []
    seen_ids: set[int] = set()
    for line in lines:
        if not line.words:
            continue
        clusters: list[list[OcrWord]] = [[line.words[0]]]
        for word in line.words[1:]:
            prev = clusters[-1][-1]
            max_h = max(prev.rect.height, word.rect.height)
            same_row = abs(word.rect.center.y - prev.rect.center.y) <= max(10, max_h)
            gap = word.rect.left - prev.rect.right
            adjacent = -max(10, min(prev.rect.width, word.rect.width)) <= gap <= max(20, int(1.8 * max_h))
            if same_row and adjacent:
                clusters[-1].append(word)
            else:
                clusters.append([word])
        for cluster in clusters:
            phrase = " ".join(w.text for w in cluster)
            for word in cluster:
                paired.append((word, phrase))
                seen_ids.add(id(word))
    for word in words:
        if id(word) not in seen_ids:
            paired.append((word, word.text))
    return paired


def is_password_label(label: str) -> bool:
    """Return whether ``label`` names a password, PIN, key, token, or secret field."""
    folded = fold(label)
    return bool(_PASSWORD_LABEL_RE.search(folded)) or secret_name(label) or secret_name(folded)


def _edit_distance_le_1(first: str, second: str) -> bool:
    """Return whether two strings are within Levenshtein distance 1 (handles l/1, O/0 OCR misreads)."""
    if first == second:
        return True
    len_a, len_b = len(first), len(second)
    if abs(len_a - len_b) > 1:
        return False
    if len_a == len_b:
        return sum(a != b for a, b in zip(first, second, strict=True)) <= 1
    shorter, longer = (first, second) if len_a < len_b else (second, first)
    i = j = diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] != longer[j]:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
        else:
            i += 1
            j += 1
    return True


def _fold_words(text: str) -> list[str]:
    return word_list(fold(text))


def word_matches(wanted: str, candidate: str, *, allow_fuzzy: bool = True) -> bool:
    """Compare single tokens using macro accent/case folding plus edit distance 1 for 5+ letter words."""
    left, right = fold(wanted).casefold(), fold(candidate).casefold()
    if left == right:
        return True
    if not allow_fuzzy or len(left) < FUZZY_MIN_WORD_LEN:
        return False
    return _edit_distance_le_1(left, right)


def words_match(wanted_words: Sequence[str], candidate_words: Sequence[str], *, allow_fuzzy: bool = True) -> bool:
    """Compare two word sequences token-by-token using :func:`word_matches`."""
    if len(wanted_words) != len(candidate_words) or not wanted_words:
        return False
    return all(
        word_matches(wanted, candidate, allow_fuzzy=allow_fuzzy)
        for wanted, candidate in zip(wanted_words, candidate_words, strict=True)
    )


def text_contains(text: str, wanted: str, *, allow_fuzzy: bool = False) -> bool:
    """Return whether the folded words of ``wanted`` appear contiguously in ``text``."""
    target = _fold_words(wanted)
    if not target:
        return False
    haystack = _fold_words(text)
    if len(target) > len(haystack):
        return False
    exact = f" {' '.join(target)} " in f" {' '.join(haystack)} "
    if exact or not allow_fuzzy:
        return exact
    span = len(target)
    return any(words_match(target, haystack[i : i + span], allow_fuzzy=True) for i in range(len(haystack) - span + 1))


def _import_winrt() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Import WinRT OCR dependencies lazily so a missing install yields a clear error."""
    try:
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter
    except ImportError as exc:
        raise OcrUnavailableError("Windows OCR (winrt) is not installed") from exc
    return Language, BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap, OcrEngine, DataWriter


class _Worker(threading.Thread):
    """Runs WinRT OCR calls sequentially on one thread with its own asyncio event loop."""

    def __init__(self) -> None:
        super().__init__(name="ocr-worker", daemon=True)
        self.jobs: queue.SimpleQueue[tuple[Callable[[_Worker], Any], concurrent.futures.Future[Any]] | None] = (
            queue.SimpleQueue()
        )
        self.abandoned = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self.start()

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            while not self.abandoned and (job := self.jobs.get()) is not None:
                function, future = job
                try:
                    result = function(self)
                except Exception as exc:  # noqa: BLE001 - forwarded to caller through the future
                    future.set_exception(exc)
                else:
                    future.set_result(result)
        finally:
            loop.close()

    def await_coro(self, coro: Any) -> Any:
        assert self._loop is not None  # noqa: S101 - always called on the worker thread
        return self._loop.run_until_complete(coro)


class WinRtOcrBackend:
    """``Windows.Media.Ocr`` implementation backed by PyWinRT."""

    def __init__(self, timeout_s: float = OCR_TIMEOUT_S) -> None:
        self._timeout_s = timeout_s
        self._worker: _Worker | None = None
        self._lock = threading.Lock()
        self._engines: dict[str, tuple[Any, str]] = {}

    def close(self) -> None:
        """Stop the OCR worker thread."""
        with self._lock:
            if self._worker is not None:
                self._worker.jobs.put(None)
                self._worker = None
            self._engines.clear()

    def _call(self, function: Callable[[_Worker], T]) -> T:
        with self._lock:
            if self._worker is None:
                self._worker = _Worker()
            worker = self._worker
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        worker.jobs.put((function, future))
        try:
            return future.result(self._timeout_s)
        except concurrent.futures.TimeoutError:
            with self._lock:
                worker.abandoned = True
                self._worker = _Worker()
            raise OcrError("Windows OCR timed out") from None

    def available_languages(self) -> list[OcrLanguage]:
        """Return all Windows OCR language packs currently installed."""
        _, _, _, _, OcrEngine, _ = _import_winrt()

        def read(_worker: _Worker) -> list[OcrLanguage]:
            return [
                OcrLanguage(str(item.language_tag), str(item.display_name))
                for item in OcrEngine.available_recognizer_languages
            ]

        return self._call(read)

    def _pick_engine(self, lang: str, Language: Any, OcrEngine: Any) -> tuple[Any, str]:
        requested = lang.strip().casefold()
        with self._lock:
            if requested and requested in self._engines:
                return self._engines[requested]

        if requested:
            for item in OcrEngine.available_recognizer_languages:
                tag = str(item.language_tag)
                if tag.casefold() == requested or tag.casefold().startswith(f"{requested}-"):
                    engine = OcrEngine.try_create_from_language(Language(tag))
                    if engine is not None:
                        with self._lock:
                            self._engines[requested] = (engine, tag)
                        return engine, tag

        with self._lock:
            if "" in self._engines:
                return self._engines[""]

        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            for prefix in ("en", "fr"):
                for item in OcrEngine.available_recognizer_languages:
                    tag = str(item.language_tag)
                    if tag.casefold() == prefix or tag.casefold().startswith(f"{prefix}-"):
                        engine = OcrEngine.try_create_from_language(Language(tag))
                        if engine is not None:
                            break
                if engine is not None:
                    break
        if engine is None:
            for item in OcrEngine.available_recognizer_languages:
                engine = OcrEngine.try_create_from_language(Language(str(item.language_tag)))
                if engine is not None:
                    break
        if engine is None:
            raise OcrUnavailableError("no Windows OCR language pack is installed")
        resolved_tag = str(engine.recognizer_language.language_tag)
        with self._lock:
            self._engines[""] = (engine, resolved_tag)
        return engine, resolved_tag

    def recognize(self, image: Image.Image, region: Rect, lang: str = "") -> OcrResult:
        """Run ``Windows.Media.Ocr`` on ``image`` and map boxes to ``region``."""
        if image.width < 1 or image.height < 1 or region.area <= 0:
            return OcrResult("", (), (), "")
        Language, BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap, OcrEngine, DataWriter = _import_winrt()

        def run(worker: _Worker) -> OcrResult:
            engine, active_tag = self._pick_engine(lang, Language, OcrEngine)
            work = image
            max_dim = int(OcrEngine.max_image_dimension)
            if max(work.width, work.height) > max_dim > 0:
                scale = max_dim / max(work.width, work.height)
                work = work.resize(
                    (max(1, round(work.width * scale)), max(1, round(work.height * scale))),
                    Image.Resampling.LANCZOS,
                )
            rgba = work if work.mode == "RGBA" else work.convert("RGBA")
            writer = DataWriter()
            writer.write_bytes(rgba.tobytes())
            bitmap = SoftwareBitmap.create_copy_from_buffer(
                writer.detach_buffer(),
                BitmapPixelFormat.RGBA8,
                rgba.width,
                rgba.height,
                BitmapAlphaMode.PREMULTIPLIED,
            )
            recognized = worker.await_coro(engine.recognize_async(bitmap))
            return _convert_winrt_result(recognized, region, rgba.size, active_tag)

        try:
            return self._call(run)
        except OcrError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise OcrError(f"Windows OCR failed: {exc}") from exc


def _convert_winrt_result(recognized: Any, region: Rect, image_size: tuple[int, int], language_tag: str) -> OcrResult:
    lines: list[OcrLine] = []
    all_words: list[OcrWord] = []
    for raw_line in recognized.lines:
        line_words: list[OcrWord] = []
        for raw_word in raw_line.words:
            word_text = clean(str(raw_word.text or ""), 80)
            if not word_text:
                continue
            box = raw_word.bounding_rect
            rect = map_box(float(box.x), float(box.y), float(box.width), float(box.height), region, image_size)
            word = OcrWord(word_text, rect)
            line_words.append(word)
            all_words.append(word)
        if line_words:
            line_rect = Rect(
                min(w.rect.left for w in line_words),
                min(w.rect.top for w in line_words),
                max(w.rect.right for w in line_words),
                max(w.rect.bottom for w in line_words),
            )
            lines.append(OcrLine(" ".join(w.text for w in line_words), tuple(line_words), line_rect))
    text = "\n".join(line.text for line in lines)
    return OcrResult(text, tuple(lines), tuple(all_words), language_tag)


@dataclass(frozen=True)
class _CacheEntry:
    thumb: bytes
    result: OcrResult


class Ocr:
    """Cached local OCR reader over an :class:`OcrBackend`."""

    def __init__(self, backend: OcrBackend | None = None, max_cache: int = 32) -> None:
        self._backend: OcrBackend = backend or WinRtOcrBackend()
        self._max_cache = max(1, max_cache)
        self._cache: OrderedDict[tuple[int, Rect, str], _CacheEntry] = OrderedDict()
        self._lock = threading.Lock()

    def close(self) -> None:
        """Release backend resources if supported."""
        close = getattr(self._backend, "close", None)
        if close is not None:
            close()

    def available_languages(self) -> list[OcrLanguage]:
        """Return installed Windows OCR languages."""
        return self._backend.available_languages()

    def invalidate(self, hwnd: int) -> None:
        """Drop any cached OCR results for ``hwnd``."""
        with self._lock:
            for key in [k for k in self._cache if k[0] == hwnd]:
                del self._cache[key]

    def clear(self) -> None:
        """Drop all cached OCR results."""
        with self._lock:
            self._cache.clear()

    def read_image(self, image: Image.Image, region: Rect, *, hwnd: int = 0, lang: str = "") -> OcrResult:
        """Recognize text in ``image`` representing ``region``, using a thumbnail cache when ``hwnd`` is set."""
        if image.width < 1 or image.height < 1 or region.area <= 0:
            return OcrResult("", (), (), "")
        thumb = thumbnail_of(image) if hwnd else b""
        key = (hwnd, region, lang.casefold())
        if hwnd:
            with self._lock:
                entry = self._cache.get(key)
                if entry is not None and not thumbnail_changed(entry.thumb, thumb):
                    self._cache.move_to_end(key)
                    return entry.result
        result = self._backend.recognize(image, region, lang=lang)
        if hwnd:
            with self._lock:
                self._cache[key] = _CacheEntry(thumb, result)
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_cache:
                    self._cache.popitem(last=False)
        return result

    def read_region(self, region: Rect, *, mask: Sequence[Rect] = (), hwnd: int = 0, lang: str = "") -> OcrResult:
        """Capture ``region``, mask sensitive rectangles in memory, and recognize text with caching."""
        if region.width < 1 or region.height < 1:
            return OcrResult("", (), (), "")
        image = screens.capture(region)
        if mask:
            image = screens.mask_rects(image, region, mask)
        return self.read_image(image, region, hwnd=hwnd, lang=lang)


def available_languages() -> list[OcrLanguage]:
    """Return installed Windows OCR languages using a temporary backend."""
    backend = WinRtOcrBackend()
    try:
        return backend.available_languages()
    finally:
        backend.close()
