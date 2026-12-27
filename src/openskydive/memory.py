"""Local persistent memory of user preferences and standing notes across sessions.

Notes stay strictly on-device in ``data/memory.md`` under tight size and count bounds, sanitized before storage and
prompt injection. Policy gates what may be saved so screen text cannot plant persistent instructions.
"""

from __future__ import annotations

import threading
from pathlib import Path

from openskydive.paths import MEMORY_PATH
from openskydive.state import clean

MAX_NOTES = 25
MAX_NOTE_LEN = 200
MAX_MEMORY_CHARS = 2500


class MemoryStore:
    """Reads, appends and resets local user preferences stored in a Markdown bullet list."""

    def __init__(self, path: Path = MEMORY_PATH) -> None:
        """Store notes in ``path``."""
        self.path = path
        self._lock = threading.RLock()
        self._cache_stat: tuple[int, int] | None = None
        self._cache_notes: list[str] = []
        self._cache_prompt: str | None = None

    def load(self) -> list[str]:
        """Return saved notes in chronological order, oldest first."""
        with self._lock:
            try:
                st = self.path.stat()
            except OSError:
                self._cache_stat = None
                self._cache_notes = []
                self._cache_prompt = None
                return []
            stat_key = (st.st_mtime_ns, st.st_size)
            if self._cache_stat == stat_key:
                return list(self._cache_notes)
            notes: list[str] = []
            for raw in self.path.read_text(encoding="utf-8").splitlines():
                stripped = raw.strip()
                if stripped.startswith("- "):
                    cleaned = clean(stripped[2:], MAX_NOTE_LEN)
                    if cleaned:
                        notes.append(cleaned)
            kept = notes[-MAX_NOTES:]
            self._cache_stat = stat_key
            self._cache_notes = list(kept)
            self._cache_prompt = None
            return kept

    def prompt_text(self) -> str:
        """Return formatted bullet lines capped to :data:`MAX_MEMORY_CHARS`, or empty string."""
        with self._lock:
            notes = self.load()
            if not notes:
                return ""
            if self._cache_prompt is not None:
                return self._cache_prompt
            lines: list[str] = []
            total = 0
            # Keep the newest notes first if near the character budget.
            for note in reversed(notes):
                line = f"- {note}"
                cost = len(line) + (1 if lines else 0)
                if total + cost > MAX_MEMORY_CHARS:
                    break
                lines.append(line)
                total += cost
            lines.reverse()
            rendered = "\n".join(lines)
            self._cache_prompt = rendered
            return rendered

    def add(self, note: str) -> str:
        """Clean, deduplicate and persist ``note``; return the cleaned note saved.

        Raises:
            ValueError: if ``note`` is empty after sanitization.
        """
        cleaned = clean(note, MAX_NOTE_LEN)
        if not cleaned:
            raise ValueError("nothing to remember")
        with self._lock:
            existing = self.load()
            key = cleaned.casefold()
            kept = [item for item in existing if item.casefold() != key]
            kept.append(cleaned)
            kept = kept[-MAX_NOTES:]
            self._write(kept)
            return cleaned

    def clear(self) -> int:
        """Delete all saved notes and return how many were removed."""
        with self._lock:
            count = len(self.load())
            if self.path.exists():
                self.path.unlink()
            self._cache_stat = None
            self._cache_notes = []
            self._cache_prompt = None
            return count

    def _write(self, notes: list[str]) -> None:
        with self._lock:
            self._cache_stat = None
            self._cache_notes = []
            self._cache_prompt = None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            body = "# OpenSkyDive Memory\n\n" + "\n".join(f"- {note}" for note in notes) + "\n"
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(body, encoding="utf-8")
            tmp.replace(self.path)
