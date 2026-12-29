"""Finding a name in what was heard, by its sound: the recogniser spells unusual names in many ways."""

from __future__ import annotations

import time

import pytest

from openskydive import sounds


@pytest.mark.parametrize(
    ("name", "heard"),
    [
        # What the recogniser really wrote for these names, spoken by several voices.
        ("Kdenlive", "caden live"),
        ("KiCad", "kai cad"),
        ("FurMark", "fur mark"),
        ("WinSCP", "win s c p"),
        ("DaVinci Resolve", "d'avinci resolve"),
        ("MuseScore", "muse score"),
        ("Cyberduck", "cyberduc"),
        ("Plexamp", "plexamb"),
        ("Zotero", "zatero"),
    ],
)
def test_a_name_is_close_to_what_the_recogniser_makes_of_it(name: str, heard: str) -> None:
    assert sounds.closeness(name, heard) >= 0.82


@pytest.mark.parametrize(
    ("name", "heard"),
    [
        ("Photos", "photoshop"),
        ("Word", "firefox"),
        ("Car", "creed shortcut"),
        ("Taxes", "my letter to the landlord"),
        ("Paint", "the plexem"),
        ("Budget 2025", "budget 2026"),
    ],
)
def test_another_name_is_not_close(name: str, heard: str) -> None:
    assert sounds.closeness(name, heard) < 0.8


def test_the_same_words_are_as_close_as_can_be() -> None:
    assert sounds.closeness("Blue Heron", "blue-heron") == 1.0
    assert sounds.closeness("Résumé", "resume") == 1.0


def test_a_verb_that_ran_into_the_name_does_not_hide_it() -> None:
    # "Ouvre Ableton Live" was heard as "Ouvrable ton live".
    glued = sounds.closeness("Ableton Live", "ouvrable ton live", free=frozenset())
    assert glued >= 0.7
    assert glued > sounds.closeness("Kdenlive", "ouvrable ton live", free=frozenset())


def test_free_words_cost_nothing_unless_the_name_uses_them() -> None:
    free = frozenset({"open", "the", "shortcut", "on", "my", "desktop"})
    said = "open the fur mark shortcut on my desktop"
    assert sounds.closeness("FurMark", said, free=free) == 1.0
    assert sounds.closeness("FurMark", said) < 0.6
    assert sounds.closeness("Desktop", said, free=free) < 0.8, "the words of the name are what is left"


@pytest.mark.parametrize("text", ["", "   ", "---", "?!"])
def test_nothing_is_close_to_no_name(text: str) -> None:
    assert sounds.closeness(text, "open paint") == 0.0
    assert sounds.closeness("Paint", text) == 0.0


def test_numbers_must_be_the_same() -> None:
    assert sounds.closeness("Tax 2026", "tax 2026") == 1.0
    assert sounds.closeness("Tax 2026", "tax 2025") < 0.8


def test_other_scripts_are_compared_as_they_are_written() -> None:
    assert sounds.closeness("Музыка", "музыка") == 1.0
    assert sounds.closeness("Музыка", "paint") == 0.0


def test_a_long_text_takes_no_time() -> None:
    started = time.perf_counter()
    for number in range(500):
        sounds.closeness(f"Some program number {number}", "open the thing that I called something like this please")
    assert time.perf_counter() - started < 1.0
    assert sounds.closeness("Paint", "x" * 100_000) < 0.8
