"""Jobs: "sort my Downloads folder by type and delete old installers", and "undo the sorting".

Moving and deleting are approved separately, because only one of them is easy to take back. Moves are written to an undo
list before they happen; installers go to the Recycle Bin, never away for good.
"""

from __future__ import annotations

import datetime as dt
import errno
import json
import logging
import re
import shutil
from collections import Counter
from pathlib import Path

from openskydive.agent import Result
from openskydive.jobs.base import Job, JobError, Move, UndoList, free_path, last_undo, write_whole
from openskydive.state import clean

log = logging.getLogger(__name__)

# An installer that was downloaded this long ago has done its work.
OLD_DAYS = 30
GROUPS = {
    "Documents": "pdf doc docx odt rtf txt md epub",
    "Spreadsheets": "xls xlsx xlsm csv ods tsv",
    "Presentations": "ppt pptx odp key",
    "Pictures": "jpg jpeg png gif bmp webp heic tif tiff svg raw psd",
    "Videos": "mp4 mkv mov avi webm wmv m4v",
    "Music": "mp3 wav flac m4a ogg aac wma",
    "Archives": "zip 7z rar tar gz bz2 xz",
    "Installers": "exe msi msix appx msixbundle appxbundle",
}
_GROUP_OF = {ending: group for group, endings in GROUPS.items() for ending in endings.split()}
_INSTALLERS = frozenset(GROUPS["Installers"].split())
# A browser still writes to these.
_UNFINISHED = (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload")


def run(job: Job) -> Result:
    """Sort the files in Downloads into folders, then offer the old installers for deletion."""
    folder = job.world.downloads()
    if not folder.is_dir():
        raise JobError("I cannot find your Downloads folder")
    job.tell("Looking through Downloads")
    now = job.world.now()
    # Kept over the question, so that exactly the moves that were shown are made.
    moves, busy, installers = job.once("plan", lambda: plan(job, folder, now))
    wants_delete = bool(
        re.search(r"\b(?:delete|remove|clean|get rid|supprime\w*|efface\w*)\b", job.goal, re.IGNORECASE)
    )
    old = [p for p in installers if wants_delete and p.exists() and _age(p, now) >= OLD_DAYS]
    # What may be deleted in a moment is not moved first.
    moves = [m for m in moves if m.old not in old]
    if not moves and not old:
        return job.done("Downloads is sorted already.", _left(busy))

    count = Counter(m.new.parent.name for m in moves)
    lines = [f"{group}: {n} files" for group, n in count.most_common()]
    names = [f"{clean(m.old.name, 50)} -> {m.new.parent.name}/{clean(m.new.name, 50)}" for m in moves[:12]]
    more = [f"... and {len(moves) - 12} more"] if len(moves) > 12 else []
    agreed = bool(moves) and job.go_ahead(
        f"Sort {len(moves)} files in Downloads into {len(count)} folders?",
        "\n".join([*lines, *names, *more, *_left(busy)]),
    )

    job.changing()
    moved, kept = 0, list(busy)
    undo = UndoList(job.world.data, "sorting Downloads", now)
    if agreed:
        job.tell(f"Moving {len(moves)} files")
        for move in moves:
            job.world.check()
            try:
                # A file with this name may have come since the plan was made.
                undo.move(move.old, free_path(move.new))
                moved += 1
            except OSError:
                log.warning("a file could not be moved")
                kept.append(move.old)
        job.check(
            f"{moved} files are in their new places, none was overwritten",
            sum(1 for m in undo._moves if m.new.exists() and not m.old.exists()) == moved,
        )
    deleted = _delete(job, old, now) if old else 0
    parts = [f"moved {moved} files into {len(count)} folders" if agreed else "moved nothing"]
    if wants_delete:
        parts.append(f"sent {deleted} old installers to the Recycle Bin" if old else "found no old installers")
    if moved:
        job.note('Say "undo the sorting" to put the files back.')
    return job.done(f"I {' and '.join(parts)}.", _left(kept))


def plan(job: Job, folder: Path, now: dt.datetime) -> tuple[list[Move], list[Path], list[Path]]:
    """Return the moves, the files that are in use, and the installers; folders and hidden files are left alone."""
    moves, busy, installers = list[Move](), list[Path](), list[Path]()
    taken: set[Path] = set()
    for path in sorted(folder.iterdir(), key=lambda p: p.name.casefold()):
        job.world.check()
        if not path.is_file() or path.is_symlink() or path.name.startswith((".", "~$")) or path.name == "desktop.ini":
            continue
        ending = path.suffix.lower().lstrip(".")
        if path.suffix.lower() in _UNFINISHED or job.world.windows.in_use(path):
            busy.append(path)
            continue
        if ending in _INSTALLERS:
            installers.append(path)
        target = free_path(folder / _GROUP_OF.get(ending, "Other") / path.name)
        while target in taken:
            target = target.with_name(f"{target.stem} (2){target.suffix}")
        taken.add(target)
        moves.append(Move(path, target))
    return moves, busy, installers


def _age(path: Path, now: dt.datetime) -> float:
    return (now.timestamp() - path.stat().st_mtime) / 86_400


def _left(paths: list[Path]) -> list[str]:
    return [f"Left alone, because it is in use: {clean(p.name, 60)}" for p in paths[:8]]


def _delete(job: Job, old: list[Path], now: dt.datetime) -> int:
    """Send the old installers to the Recycle Bin after a question of their own; return how many went."""
    if job.forbidden("delete"):
        job.note("You said not to delete anything, so the installers are still there.")
        return 0
    shown = ", ".join(
        f"{clean(p.name, 34)} ({_age(p, now):.0f} days, {p.stat().st_size / 2**20:.0f} MB)" for p in old[:6]
    )
    more = f" and {len(old) - 6} more" if len(old) > 6 else ""
    stamps = {p: p.stat().st_mtime_ns for p in old}
    if not job.approve(f"Send {len(old)} old installers to the Recycle Bin? {shown}{more}", "this deletes files"):
        job.note("You kept the old installers.")
        return 0
    gone = 0
    for path in old:
        job.world.check()
        try:
            # The yes was for this very file, not for a new one that took its name.
            if path.stat().st_mtime_ns != stamps[path]:
                continue
            job.world.windows.recycle(path)
            gone += not path.exists()
        except OSError:
            log.warning("an installer could not be sent to the Recycle Bin")
    job.check(f"{gone} of {len(old)} installers are in the Recycle Bin", gone == len(old))
    if len(old) > 6:
        job.note("Installers: " + ", ".join(clean(p.name, 60) for p in old))
    return gone


def undo(job: Job) -> Result:
    """Take back the moves or new names of the last job that made some."""
    found = last_undo(job.world.data)
    if found is None:
        raise JobError("there is nothing that I could undo")
    path, name, moves = found
    if not job.go_ahead(f"Undo {name}? {len(moves)} files get their old place and name back.", ""):
        return job.done("I left everything as it is.")
    job.changing()
    back, failed, remaining = 0, list[Path](), list[Move]()
    for move in reversed(moves):
        job.world.check()
        try:
            if move.old.exists() or not move.new.exists():
                failed.append(move.new)
                remaining.append(move)
                continue
            move.old.parent.mkdir(parents=True, exist_ok=True)
            try:
                move.new.rename(move.old)
            except OSError as exc:
                if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                    shutil.move(str(move.new), str(move.old))
                else:
                    raise
            back += 1
        except OSError:
            log.warning("a file could not be moved back")
            failed.append(move.new)
            remaining.append(move)
    for folder in {m.new.parent for m in moves}:
        try:
            folder.rmdir()  # only works on an empty folder, which is what is wanted
        except OSError:
            log.debug("a folder stays, because it is not empty")
    if remaining:
        # Keep un-undone moves on disk so the owner can close locking apps and retry undo (CR52).
        kept = [{"old": str(m.old), "new": str(m.new)} for m in reversed(remaining)]
        write_whole(path, json.dumps({"name": name, "moves": kept}, ensure_ascii=False, indent=1))
    else:
        path.unlink(missing_ok=True)
    job.check(f"{back} of {len(moves)} files are back", not failed)
    return job.done(f"I put {back} files back.", [f"Could not move back: {clean(p.name, 60)}" for p in failed[:10]])
