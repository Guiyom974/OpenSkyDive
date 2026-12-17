"""Runs another program with a deadline, a limit on its output and a stop button."""

from __future__ import annotations

import contextlib
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

import psutil

MAX_OUTPUT = 60_000_000


class ProcessError(RuntimeError):
    """The program could not be started, took too long or wrote too much."""


@dataclass(frozen=True)
class Finished:
    """How a program ended."""

    code: int
    out: bytes
    err: bytes


def run(
    args: Sequence[str],
    *,
    given: bytes = b"",
    timeout: float = 60.0,
    check: Callable[[], None] = lambda: None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Finished:
    """Run a program without a window and return what it wrote.

    Args:
        args: Program and arguments; never a shell command line.
        given: What the program reads from its standard input, which ends after that.
        timeout: Seconds until the program and everything that it started is ended.
        check: Called ten times per second. Whatever it raises ends the program and is passed on.
        env: Environment; the own one by default.
        cwd: Folder to start in.

    Raises:
        ProcessError: if it cannot start, misses the deadline or writes more than :data:`MAX_OUTPUT`.
    """
    # Files instead of pipes: a program that fills a pipe nobody reads would wait forever.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        source.write(given)
        source.seek(0)
        try:
            process = subprocess.Popen(
                list(args), stdin=source, stdout=out, stderr=err, env=env, cwd=cwd,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )  # fmt: skip
        except OSError as exc:
            raise ProcessError(f"{Path(args[0]).stem} could not be started") from exc
        deadline = time.monotonic() + timeout
        try:
            while True:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(0.1)
                    break
                check()
                if time.monotonic() > deadline:
                    raise ProcessError(f"{Path(args[0]).stem} did not finish within {timeout:.0f} s")
                if _size(out) > MAX_OUTPUT:
                    raise ProcessError(f"{Path(args[0]).stem} wrote too much")
        finally:
            if process.poll() is None:
                _end(process)
        if _size(out) > MAX_OUTPUT:
            raise ProcessError(f"{Path(args[0]).stem} wrote too much")
        out.seek(0)
        err.seek(0)
        return Finished(process.returncode, out.read(), err.read(1_000_000))


def _size(file: IO[bytes]) -> int:
    # The position of our handle does not move when the child writes, so the size comes from the file itself.
    return os.fstat(file.fileno()).st_size


def _end(process: subprocess.Popen[bytes]) -> None:
    """End a program that we started, and what it started."""
    family: list[psutil.Process] = []
    with contextlib.suppress(psutil.Error):
        family = psutil.Process(process.pid).children(recursive=True)
    for member in family:
        with contextlib.suppress(psutil.Error):
            member.kill()
    process.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(5)
