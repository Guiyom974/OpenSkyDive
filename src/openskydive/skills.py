"""Reads the user's Claude Code skills, so that a coding task can follow them.

A skill is a folder with a ``SKILL.md`` that starts with its name and description. The coding model sees the list of
names and descriptions, asks for what it needs, and gets that text; the skill's other files are copied into the sandbox.
Skills are only read here, never run on this computer.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from openskydive.helpers import holds_secret
from openskydive.sandbox import safe_name
from openskydive.state import words

log = logging.getLogger(__name__)

MAX_SKILLS = 60
MAX_DESCRIPTION, MAX_TEXT = 220, 14_000
MAX_FILE, MAX_FOLDER = 200_000, 3_000_000
# These reach out to models or drive this computer. The app itself does that (see openskydive.helpers); in a sandbox
# without network they could only fail.
_USELESS_INSIDE = re.compile(
    r"^(?:delegate-|poe-|ollama-|zai-|browser-skill|skill-finder|notebooklm|studyvideos|strata-|llmwiki|hyperframes|"
    r"media-use|dre-)"
)
_WITH_CODE = frozenset(".md .txt .py .js .mjs .ts .sh .json .css .html .svg .csv .toml .yaml .yml".split())


@dataclass(frozen=True)
class Skill:
    """One skill: what it is called, what it is for, and where it lies."""

    name: str
    description: str
    folder: Path

    def text(self) -> str:
        """Return the instructions, cut at a length that leaves room for the task."""
        return _read(self.folder / "SKILL.md")[:MAX_TEXT]

    def files(self) -> dict[str, bytes]:
        """Return the skill's text files under ``<name>/``. Hidden files and files that hold keys stay here."""
        found: dict[str, bytes] = {}
        total = 0
        root = self.folder.resolve()
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            name = safe_name(f"{self.name}/{relative.as_posix()}")
            hidden = any(part.startswith(".") for part in relative.parts)
            if hidden or name is None or path.suffix.casefold() not in _WITH_CODE or not path.is_file():
                continue
            # A link inside the skill could lead anywhere.
            if not path.resolve().is_relative_to(root) or path.stat().st_size > MAX_FILE:
                continue
            content = path.read_bytes()
            if holds_secret(content.decode("utf-8", errors="replace")):
                log.warning("left out a file of the skill %s: it looks like it holds a key", self.name)
                continue
            total += len(content)
            if total > MAX_FOLDER:
                break
            found[name] = content
        return found


def find_skills(folders: tuple[str, ...]) -> dict[str, Skill]:
    """Return the skills in ``folders`` that can help with code, by name. Unreadable ones are left out."""
    found: dict[str, Skill] = {}
    for folder in folders:
        roots = _matching(Path(folder).expanduser())
        if not roots:
            log.warning("no skills folder at the configured place")
        for entry in (entry for root in roots for entry in sorted(root.iterdir())):
            text = _read(entry / "SKILL.md")
            name, description = _header(text)
            if not name or _USELESS_INSIDE.match(name) or holds_secret(text) or len(found) >= MAX_SKILLS:
                continue
            found.setdefault(name, Skill(name, description[:MAX_DESCRIPTION], entry))
    return found


def _matching(pattern: Path) -> list[Path]:
    """Return the folders that fit ``pattern``, newest name first; ``*`` stands for the version of a plugin."""
    if "*" not in str(pattern):
        return [pattern] if pattern.is_dir() else []
    found = Path(pattern.anchor).glob(str(pattern.relative_to(pattern.anchor)))
    return sorted((path for path in found if path.is_dir()), reverse=True)


def named_skills(task: str, skills: dict[str, Skill]) -> dict[str, Skill]:
    """Return the skills that the user asked for by name, as in "use the frontend design skill"."""
    said = words(task)
    if not said & {"skill", "skills"}:
        return {}
    return {name: skill for name, skill in skills.items() if words(name.replace("-", " ")) <= said}


def catalogue(skills: dict[str, Skill]) -> str:
    """List names and descriptions for the coding model."""
    return "\n".join(f"- {skill.name}: {skill.description}" for skill in skills.values())


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8") if path.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return ""


def _header(text: str) -> tuple[str, str]:
    """Return name and description from the block between the two ``---`` lines."""
    block = re.match(r"---\s*\n(.*?)\n---\s*(?:\n|$)", text.replace("\r\n", "\n"), re.DOTALL)
    if not block:
        return "", ""
    fields: dict[str, str] = {}
    key = ""
    for line in block[1].split("\n"):
        if found := re.match(r"([A-Za-z_-]+):\s*(.*)$", line):
            key, value = found[1], found[2].strip()
            fields[key] = "" if value in {">", "|", ">-", "|-"} else value.strip("\"'")
        elif key and line.startswith((" ", "\t")):
            fields[key] = f"{fields[key]} {line.strip()}".strip()
    name = fields.get("name", "")
    return (name if re.fullmatch(r"[\w-]{2,64}", name) else ""), " ".join(fields.get("description", "").split())
