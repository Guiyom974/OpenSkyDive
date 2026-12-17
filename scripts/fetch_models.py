"""Download and verify every file in ``models.lock.json`` into ``App/models`` (the only networked step).

Downloads resume after an interruption, are checked against the pinned size and SHA-256, and are renamed into
place only when the check passes, so a partial or tampered file is never used. The llama.cpp archives are
unpacked into ``models/engine/bin``, and ``--check`` compares every unpacked program with the verified archive. The
runtime package itself never opens a non-loopback connection.

Usage:
    python scripts/fetch_models.py                 # fetch everything that is missing
    python scripts/fetch_models.py --only stt vad  # fetch some components
    python scripts/fetch_models.py --check         # verify files on disk, download nothing
    python scripts/fetch_models.py --pin-missing   # maintainer: record hashes the publisher does not provide
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import ssl
import sys
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

import httpx
import truststore

APP_DIR = Path(__file__).resolve().parents[1]
LOCK_PATH = APP_DIR / "models.lock.json"
MODELS_DIR = APP_DIR / "models"
CHUNK = 1 << 20
MAX_ATTEMPTS = 8


def sha256_of(path: Path) -> str:
    """Return the SHA-256 hex digest of a file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def safe_target(relative: str) -> Path:
    """Resolve a lock-file path and refuse anything that escapes the models directory."""
    target = (MODELS_DIR / relative).resolve()
    if not target.is_relative_to(MODELS_DIR.resolve()):
        raise ValueError(f"lock file path escapes the models directory: {relative}")
    return target


class OversizeError(RuntimeError):
    """A server sent more data than the lock file allows."""


def verify(entry: dict[str, Any], path: Path) -> str | None:
    """Return ``None`` when the file matches its lock entry, otherwise a description of the mismatch.

    An entry without a hash never matches: a missing pin must stop the setup, not weaken it.
    """
    if not path.exists():
        return "missing"
    if path.stat().st_size != entry["size"]:
        return f"size {path.stat().st_size} != {entry['size']}"
    if not entry["sha256"]:
        return "no sha256 in the lock file"
    if sha256_of(path) != entry["sha256"]:
        return "sha256 mismatch"
    return None


def download(client: httpx.Client, entry: dict[str, Any], target: Path) -> None:
    """Download one file with resume, verify it, then move it into place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        have = partial.stat().st_size if partial.exists() else 0
        if have < entry["size"]:
            headers = {"Range": f"bytes={have}-"} if have else {}
            try:
                with client.stream("GET", entry["url"], headers=headers) as response:
                    response.raise_for_status()
                    # A server that ignores Range answers 200 with the whole file: start over.
                    mode = "ab" if response.status_code == 206 else "wb"
                    with partial.open(mode) as handle:
                        for block in response.iter_bytes(CHUNK):
                            # A server that sends more than it announced must not be able to fill the disk.
                            if handle.tell() + len(block) > entry["size"]:
                                raise OversizeError(f"{entry['path']}: the server sent more than {entry['size']} bytes")
                            handle.write(block)
            except (httpx.HTTPError, OSError) as exc:
                print(f"  attempt {attempt}/{MAX_ATTEMPTS} interrupted: {type(exc).__name__}: {exc}", flush=True)
                time.sleep(min(2**attempt, 30))
                continue
        problem = verify(entry, partial)
        if problem is None:
            partial.replace(target)
            return
        print(f"  {problem}; discarding and retrying", flush=True)
        partial.unlink(missing_ok=True)
    raise RuntimeError(f"could not download {entry['path']} after {MAX_ATTEMPTS} attempts")


def engine_files(archives: list[Path]) -> Iterator[tuple[str, IO[bytes]]]:
    """Yield the file name and content of everything in ``archives``, without their folders.

    Only the base name is used, so a crafted "../" member cannot lead outside the target folder.
    """
    for archive in archives:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                name = Path(member.filename).name
                if name and not member.is_dir():
                    with bundle.open(member) as content:
                        yield name, content


def unpack_engine(archives: list[Path], bin_dir: Path) -> None:
    """Unpack the verified llama.cpp and CUDA runtime ``archives`` into ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, content in engine_files(archives):
        with (bin_dir / name).open("wb") as sink:
            shutil.copyfileobj(content, sink, CHUNK)
    print(f"engine unpacked to {bin_dir}", flush=True)


def engine_problems(archives: list[Path], bin_dir: Path) -> list[str]:
    """Compare the unpacked engine with its ``archives``; also report files that do not belong there.

    Windows loads libraries from the program's own folder first, so one foreign DLL is enough to take it over.
    """
    problems, expected = [], set()
    for name, content in engine_files(archives):
        expected.add(name.lower())
        path = bin_dir / name
        if not path.exists():
            problems.append(f"{name}: missing")
        elif sha256_of(path) != hashlib.file_digest(content, "sha256").hexdigest():
            problems.append(f"{name}: differs from the verified archive")
    present = {path.name for path in bin_dir.iterdir()} if bin_dir.exists() else set()
    return problems + [f"{name}: does not belong here" for name in sorted(present) if name.lower() not in expected]


def main() -> int:
    """Run the command line interface; return a process exit code."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Download and verify OpenSkyDive models.")
    parser.add_argument("--only", nargs="+", metavar="COMPONENT", help="limit to these components")
    parser.add_argument("--check", action="store_true", help="verify only, do not download")
    parser.add_argument("--pin-missing", action="store_true", help="record hashes absent from the lock file")
    args = parser.parse_args()

    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    known = {entry["component"] for entry in lock["files"]}
    if args.only and not set(args.only) <= known:
        parser.error(f"unknown component; choose from {sorted(known)}")
    entries = [e for e in lock["files"] if not args.only or e["component"] in args.only]

    if args.pin_missing:
        for entry in entries:
            if not entry["sha256"]:
                entry["sha256"] = sha256_of(safe_target(entry["path"]))
                print(f"pinned {entry['path']}")
        LOCK_PATH.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")

    bad = [(e, problem) for e in entries if (problem := verify(e, safe_target(e["path"])))]
    archives = [safe_target(e["path"]) for e in entries if e["component"] == "engine"]
    bin_dir = MODELS_DIR / "engine" / "bin"
    if args.check:
        failures = [f"{entry['path']}: {problem}" for entry, problem in bad]
        if not any(entry["component"] == "engine" for entry, _ in bad):
            failures += [f"engine/bin/{problem}" for problem in engine_problems(archives, bin_dir) if archives]
        for failure in failures:
            print(f"FAIL {failure}")
        print(f"{len(entries) - len(bad)}/{len(entries)} files verified")
        return 1 if failures else 0

    if unpinned := [entry["path"] for entry, _ in bad if not entry["sha256"]]:
        print(f"refusing to continue: the lock file has no hash for {', '.join(unpinned)}", file=sys.stderr)
        return 1
    if bad:
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with httpx.Client(verify=context, follow_redirects=True, timeout=httpx.Timeout(60, read=120)) as client:
            for number, (entry, _) in enumerate(sorted(bad, key=lambda b: b[0]["size"]), start=1):
                print(f"[{number}/{len(bad)}] {entry['path']} ({entry['size'] / 1e6:.0f} MB)", flush=True)
                started = time.monotonic()
                download(client, entry, safe_target(entry["path"]))
                print(f"  ok in {time.monotonic() - started:.0f} s", flush=True)
    if archives and engine_problems(archives, bin_dir):
        unpack_engine(archives, bin_dir)
        if problems := engine_problems(archives, bin_dir):
            print("the engine folder is not clean: " + "; ".join(problems), file=sys.stderr)
            return 1
    print("all files verified", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
