"""Small task-local timing counters for observation and execution measurements (round 3, R15).

A record holds counts and elapsed nanoseconds for named measurements and never retains screen content, prompts or
other payloads, so records can be printed, merged and compared freely. Every executing thread keeps its own record;
completed records are merged into the session record instead of updating one shared counter from several threads.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class Timings:
    """Aggregate counts and elapsed nanoseconds without retaining screen content."""

    counts: Counter[str] = field(default_factory=Counter)
    elapsed_ns: Counter[str] = field(default_factory=Counter)

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        """Count one completed instance of ``name`` and accumulate its elapsed nanoseconds, even on an error."""
        started = time.perf_counter_ns()
        try:
            yield
        finally:
            self.count(name)
            self.elapsed_ns[name] += time.perf_counter_ns() - started

    def count(self, name: str) -> None:
        """Record one completed instance of ``name`` without timing it."""
        self.counts[name] += 1

    def milliseconds(self, name: str) -> float:
        """Return the recorded elapsed milliseconds for ``name``; 0.0 when it was never measured."""
        return self.elapsed_ns[name] / 1_000_000

    def merge(self, other: Timings) -> None:
        """Absorb another record so completed thread-local records can be combined (round 3, R15)."""
        self.counts.update(other.counts)
        self.elapsed_ns.update(other.elapsed_ns)
        other.counts.clear()
        other.elapsed_ns.clear()
