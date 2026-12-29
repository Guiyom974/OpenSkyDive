"""CR34: timers and reminders understood by code, kept on disk, and never run as requests.

Made-up sentences, a fixed clock and a temporary folder; nothing is played, shown or scheduled for real.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import pytest

from openskydive import reminders, schedule
from openskydive.reminders import Item, Reminders
from openskydive.when import parse_duration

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
        ("5 minutes 30", 330),
        ("cinq minutes trente", 330),
        ("1 minute 5", 65),
        ("5 minutes 90", None),
        ("5 minutes 30 40", None),
        ("une heure trois quarts", 6300),
        ("2 heures et trois quarts", 9900),
        ("two and three quarter hours", 9900),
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
        ("minuteur pâtes 8 minutes", "Minuteur pâtes : 8 minutes.", "pâtes", 480),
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
        ("Remind me at 5 pm to enter my password hunter2", "I do not keep passwords or secrets."),
        ("Remind me in 10000 hours to renew", "That is too far ahead."),
        (
            "Remind me every month to pay the rent",
            "I can repeat it every day, on days of the week or after a number of hours.",
        ),
        (
            "Rappelle-moi tous les mois de payer",
            "Je peux le répéter tous les jours, certains jours de la semaine ou après un nombre d'heures.",
        ),
        ("Remind me every minute to drink", "Every five minutes is the shortest."),
        (
            "Remind me every other day to water the plants",
            "I can repeat it every day, on days of the week or after a number of hours.",
        ),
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
    assert set(saved["items"][0]) == {"id", "kind", "text", "ends", "at", "told", "made", "every", "rest", "french"}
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


# --- alarms ------------------------------------------------------------------------------------------------------

AWAKE = "It rings even with the sound off, but only while this computer is awake."
EVEILLE = "Il sonne même si le son est coupé, mais seulement si l'ordinateur n'est ni éteint ni en veille."


@pytest.mark.parametrize(
    ("said", "when", "answer"),
    [
        ("Wake me up at 7", "2026-12-22T07:00:00", f"Alarm set for tomorrow at 7 am. {AWAKE}"),
        ("Could you wake me up at 6:45 please?", "2026-12-22T06:45:00", f"Alarm set for tomorrow at 6:45 am. {AWAKE}"),
        ("Wake me at 7 pm", "2026-12-21T19:00:00", f"Alarm set for today at 7 pm. {AWAKE}"),
        # In the early afternoon "at 3" is a nap, not the middle of the night.
        ("Wake me up at 3", "2026-12-21T15:00:00", f"Alarm set for today at 3 pm. {AWAKE}"),
        ("Set an alarm for 7", "2026-12-22T07:00:00", f"Alarm set for tomorrow at 7 am. {AWAKE}"),
        (
            "Set an alarm for half past six tomorrow",
            "2026-12-22T06:30:00",
            f"Alarm set for tomorrow at 6:30 am. {AWAKE}",
        ),
        ("set my alarm for six thirty", "2026-12-22T06:30:00", f"Alarm set for tomorrow at 6:30 am. {AWAKE}"),
        ("alarm at 7 o'clock", "2026-12-22T07:00:00", f"Alarm set for tomorrow at 7 am. {AWAKE}"),
        ("I need an alarm for 5 in the morning", "2026-12-22T05:00:00", f"Alarm set for tomorrow at 5 am. {AWAKE}"),
        (
            "Set an alarm for Friday at quarter to eight",
            "2026-12-25T07:45:00",
            f"Alarm set for Friday at 7:45 am. {AWAKE}",
        ),
        ("Réveille-moi à 7 heures", "2026-12-22T07:00:00", f"Réveil réglé pour demain à 7 h. {EVEILLE}"),
        ("Tu peux me réveiller à 6 h 30 ?", "2026-12-22T06:30:00", f"Réveil réglé pour demain à 6 h 30. {EVEILLE}"),
        (
            "Mets une alarme pour demain six heures et demie",
            "2026-12-22T06:30:00",
            f"Réveil réglé pour demain à 6 h 30. {EVEILLE}",
        ),
        ("mets un réveil à sept heures", "2026-12-22T07:00:00", f"Réveil réglé pour demain à 7 h. {EVEILLE}"),
        ("Réveille-moi à 7 heures du soir", "2026-12-21T19:00:00", f"Réveil réglé pour aujourd'hui à 19 h. {EVEILLE}"),
    ],
)
def test_an_alarm_at_a_time(store: Reminders, said: str, when: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.kind, item.at, item.every) == ("alarm", when, "")


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("wake me up at 6.30", f"Alarm set for tomorrow at 6:30 am. {AWAKE}"),
        ("yo set me an alarm for ten past eight", f"Alarm set for tomorrow at 8:10 am. {AWAKE}"),
        ("set a 6:30 am alarm", f"Alarm set for tomorrow at 6:30 am. {AWAKE}"),
        ("turn on my 7 am alarm", f"Alarm set for tomorrow at 7 am. {AWAKE}"),
        ("tomorrow at 8 wake me up", f"Alarm set for tomorrow at 8 am. {AWAKE}"),
        ("set an alarm for 7 called gym", f"Alarm set for tomorrow at 7 am: gym. {AWAKE}"),
        ("wake me up in an hour and a half", f"Alarm set: in 1 hour 30 minutes. {AWAKE}"),
        ("can you wake me up in like 20 minutes", f"Alarm set: in 20 minutes. {AWAKE}"),
        ("set an alarm for January 5th at 9", f"Alarm set for January 5 at 9 am. {AWAKE}"),
        ("mets le réveil à 6h30 tous les jours de la semaine", f"Réveil réglé : en semaine à 6 h 30. {EVEILLE}"),
    ],
)
def test_other_ways_to_set_an_alarm(store: Reminders, said: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    assert reminders.apart(said, NOW) is None


def test_two_alarms_in_one_sentence(store: Reminders) -> None:
    assert store.handle("wake me up at 7 and at 7:15", NOW) == (
        f"Alarm set for tomorrow at 7 am. {AWAKE} Alarm set for tomorrow at 7:15 am. {AWAKE}"
    )
    assert [i.at for i in store.load()] == ["2026-12-22T07:00:00", "2026-12-22T07:15:00"]


def test_an_alarm_after_a_while(store: Reminders) -> None:
    assert store.handle("wake me up in 20 minutes", NOW) == f"Alarm set: in 20 minutes. {AWAKE}"
    (item,) = store.load()
    assert (item.kind, item.ends) == ("alarm", NOW.timestamp() + 1200)


@pytest.mark.parametrize(
    ("said", "question"),
    [
        ("Set an alarm", "For what time?"),
        ("wake me up in the morning", "For what time?"),
        ("Wake me up tomorrow", "For what time?"),
        ("mets une alarme", "Pour quelle heure ?"),
        ("réveille-moi demain matin", "Pour quelle heure ?"),
    ],
)
def test_an_alarm_never_guesses_its_time(store: Reminders, said: str, question: str) -> None:
    assert store.handle(said, NOW) == question
    assert store.load() == []


@pytest.mark.parametrize(
    "said",
    [
        "the alarm went off at 7",
        "why did the alarm ring at 7",
        "open the alarm app",
        "write an email about the alarm system",
        "is there an alarm sound I can download",
        "l'alarme de la voiture a sonné à 7 heures",
        "wake up",
        "wake up the other computer",
        "set the alarm volume to 50",
        "wake me up when the download is done",
    ],
)
def test_talk_about_an_alarm_sets_none(store: Reminders, said: str) -> None:
    assert store.handle(said, NOW) is None
    assert store.load() == []


def test_alarms_are_listed_and_cancelled_by_their_time(store: Reminders) -> None:
    store.handle("wake me up at 7", NOW)
    store.handle("set an alarm for 8:30", NOW)
    store.handle("Remind me at 5 pm to call Anna", NOW)
    assert (
        store.handle("what alarms do I have?", NOW)
        == "You have: alarm (tomorrow at 7 am); alarm (tomorrow at 8:30 am)."
    )
    assert store.handle("j'ai quoi comme alarmes", NOW) == "Voici : réveil (demain à 7 h); réveil (demain à 8 h 30)."
    assert store.handle("cancel my 7 o'clock alarm", NOW) == "Cancelled the alarm at 7 am."
    assert [i.at for i in store.load() if i.kind == "alarm"] == ["2026-12-22T08:30:00"]
    assert store.handle("annule mon réveil de 8 h 30", NOW) == "Annulé : réveil à 8 h 30."
    assert store.handle("turn off my alarm", NOW) == "I found nothing to cancel."
    assert [i.text for i in store.load()] == ["call Anna"]


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("show my reminders", "You have no reminders."),
        ("what's on my reminders list", "You have no reminders."),
        ("quels sont mes rappels", "Tu n'as aucun rappel."),
        ("is my alarm on", "There is no alarm set."),
        ("est-ce que j'ai des alarmes demain", "Aucun réveil n'est réglé."),
        ("timer", "For how long?"),
    ],
)
def test_asking_when_nothing_is_set(store: Reminders, said: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer


def test_which_alarm_to_cancel_is_asked_when_there_are_two(store: Reminders) -> None:
    store.handle("wake me up at 7", NOW)
    store.handle("wake me up at 8", NOW)
    assert store.handle("cancel my alarm", NOW) == "Which one: the alarm at 7 am or the alarm at 8 am?"
    assert store.handle("cancel my alarm the one at 8", NOW) == "Cancelled the alarm at 8 am."
    assert len(store.load()) == 1


# --- timers in everyday words ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "answer", "name", "seconds"),
    [
        ("Ten minutes for the pasta", "Pasta timer set for 10 minutes.", "pasta", 600),
        ("Dix minutes pour les pâtes", "Minuteur pâtes : 10 minutes.", "pâtes", 600),
        ("Can you set a timer for 10 minutes please", "Timer set for 10 minutes.", "", 600),
        ("hey could you start a 5 minute timer", "Timer set for 5 minutes.", "", 300),
        ("I need a timer for 3 minutes", "Timer set for 3 minutes.", "", 180),
        ("Tell me when 5 minutes are up", "Timer set for 5 minutes.", "", 300),
        ("let me know when 20 minutes have passed", "Timer set for 20 minutes.", "", 1200),
        ("Let me know in half an hour", "Timer set for 30 minutes.", "", 1800),
        ("countdown 5 minutes", "Timer set for 5 minutes.", "", 300),
        ("Préviens-moi dans 5 minutes", "Minuteur : 5 minutes.", "", 300),
        ("dis-moi quand dix minutes sont passées", "Minuteur : 10 minutes.", "", 600),
        ("tu peux mettre un minuteur de 10 minutes s'il te plaît", "Minuteur : 10 minutes.", "", 600),
        ("compte à rebours de 5 minutes", "Minuteur : 5 minutes.", "", 300),
        ("tell me when it's been 10 minutes", "Timer set for 10 minutes.", "", 600),
        ("start a 10 minute pasta timer", "Pasta timer set for 10 minutes.", "pasta", 600),
        ("lance un minuteur de 3 minutes pour le thé", "Minuteur thé : 3 minutes.", "thé", 180),
        ("mets 10 minutes pour les pâtes", "Minuteur pâtes : 10 minutes.", "pâtes", 600),
        ("mets un chrono de 5 minutes", "Minuteur : 5 minutes.", "", 300),
        ("set a timer for one and a half hours", "Timer set for 1 hour 30 minutes.", "", 5400),
        ("I'm boiling eggs, set a timer for 7 minutes", "Timer set for 7 minutes.", "", 420),
    ],
)
def test_a_timer_in_everyday_words(store: Reminders, said: str, answer: str, name: str, seconds: float) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.kind, item.text, item.ends) == ("timer", name, NOW.timestamp() + seconds)


def test_two_timers_in_one_sentence(store: Reminders) -> None:
    said = "set a timer for 5 minutes and another one for 10 minutes"
    assert store.handle(said, NOW) == "Timer set for 5 minutes. Timer set for 10 minutes."
    assert [i.ends for i in store.load()] == [NOW.timestamp() + 300, NOW.timestamp() + 600]


@pytest.mark.parametrize(
    "said",
    [
        "the timer went off 5 minutes ago",
        "le minuteur a sonné il y a 5 minutes",
        "tell me when the download is done",
        "let me know when Anna writes",
        "ten minutes for the whole trip is not enough time to eat",
        "it takes 10 minutes for the pasta",
        "write that the meeting lasts 10 minutes",
        "skip ahead 30 seconds",
        "add 5 minutes to the meeting",
        "add two minutes",
        "how much time is left on the battery",
        "how long is left on this video",
        "il reste combien de temps sur la vidéo",
        "how long is left",
        "pause",
        "pause the video",
    ],
)
def test_talk_about_minutes_starts_no_timer(store: Reminders, said: str) -> None:
    assert store.handle(said, NOW) is None
    assert store.load() == []


def test_a_running_timer_is_extended_and_asked_about(store: Reminders) -> None:
    store.handle("pasta timer 8 minutes", NOW)
    assert store.handle("add two minutes", NOW) == "Pasta timer: 10 minutes left."
    assert store.handle("add 5 minutes to the pasta timer", NOW) == "Pasta timer: 15 minutes left."
    assert store.handle("ajoute une minute", NOW) == "Minuteur pasta : il reste 16 minutes."
    assert store.handle("add 5 minutes to the meeting", NOW) is None
    assert store.handle("how long is left?", NOW) == "You have: pasta (16 minutes)."
    assert store.handle("il reste combien de temps ?", NOW) == "Voici : pasta (16 minutes)."
    assert store.handle("how much time on the pasta timer", NOW) == "You have: pasta (16 minutes)."
    assert store.handle("how much time is left on the battery", NOW) is None


def test_which_timer_to_extend_is_asked_when_there_are_two(store: Reminders) -> None:
    store.handle("pasta timer 8 minutes", NOW)
    store.handle("tea timer 4 minutes", NOW)
    assert store.handle("add two minutes", NOW) == "Which timer: tea or pasta?"
    assert store.handle("add two minutes tea", NOW) == "Tea timer: 6 minutes left."


def test_a_timer_can_be_paused_and_resumed(store: Reminders) -> None:
    store.handle("timer 10 minutes", NOW)
    later = NOW + dt.timedelta(minutes=4)
    assert store.handle("pause the timer", later) == "Timer paused with 6 minutes left."
    much_later = NOW + dt.timedelta(hours=1)
    assert store.due(much_later) == [] and not store.has_due(much_later)
    assert store.handle("what timers do I have", much_later) == "You have: timer (6 minutes, paused)."
    assert store.handle("reprends le minuteur", much_later) == "Minuteur : il reste 6 minutes."
    assert store.due(much_later + dt.timedelta(minutes=5)) == []
    assert len(store.due(much_later + dt.timedelta(minutes=6))) == 1


# --- reminders in everyday words ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "when", "answer"),
    [
        (
            "Don't let me forget the bins tonight",
            "2026-12-21T20:00:00",
            "I will remind you today at 8 pm: the bins.",
        ),
        (
            "Can you remind me to call mum at 5?",
            "2026-12-21T17:00:00",
            "I will remind you at 5 pm: call mum.",
        ),
        (
            "Set a reminder to water the plants tomorrow morning",
            "2026-12-22T09:00:00",
            "I will remind you tomorrow at 9 am: water the plants.",
        ),
        (
            "Add a reminder for 6 pm to call the vet",
            "2026-12-21T18:00:00",
            "I will remind you at 6 pm: call the vet.",
        ),
        (
            "Remind me tonight at 9 to lock the door",
            "2026-12-21T21:00:00",
            "I will remind you today at 9 pm: lock the door.",
        ),
        (
            "Remind me this evening to take the bins out",
            "2026-12-21T20:00:00",
            "I will remind you today at 8 pm: take the bins out.",
        ),
        (
            "Remind me tomorrow afternoon to buy milk",
            "2026-12-22T15:00:00",
            "I will remind you tomorrow at 3 pm: buy milk.",
        ),
        (
            "Remind me at 8 to take my morning pills",
            "2026-12-21T20:00:00",
            "I will remind you at 8 pm: take my morning pills.",
        ),
        (
            "Fais-moi penser aux poubelles ce soir",
            "2026-12-21T20:00:00",
            "Je te le rappellerai aujourd'hui à 20 h : poubelles.",
        ),
        (
            "Rappelle-moi d'appeler maman à 17 heures",
            "2026-12-21T17:00:00",
            "Je te le rappellerai à 17 h : appeler maman.",
        ),
        (
            "Tu peux me rappeler de sortir le chien à 18 h ?",
            "2026-12-21T18:00:00",
            "Je te le rappellerai à 18 h : sortir le chien.",
        ),
        (
            "Mets un rappel pour demain matin : payer le loyer",
            "2026-12-22T09:00:00",
            "Je te le rappellerai demain à 9 h : payer le loyer.",
        ),
        (
            "Tomorrow at 9 remind me to email Bob",
            "2026-12-22T09:00:00",
            "I will remind you tomorrow at 9 am: email Bob.",
        ),
        (
            "Demain à 8h rappelle-moi de sortir les poubelles",
            "2026-12-22T08:00:00",
            "Je te le rappellerai demain à 8 h : sortir les poubelles.",
        ),
        (
            "Remind me to call Anna at 5 and Bob at 6",
            "2026-12-21T17:00:00",
            "I will remind you at 5 pm: call Anna and Bob at 6.",
        ),
        (
            "Set a 5 pm reminder to call Anna",
            "2026-12-21T17:00:00",
            "I will remind you at 5 pm: call Anna.",
        ),
        (
            "Put a reminder in for tomorrow at noon to call Sam",
            "2026-12-22T12:00:00",
            "I will remind you tomorrow at 12 pm: call Sam.",
        ),
        (
            "Remind me at lunch time to call Anna",
            "2026-12-22T12:00:00",
            "I will remind you tomorrow at 12 pm: call Anna.",
        ),
        (
            "Remind me after work to buy bread",
            "2026-12-21T18:00:00",
            "I will remind you at 6 pm: buy bread.",
        ),
        (
            "Remind me next week to call the bank",
            "2026-12-28T09:00:00",
            "I will remind you Monday at 9 am: call the bank.",
        ),
        (
            "Rappelle-moi ce week-end de laver la voiture",
            "2026-12-26T09:00:00",
            "Je te le rappellerai samedi à 9 h : laver la voiture.",
        ),
        (
            "Rappelle-moi après-demain à 10 heures d'aller chez le dentiste",
            "2026-12-23T10:00:00",
            "Je te le rappellerai mercredi à 10 h : aller chez le dentiste.",
        ),
        (
            "Remind me on the 5th to pay the rent",
            "2027-01-05T09:00:00",
            "I will remind you on January 5 at 9 am: pay the rent.",
        ),
        (
            "Remind me in 3 days at 8 am to water the plants",
            "2026-12-24T08:00:00",
            "I will remind you Thursday at 8 am: water the plants.",
        ),
        (
            "Remind me to take the 6 pm train at 5",
            "2026-12-21T17:00:00",
            "I will remind you at 5 pm: take the 6 pm train.",
        ),
        (
            "Remind me at 5 to read today's paper",
            "2026-12-21T17:00:00",
            "I will remind you at 5 pm: read today's paper.",
        ),
        (
            "Fais-moi penser que la réunion est à 16h",
            "2026-12-21T16:00:00",
            "Je te le rappellerai à 16 h : la réunion est à 16h.",
        ),
    ],
)
def test_a_reminder_in_everyday_words(store: Reminders, said: str, when: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.kind, item.at) == ("reminder", when)


def test_a_vague_time_that_has_begun_is_an_hour_from_now(store: Reminders) -> None:
    evening = NOW.replace(hour=20, minute=40)
    assert store.handle("Remind me tonight to lock the door", evening) == (
        "I will remind you today at 9:40 pm: lock the door."
    )
    late = NOW.replace(hour=23, minute=30)
    assert store.handle("Remind me this evening to lock the door", late) == "When?"


@pytest.mark.parametrize(
    "said",
    [
        "remind me what the capital of Peru is",
        "Remind me how to make pancakes",
        "rappelle-moi comment on fait un gâteau",
        "remind me who wrote that book",
        "tell me at what time the shop closes",
        "tell me a joke in 5 minutes or less",
        "set up a meeting tomorrow at 9",
        "the reminder app is broken",
        "add a reminder feature to the app",
        "rappelle Paul",
        "send an email to Bob to remind him of the meeting at 5",
        'write "remind me at 5" in the note',
    ],
)
def test_a_question_is_no_reminder(store: Reminders, said: str) -> None:
    assert store.handle(said, NOW) is None
    assert store.load() == []


# --- repeating ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "every", "when", "answer"),
    [
        (
            "Remind me every Monday to send the report",
            "0",
            "2026-12-28T09:00:00",
            "I will remind you every Monday at 9 am: send the report.",
        ),
        (
            "Remind me every day at noon to take my pills",
            "0123456",
            "2026-12-22T12:00:00",
            "I will remind you every day at 12 pm: take my pills.",
        ),
        (
            "Remind me to stretch at 5 pm every weekday",
            "01234",
            "2026-12-21T17:00:00",
            "I will remind you on weekdays at 5 pm: stretch.",
        ),
        (
            "Remind me every Tuesday and Friday at 6 pm to go running",
            "14",
            "2026-12-22T18:00:00",
            "I will remind you every Tuesday and Friday at 6 pm: go running.",
        ),
        (
            "Remind me every evening to lock the door",
            "0123456",
            "2026-12-21T20:00:00",
            "I will remind you every day at 8 pm: lock the door.",
        ),
        (
            "Rappelle-moi tous les lundis d'envoyer le rapport",
            "0",
            "2026-12-28T09:00:00",
            "Je te le rappellerai tous les lundis à 9 h : envoyer le rapport.",
        ),
        (
            "Rappelle-moi tous les jours à midi de prendre mes médicaments",
            "0123456",
            "2026-12-22T12:00:00",
            "Je te le rappellerai tous les jours à 12 h : prendre mes médicaments.",
        ),
        (
            "Rappelle-moi chaque lundi et chaque jeudi à 18 h de sortir les poubelles",
            "03",
            "2026-12-21T18:00:00",
            "Je te le rappellerai tous les lundis et jeudis à 18 h : sortir les poubelles.",
        ),
    ],
)
def test_a_reminder_can_repeat(store: Reminders, said: str, every: str, when: str, answer: str) -> None:
    assert store.handle(said, NOW) == answer
    (item,) = store.load()
    assert (item.every, item.at) == (every, when)


def test_a_repeating_alarm(store: Reminders) -> None:
    assert store.handle("Wake me up every weekday at 7", NOW) == f"Alarm set: on weekdays at 7 am. {AWAKE}"
    (item,) = store.load()
    assert (item.kind, item.every, item.at) == ("alarm", "01234", "2026-12-22T07:00:00")


def test_a_reminder_after_every_so_many_minutes(store: Reminders) -> None:
    assert store.handle("Remind me every hour to drink water", NOW) == "I will remind you every hour: drink water."
    assert store.handle("Rappelle-moi toutes les 30 minutes de bouger", NOW) == (
        "Je te le rappellerai toutes les 30 minutes : bouger."
    )
    hourly, often = store.load()
    assert (hourly.every, hourly.ends) == ("+3600", NOW.timestamp() + 3600)
    assert (often.every, often.ends) == ("+1800", NOW.timestamp() + 1800)


def test_a_repeating_reminder_comes_back_after_it_was_answered(store: Reminders) -> None:
    store.handle("Remind me every weekday at 5 pm to stretch", NOW)
    friday = dt.datetime(2026, 12, 25, 17, 0, tzinfo=ZONE)
    (alert,) = store.due(friday)
    assert alert.text == "stretch"
    assert store.due(friday) == []
    assert store.handle("done", friday, alerting=alert) == "Okay."
    (item,) = store.load()
    # The weekend is skipped.
    assert (item.at, item.told, item.every) == ("2026-12-28T17:00:00", False, "01234")
    assert store.handle("cancel the reminder about stretching", friday) == "I found nothing to cancel."
    assert store.handle("cancel the stretch reminder", friday) == "Cancelled the reminder: stretch."
    assert store.load() == []


def test_unanswered_repeats_do_not_pile_up(store: Reminders) -> None:
    store.handle("Remind me every day at 5 pm to stretch", NOW)
    for day in range(10):
        assert len(store.due(NOW.replace(hour=17) + dt.timedelta(days=day))) == 1
    assert len(store.load()) <= 2


def test_a_missed_repeat_is_told_once_and_goes_on(store: Reminders) -> None:
    store.handle("Remind me every day at 5 pm to stretch", NOW)
    store.handle("Remind me every hour to drink water", NOW)
    three_days = NOW + dt.timedelta(days=3)
    # Nobody needs to hear of three days of hourly reminders; the daily one is told once.
    assert [i.text for i in store.missed(three_days)] == ["stretch"]
    assert store.missed(three_days) == []
    assert sorted((i.at, i.ends) for i in store.load() if not i.told) == [
        ("", three_days.timestamp() + 3600),
        ("2026-12-24T17:00:00", None),
    ]


def test_an_old_file_without_the_new_fields_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "reminders.json"
    entry = {"id": "a", "kind": "reminder", "text": "x", "ends": None, "at": "2026-12-21T17:00:00", "told": False}
    path.write_text(json.dumps({"version": 1, "items": [entry | {"made": 0.0}]}), encoding="utf-8")
    (item,) = Reminders(path).load()
    assert (item.every, item.rest) == ("", None)


# --- answers to an alert -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    ["done", "stop it", "stop the alarm", "turn off the alarm", "I'm up", "got it", "arrête ça", "c'est bon",
     "arrête le réveil", "je suis réveillé", "OK, thanks"],
)  # fmt: skip
def test_an_alert_is_ended_in_everyday_words(store: Reminders, said: str) -> None:
    store.handle("wake me up in 20 minutes", NOW)
    soon = NOW + dt.timedelta(minutes=20)
    (alert,) = store.due(soon)
    assert store.handle(said, soon, alerting=alert) in {"Okay.", "D'accord."}
    assert store.load() == []


@pytest.mark.parametrize(
    ("said", "minutes"),
    [
        ("snooze", 5),
        ("snooze for 10 minutes", 10),
        ("remind me again in 10 minutes", 10),
        ("remind me in 15 minutes", 15),
        ("5 more minutes please", 5),
        ("give me ten minutes", 10),
        ("later", 5),
        ("Rappelle-moi dans cinq minutes", 5),
        ("encore dix minutes", 10),
        ("plus tard", 5),
    ],
)
def test_an_alert_can_come_back_later(store: Reminders, said: str, minutes: int) -> None:
    store.handle("Remind me in 1 minute to stretch", NOW)
    soon = NOW + dt.timedelta(minutes=1)
    (alert,) = store.due(soon)
    answer = store.handle(said, soon, alerting=alert)
    assert answer is not None and str(minutes) in answer
    (moved,) = store.load()
    assert (moved.text, moved.ends) == ("stretch", soon.timestamp() + minutes * 60)


# --- a timer together with something else ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "mine", "other"),
    [
        (
            "set a timer for 10 minutes and turn the volume down",
            "set a timer for 10 minutes",
            "turn the volume down",
        ),
        ("open Spotify and set a timer for 10 minutes", "set a timer for 10 minutes", "open Spotify"),
        ("mute the sound, then wake me up at 7", "wake me up at 7", "mute the sound"),
        ("baisse le son et mets un minuteur de 5 minutes", "mets un minuteur de 5 minutes", "baisse le son"),
        ("open my notes and remind me at 5 pm to call Anna", "remind me at 5 pm to call Anna", "open my notes"),
        ("set a timer for 5 minutes and wake me up at 7", "set a timer for 5 minutes", "wake me up at 7"),
    ],
)
def test_a_timer_is_told_apart_from_another_request(said: str, mine: str, other: str) -> None:
    assert reminders.apart(said, NOW) == (mine, other)


@pytest.mark.parametrize(
    "said",
    [
        "set a timer for 10 minutes",
        "set a timer for 1 hour and 10 minutes",
        "set a timer for 5 minutes and another one for 10 minutes",
        "remind me at 5 pm to buy bread and call Anna",
        "open Spotify and play some jazz",
        "write that I set a timer for 10 minutes and left",
        "",
    ],
)
def test_one_request_is_not_taken_apart(said: str) -> None:
    assert reminders.apart(said, NOW) is None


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
    app.session = SimpleNamespace(macros=None)  # type: ignore[assignment]
    shown: list[Display] = []
    said: list[str] = []
    news: list[str] = []
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._say = said.append  # type: ignore[method-assign]
    app._news = news.append  # type: ignore[method-assign]
    app._ringer = Bell()  # type: ignore[assignment]
    app._rang = set()
    app._unheard = []
    app._recording = False
    return app, shown, said, news


class Bell:
    """Stands in for the sound of alarms and timers."""

    def __init__(self) -> None:
        self.ringing = False
        self.rang: list[str] = []

    def start(self, kind: str) -> None:
        self.ringing = True
        self.rang.append(kind)

    def stop(self) -> None:
        self.ringing = False


def test_the_app_answers_a_command_and_never_runs_it_as_a_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, said, _ = _app(tmp_path, monkeypatch)
    answer = app._remind_command("Set a timer for ten minutes", "Set a timer for ten minutes")
    assert answer == "Timer set for 10 minutes."
    app._answer_reminder_command(answer)
    assert [d.title for d in shown] == [answer] and said == [answer]
    assert app._remind_command("scroll down", "scroll down") is None


@pytest.mark.parametrize(
    ("turns", "kept"),
    [
        (["Remind me about the contract", "tomorrow at nine"], ("reminder", "contract")),
        (["Set a timer", "ten minutes"], ("timer", "")),
        (["Remind me tomorrow at nine", "call the bank"], ("reminder", "call the bank")),
        (["Remind me", "tomorrow at nine", "call the bank"], ("reminder", "call the bank")),
        (["Rappelle-moi d'appeler la banque", "demain à neuf heures"], ("reminder", "banque")),
    ],
)
def test_the_answer_to_a_reminders_question_completes_it(
    turns: list[str], kept: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _shown, _said, _ = _app(tmp_path, monkeypatch)
    for words in turns[:-1]:
        answer = app._remind_command(words, words)
        assert answer is not None and answer.endswith("?") and app._reminders.load() == []
    answer = app._remind_command(turns[-1], turns[-1])
    assert answer is not None and not answer.endswith("?")
    [item] = app._reminders.load()
    assert item.kind == kept[0] and kept[1] in item.text


def test_the_microphone_opens_for_the_answer_to_a_reminders_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _shown, said, _ = _app(tmp_path, monkeypatch)
    opened: list[bool] = []
    app._mouth = None
    app._start_listen_window = lambda: opened.append(True)  # type: ignore[method-assign]
    app._answer_reminder_command("Timer set for 10 minutes.")
    assert opened == []
    app._answer_reminder_command("When?")
    assert opened == [True] and said[-1] == "When?"


def test_other_words_after_a_reminders_question_are_a_request_of_their_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _shown, _said, _ = _app(tmp_path, monkeypatch)
    assert app._remind_command("Remind me about the contract", "Remind me about the contract") == "When?"
    assert app._remind_command("scroll down", "scroll down") is None
    # The question is over then; a time said later is no late answer.
    assert app._remind_command("tomorrow at nine", "tomorrow at nine") is None
    assert app._reminders.load() == []


def test_a_reminders_question_does_not_wait_for_ever(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import app as app_module

    app, _shown, _said, _ = _app(tmp_path, monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
    assert app._remind_command("Remind me about the contract", "Remind me about the contract") == "When?"
    clock[0] += app_module.FOLLOW_UP_S + 1
    assert app._remind_command("tomorrow at nine", "tomorrow at nine") is None
    assert app._reminders.load() == []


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


def _ago(minutes: float) -> dt.datetime:
    return dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes)


def test_an_alarm_rings_on_a_locked_computer_but_tells_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, said, _ = _app(tmp_path, monkeypatch, locked=True)
    app._check_reminders()
    app._reminders.handle("wake me up in 1 minute to feed the cat", _ago(2))
    app._check_reminders()
    app._check_reminders()
    assert app._ringer.rang == ["alarm"] and app._ringer.ringing
    assert shown == [] and said == []
    monkeypatch.setattr(schedule, "is_locked", lambda: False)
    app._check_reminders()
    # Somebody is there now: the words are told, and it does not begin to ring again.
    assert "feed the cat" in shown[0].title and said == [shown[0].title]
    assert app._ringer.rang == ["alarm"]
    assert app._remind_command("I'm up", "I'm up") == "Okay."
    assert not app._ringer.ringing


def test_a_timer_rings_during_a_task_and_is_told_afterwards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, _, _ = _app(tmp_path, monkeypatch)
    app._check_reminders()
    app._reminders.handle("pasta timer 1 minute", _ago(2))
    app._running = 1
    app._check_reminders()
    assert app._ringer.rang == ["timer"] and shown == []
    app._running = 0
    app._check_reminders()
    assert [d.title for d in shown] == ["The pasta timer is up"]


def test_nothing_rings_into_the_microphone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, _, _ = _app(tmp_path, monkeypatch)
    app._check_reminders()
    app._reminders.handle("timer 1 minute", _ago(2))
    app._recording = True
    app._check_reminders()
    assert app._ringer.rang == []


def test_a_reminder_does_not_ring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, shown, _, _ = _app(tmp_path, monkeypatch)
    app._check_reminders()
    app._reminders.handle("Remind me in 1 minute to stretch", _ago(2))
    app._check_reminders()
    assert shown and app._ringer.rang == []


def test_what_was_due_while_the_app_was_closed_does_not_ring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, _, news = _app(tmp_path, monkeypatch, locked=True)
    app._reminders.handle("wake me up in 1 minute", _ago(200))
    app._check_reminders()
    assert app._ringer.rang == []
    monkeypatch.setattr(schedule, "is_locked", lambda: False)
    app._check_reminders()
    assert news == ["You missed 1 reminder: alarm."]


@pytest.mark.parametrize(
    ("said", "title", "detail"),
    [
        ("timer 1 minute", "Your timer is up", 'Say "done" or "five more minutes"'),
        ("pasta timer 1 minute", "The pasta timer is up", 'Say "done" or "five more minutes"'),
        ("Remind me in 1 minute to stretch", "Reminder: stretch", 'Say "done" or "five more minutes"'),
        ("minuteur pâtes 1 minute", "Le minuteur pâtes est terminé", "Dis « c'est bon » ou « encore cinq minutes »"),
        ("Rappelle-moi dans 1 minute de bouger", "Rappel : bouger", "Dis « c'est bon » ou « encore cinq minutes »"),
    ],
)
def test_an_alert_speaks_the_language_it_was_set_in(
    said: str, title: str, detail: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, shown, _, _ = _app(tmp_path, monkeypatch)
    app._check_reminders()
    app._reminders.handle(said, _ago(2))
    app._check_reminders()
    assert [(d.title, d.detail) for d in shown] == [(title, detail)]


def test_a_timer_and_another_request_in_one_sentence_are_both_carried_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _, _ = _app(tmp_path, monkeypatch)
    requests: list[str] = []
    app._request = lambda text, hear_ms=0.0: requests.append(text)  # type: ignore[method-assign]
    assert app._timer_beside("open Spotify and set a timer for 10 minutes", 0.0)
    assert requests == ["open Spotify"]
    assert [i.kind for i in app._reminders.load()] == ["timer"]
    # The answer to the timer waits until the other request has been answered.
    assert app._unheard == ["Timer set for 10 minutes."]
    assert not app._timer_beside("open Spotify and play some jazz", 0.0)


# --- alarms by the parts of the sentence -----------------------------------------------------------------------------

SEVEN = "Alarm set for tomorrow at 7 am"


@pytest.mark.parametrize(
    ("said", "at"),
    [
        ("I need an alarm for 8 am", "2026-12-22T08:00:00"),
        ("I'd like an alarm set for this Saturday at ten", "2026-12-26T10:00:00"),
        ("need an alarm set for Sunday at five in the morning", "2026-12-27T05:00:00"),
        ("at seven am tomorrow morning ring the alarm", "2026-12-22T07:00:00"),
        ("i wanna get up at six am", "2026-12-22T06:00:00"),
        ("please arrange to wake me up at three am", "2026-12-22T03:00:00"),
        ("turn on an alarm for nine am", "2026-12-22T09:00:00"),
        ("i want the alarm set for six", "2026-12-22T06:00:00"),
        ("six am alarm please", "2026-12-22T06:00:00"),
        ("i need a six am wake up call", "2026-12-22T06:00:00"),
        ("alarm 5 pm Tuesday", "2026-12-22T17:00:00"),
        ("i would like a wake up alarm at seven am tomorrow", "2026-12-22T07:00:00"),
        ("could you please put an alarm at five o'clock in the morning", "2026-12-22T05:00:00"),
        ("régler une alarme à six heures du matin", "2026-12-22T06:00:00"),
        ("pourriez-vous s'il vous plaît régler une alarme à six heures du matin", "2026-12-22T06:00:00"),
        ("veuillez régler une alarme à 6 h", "2026-12-22T06:00:00"),
        ("j'ai besoin d'une alarme pour dimanche à huit heures", "2026-12-27T08:00:00"),
        ("je voudrais un réveil à sept heures demain matin", "2026-12-22T07:00:00"),
        ("faites-moi une alarme pour demain cinq heures du matin", "2026-12-22T05:00:00"),
        ("je veux me lever à six heures demain matin s'il vous plait", "2026-12-22T06:00:00"),
        ("à sept heures demain matin sonne l'alarme", "2026-12-22T07:00:00"),
    ],
)
def test_an_alarm_is_set_however_it_is_said(store: Reminders, said: str, at: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and ("Alarm set" in answer or "Réveil réglé" in answer), answer
    (item,) = store.load()
    assert (item.kind, item.at, item.text) == ("alarm", at, "")


def test_an_alarm_from_now_is_relative(store: Reminders) -> None:
    store.handle("set an alarm forty minutes from now", NOW)
    (item,) = store.load()
    assert (item.kind, item.ends) == ("alarm", NOW.timestamp() + 2400)


@pytest.fixture
def alarms(store: Reminders) -> Reminders:
    for said in ("set an alarm for 7 am", "set an alarm for 9 pm", "set an alarm for Thursday at 6 am"):
        assert store.handle(said, NOW)
    return store


@pytest.mark.parametrize(
    "said",
    [
        "what alarms do I have",
        "show me my alarms",
        "how many alarms are set",
        "are there any alarms set what are they",
        "would like to know the alarms you set",
        "let me see my alarms",
        "quelles alarmes ai-je définies",
        "combien d'alarmes sont réglées",
        "veuillez lister les alarmes",
        "y a-t-il des alarmes",
        "affiche mes alarmes",
        "did I set an alarm to wake up",
        "est-ce que j'ai mis une alarme pour me réveiller",
        "fournissez-moi les heures d'alarme que vous avez définies",
    ],
)
def test_the_alarms_are_told_however_one_asks(alarms: Reminders, said: str) -> None:
    answer = alarms.handle(said, NOW)
    assert answer is not None and answer.count("alarm") + answer.count("réveil") == 3, answer
    assert len(alarms.load()) == 3


@pytest.mark.parametrize(
    ("said", "has", "has_not"),
    [
        ("what alarms do I have for tomorrow", "7 am", "6 am"),
        ("do i have any alarms for tomorrow morning", "7 am", "9 pm"),
        ("what alarms are set for Thursday", "6 am", "7 am"),
        ("is there an alarm at 9 pm", "9 pm", "7 am"),
        ("what time am I waking up tomorrow", "7 am", "6 am"),
        ("quelles alarmes ai-je réglées pour jeudi", "6 h", "7 h"),
        ("à quelle heure je me réveille demain", "7 h", "6 h"),
    ],
)
def test_only_the_alarms_of_that_time_are_told(alarms: Reminders, said: str, has: str, has_not: str) -> None:
    answer = alarms.handle(said, NOW)
    assert answer is not None and has in answer and has_not not in answer, answer


def test_no_alarm_for_that_time_is_said_too(alarms: Reminders) -> None:
    assert alarms.handle("do I have an alarm set for Friday", NOW) == "There is no alarm set for Friday."
    assert alarms.handle("est-ce que j'ai une alarme pour vendredi", NOW) == "Aucun réveil n'est réglé pour vendredi."


@pytest.mark.parametrize(
    ("said", "gone"),
    [
        ("i need to delete the alarm at 9 pm", ["2026-12-21T21:00:00"]),
        ("get rid of the alarm for Thursday", ["2026-12-24T06:00:00"]),
        ("turn the 7 am alarm off for me", ["2026-12-22T07:00:00"]),
        ("i no longer need the 7 am alarm", ["2026-12-22T07:00:00"]),
        ("je n'ai plus besoin de l'alarme de jeudi", ["2026-12-24T06:00:00"]),
        ("veuillez éteindre l'alarme pour demain matin", ["2026-12-22T07:00:00"]),
        ("get rid of all my alarms", ["2026-12-21T21:00:00", "2026-12-22T07:00:00", "2026-12-24T06:00:00"]),
        ("désactiver toutes mes alarmes", ["2026-12-21T21:00:00", "2026-12-22T07:00:00", "2026-12-24T06:00:00"]),
    ],
)
def test_an_alarm_is_cancelled_however_it_is_said(alarms: Reminders, said: str, gone: list[str]) -> None:
    before = {i.at for i in alarms.load()}
    assert alarms.handle(said, NOW) is not None
    assert sorted(before - {i.at for i in alarms.load()}) == gone


def test_which_alarm_to_cancel_is_asked_and_never_guessed(alarms: Reminders) -> None:
    answer = alarms.handle("please get rid of my alarm", NOW)
    assert answer is not None and answer.endswith("?")
    assert len(alarms.load()) == 3


def test_nothing_is_cancelled_if_no_alarm_is_at_that_time(alarms: Reminders) -> None:
    assert alarms.handle("i no longer need the 5 am alarm", NOW) == "I found nothing to cancel."
    assert alarms.handle("get rid of the alarm for Friday", NOW) == "I found nothing to cancel."
    assert len(alarms.load()) == 3


@pytest.mark.parametrize(
    ("said", "at"),
    [
        ("change my alarm to 8 am", "2026-12-22T08:00:00"),
        ("move my alarm to midnight", "2026-12-22T00:00:00"),
        ("postpone my alarm by fifteen minutes", "2026-12-22T07:15:00"),
        ("bring my alarm forward by half an hour", "2026-12-22T06:30:00"),
        ("reporter mon réveil de quinze minutes", "2026-12-22T07:15:00"),
        ("avance mon réveil de dix minutes", "2026-12-22T06:50:00"),
        ("change l'alarme pour 8 heures", "2026-12-22T08:00:00"),
    ],
)
def test_an_alarm_is_moved(store: Reminders, said: str, at: str) -> None:
    store.handle("set an alarm for 7 am", NOW)
    answer = store.handle(said, NOW)
    assert answer is not None and not answer.endswith("?"), answer
    assert [i.at for i in store.load()] == [at]


def test_with_several_alarms_it_is_asked_which_one_to_move(alarms: Reminders) -> None:
    before = alarms.load()
    answer = alarms.handle("postpone my alarm by fifteen minutes", NOW)
    assert answer is not None and answer.endswith("?")
    assert alarms.load() == before


@pytest.mark.parametrize(
    "said",
    [
        "did I set my house alarm",
        "is the alarm to the backdoor set",
        "test the smoke alarm",
        "turn up the alarm volume",
        "change the alarm tone",
        "do not wake me up on weekends",
        "if my package arrives tomorrow can you set up an alarm one hour after",
        "open the alarm app",
        "write that the alarm rang at 7",
        "the alarm at the museum went off in 1990",
        "alert me when the download is finished",
        "is there an alarm in this movie",
        "read the article about alarms",
        "change my alarms to mountain time",
        "supprime la diapo sur les alarmes",
    ],
)
def test_other_alarms_and_conditions_are_left_alone(alarms: Reminders, said: str) -> None:
    before = alarms.load()
    alarms.handle(said, NOW)
    assert alarms.load() == before
    assert alarms.handle(said, NOW) is None


@pytest.mark.parametrize(
    "said",
    [
        "set a password hunter2 timer for 10 minutes",
        "set a timer for 10 minutes called password hunter2",
        "remind me at 5 pm to type the passwords hunter2 and swordfish",
        "remind me at 5 pm to revoke sk-proj-abcdefghijklmnopqrstuvwxyz1234567890",
        "remind me at 5 pm that the door code is 4821",
        "wake me up at 7 for password hunter2",
        "rappelle-moi à 17 h que le code de la carte bleue est 4821",
    ],
)
def test_no_secret_is_written_into_the_file(store: Reminders, tmp_path: Path, said: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and ("I do not keep" in answer or "Je ne garde pas" in answer)
    written = "".join(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert not any(secret in written.casefold() for secret in ("hunter2", "sk-proj", "4821"))


def test_deleting_all_reminders_deletes_the_copies_too(tmp_path: Path) -> None:
    path = tmp_path / "reminders.json"
    path.write_text('{"items": ["chemo at 9"', encoding="utf-8")
    kept = Reminders(path)
    assert kept.load() == []
    (tmp_path / "reminders.tmp").write_text("chemo", encoding="utf-8")
    assert len(list(tmp_path.glob("reminders.*"))) == 2
    kept.clear()
    assert list(tmp_path.iterdir()) == []


# --- "except", quarter hours, midnight, and timers that are not ours -------------------------------------------------


@pytest.mark.parametrize(
    ("said", "every", "at", "told"),
    [
        ("wake me up at 7 except on Friday", "012356", "07:00", "every day except Friday at 7 am"),
        ("remind me every day except weekends at 9 to stretch", "01234", "09:00", "on weekdays at 9 am: stretch"),
        ("remind me at 9 every day except Sunday to stretch", "012345", "09:00", "every day except Sunday at 9 am"),
        ("wake me up at 7 every weekday but not on Wednesday", "0134", "07:00", "every Monday, Tuesday, Thursday"),
        ("wake me up every day at 8 apart from Saturday and Sunday", "01234", "08:00", "on weekdays at 8 am"),
        (
            "wake me up at 6 every day except for Tuesday and Friday",
            "02356",
            "06:00",
            "every day except Tuesday and Friday",
        ),
        (
            "réveille-moi à 7 h tous les jours sauf le dimanche",
            "012345",
            "07:00",
            "tous les jours sauf le dimanche à 7 h",
        ),
        ("rappelle-moi tous les jours sauf le week-end à 9 h de bouger", "01234", "09:00", "en semaine à 9 h : bouger"),
    ],
)
def test_the_days_that_are_left_out_are_left_out(store: Reminders, said: str, every: str, at: str, told: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and told in answer and "except to" not in answer
    (item,) = store.load()
    assert item.every == every and item.at.endswith(f"T{at}:00")


@pytest.mark.parametrize(
    "said",
    [
        "wake me up at 7 except when it rains",
        "remind me every day except holidays at 9 to stretch",
        "wake me up at 7 except on every day",
        "remind me every hour except on Sunday to stretch",
        "remind me on Friday at 9 except Friday to stretch",
        "réveille-moi à 7 h sauf pendant les vacances",
    ],
)
def test_an_exception_that_is_not_understood_sets_nothing(store: Reminders, said: str) -> None:
    store.handle(said, NOW)
    assert store.load() == []


def test_except_in_what_to_be_told_stays_there(store: Reminders) -> None:
    store.handle("remind me at 5 pm to pack everything except the lamp", NOW)
    (item,) = store.load()
    assert item.text == "pack everything except the lamp" and item.every == ""


@pytest.mark.parametrize(
    ("said", "left"),
    [
        ("cancel all my reminders except the dentist", ["call the dentist"]),
        ("cancel every reminder but the one about the dentist", ["call the dentist"]),
        ("annule tous mes rappels sauf le dentiste", ["call the dentist", "water the plants", "email Bob"]),
        ("cancel the reminders except the zoo", ["call the dentist", "water the plants", "email Bob"]),
        ("cancel the reminder about the dentist", ["water the plants", "email Bob"]),
    ],
)
def test_what_is_to_stay_is_never_cancelled(store: Reminders, said: str, left: list[str]) -> None:
    for text in ("at 5 pm to call the dentist", "at 6 pm to water the plants", "at 7 pm to email Bob"):
        assert store.handle(f"remind me {text}", NOW)
    store.handle(said, NOW)
    assert [item.text for item in store.load()] == left


@pytest.mark.parametrize(
    ("said", "seconds"),
    [
        ("an hour and a quarter", 4500), ("one hour and a quarter", 4500), ("une heure et quart", 4500),
        ("2 heures et quart", 8100), ("two hours and three quarters", 9900), ("three quarters of an hour", 2700),
        ("trois quarts d'heure", 2700), ("half a minute", 30), ("une demi-minute", 30), ("an hour and a half", 5400),
        ("a quarter of an hour", 900), ("1 h 30", 5400), ("an hour and 20", 4800),
    ],
)  # fmt: skip
def test_quarter_hours(said: str, seconds: int) -> None:
    assert parse_duration(said) == seconds


@pytest.mark.parametrize(
    ("said", "told"),
    [
        ("set a timer for an hour and a quarter", "Timer set for 1 hour 15 minutes."),
        ("set a timer for three quarters of an hour", "Timer set for 45 minutes."),
        ("set a timer for half a minute", "Timer set for 30 seconds."),
        ("rappelle-moi dans une heure et quart d'appeler Anna", "dans 1 heure 15 minutes : appeler Anna"),
        ("rappelle-moi à midi et quart de manger", "à 12 h 15 : manger"),
        ("rappelle-moi demain à midi moins le quart de manger", "demain à 11 h 45 : manger"),
        ("remind me tonight at midnight to lock the door", "tomorrow at 12 am: lock the door"),
        ("remind me at 12 tonight to lock the door", "tomorrow at 12 am: lock the door"),
        ("rappelle-moi ce soir à minuit de fermer la porte", "demain à 0 h : fermer la porte"),
        ("remind me tonight at 9 to lock the door", "at 9 pm: lock the door"),
    ],
)
def test_times_that_were_read_wrongly(store: Reminders, said: str, told: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and told in answer


@pytest.mark.parametrize(
    "said",
    [
        "delete the reminder email", "delete the reminder email from Paul", "remove the alarm column",
        "efface le mail de rappel", "delete the timer slide", "remove the reminder from the contract",
        "change the timer on the slide to 5 minutes", "write that the timer lasts 10 minutes",
        "the exam timer is 2 hours long", "type set a timer for 5 minutes", "dictate: set a timer for ten minutes",
        "delete the routine tea timer", "run the macro morning alarm", "écris que le minuteur dure 10 minutes",
        "dicte : mets un minuteur de dix minutes", "supprime la routine minuteur du thé",
    ],
)  # fmt: skip
def test_timers_in_a_program_are_left_to_it(store: Reminders, said: str) -> None:
    store.handle("remind me at 5 pm to email Bob", NOW)
    store.handle("set a tea timer for 20 minutes", NOW)
    assert store.handle(said, NOW) is None
    assert [item.text for item in store.load()] == ["email Bob", "tea"]


def test_a_locked_file_loses_no_reminder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "reminders.json"
    Reminders(path).handle("remind me at 5 pm to email Bob", NOW)
    read, fresh = Path.read_text, Reminders(path)

    def locked(self: Path, *args: str, **kwargs: str) -> str:
        if self == path:
            raise PermissionError(13, "used by another process")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    answer = fresh.handle("remind me at 6 pm to call Anna", NOW)
    assert answer == "I cannot open your reminders right now, so nothing was changed. Try again in a moment."
    assert not fresh.damaged
    monkeypatch.setattr(Path, "read_text", read)
    assert [item.text for item in fresh.load()] == ["email Bob"]
    assert [p.name for p in tmp_path.iterdir()] == ["reminders.json"]


@pytest.mark.parametrize(
    ("said", "minutes"),
    [
        ("change the pasta timer to 8 minutes", 8),
        ("change my timer to an hour and a quarter", 75),
        ("passe le minuteur à 5 minutes", 5),
        ("passe le minuteur des pasta à 5 minutes", 5),
    ],
)
def test_a_running_timer_gets_another_length(store: Reminders, said: str, minutes: int) -> None:
    store.handle("set a pasta timer for 20 minutes", NOW)
    assert store.handle(said, NOW) is not None
    (item,) = store.load()
    assert item.text == "pasta" and item.left(NOW) == minutes * 60


def test_a_timer_that_is_not_running_is_not_changed(store: Reminders) -> None:
    assert store.handle("change the pasta timer to 8 minutes", NOW) is None
    assert store.load() == []


@pytest.mark.parametrize(
    ("said", "told"),
    [
        ("remind me at half past midnight to lock the door", "at 12:30 am"),
        ("remind me at quarter to noon to eat", "at 11:45 am"),
        ("remind me at ten to midnight to lock the door", "at 11:50 pm"),
        ("remind me that the shop is open from 9 to noon tomorrow at 8", "8 am"),
        ("remind me every friday night at midnight to lock up", "every Saturday at 12 am"),
    ],
)
def test_noon_and_midnight_with_minutes(store: Reminders, said: str, told: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and told in answer


def test_tonight_said_after_midnight_is_this_night(store: Reminders) -> None:
    late = NOW.replace(hour=0, minute=30) + dt.timedelta(days=1)
    store.handle("remind me tonight at 1 am to lock the door", late)
    (item,) = store.load()
    assert item.left(late) == 1800


def test_without_a_readable_file_nothing_is_guessed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "reminders.json"
    Reminders(path).handle("set a tea timer for 5 minutes", NOW)
    later, read = NOW + dt.timedelta(minutes=6), Path.read_text

    def locked(self: Path, *args: str, **kwargs: str) -> str:
        raise PermissionError(13, "used by another process")

    fresh = Reminders(path)
    monkeypatch.setattr(Path, "read_text", locked)
    told = "I cannot open your reminders right now, so nothing was changed. Try again in a moment."
    assert fresh.handle("what are my timers", NOW) == told
    assert fresh.handle("cancel the tea timer", NOW) == told
    french = fresh.handle("quels sont mes minuteurs", NOW)
    assert french is not None and french.startswith("Je ne peux pas ouvrir tes rappels")
    assert fresh.handle("open Spotify", NOW) is None, "other requests are not disturbed"
    assert fresh.due(later) == [] and fresh.missed(later) == [] and not fresh.has_due(later)
    monkeypatch.setattr(Path, "read_text", read)
    assert [item.text for item in fresh.due(later)] == ["tea"]


def test_an_alert_that_cannot_be_marked_as_told_waits(store: Reminders, monkeypatch: pytest.MonkeyPatch) -> None:
    store.handle("set a tea timer for 5 minutes", NOW)
    later, replace = NOW + dt.timedelta(minutes=6), Path.replace

    def refused(self: Path, _target: Path) -> Path:
        raise PermissionError(13, "used by another process")

    monkeypatch.setattr(Path, "replace", refused)
    assert store.due(later) == []
    monkeypatch.setattr(Path, "replace", replace)
    assert [item.text for item in store.due(later)] == ["tea"]


# --- days that cannot be left out, lengths with seconds, and one alarm that stays -------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "wake me up at 7 every day except tomorrow",
        "remind me every day except today to stretch",
        "remind me every 2 hours except at night to stretch",
        "remind me every day at 9 except this Friday to stretch",
        "remind me every day at 9 except next week to stretch",
        "réveille-moi à 7 h tous les jours sauf demain",
        "rappelle-moi toutes les 2 heures sauf la nuit de m'étirer",
        "rappelle-moi tous les jours à 9 h sauf la semaine prochaine de m'étirer",
    ],
)
def test_a_day_that_cannot_be_left_out_is_never_kept_as_words(store: Reminders, said: str) -> None:
    answer = store.handle(said, NOW)
    assert answer is not None and answer.startswith(("I can only leave out", "Je peux seulement laisser"))
    assert store.load() == []


@pytest.mark.parametrize(
    ("said", "every"),
    [
        ("remind me every day at 9 except Monday to Wednesday to stretch", "3456"),
        ("remind me every day at 9 except from Monday through Wednesday to stretch", "3456"),
        ("wake me up at 7 every day except Friday to Monday", "123"),
        ("réveille-moi à 7 h tous les jours sauf de lundi à mercredi", "3456"),
        ("réveille-moi à 7 h tous les jours sauf du vendredi au dimanche", "0123"),
    ],
)
def test_a_run_of_days_is_left_out(store: Reminders, said: str, every: str) -> None:
    store.handle(said, NOW)
    (item,) = store.load()
    assert item.every == every
    assert not re.search(r"except|sauf|day|wednesday|mercredi|dimanche", item.text)


@pytest.mark.parametrize(
    ("said", "seconds", "name"),
    [
        ("set a timer for 5 minutes 30", 330, ""),
        ("set a 5 minutes 30 timer", 330, ""),
        ("mets un minuteur de 5 minutes 30", 330, ""),
        ("mets un minuteur d'une heure trois quarts", 6300, ""),
        ("set a timer for 20 minutes for 2 eggs", 1200, "2 eggs"),
    ],
)
def test_a_bare_number_after_minutes_counts_seconds(store: Reminders, said: str, seconds: int, name: str) -> None:
    store.handle(said, NOW)
    (item,) = store.load()
    assert item.left(NOW) == seconds and item.text == name


@pytest.mark.parametrize(
    "said",
    [
        "cancel all my alarms except the 7 am one",
        "cancel all alarms except the one at 7",
        "annule tous mes réveils sauf celui de 7 h",
    ],
)
def test_the_alarm_to_keep_can_be_named_by_its_time(store: Reminders, said: str) -> None:
    for clock in ("7 am", "8 am", "9:30 am"):
        store.handle(f"wake me up at {clock}", NOW)

    store.handle(said, NOW)
    assert [item.at[11:16] for item in store.load()] == ["07:00"]


def test_no_alarm_goes_if_the_one_to_keep_is_not_there(store: Reminders) -> None:
    store.handle("wake me up at 8 am", NOW)
    assert "nothing was changed" in (store.handle("cancel all my alarms except the 7 am one", NOW) or "")
    assert len(store.load()) == 1


@pytest.mark.parametrize("said", ["pause the timer for 5 minutes", "mets le minuteur en pause pendant 5 minutes"])
def test_a_timer_that_waits_for_five_minutes_rings_five_minutes_later(store: Reminders, said: str) -> None:
    store.handle("set a timer for 10 minutes", NOW)
    answer = store.handle(said, NOW)
    (item,) = store.load()
    assert item.left(NOW) == 900 and item.rest is None
    assert answer in {
        "The timer rings 5 minutes later: 15 minutes left.",
        "Le minuteur sonnera 5 minutes plus tard : il reste 15 minutes.",
    }


# --- the way back ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    ["set a timer for 5 minutes", "cancel the pasta timer", "add two minutes to the pasta timer", "cancel my alarm",
     "move my alarm to 8 am", "pause the pasta timer", "cancel all my reminders"],
)  # fmt: skip
def test_the_last_change_can_be_taken_back(store: Reminders, said: str) -> None:
    for before in ("set a pasta timer for 10 minutes", "wake me up at 7", "remind me at 5 pm to stretch"):
        store.handle(before, NOW)
    items = store.load()
    store.handle(said, NOW)
    back = store.way_back()

    assert back is not None and store.load() != items
    assert back(NOW) is True
    assert sorted(store.load(), key=lambda i: i.id) == sorted(items, key=lambda i: i.id)


@pytest.mark.parametrize("said", ["what timers are running", "how much time is left", "open Spotify"])
def test_there_is_no_way_back_from_a_question(store: Reminders, said: str) -> None:
    store.handle("set a timer for 10 minutes", NOW)
    store.handle(said, NOW)
    assert store.way_back() is None


def test_a_reminder_that_was_confirmed_does_not_come_back(store: Reminders) -> None:
    store.handle("set a timer for 5 minutes", NOW)
    (alert,) = store.due(NOW + dt.timedelta(minutes=6))
    store.handle("done", NOW, alerting=alert)
    back = store.way_back()

    assert back is not None and back(NOW) is False, "it did change something, so undo is about nothing older"
    assert store.load() == []


def test_other_timers_stay_as_they_are_when_one_change_is_taken_back(store: Reminders) -> None:
    store.handle("set a pasta timer for 10 minutes", NOW)
    back = store.way_back()
    store.handle("set an egg timer for 5 minutes", NOW)

    assert back is not None and back(NOW) is True
    assert [item.text for item in store.load()] == ["egg"]
