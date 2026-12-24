"""Build the offline list of places that names holiday photos, from the GeoNames files that were downloaded by hand.

Usage: ``python scripts/build_places.py <folder>``, where the folder holds ``cities15000.zip`` and ``countryInfo.txt``
from https://download.geonames.org/export/dump/ (Creative Commons Attribution 4.0). The app itself never downloads it.
"""

from __future__ import annotations

import csv
import gzip
import io
import sys
import zipfile
from pathlib import Path

TARGET = Path(__file__).resolve().parents[1] / "src" / "openskydive" / "jobs" / "places.csv.gz"


def main() -> int:
    """Write name, country, latitude, longitude and population of every city, and return 0."""
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    folder = Path(sys.argv[1])
    countries = {}
    for line in (folder / "countryInfo.txt").read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if not line.startswith("#") and len(parts) > 4:
            countries[parts[0]] = parts[4]
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    count = 0
    with zipfile.ZipFile(folder / "cities15000.zip") as archive:
        for line in archive.read("cities15000.txt").decode("utf-8").splitlines():
            parts = line.split("\t")
            # Column 7 is the kind of place; PPLX is a part of a city, which would hide the city's own name.
            if parts[7] in {"PPLX", "PPLH", "PPLQ", "PPLW"}:
                continue
            row = [
                parts[1],
                countries.get(parts[8], parts[8]),
                f"{float(parts[4]):.3f}",
                f"{float(parts[5]):.3f}",
                parts[14],
            ]
            writer.writerow(row)
            count += 1
    # mtime=0 keeps the file the same when it is built again from the same data.
    TARGET.write_bytes(gzip.compress(out.getvalue().encode("utf-8"), 9, mtime=0))
    print(f"{count} places, {TARGET.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
