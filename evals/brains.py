"""Which local model an eval asks: Holo, started for the run, or the bigger local model with ``--brain URL``.

``--brain`` takes the address of a running server, such as Magnitude at http://127.0.0.1:10100. It must be on this
computer; the loopback client refuses anything else.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from openskydive.config import LOOPBACK_URL
from openskydive.engine import HOLO, VISION_SLOT, Engine
from openskydive.loopback import brain_base_url, local_client


def brain_url(argv: list[str]) -> str:
    """Return the address after ``--brain`` in ``argv``, or an empty string.

    Raises:
        SystemExit: if the address is not on this computer.
    """
    if "--brain" not in argv:
        return ""
    url = argv[argv.index("--brain") + 1] if argv.index("--brain") + 1 < len(argv) else "http://127.0.0.1:10100"
    if not LOOPBACK_URL.fullmatch(url):
        raise SystemExit("--brain must be http://127.0.0.1:<port>")
    return url


@contextmanager
def brain_or_holo(argv: list[str] | None = None) -> Iterator[tuple[httpx.Client, int]]:
    """Yield a client and a slot: the brain's if ``--brain`` is given, else Holo's after starting it."""
    url = brain_url(sys.argv if argv is None else argv)
    if url:
        print(f"asking the model at {url}")
        yield local_client(brain_base_url(url), timeout=120.0), -1
        return
    with Engine().start((HOLO,)) as engine:
        client = engine.client("holo")
        assert client is not None  # noqa: S101 - start() raised otherwise
        yield client, VISION_SLOT
