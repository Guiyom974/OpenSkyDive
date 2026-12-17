"""Tests for schedules (CR6): what is understood, when they are due, that they ask and never run unattended."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import schedule
from openskydive.schedule import (
    GRACE,
    Command,
    Due,
    Schedule,
    ScheduleError,
    Scheduler,
    ScheduleStore,
    When,
    missed,
    next_due,
    understand,
)

TZ = dt.timezone(dt.timedelta(hours=8))
MONDAY_8 = dt.datetime(2026, 12, 14, 8, 0, tzinfo=TZ)  # a Monday


@pytest.mark.parametrize(
    ("said", "when", "wanted"),
    [
        ("Every Monday at 9, run the price checker macro", When(every="week", at="09:00", days=("monday",)),
         "run the price checker macro"),
        ("every weekday at 8:30 am run the routine good morning", When(every="weekday", at="08:30"),
         "run the routine good morning"),
        ("each day at 6 pm, run the backup macro", When(every="day", at="18:00"), "run the backup macro"),
        ("every monday and thursday at 17h15 run the report macro",
         When(every="week", at="17:15", days=("monday", "thursday")), "run the report macro"),
        ("on the 1st of every month at 9 run the invoices macro", When(every="month", day=1, at="09:00"),
         "run the invoices macro"),
        ("When I unlock the computer, run the routine good morning", When(event="unlock"),
         "run the routine good morning"),
        ("each time a pdf lands in Downloads, run the invoice filer macro",
         When(event="file_in", folder="Downloads", types=("pdf",)), "run the invoice filer macro"),
    ],
)  # fmt: skip
def test_spoken_schedules(said: str, when: When, wanted: str) -> None:
    assert understand(said) == Command("add", wanted, when)


@pytest.mark.parametrize(
    ("said", "kind", "name"),
    [("list my schedules", "list", ""), ("pause all schedules", "pause", ""), ("resume schedules", "resume", ""),
     ("delete the schedule price checker", "delete", "price checker"), ("renew schedule backup", "renew", "backup")],
)  # fmt: skip
def test_commands_about_schedules(said: str, kind: str, name: str) -> None:
    command = understand(said)
    assert command is not None and command.kind == kind and command.name == name


@pytest.mark.parametrize("said", ["open notepad", "every time I open paint it crashes", "run the price checker macro"])
def test_other_requests_are_left_alone(said: str) -> None:
    assert understand(said) is None


@pytest.mark.parametrize("said", ["every day at 25:00 run the backup macro", "on the 31st of every month at 9 run x"])
def test_impossible_times_are_refused(said: str) -> None:
    with pytest.raises(ScheduleError):
        understand(said)


@pytest.mark.parametrize(
    ("when", "after", "expected"),
    [
        (When(every="day", at="09:00"), MONDAY_8, dt.datetime(2026, 12, 14, 9, 0, tzinfo=TZ)),
        (When(every="day", at="07:00"), MONDAY_8, dt.datetime(2026, 12, 15, 7, 0, tzinfo=TZ)),
        (When(every="weekday", at="09:00"), dt.datetime(2026, 12, 19, 10, tzinfo=TZ),
         dt.datetime(2026, 12, 21, 9, 0, tzinfo=TZ)),  # Saturday -> Monday
        (When(every="week", at="09:00", days=("friday",)), MONDAY_8, dt.datetime(2026, 12, 18, 9, 0, tzinfo=TZ)),
        (When(every="month", day=1, at="09:00"), MONDAY_8, dt.datetime(2027, 1, 1, 9, 0, tzinfo=TZ)),
        (When(event="unlock"), MONDAY_8, None),
    ],
)  # fmt: skip
def test_next_due(when: When, after: dt.datetime, expected: dt.datetime | None) -> None:
    assert next_due(when, after) == expected


def plan(name: str = "prices", when: When | None = None, **changes: Any) -> Schedule:
    return Schedule(name=name, request=f"run the {name} macro", when=when or When(every="day", at="09:00"),
                    **{"expires": dt.date(2027, 6, 1), **changes})  # fmt: skip


def test_runs_missed_while_closed_are_reported_not_run() -> None:
    closed = dt.datetime(2026, 12, 14, 8, 0, tzinfo=TZ)
    assert missed([plan()], closed, dt.datetime(2026, 12, 14, 11, 0, tzinfo=TZ)) == [plan()]
    # Back within the grace period after sleep: due, not missed.
    assert missed([plan()], closed, dt.datetime(2026, 12, 14, 9, 30, tzinfo=TZ)) == []
    assert missed([plan(paused=True)], closed, dt.datetime(2026, 12, 14, 11, 0, tzinfo=TZ)) == []
    assert missed([plan()], None, MONDAY_8) == []


def test_the_store_keeps_adds_and_finds(tmp_path: Path) -> None:
    store = ScheduleStore(tmp_path / "schedule.json")
    made = store.add("run the price checker macro", When(every="day", at="09:00"), dt.date(2026, 12, 17))
    assert made.name == "price checker macro" and made.expires == dt.date(2026, 12, 17) + dt.timedelta(days=182)
    store.add("run the price checker macro", When(every="day", at="09:00"), dt.date(2026, 12, 18))
    assert len(store.load()) == 1
    assert store.find("price checker") == store.load()[0] and store.find("other") is None
    (tmp_path / "schedule.json").write_text("{ broken", encoding="utf-8")
    assert store.load() == []


class World:
    """A fake clock, idle time, lock state and interface for the scheduler."""

    def __init__(self, tmp_path: Path, schedules: list[Schedule]) -> None:
        self.now = MONDAY_8
        self.idle, self.locked, self.taking = 60.0, False, True
        self.offered: list[Due] = []
        self.told: list[str] = []
        self.store = ScheduleStore(tmp_path / "schedule.json")
        self.store.save(schedules, MONDAY_8 - dt.timedelta(minutes=1))
        self.folder = tmp_path / "Downloads"
        self.folder.mkdir()
        self.scheduler = Scheduler(
            self.store, self.offer, self.told.append, now=lambda: self.now, idle=lambda: self.idle,
            locked=lambda: self.locked, folders=lambda name: self.folder if name == "Downloads" else None,
        )  # fmt: skip

    def offer(self, due: Due) -> bool:
        if self.taking:
            self.offered.append(due)
        return self.taking


def test_a_schedule_is_offered_once_when_due_and_the_user_is_idle(tmp_path: Path) -> None:
    world = World(tmp_path, [plan()])
    world.scheduler.begin()
    world.scheduler.check()
    assert world.offered == []
    world.now = MONDAY_8 + dt.timedelta(hours=1, seconds=5)
    world.idle = 1.0
    world.scheduler.check()
    assert world.offered == []  # the user is typing: wait
    world.idle = 30.0
    world.scheduler.check()
    world.scheduler.check()
    assert [d.reason for d in world.offered] == ["it is time"]


def test_a_busy_interface_gets_the_schedule_again_later(tmp_path: Path) -> None:
    world = World(tmp_path, [plan()])
    world.scheduler.begin()
    world.now = MONDAY_8 + dt.timedelta(hours=1, seconds=5)
    world.taking = False
    world.scheduler.check()
    world.taking = True
    world.scheduler.check()
    assert len(world.offered) == 1


def test_unlocking_and_new_files_are_events(tmp_path: Path) -> None:
    world = World(tmp_path, [plan("morning", When(event="unlock")),
                             plan("filer", When(event="file_in", folder="Downloads", types=("pdf",)))])  # fmt: skip
    world.scheduler.begin()
    world.scheduler.check()
    world.locked = True
    world.scheduler.check()
    world.locked = False
    (world.folder / "notes.txt").write_text("x", encoding="utf-8")
    (world.folder / "bill.pdf").write_bytes(b"%PDF")
    world.scheduler.check()
    world.scheduler.check()
    assert sorted(d.reason for d in world.offered) == ["bill.pdf arrived in Downloads", "you unlocked the computer"]


def test_paused_and_expired_schedules_never_run(tmp_path: Path) -> None:
    world = World(tmp_path, [plan(paused=True), plan("old", expires=dt.date(2026, 1, 1))])
    world.scheduler.begin()
    world.now = MONDAY_8 + dt.timedelta(hours=1, seconds=5)
    world.scheduler.check()
    world.scheduler.check()
    assert world.offered == []
    assert len(world.told) == 1 and "expired" in world.told[0]


def test_a_late_wake_beyond_the_grace_period_does_not_run(tmp_path: Path) -> None:
    world = World(tmp_path, [plan()])
    world.scheduler.begin()
    world.scheduler.check()
    world.now = MONDAY_8 + dt.timedelta(hours=1) + GRACE + dt.timedelta(minutes=5)
    world.scheduler.check()
    assert world.offered == []


def session_for(tmp_path: Path, macros: list[str], routine_names: list[str]) -> Any:
    from openskydive.session import Session

    session = Session.__new__(Session)
    session.schedules = ScheduleStore(tmp_path / "schedule.json")
    session.macros = SimpleNamespace(store=SimpleNamespace(load=lambda: dict.fromkeys(macros)))
    session.routines = SimpleNamespace(load=lambda: dict.fromkeys(routine_names))
    return session


def test_only_saved_macros_and_routines_can_be_scheduled(tmp_path: Path) -> None:
    session = session_for(tmp_path, ["price_checker"], ["good morning"])
    done = session._schedule("every monday at 9 run the price checker macro")
    assert done.end == "done" and "will ask you every Monday at 09:00" in done.message
    assert session._schedule("when I unlock the computer, run the routine good morning").end == "done"
    refused = session._schedule("every day at 9 run format the disk")
    assert refused.end == "fail" and "saved macro or routine" in refused.message
    listed = session._schedule("list my schedules")
    assert listed.message == "2 schedules." and "price checker macro: every Monday at 09:00" in listed.detail
    assert session._schedule("pause all schedules").message == "All schedules are paused."
    assert all(s.paused for s in session.schedules.load())
    assert session._schedule("delete the schedule price checker").end == "done"
    assert len(session.schedules.load()) == 1
    assert session._schedule("open notepad") is None


def test_the_scheduler_module_never_imports_the_agent() -> None:
    """Nothing in it can act on the computer; it only offers."""
    source = Path(schedule.__file__).read_text(encoding="utf-8")
    assert "import agent" not in source and "openskydive.agent" not in source and "inputs" not in source
