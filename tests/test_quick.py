"""Everyday commands that skip the model, and the rule against saving unasked."""

from __future__ import annotations

import pytest

from conftest import element, snapshot, window
from openskydive import apps
from openskydive.agent import Agent
from openskydive.desktop import Desktop, EffectStatus, Outcome
from openskydive.policy import Policy
from openskydive.quick import _web_site, quick_call
from openskydive.tools import Call
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner

NOTEPAD = snapshot(element())
BROWSER = snapshot(element(), active=window("News - Chrome", "chrome.exe"))


def is_app(name: str) -> bool:
    return name in {"paint", "notepad", "task manager"}


@pytest.mark.parametrize(
    ("said", "call"),
    [
        ("Scroll down.", Call("scroll", {"direction": "down"})),
        ("Please scroll down a bit", Call("scroll", {"direction": "down"})),
        ("scroll all the way down", Call("scroll", {"direction": "bottom"})),
        ("scroll to the top", Call("scroll", {"direction": "top"})),
        ("Undo that, please.", Call("press", {"keys": "ctrl+z"})),
        ("press escape", Call("press", {"keys": "escape"})),
        ("Maximise the window", Call("arrange_window", {"window": 1, "how": "maximize"})),
        ("Open Paint.", Call("open_app", {"name": "paint"})),
        ("could you start the task manager", Call("open_app", {"name": "task manager"})),
    ],
)
def test_plain_commands_are_recognised(said: str, call: Call) -> None:
    found = quick_call(said, NOTEPAD, is_app)
    assert found is not None
    assert found[0] == call


@pytest.mark.parametrize(
    "said",
    [
        "",
        "scroll down and click Save",
        "open Paint and draw a house",
        "open the letter to my landlord",
        "open notepad",  # it is open already, so it must come to the front instead
        "press the red button",
        "close it",
        "delete everything",
        "paste",  # what is in the clipboard is not known here, so the usual checks must see it
        "new tab",
        "don't scroll down",
    ],
)
def test_everything_else_is_planned(said: str) -> None:
    assert quick_call(said, NOTEPAD, is_app) is None


def test_tab_commands_work_only_in_a_browser() -> None:
    found = quick_call("new tab", BROWSER, is_app)
    assert found is not None
    assert found[0].args == {"keys": "ctrl+t"}


@pytest.mark.parametrize(
    ("said", "url"),
    [
        # The request that Holo could not finish by clicking around Firefox's New Tab page.
        ("Open LinkedIn in a separate tab.", "https://linkedin.com"),
        ("open linkedin in a new tab", "https://linkedin.com"),
        ("Could you go to YouTube in another tab please", "https://youtube.com"),
        ("open the LinkedIn website", "https://linkedin.com"),
        ("visit the BBC site in a new tab", "https://bbc.com"),
        ("Open linkedin.com.", "https://linkedin.com"),
        ("go to bbc.co.uk in a new tab", "https://bbc.co.uk"),
        ("open wikipedia dot org", "https://wikipedia.org"),
        ("open https://example.org/prices", "https://example.org/prices"),
    ],
)
def test_a_web_site_opens_directly_in_a_new_tab(said: str, url: str) -> None:
    for seen in (BROWSER, NOTEPAD):
        found = quick_call(said, seen, is_app)
        assert found is not None, said
        assert found.call == Call("open_url", {"url": url})


@pytest.mark.parametrize(
    "said",
    [
        "open LinkedIn",  # an app or a site: the planner sees what is installed and open
        "open Le Monde in a new tab",  # two words make no address; the planner can search for it
        "open Paint in a new tab",  # an app of that name is not guessed into a web site
        "open my LinkedIn messages in a new tab",
        "open a new tab",
        "open the file report.docx",  # a file name looks like an address but is not one
        "open ftp://example.org",
        "open evil@bank.com",  # userinfo in a host would steer a URL elsewhere; the regexes reject it
        "open https://user:pass@example.org",
    ],
)
def test_what_is_no_plain_web_site_is_not_opened_as_one(said: str) -> None:
    found = quick_call(said, NOTEPAD, is_app)
    assert found is None or found.call.tool != "open_url", said


