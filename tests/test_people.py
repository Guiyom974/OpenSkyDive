"""Names of the owner's contacts: how they are recognised, and that no search passes the policy with one unasked."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import people
from openskydive.config import Config
from openskydive.policy import Policy, Tier
from openskydive.session import Session
from test_safety_parity import Asker, fake_desktop

CONTACTS = ("Marek Kowalski", "Claire Dubois", "ben", "Łukasz", "Søren Holm", "Ana de la Cruz", "Al Weiß")


@pytest.mark.parametrize(
    "about",
    ["who is Ben", "Lukasz divorce", "Łukasz", "Soren", "photos of Søren", "Ana", "how old is Al", "who is Mr Weiss",
     "Zoe and Marek"],
)  # fmt: skip
def test_any_part_of_a_name_is_seen_in_a_question(about: str) -> None:
    assert people.names_any(about, CONTACTS)


@pytest.mark.parametrize("about", ["the history of the bicycle", "de la musique", "", "a benchmark", "la mer", "also"])
def test_small_words_are_no_names(about: str) -> None:
    assert not people.names_any(about, CONTACTS)


@pytest.mark.parametrize(
    "about",
    ["Marek Kowalski", "marek kowalski divorce", "Mr Kowalski", "Madame Dubois", "Dr. Claire Dubois", "photos of Marek",
     "Ben", "Ben Carter", "what Marek wrote", "Monsieur Kowalski", "Soren Holm", "Kowalski Marek", "Lukasz Nowak"],
)  # fmt: skip
def test_who_may_be_meant_is_asked_about(about: str) -> None:
    assert people.names_one(about, CONTACTS)


@pytest.mark.parametrize("about", ["Claire Danes films", "Marek Hamsik goals", "Penelope Cruz", "red pandas",
                                   "Taylor Swift"])  # fmt: skip
def test_a_namesake_is_not_the_contact(about: str) -> None:
    assert not people.names_one(about, CONTACTS)


def test_every_search_is_asked_about_wherever_it_comes_from() -> None:
    said = "search Google for Marek Kowalski and tell me what you find"
    rules = Policy(said, contacts=CONTACTS)
    for verdict in (
        rules.search("Google", "Marek Kowalski"),
        rules.open_url("https://www.google.com/search?q=Marek%20Kowalski"),
        rules.for_round().search("Google", "Marek Kowalski"),
    ):
        assert verdict.tier is Tier.ASK and "contacts" in verdict.why
    assert rules.web_search("Marek Kowalski phone").tier is Tier.REFUSE
    assert Policy(said).search("Google", "Marek Kowalski").tier is Tier.RUN
    pandas = Policy("google red pandas", contacts=CONTACTS)
    assert pandas.open_url("https://www.google.com/search?q=red%20pandas").tier is Tier.RUN


def test_a_page_that_is_read_for_a_second_job_is_asked_about_too(monkeypatch: pytest.MonkeyPatch) -> None:
    asker = Asker(answer=False)
    rules = Policy("google Marek Kowalski and tell me what he does", contacts=CONTACTS)
    desk: Any = fake_desktop(rules, asker, [])
    desk._open_page = lambda *_a: pytest.fail("the page was opened")
    site: Any = SimpleNamespace(
        name="Google", mark="google", url=lambda about: f"https://www.google.com/search?q={about}"
    )
    outcome, page = desk.read_site(site, "Marek Kowalski")
    assert outcome.status == "declined" and page is None
    assert "contacts" in asker.asked[0].why


def test_the_session_gives_its_contacts_to_the_rules() -> None:
    session: Any = Session.__new__(Session)
    session.config = Config(contacts={"Marek Kowalski": "marek@example.org"})
    verdict = session.policy("google Marek Kowalski").search("Google", "Marek Kowalski")
    assert verdict.tier is Tier.ASK
