"""Runs work with Windows' COM objects in a thread of its own.

The shell's and the sound system's objects only work properly in a thread of the single-threaded COM kind. Used from any
other thread they caused access violations now and then, which end the whole process; and a thread that another library
has already set up differently cannot be changed. So every piece of such work gets a fresh thread and leaves nothing
behind.

Entry point: :func:`apart`.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import comtypes


def apart[T](work: Callable[[], T]) -> T:
    """Return what ``work`` returns, called in a fresh thread that is set up for COM. Its errors are raised here.

    ``work`` must not return COM objects: they belong to the thread, which is over afterwards.
    """

    def run() -> T:
        comtypes.CoInitialize()
        try:
            return work()
        finally:
            # Every object is released by now, because ``work`` has returned; afterwards would be too late.
            comtypes.CoUninitialize()

    with ThreadPoolExecutor(1, "com") as pool:
        return pool.submit(run).result()
