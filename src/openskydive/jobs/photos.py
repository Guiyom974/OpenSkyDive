"""Job: "rename these holiday photos by date and place, but show me first".

Date and place come from the photo itself: the time the camera wrote, and its position looked up in a list of cities
that ships with the app (GeoNames, CC BY 4.0), so no position leaves this computer. A photo without a date
keeps its name.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import logging
import math
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from openskydive.agent import Result
from openskydive.downloads import safe_name
from openskydive.files import FileIndex
from openskydive.jobs.base import Job, JobError, UndoList
from openskydive.jobs.reading import inside, selected
from openskydive.state import clean

log = logging.getLogger(__name__)

KINDS = ("jpg", "jpeg", "tif", "tiff", "png", "webp")
# Pillow cannot open these without a further library, so they are named in the report.
UNREADABLE = ("heic", "heif", "raw", "cr2", "cr3", "nef", "arw", "dng")
PLACES = Path(__file__).with_name("places.csv.gz")
# A photo further than this from every listed town gets the name of the country only.
NEAR_KM = 40.0
_TAKEN, _TAKEN_IFD, _GPS_IFD = 0x9003, 0x8769, 0x8825
_DATE_TIME = 0x0132


def run(job: Job) -> Result:
    """Rename photos to "2026-08-14 Lisbon 01.jpg" after showing the new names."""
    photos, skipped = job.once("photos", lambda: _photos(job))
    job.tell(f"Reading {len(photos)} photos")
    # Kept over the question, so that exactly the names that were shown are given.
    names, undated = job.once("names", lambda: plan(job, photos))
    changes = {old: new for old, new in names.items() if old.name != new.name}
    if not changes:
        raise JobError("none of these photos holds the date it was taken, so I renamed nothing" if undated else
                       "these photos have their names already")  # fmt: skip
    shown = [f"{clean(old.name, 50)} -> {new.name}" for old, new in changes.items()]
    left = [f"No date in {clean(p.name, 50)}, so it keeps its name" for p in undated[:6]]
    left += [f"Cannot read {clean(p.name, 50)}" for p in skipped[:6]]
    more = [f"... and {len(shown) - 20} more"] if len(shown) > 20 else []
    if not job.go_ahead(f"Rename {len(changes)} photos like this?", "\n".join([*shown[:20], *more, *left])):
        return job.done("I renamed nothing.")

    folders = {p.parent for p in photos}
    before = sum(len(list(f.iterdir())) for f in folders)
    sizes = {old: old.stat().st_size for old in changes if old.exists()}
    job.changing()
    undo = UndoList(job.world.data, "renaming the photos", job.world.now())
    done: list[tuple[Path, Path]] = []
    for old, new in changes.items():
        job.world.check()
        try:
            undo.move(old, new)
            done.append((old, new))
        except OSError:
            log.warning("a photo could not be renamed")
            left.append(f"Could not rename {clean(old.name, 50)}")
    after = sum(len(list(f.iterdir())) for f in folders)
    job.check(f"the number of files is unchanged ({after})", before == after)
    broken = [new for old, new in done if new.stat().st_size != sizes[old] or not _opens(new)]
    job.check(f"all {len(done)} renamed photos open", not broken and len(done) == len(changes))
    job.note('Say "undo the renaming" to get the old names back.')
    return job.done(f"I renamed {len(done)} photos.", left)


def _photos(job: Job) -> tuple[list[Path], list[Path]]:
    """Return the selected photos, or those of the folder that the request or a question names."""
    pictures = job.world.pictures()
    marked = selected(job, (*KINDS, *UNREADABLE), pictures)
    if not marked:
        folders: dict[Path, int] = defaultdict(int)
        for item in [*job.world.files(), *FileIndex(lambda: [pictures]).files()]:
            if item.path.suffix.lower().lstrip(".") in KINDS:
                folders[item.path.parent] += 1
        said = job.goal.casefold()
        named = [f for f in folders if len(f.name) > 3 and f.name.casefold() in said]
        options = named or sorted(folders, key=lambda f: folders[f], reverse=True)
        if not options:
            raise JobError("I found no photos. Select them in File Explorer and ask again")
        shown = [f"{f.name} ({folders[f]} photos, in {f.parent.name})" for f in options]
        folder = options[job.choose("Which folder has the holiday photos?", shown)]
        marked = [p for p in folder.iterdir() if p.is_file()]
    marked = sorted((p for p in marked if inside(job, p, pictures)), key=lambda p: p.name.casefold())
    photos = [p for p in marked if p.suffix.lower().lstrip(".") in KINDS]
    if not photos:
        raise JobError("I cannot read photos of this kind")
    return photos, [p for p in marked if p.suffix.lower().lstrip(".") in UNREADABLE]


def plan(job: Job, photos: list[Path]) -> tuple[dict[Path, Path], list[Path]]:
    """Return the new path of every photo with a date, and the photos without one.

    Photos of one day and place are numbered in the order they were taken; a name that exists already is passed over.
    """
    read: list[tuple[dt.datetime, str, Path]] = []
    undated: list[Path] = []
    for path in photos:
        job.world.check()
        taken, position = facts(path)
        if taken is None:
            undated.append(path)
        else:
            read.append((taken, place(*position) if position else "", path))
    groups: dict[tuple[Path, str], list[Path]] = defaultdict(list)
    for taken, where, path in sorted(read, key=lambda r: (r[0], r[2].name)):
        groups[path.parent, safe_name(f"{taken:%Y-%m-%d} {where}".strip())].append(path)
    names: dict[Path, Path] = {}
    for (folder, base), members in groups.items():
        digits = max(2, len(str(len(members))))
        own = {p.name.casefold() for p in members}
        others = {p.name.casefold() for p in folder.iterdir()} - own
        # Photos named in an earlier run keep their names, so that a second run changes nothing.
        pattern = re.compile(rf"{re.escape(base)} \d{{{digits},}}\.\w+", re.IGNORECASE)
        fixed = {p for p in members if pattern.fullmatch(p.name)}
        taken_names = others | {p.name.casefold() for p in members}
        number = 1
        for path in members:
            if path in fixed:
                names[path] = path
                continue
            while (name := f"{base} {number:0{digits}d}{path.suffix.lower()}").casefold() in taken_names:
                number += 1
            taken_names.add(name.casefold())
            names[path] = folder / name
    return names, undated


def facts(path: Path) -> tuple[dt.datetime | None, tuple[float, float] | None]:
    """Return when and where a photo was taken, as far as it says so."""
    from PIL import Image  # noqa: PLC0415 - loaded only when photos are read

    try:
        with Image.open(path) as image:
            exif = image.getexif()
            details, gps = exif.get_ifd(_TAKEN_IFD), exif.get_ifd(_GPS_IFD)
            written = str(details.get(_TAKEN) or exif.get(_DATE_TIME) or "")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None, None
    try:
        taken = dt.datetime.strptime(written.strip("\x00 ")[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        taken = None
    # A camera whose clock was never set says 1970, 1980 or 2000-01-01.
    if taken is not None and (taken.year < 1990 or (taken.year, taken.month, taken.day) == (2000, 1, 1)):
        taken = None
    try:
        latitude = _degrees(gps[2]) * (-1 if str(gps[1]).upper().startswith("S") else 1)
        longitude = _degrees(gps[4]) * (-1 if str(gps[3]).upper().startswith("W") else 1)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, IndexError):
        return taken, None
    valid = abs(latitude) <= 90 and abs(longitude) <= 180 and (latitude, longitude) != (0, 0)
    return taken, (latitude, longitude) if valid else None


def _degrees(parts: tuple[float, float, float]) -> float:
    value = float(parts[0]) + float(parts[1]) / 60 + float(parts[2]) / 3600
    if not math.isfinite(value):
        raise ValueError("no position")
    return value


@lru_cache(maxsize=1)
def _grid() -> dict[tuple[int, int], list[tuple[str, str, float, float, int]]]:
    """Return the places by whole degree, so that a photo is compared with a few of them only."""
    grid: dict[tuple[int, int], list[tuple[str, str, float, float, int]]] = defaultdict(list)
    text = gzip.decompress(PLACES.read_bytes()).decode("utf-8")
    for name, country, latitude, longitude, people in csv.reader(io.StringIO(text)):
        at = (float(latitude), float(longitude))
        grid[math.floor(at[0]), math.floor(at[1])].append((name, country, *at, int(people)))
    return dict(grid)


def place(latitude: float, longitude: float) -> str:
    """Return the town at a position, the country if no town is near, or an empty text at sea."""
    near: list[tuple[float, int, str, str]] = []
    row, column = math.floor(latitude), math.floor(longitude)
    # A degree of longitude gets shorter towards the poles, so more columns are needed there.
    reach = min(180, math.ceil(1 / max(0.05, math.cos(math.radians(latitude)))))
    for y in range(row - 1, row + 2):
        for x in range(column - reach, column + reach + 1):
            for name, country, lat, lon, people in _grid().get((y, (x + 180) % 360 - 180), []):
                near.append((distance_km(latitude, longitude, lat, lon), people, name, country))
    if not near:
        return ""
    nearest = min(near)
    if nearest[0] > NEAR_KM:
        return nearest[3]
    # A suburb with its own entry is closer than the middle of the city it belongs to.
    big = [n for n in near if n[1] >= 20 * nearest[1] and n[0] <= min(12.0, 3 + n[1] ** 0.5 / 150)]
    return min(big)[2] if big else nearest[2]


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the distance between two positions on the ground."""
    a, b = math.radians(lat1), math.radians(lat2)
    half = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(half)))


def _opens(path: Path) -> bool:
    from PIL import Image  # noqa: PLC0415

    try:
        with Image.open(path) as image:
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True
