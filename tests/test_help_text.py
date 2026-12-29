"""What the answer to "what can you do?" promises: each example in it is carried out without the planner.

The first and the last line describe a kind of request; every line between them lists sentences one can say.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from openskydive import everyday, lookup, newfolder, seeking, sums, wishes
from openskydive.own_lists import OwnLists
from openskydive.reminders import Reminders

NOW = dt.datetime(2026, 3, 10, 14, 0, tzinfo=dt.UTC)
APPS = {"spotify"}


def _sentences(text: str) -> list[str]:
    lines = text.splitlines()[1:-1]
    return [sentence for line in lines for sentence in line.partition(":")[2].strip().split(", ")]


@pytest.mark.parametrize("sentence", _sentences(everyday._EXAMPLES) + _sentences(everyday._EXEMPLES))
def test_every_example_is_understood_at_once(sentence: str, tmp_path: Path) -> None:
    ways = {
        "everyday": wishes.meant(sentence, APPS.__contains__),
        "sum": sums.asked(sentence, NOW),
        "web": lookup.wanted(sentence, APPS.__contains__),
        "find": seeking.understand(sentence),
        "new folder": newfolder.understand(sentence),
        "reminder": Reminders(tmp_path / "reminders.json").handle(sentence, NOW),
        "list": OwnLists(tmp_path / "lists.json").handle(sentence),
    }
    assert any(ways.values()), f"the help promises {sentence!r}, but no rule knows it"
