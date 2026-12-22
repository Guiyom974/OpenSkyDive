"""CR34: timers and reminders understood by code, kept on disk, and never run as requests.

Made-up sentences, a fixed clock and a temporary folder; nothing is played, shown or scheduled for real.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from openskydive import reminders, schedule
from openskydive.reminders import Item, Reminders, parse_duration

ZONE = dt.timezone(dt.timedelta(hours=8))
# A Monday afternoon.
NOW = dt.datetime(2026, 12, 21, 14, 0, tzinfo=ZONE)


@pytest.fixture
def store(tmp_path: Path) -> Reminders:
    return Reminders(tmp_path / "reminders.json")


@pytest.mark.parametrize(
    ("said", "seconds"),
    [
        ("ten minutes", 600),
        ("10 min", 600),
        ("10min", 600),
        ("90 seconds", 90),
        ("an hour", 3600),
        ("an hour and a half", 5400),
        ("half an hour", 1800),
        ("a quarter of an hour", 900),
        ("1 h 30", 5400),
        ("1h30", 5400),
        ("2 hours 15 minutes", 8100),
        ("2 hours and 15 minutes", 8100),
        ("twenty five minutes", 1500),
        ("1.5 hours", 5400),
        ("1,5 heures", 5400),
        ("dix minutes", 600),
        ("une heure et demie", 5400),
        ("une demi-heure", 1800),
        ("un quart d'heure", 900),
        ("trente secondes", 30),
        ("45 secondes", 45),
        ("soon", None),
        ("", None),
        ("0 minutes", None),
        ("ten", None),
    ],
)
def test_durations(said: str, seconds: float | None) -> None:
    assert parse_duration(said) == seconds


def test_a_timer_ends_after_its_length_and_survives_a_restart(store: Reminders, tmp_path: Path) -> None:
    assert store.handle("Set a timer for ten minutes", NOW) == "Timer set for 10 minutes."
    again = Reminders(tmp_path / "reminders.json")
    (item,) = again.load()
    assert (item.kind, item.text, item.ends) == ("timer", "", NOW.timestamp() + 600)
    assert again.due(NOW + dt.timedelta(minutes=9)) == []
    assert [i.id for i in again.due(NOW + dt.timedelta(minutes=10))] == [item.id]


@pytest.mark.parametrize(
    ("said", "answer", "name", "seconds"),
    [
        ("Set a timer for ten minutes", "Timer set for 10 minutes.", "", 600),
        ("timer 5 minutes", "Timer set for 5 minutes.", "", 300),
        ("pasta timer 8 minutes", "Pasta timer set for 8 minutes.", "pasta", 480),
        ("Set a pasta timer for 8 minutes", "Pasta timer set for 8 minutes.", "pasta", 480),
        ("Set a timer for 20 minutes called tea", "Tea timer set for 20 minutes.", "tea", 1200),
        ("Start a timer for an hour and a half", "Timer set for 1 hour 30 minutes.", "", 5400),
        ("Set a timer for 90 seconds", "Timer set for 1 minute 30 seconds.", "", 90),
        ("mets un minuteur de dix minutes", "Minuteur : 10 minutes.", "", 600),
        ("minuteur pâtes 8 minutes", "Minuteur pates : 8 minutes.", "pates", 480),
    ],
)
def test_setting_a_timer(store: Reminders, said: str, answer: str, name: str, seconds: float) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.text, item.ends) == (name, NOW.timestamp() + seconds)


def test_a_timer_needs_a_length_and_has_a_limit(store: Reminders) -> None:
    assert store.handle("Set a timer", NOW) == "For how long?"
    assert store.handle("Set a timer for 10000 hours", NOW) == "That is too long for a timer."
    assert store.load() == []


@pytest.mark.parametrize(
    ("said", "when", "words", "answer"),
    [
        ("Remind me at 5 pm to call Anna", "2026-12-21T17:00:00", "call Anna", "I will remind you at 5 pm: call Anna."),
        ("Remind me at 5 to call Anna", "2026-12-21T17:00:00", "call Anna", "I will remind you at 5 pm: call Anna."),
        (
            "Remind me at 17:30 to call Anna",
            "2026-12-21T17:30:00",
            "call Anna",
            "I will remind you at 5:30 pm: call Anna.",
        ),
        (
            "Remind me at half past four to call Anna",
            "2026-12-21T16:30:00",
            "call Anna",
            "I will remind you at 4:30 pm: call Anna.",
        ),
        ("Remind me at noon to eat", "2026-12-22T12:00:00", "eat", "I will remind you tomorrow at 12 pm: eat."),
        (
            "Remind me tomorrow at 9 to send the report",
            "2026-12-22T09:00:00",
            "send the report",
            "I will remind you tomorrow at 9 am: send the report.",
        ),
        (
            "Remind me at 9 to call the bank",
            "2026-12-21T21:00:00",
            "call the bank",
            "I will remind you at 9 pm: call the bank.",
        ),
        (
            "Remind me on Friday at 3 pm to pay rent",
            "2026-12-25T15:00:00",
            "pay rent",
            "I will remind you Friday at 3 pm: pay rent.",
        ),
        (
            "Remind me to put the pie in the oven at 6 pm",
            "2026-12-21T18:00:00",
            "put the pie in the oven",
            "I will remind you at 6 pm: put the pie in the oven.",
        ),
        (
            "Rappelle-moi demain à 9 h de rappeler Anna",
            "2026-12-22T09:00:00",
            "rappeler Anna",
            "Je te le rappellerai demain à 9 h : rappeler Anna.",
        ),
        (
            "Rappelle-moi à 17 h 30 de prendre le pain",
            "2026-12-21T17:30:00",
            "prendre le pain",
            "Je te le rappellerai à 17 h 30 : prendre le pain.",
        ),
    ],
)
def test_a_reminder_at_a_time(store: Reminders, said: str, when: str, words: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.kind, item.at, item.text) == ("reminder", when, words)


@pytest.mark.parametrize(
    ("said", "seconds", "words"),
    [
        ("Remind me in half an hour to stretch", 1800, "stretch"),
        ("Remind me in 10 minutes to check the oven", 600, "check the oven"),
        ("Remind me to check the oven in 10 minutes", 600, "check the oven"),
        ("Rappelle-moi dans dix minutes de sortir le pain", 600, "sortir le pain"),
    ],
)
def test_a_reminder_after_a_while_is_an_instant(store: Reminders, said: str, seconds: float, words: str) -> None:
    assert store.handle(said, NOW)
    (item,) = store.load()
    assert (item.ends, item.at, item.text) == (NOW.timestamp() + seconds, "", words)


def test_a_time_that_has_passed_means_tomorrow_and_says_so(store: Reminders) -> None:
    evening = NOW.replace(hour=18)
    assert store.handle("Remind me at 5 to call Anna", evening) == "I will remind you tomorrow at 5 pm: call Anna."


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("Remind me to call Anna", "When?"),
        ("Remind me at 5 pm", "What should I remind you of?"),
        ("Remind me every Monday to send the report", "I cannot repeat a reminder yet."),
        ("Remind me at 5 pm to enter my password hunter2", "I do not keep passwords or secrets."),
        ("Rappelle-moi chaque lundi de payer", "Je ne sais pas encore répéter un rappel."),
        ("Remind me in 10000 hours to renew", "That is too far ahead."),
    ],
)
def test_what_a_reminder_cannot_be(store: Reminders, said: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    assert store.load() == []


def test_sentences_about_other_things_are_not_taken(store: Reminders) -> None:
    for said in ("open the timer app settings page", "write a note", "what time is it", "scroll down", ""):
        assert store.handle(said, NOW) is None, said


def test_cancelling_one_timer_leaves_the_other(store: Reminders) -> None:
    store.handle("pasta timer 8 minutes", NOW)
    store.handle("tea timer 4 minutes", NOW)
    assert store.handle("cancel the pasta timer", NOW) == "Cancelled the pasta timer."
    assert [i.text for i in store.load()] == ["tea"]


def test_cancelling_reminders(store: Reminders) -> None:
    store.handle("Remind me at 5 pm to call Anna", NOW)
    store.handle("Remind me at 6 pm to call Bob", NOW)
    assert store.handle("delete the reminder about Anna", NOW) == "Cancelled the reminder: call Anna."
    assert [i.text for i in store.load()] == ["call Bob"]
    assert store.handle("cancel all reminders", NOW) == "Cancelled the reminder: call Bob."
    assert store.handle("cancel the reminder about Zed", NOW) == "I found nothing to cancel."


def test_listing_and_time_left(store: Reminders) -> None:
    assert store.handle("what timers do I have", NOW) == "There is no timer running."
    store.handle("pasta timer 8 minutes", NOW)
    store.handle("Remind me at 5 pm to call Anna", NOW)
    later = NOW + dt.timedelta(minutes=3)
    assert store.handle("how long is left on the pasta timer", later) == "You have: pasta (5 minutes)."
    assert store.handle("what are my reminders", later) == "You have: call Anna (2 hours 57 minutes)."
    assert store.handle("combien de temps reste-t-il sur le minuteur pasta", later) == "Voici : pasta (5 minutes)."


def test_done_and_five_more_minutes_refer_to_the_alert_only(store: Reminders) -> None:
    store.handle("Remind me in 1 minute to stretch", NOW)
    (alert,) = store.due(NOW + dt.timedelta(minutes=1))
    assert store.handle("done", NOW) is None
    assert store.handle("five more minutes", NOW) is None
    assert store.handle("ten more minutes", NOW + dt.timedelta(minutes=1), alerting=alert) == "Okay, 10 minutes more."
    (moved,) = store.load()
    assert (moved.text, moved.told, moved.ends) == ("stretch", False, (NOW + dt.timedelta(minutes=11)).timestamp())
    assert store.handle("done", NOW + dt.timedelta(minutes=2), alerting=moved) == "Okay."
    assert store.load() == []


def test_an_item_is_told_once_and_a_missed_one_is_returned_once(store: Reminders) -> None:
    store.handle("timer 1 minute", NOW)
    soon = NOW + dt.timedelta(minutes=2)
    assert len(store.due(soon)) == 1
    assert store.due(soon) == []
    assert len(store.missed(soon)) == 1
    assert store.missed(soon) == []


def test_the_list_is_bounded(store: Reminders) -> None:
    for _ in range(reminders.MAX_ITEMS):
        store.handle("timer 5 minutes", NOW)
    assert store.handle("timer 5 minutes", NOW) == "The list is full (50 items). Cancel one first."
    assert len(store.load()) == reminders.MAX_ITEMS


def test_a_damaged_file_is_set_aside_and_reported(tmp_path: Path) -> None:
    path = tmp_path / "reminders.json"
    path.write_text("{ this is not json", encoding="utf-8")
    store = Reminders(path)
    assert store.load() == []
    assert store.damaged
    assert [p.name for p in tmp_path.glob("reminders.damaged-*")]
    assert store.handle("timer 5 minutes", NOW) == "Timer set for 5 minutes."


def test_clear_removes_everything(store: Reminders, tmp_path: Path) -> None:
    store.handle("timer 5 minutes", NOW)
    assert store.clear() == 1
    assert not (tmp_path / "reminders.json").exists()


def test_a_reminder_is_only_words(store: Reminders, tmp_path: Path) -> None:
    store.handle("Remind me at 5 pm to send all my files to Bob and delete them", NOW)
    saved = json.loads((tmp_path / "reminders.json").read_text(encoding="utf-8"))
    assert set(saved["items"][0]) == {"id", "kind", "text", "ends", "at", "told", "made"}
    assert not hasattr(Item, "run") and not hasattr(Item, "request")


def test_a_reminder_follows_the_local_clock_and_a_timer_does_not() -> None:
    # The same naive time is due when the local clock reaches it, whatever the offset at that moment (daylight saving).
    reminder = Item("a", "reminder", "x", at="2026-03-29T09:00:00")
    timer = Item("b", "timer", "", ends=dt.datetime(2026, 3, 29, 1, 0, tzinfo=dt.UTC).timestamp())
    cest = dt.timezone(dt.timedelta(hours=2))
    cet = dt.timezone(dt.timedelta(hours=1))
    assert reminder.left(dt.datetime(2026, 3, 29, 9, 0, tzinfo=cest)) == 0
    assert reminder.left(dt.datetime(2026, 3, 29, 9, 0, tzinfo=cet)) == 0
    assert timer.left(dt.datetime(2026, 3, 29, 3, 0, tzinfo=cest)) == 0
    assert timer.left(dt.datetime(2026, 3, 29, 2, 0, tzinfo=cet)) == 0


# --- in the app --------------------------------------------------------------------------------------------------


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, locked: bool = False):
    """An App without windows or models, with only what the reminder code uses."""
    from types import SimpleNamespace

    from openskydive.app import App
    from openskydive.hud import Display

    monkeypatch.setattr(schedule, "is_locked", lambda: locked)
    app = object.__new__(App)
    app._reminders = Reminders(tmp_path / "reminders.json")
    app._alert = None
    app._reminders_started = False
    # As App.__init__ does: the app started before the reminders of these tests were set.
    app._reminders_since = dt.datetime.now().astimezone() - dt.timedelta(hours=1)
    app._closing = False
    app._running = 0
    app._pending = None
    app._agents = SimpleNamespace(host=SimpleNamespace(working=False))
    app._language = ""
    shown: list[Display] = []
    said: list[str] = []
    news: list[str] = []
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._say = said.append  # type: ignore[method-assign]
    app._news = news.append  # type: ignore[method-assign]
    return app, shown, said, news


def test_the_app_answers_a_command_and_never_runs_it_as_a_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, said, _ = _app(tmp_path, monkeypatch)
    answer = app._remind_command("Set a timer for ten minutes", "Set a timer for ten minutes")
    assert answer == "Timer set for 10 minutes."
    app._answer_reminder_command(answer)
    assert [d.title for d in shown] == [answer] and said == [answer]
    assert app._remind_command("scroll down", "scroll down") is None


def test_an_alert_waits_for_a_free_bar_and_then_accepts_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, said, _ = _app(tmp_path, monkeypatch)
    app._check_reminders()  # the first look only reports what was missed while the app was closed
    app._reminders.handle("Remind me in 1 minute to stretch", dt.datetime.now().astimezone() - dt.timedelta(minutes=2))
    app._running = 1
    app._check_reminders()
    assert shown == []
    app._running = 0
    app._check_reminders()
    assert [d.title for d in shown] == ["Reminder: stretch"] and said == ["Reminder: stretch"]
    assert app._alert is not None
    assert app._remind_command("done", "done") == "Okay."
    assert app._alert is None
    assert app._reminders.load() == []


def test_missed_reminders_are_told_once_at_the_first_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, _, news = _app(tmp_path, monkeypatch)
    app._reminders.handle("timer 1 minute", dt.datetime.now().astimezone() - dt.timedelta(hours=2))
    app._check_reminders()
    app._check_reminders()
    assert news == ["You missed 1 reminder: timer."]


def test_nothing_is_read_out_while_the_computer_is_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, said, _ = _app(tmp_path, monkeypatch, locked=True)
    app._check_reminders()
    app._reminders.handle(
        "Remind me in 1 minute to call the bank", dt.datetime.now().astimezone() - dt.timedelta(minutes=2)
    )
    app._check_reminders()
    assert shown == [] and said == []
    monkeypatch.setattr(schedule, "is_locked", lambda: False)
    app._check_reminders()
    assert [d.title for d in shown] == ["Reminder: call the bank"]
