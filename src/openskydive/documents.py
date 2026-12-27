"""Whole documents and long pages as notes for answers and summaries (CR8), on this computer.

The text of a PDF (its text layer), a Word file, a text file or a long web page is read in full and labelled with its
pages or sections. If it fits the model it goes in at once; a longer one is summarised part by part, and the question
is answered from those summaries plus the parts that share most words with it, so that the answer can name the page.
Scanned PDFs without text are reported, never guessed at. Nothing is written to disk.
"""

from __future__ import annotations

import logging
import re
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

from openskydive.errands import Note
from openskydive.state import words

log = logging.getLogger(__name__)

MAX_TEXT = 2_000_000
# The most that a text file, or the unpacked text of a Word file, may take before reading; larger ones are refused.
MAX_FILE = 50 * 2**20
MAX_SUMMARY_WORDS = 300
BEST_PARTS = 3
READABLE = frozenset({"pdf", "docx", "txt", "md", "csv"})
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_NAMED = re.compile(r"(?P<name>[^\\/:*?\"<>|]+\.(?:pdf|docx|txt|md|csv))\b", re.IGNORECASE)


class DocumentError(RuntimeError):
    """The document cannot be read; the message is for the user."""


@dataclass(frozen=True)
class Part:
    """A piece of a document and where it is: "page 4" or "section Termination"."""

    label: str
    text: str


@dataclass(frozen=True)
class Document:
    """A document's name and its parts in order."""

    name: str
    parts: tuple[Part, ...]

    def size(self) -> int:
        """Return the number of characters of text."""
        return sum(len(p.text) for p in self.parts)


def from_address(address: str, roots: Sequence[Path]) -> Path | None:
    """Return the file that a browser shows at a ``file:`` address, if it lies in the user's folders."""
    parts = urlsplit(address)
    if parts.scheme != "file" or parts.netloc.casefold() not in {"", "localhost"}:
        return None
    raw = unquote(parts.path).lstrip("/")
    if not raw or "\x00" in raw or raw.replace("/", "\\").startswith("\\\\"):
        return None
    path = Path(raw)
    try:
        return path if _inside(path, roots) and path.is_file() else None
    except (OSError, ValueError):
        return None


def from_title(title: str, find: Callable[[str], Path | None]) -> Path | None:
    """Return the file named in a window title such as "contract.pdf - Adobe Acrobat", found by ``find``."""
    match = _NAMED.search(title)
    return find(match["name"].strip()) if match else None


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    real = path.resolve()
    return any(root.resolve() in real.parents for root in roots)


