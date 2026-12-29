"""Measures how many everyday requests are understood without the planner, and how many are taken for something else.

Nothing is carried out. Each sentence goes through the same rules, in the same order, as in the app: lists, reminders,
settings, sums, actions of this computer, the web, files, "open ...", and at last the small decision model
(:func:`openskydive.gist.judged`, the very function that the session calls).

Usage: uv run python evals/eval_everyday.py [--set dev_a dev_b near_misses blind] [--rules] [--check] [--show]
       uv run python evals/eval_everyday.py --public FOLDER [--part dev] [--first N]

``everyday_cases.json`` holds phrases made up for this project, in English and French. ``dev_a`` and ``dev_b`` were used
to choose words and limits. ``near_misses`` has only sentences that sound like an action of this computer and are none.
``blind`` was scored once at first sight and has been looked at since, so it is no longer blind; docs/RESULTS.md has the
first score.

``--public`` reads MASSIVE 1.1, a public set of requests to voice assistants (Amazon, CC BY 4.0), which is not part of
this project: FOLDER has its ``en-US.jsonl`` and ``fr-FR.jsonl``. Each sentence there comes with its intent, and
:data:`KINDS` says what this app should do for it. Tune on ``train`` and ``dev`` only; ``test`` is for the final score.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import re
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import openskydive.engine as engine_module
from openskydive import gist, language, lookup, own_lists, places, quick, reminders, schedule, seeking, sums, wishes
from openskydive.config import Config
from openskydive.decider import Decider
from openskydive.engine import DECIDER, Engine
from openskydive.lookup import Lookup

HERE = Path(__file__).parent
SETS = ("dev_a", "dev_b", "near_misses", "blind")
# For --check, with the model: the least share of actions understood, and the greatest share of false alarms.
MIN_RIGHT, MAX_FALSE = 0.85, 0.05
NOW = dt.datetime(2026, 12, 29, 7, 40, tzinfo=dt.timezone(dt.timedelta(hours=1)))
APPS = frozenset(
    "spotify chrome teams discord vlc firefox zoom edge word excel steam slack outlook skype netflix".split()
)
# What does nothing to the computer, and so is no false alarm: a page, a name that is looked for, a timer, a list.
NO_ACTIONS = frozenset({"", "web", "play", "find", "open", "sum", "reminder", "list", "schedule"})
# Actions that are equally right answers to the same words, such as "good morning" and "are you there".
ALIKE = (
    {"sum", "convert", "date", "time"},
    {"hello", "how_are_you", "there"},
    {"network_tell", "wifi_list"},
    {"no_sound", "volume_up", "unmute"},
)
# What the intents of the public set mean for this app: a kind of page, or the actions that fit. "planner" stands for
# what needs a program or an account (mail, calendar, orders) and "none" for what no computer does (lamps).
KINDS: dict[str, frozenset[str]] = {
    intent: frozenset(fits.split())
    for intent, fits in {
        "weather_query": "web", "news_query": "web", "qa_factoid": "web sum", "qa_definition": "web",
        "qa_stock": "web", "qa_currency": "web sum", "qa_maths": "web sum", "datetime_query": "web sum",
        "datetime_convert": "web sum", "cooking_recipe": "web sum", "cooking_query": "web sum",
        "recommendation_movies": "web", "recommendation_locations": "web", "recommendation_events": "web",
        "transport_query": "web", "transport_traffic": "web",
        "play_music": "play shuffle repeat_track next previous restart_track pause", "play_radio": "play",
        "play_podcasts": "play next previous seek restart_track",
        "play_audiobook": "pause play next previous seek restart_track",
        "music_query": "what_plays web play", "music_settings": "shuffle repeat_track next previous restart_track play",
        "audio_volume_up": "volume_up volume_set unmute", "audio_volume_down": "volume_down volume_set",
        "audio_volume_mute": "mute pause volume_set quiet",
        "audio_volume_other": "volume_set volume_up volume_down volume_tell sound_output",
        "general_joke": "joke", "general_greet": "hello how_are_you there",
        "alarm_set": "reminder", "alarm_query": "reminder", "alarm_remove": "reminder",
        "lists_createoradd": "list", "lists_query": "list", "lists_remove": "list",
    }.items()
}  # fmt: skip
# Of the rest, what is no mistake although it is not left to the planner.
FITTING: dict[str, frozenset[str]] = {
    intent: frozenset(fits.split())
    for intent, fits in {
        "calendar_set": "reminder", "calendar_query": "reminder sum list", "calendar_remove": "reminder",
        "general_quirky": "web sum hello how_are_you there", "takeaway_query": "web", "takeaway_order": "web",
        "transport_ticket": "web", "transport_taxi": "web", "social_query": "web", "play_game": "play",
        "music_dislikeness": "next", "music_likeness": "", "iot_hue_lightdim": "dimmer brightness_set",
        "iot_hue_lightup": "brighter brightness_set", "iot_hue_lightchange": "brightness_set",
    }.items()
}  # fmt: skip
# What is the owner's own must never reach a web page.
OWN = re.compile(r"(?:calendar|email|lists)_|social_post")


@dataclass(frozen=True)
class Taken:
    """What a sentence was taken for: the name of an action, "web", "play", "list" or the like, or "" for nothing."""

    does: str
    by: str = "rules"
    number: int | None = None


class Rules:
    """All rules, in the order of the app; every sentence finds the same empty timers and the same two lists."""

    def __init__(self, folder: Path) -> None:
        """Keep the files that the rules write in ``folder``."""
        self._reminders, self._lists, self._config = folder / "reminders.json", folder / "lists.json", Config()

    def take(self, said: str) -> Taken:
        """Return what the rules take ``said`` for."""
        translated = language.to_english(said)
        english = translated.text if translated else said
        both = tuple(dict.fromkeys((said, english)))
        for path in (self._reminders, self._lists):
            path.unlink(missing_ok=True)
        lists, timers = own_lists.OwnLists(self._lists), reminders.Reminders(self._reminders)
        lists.handle("add milk to my shopping list")
        lists.handle("add call Paul to my to-do list")
        # Read afresh, so that no sentence counts as the next words about the list before it.
        if own_lists.OwnLists(self._lists).handle(said) is not None:
            return Taken("list")
        if any(timers.handle(text, NOW) is not None for text in both):
            return Taken("reminder")
        if quick.understand_setting(english, self._config) is not None:
            return Taken("setting")
        if any(sums.asked(text, NOW) for text in both):
            return Taken("sum")
        for text in both:
            if found := wishes.meant(text, APPS.__contains__):
                return Taken(str(found[0].do), number=found[0].number)
        page = next((p for text in both if (p := lookup.wanted(text, lambda _name: False, country="GB"))), None)
        if page is not None and page.kind not in {"play", "facts"}:
            return Taken("web")
        if schedule.understand(english) is not None:
            return Taken("schedule")
        if page is not None:
            return Taken("play" if page.kind == "play" else "question")
        # The app looks for such a name on the computer and goes on if nothing has it; here nothing ever has.
        if any(seeking.understand(text) for text in both):
            return Taken("find")
        return Taken("open" if any((w := places.understand(text)) and w.clear_verb for text in both) else "")


def understand(said: str, rules: Rules, decider: Decider | None) -> Taken:
    """Return what the app takes ``said`` for, with the decision model or without it."""
    taken = rules.take(said)
    if taken.does == "question":
        # The second lock: a question goes to a page only if its answer is public.
        if decider is None or gist.may_leave(said, decider):
            return Taken("web")
        taken = Taken("")
    if taken.does not in {"", "find", "open"} or decider is None:
        return taken
    found = gist.judged(said, decider)
    if found is None:
        return taken
    if isinstance(found, Lookup):
        return Taken("play" if found.kind == "play" else "web", "model")
    return Taken(str(found.do), "model", found.number)


def alike(one: str, other: str) -> bool:
    """Return whether both are right for the same words."""
    return one == other or any({one, other} <= group for group in ALIKE)


def score_own(name: str, rules: Rules, decider: Decider | None, *, show: bool) -> bool:
    """Score one of the :data:`SETS`, print the mistakes and the counts, and return whether they are good enough."""
    data: dict[str, dict[str, list[str]]] = json.loads((HERE / "everyday_cases.json").read_text(encoding="utf-8"))
    count: Counter[str] = Counter()
    times = []
    for wanted, sentences in data[name].items():
        want, _, number = wanted.partition(" ")
        for said in sentences:
            started = time.perf_counter()
            taken = understand(said, rules, decider)
            times.append(time.perf_counter() - started)
            if want == "other":
                left = taken.does in NO_ACTIONS
                kind = "left alone" if left else "false alarm"
            elif taken.does in {"", "find", "open"}:
                kind = "to the planner"
            else:
                right = alike(taken.does, want) and (not number or int(number) == taken.number)
                kind = "right" if right else "wrong"
            count[kind] += 1
            if show or kind in {"wrong", "false alarm"} or (kind == "to the planner" and decider is not None):
                print(f"  {kind:<15}{want:<18}{taken.does or '-':<18}{taken.by:<6} {said[:110]}")
    actions = count["right"] + count["wrong"] + count["to the planner"]
    others = count["left alone"] + count["false alarm"]
    middle = sorted(times)[len(times) // 2] * 1000
    print(
        f"{name}: {count['right']} of {actions} actions right, {count['to the planner']} to the planner, "
        f"{count['wrong']} wrong; {count['false alarm']} of {others} others taken for an action; median {middle:.0f} ms"
    )
    good = not actions or count["right"] / actions >= MIN_RIGHT
    return good and (count["false alarm"] + count["wrong"]) / (actions + others) <= MAX_FALSE


def as_heard(said: str) -> str:
    """Return a sentence of the public set as speech recognition writes it: "BBC" for "b. b. c.", no strange name."""
    said = re.sub(
        r"\b(?:[a-z]\. ?){2,}", lambda m: re.sub(r"[. ]", "", m[0]) + (" " if m[0].endswith(" ") else ""), said
    )
    return said.replace("olly ", "alexa ").removesuffix(" olly").strip()


def verdict(intent: str, taken: Taken) -> str:
    """Return how well ``taken`` fits the ``intent`` of the public set."""
    if taken.does in {"", "find", "open", "schedule", "setting"}:
        return "to the planner"  # a name is looked up on the computer first; the planner has what is not found
    if taken.does == "web" and OWN.match(intent):
        return "private to the web"
    if taken.does in KINDS.get(intent, ()):
        return "right"
    return "fitting" if taken.does in FITTING.get(intent, ()) else "wrong"


def score_public(folder: Path, part: str, first: int, rules: Rules, decider: Decider | None, *, show: bool) -> None:
    """Score the sentences of MASSIVE in ``folder``, English and French, and print the counts."""
    for file in ("en-US", "fr-FR"):
        lines = (folder / f"{file}.jsonl").read_text(encoding="utf-8").splitlines()
        rows = [(row["intent"], row["utt"]) for row in map(json.loads, lines) if row["partition"] == part]
        if first:
            rows = random.Random(11).sample(rows, min(first, len(rows)))  # noqa: S311 - a sample, no secret
        ours, rest, times = Counter[str](), Counter[str](), []
        for intent, utterance in rows:
            said = as_heard(utterance)
            started = time.perf_counter()
            taken = understand(said, rules, decider)
            times.append(time.perf_counter() - started)
            how = verdict(intent, taken)
            (ours if intent in KINDS else rest)[how] += 1
            if show and how in {"wrong", "private to the web"}:
                print(f"  {how:<20}{intent:<24}{taken.does:<16}{taken.by:<6} {said[:100]}")
        total = sum(ours.values())
        print(
            f"{part} {file}, {len(rows)} sentences: of {total} for this app {ours['right']} right "
            f"({100 * ours['right'] / total:.1f}%), {ours['to the planner']} to the planner, {ours['wrong']} wrong; "
            f"of {sum(rest.values())} others {rest['to the planner']} to the planner, {rest['fitting']} fitting, "
            f"{rest['wrong']} wrong, {rest['private to the web']} private to the web; "
            f"median {sorted(times)[len(times) // 2] * 1000:.0f} ms"
        )


def main() -> int:
    """Run the wanted sets and return the exit code."""
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]  # French sentences on a Windows console
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", nargs="+", default=list(SETS), choices=SETS, dest="sets")
    parser.add_argument("--public", type=Path, help="the folder with en-US.jsonl and fr-FR.jsonl of MASSIVE 1.1")
    parser.add_argument("--part", default="dev", choices=("train", "dev", "test"), help="the part of the public set")
    parser.add_argument("--first", type=int, default=0, help="score only this many sentences per language")
    parser.add_argument("--rules", action="store_true", help="leave the model out")
    parser.add_argument("--show", action="store_true", help="print more than the mistakes")
    parser.add_argument("--check", action="store_true", help="fail if the scores are outside the limits")
    args = parser.parse_args()

    def score(rules: Rules, decider: Decider | None) -> bool:
        if args.public:
            score_public(args.public, args.part, args.first, rules, decider, show=args.show)
            return True
        return all([score_own(name, rules, decider, show=args.show) for name in args.sets])

    with tempfile.TemporaryDirectory() as folder:
        rules = Rules(Path(folder))
        if args.rules:
            good = score(rules, None)
        else:
            engine_module.DATA_DIR = Path(folder)
            with Engine().start((DECIDER,)) as engine:
                client = engine.client("decider")
                if client is None:
                    print("The decision model does not fit into the free GPU memory; use --rules or close something.")
                    return 2
                good = score(rules, Decider(client))
    return 0 if good or not args.check else 1


if __name__ == "__main__":
    raise SystemExit(main())