def test_a_web_site_needs_no_plan() -> None:
    hands, planner = PretendHands(), ScriptedPlanner(DONE)
    result = Agent(planner, hands, CalmWatch()).run("Open LinkedIn in a separate tab.")
    assert result.end == "done"
    assert hands.performed == [Call("open_url", {"url": "https://linkedin.com"})]


def test_the_policy_lets_a_named_site_open_without_asking() -> None:
    policy = Policy("Open LinkedIn in a separate tab.")
    assert policy.open_url("https://linkedin.com").tier.name == "RUN"
    assert policy.open_url("https://linkedin-login.com").tier.name != "RUN"


def test_app_names_must_match_exactly() -> None:
    installed = [apps.App("Paint", "x"), apps.App("Paint 3D", "y")]
    assert apps.is_exactly("  PAINT ", installed)
    assert not apps.is_exactly("pain", installed)
    assert not apps.is_exactly("", installed)


def test_a_quick_command_needs_no_plan() -> None:
    hands, planner = PretendHands(), ScriptedPlanner(DONE)
    result = Agent(planner, hands, CalmWatch()).run("open paint")
    assert (result.end, result.message, len(hands.performed)) == ("done", "Paint is open.", 1)
    assert planner.situations == []


def test_a_failed_quick_command_is_planned_and_a_no_is_accepted() -> None:
    planner = ScriptedPlanner(DONE)
    Agent(
        planner, PretendHands(Outcome("failed", "nothing moved", effect=EffectStatus.NOT_DISPATCHED)), CalmWatch()
    ).run("scroll down")
    assert len(planner.situations) == 1
    planner = ScriptedPlanner(DONE)
    result = Agent(
        planner, PretendHands(Outcome("declined", "no", effect=EffectStatus.NOT_DISPATCHED)), CalmWatch()
    ).run("scroll down")
    assert (result.end, planner.situations) == ("fail", [])


def test_notes_of_a_step_reach_the_user() -> None:
    sketch = Call("sketch", {"what": "a dinosaur"})
    hands = PretendHands(Outcome("ok", "drew dinosaur", "I improvised it.", effect=EffectStatus.OBSERVED))
    result = Agent(ScriptedPlanner(sketch, DONE), hands, CalmWatch()).run("draw a dinosaur")
    assert result.message == "Saved. I improvised it."


@pytest.mark.parametrize(
    ("said", "wants"),
    [
        ("draw a house", False),
        ("draw a house and save it", True),
        ("dessine une maison et enregistre-la", True),
        ("press ctrl s", True),
        ("press control s", True),
        ("", False),
    ],
)
def test_saving_must_be_asked_for(said: str, wants: bool) -> None:
    assert Policy(said).wants_saving() is wants


def test_an_unasked_save_is_skipped(monkeypatch) -> None:
    """Found live: after drawing a house the planner pressed Ctrl+S, which opened a dialog nobody wanted."""
    hands = object.__new__(Desktop)
    hands._policy = Policy("draw a house")
    monkeypatch.setattr(hands, "_approve", lambda _verdict: None, raising=False)
    hands._uia = type("Uia", (), {"focused": lambda _self: None})()
    seen = snapshot(element(), active=window("Untitled - Paint", "mspaint.exe"))
    outcome = hands._do_press(Call("press", {"keys": "ctrl+s"}), seen, "draw a house")
    assert (outcome.status, "does not ask to save" in outcome.text) == ("ok", True)


@pytest.mark.parametrize(
    "said",
    [
        "google the name on the invoice",
        "search google for the clipboard",
        "google the highlighted sentence",
        "cherche sur google le nom dans le mail",
    ],
)
def test_a_search_for_something_on_the_screen_is_left_to_the_planner(said: str) -> None:
    """The planner can read the invoice; the site would only get the words "the name on the invoice"."""
    assert _web_site(said, lambda _name: False) is None