def read_file(path: Path) -> Document:
    """Read a PDF, Word, text or CSV file into labelled parts.

    Raises:
        DocumentError: if the type is not readable, the PDF has no text, or the file is damaged.
    """
    kind = path.suffix.lower().lstrip(".")
    if kind not in READABLE:
        raise DocumentError(f"I cannot read .{kind} files")
    try:
        if kind == "pdf":
            parts = _pdf(path)
        elif kind == "docx":
            parts = _docx(path)
        else:
            if path.stat().st_size > MAX_FILE:
                raise DocumentError(f"{path.name} is too large to read")
            parts = _plain(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
        raise DocumentError(f"I could not read {path.name}: {type(exc).__name__}") from exc
    if not any(p.text.strip() for p in parts):
        if kind == "pdf":
            raise DocumentError(f"{path.name} is a picture of text, without a text layer, so I cannot read it")
        raise DocumentError(f"{path.name} is empty")
    return Document(path.name, _capped(parts))


def _pdf(path: Path) -> tuple[Part, ...]:
    from pypdf import PdfReader  # noqa: PLC0415 - only needed for PDFs
    from pypdf.errors import PdfReadError  # noqa: PLC0415

    try:
        reader = PdfReader(str(path))
        parts, size = [], 0
        for i, page in enumerate(reader.pages, 1):
            text = page.extract_text() or ""
            parts.append(Part(f"page {i}", text))
            size += len(text)
            # The rest would be cut anyway (see _capped); extracting it would only cost time.
            if size > MAX_TEXT:
                break
        return tuple(parts)
    except PdfReadError as exc:
        raise ValueError(str(exc)) from exc


def _docx(path: Path) -> tuple[Part, ...]:
    """Read a Word file's paragraphs and start a new part at each heading.

    Raises:
        DocumentError: if its text would unpack to more than :data:`MAX_FILE` bytes, as a zip bomb would.
    """
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo("word/document.xml").file_size > MAX_FILE:
            raise DocumentError(f"{path.name} is too large to read")
        xml = archive.read("word/document.xml")
    # Word files may come from anywhere. Expat (2.4.1 and later; Python ships 2.6) limits entity expansion, so
    # "billion laughs" fails with a ParseError, and ElementTree never fetches external entities.
    root = ElementTree.fromstring(xml)  # noqa: S314  # nosec B314
    parts: list[Part] = []
    label, lines = "the beginning", list[str]()
    for paragraph in root.iter(f"{_W}p"):
        text = "".join(t.text or "" for t in paragraph.iter(f"{_W}t")).strip()
        style = paragraph.find(f"{_W}pPr/{_W}pStyle")
        heading = style is not None and "heading" in (style.get(f"{_W}val") or "").casefold()
        if heading and text:
            if lines:
                parts.append(Part(label, "\n".join(lines)))
            label, lines = f"section {text[:60]}", []
        elif text:
            lines.append(text)
    if lines:
        parts.append(Part(label, "\n".join(lines)))
    return tuple(parts)


def _plain(text: str, size: int = 6000) -> tuple[Part, ...]:
    """Split plain text into numbered parts at paragraph ends."""
    parts, current, number = [], [], 1
    for paragraph in re.split(r"\n\s*\n", text):
        current.append(paragraph.strip())
        if sum(len(p) for p in current) >= size:
            parts.append(Part(f"part {number}", "\n\n".join(current)))
            current, number = [], number + 1
    if current:
        parts.append(Part(f"part {number}", "\n\n".join(current)))
    return tuple(parts)


def from_page(title: str, raw: str) -> Document:
    """Turn the whole text of a web page into a document."""
    # Each line of a page is a paragraph of its own.
    text = "\n\n".join(" ".join(line.split()) for line in re.split(r"[\r\n￼]+", raw) if line.strip())
    return Document(title, _capped(_plain(text)))


def _capped(parts: Sequence[Part]) -> tuple[Part, ...]:
    kept, total = [], 0
    for part in parts:
        if total + len(part.text) > MAX_TEXT:
            break
        kept.append(part)
        total += len(part.text)
    return tuple(kept)


def _short_lines(text: str, most: int = 380) -> str:
    """Break long paragraphs at sentence ends: a note keeps at most 400 characters of each line."""
    lines = []
    for line in text.splitlines():
        while len(line) > most:
            # A sentence end first, then a semicolon, then any space; only a very long word is cut.
            ends = (line.rfind(". ", 0, most), line.rfind("; ", 0, most), line.rfind(" ", 0, most))
            cut = next((at + 1 for at in ends if at > most // 3), most)
            lines.append(line[:cut].strip())
            line = line[cut:].strip()
        lines.append(line)
    return "\n".join(lines)


def labelled(parts: Sequence[Part]) -> str:
    """Return parts as text with their labels in brackets, which the model can cite."""
    return "\n\n".join(f"[{p.label}]\n{_short_lines(p.text.strip())}" for p in parts if p.text.strip())


def best_parts(document: Document, question: str, count: int = BEST_PARTS) -> list[Part]:
    """Return the parts that share most words with the question, in document order."""
    wanted = {w for w in words(question) if len(w) > 3}
    ranked = sorted(range(len(document.parts)), key=lambda i: len(wanted & words(document.parts[i].text)), reverse=True)
    chosen = sorted(i for i in ranked[:count] if wanted & words(document.parts[i].text))
    return [document.parts[i] for i in chosen]


def notes_for(document: Document, question: str, room: int, summarize: Callable[[str, str], str]) -> list[Note]:
    """Return notes about ``document`` that fit ``room`` characters per note and answer ``question``.

    Args:
        document: The document.
        question: The user's request.
        room: How many characters of notes the model takes (its budget's ``notes``).
        summarize: Writes a short summary of a labelled text: (label, text) to summary. Only for long documents.
    """
    # A note is cut at ``room`` characters when the prompt is made, so only what fits goes in whole.
    if len(labelled(document.parts)) <= room:
        return [Note(document.name, labelled(document.parts))]
    chunks: list[list[Part]] = [[]]
    for part in document.parts:
        if chunks[-1] and sum(len(p.text) for p in chunks[-1]) + len(part.text) > room:
            chunks.append([])
        chunks[-1].append(part)
    summaries = []
    for chunk in chunks:
        span = chunk[0].label if len(chunk) == 1 else f"{chunk[0].label} to {chunk[-1].label}"
        summaries.append(f"[{span}]\n{_short_lines(summarize(span, labelled(chunk)[:room]))}")
    notes = [Note(f"{document.name}, summary of its parts", "\n\n".join(summaries))]
    if best := best_parts(document, question):
        notes.append(Note(f"{document.name}, the parts that fit the question", labelled(best)[:room]))
    return notes
