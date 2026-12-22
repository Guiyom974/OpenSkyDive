"""CR29: a UI Automation job that its caller gave up must not start later (no real UI Automation is touched)."""

from __future__ import annotations

import concurrent.futures
import threading

from openskydive import uia


def test_a_cancelled_job_that_has_not_started_never_runs_and_the_worker_goes_on() -> None:
    worker = uia._Worker()
    release, started = threading.Event(), threading.Event()
    ran: list[str] = []

    def slow() -> str:
        started.set()
        release.wait(5)
        ran.append("slow")
        return "slow"

    first: concurrent.futures.Future[str] = concurrent.futures.Future()
    second: concurrent.futures.Future[str] = concurrent.futures.Future()
    third: concurrent.futures.Future[str] = concurrent.futures.Future()
    worker.jobs.put((slow, first))
    assert started.wait(5)
    worker.jobs.put((lambda: ran.append("second") or "second", second))
    worker.jobs.put((lambda: ran.append("third") or "third", third))
    assert second.cancel()  # the caller gave up while the first job was still running
    release.set()
    assert first.result(5) == "slow" and third.result(5) == "third"
    assert ran == ["slow", "third"] and second.cancelled()
    worker.jobs.put(None)


def test_a_running_job_cannot_be_cancelled_and_keeps_its_result() -> None:
    worker = uia._Worker()
    release, started = threading.Event(), threading.Event()
    future: concurrent.futures.Future[int] = concurrent.futures.Future()

    def job() -> int:
        started.set()
        release.wait(5)
        return 7

    worker.jobs.put((job, future))
    assert started.wait(5)
    assert not future.cancel()
    release.set()
    assert future.result(5) == 7
    worker.jobs.put(None)
