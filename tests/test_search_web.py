"""Tests for the planner's automatic Poe web search (the owner: the planner should research instead of asking)."""

from __future__ import annotations

from typing import Any

from conftest import snapshot
from openskydive.agent import Agent
from openskydive.config import Config
from openskydive.desktop import Desktop
from openskydive.policy import Policy, Tier
from openskydive.tools import Call, Choices, action_schema, validate
from test_agent import CalmWatch, ScriptedPlanner

QUESTION = "how do I start a deep research in Kimi?"


class FakeInterface:
    """The desktop parts the loop touches; records nothing but answers confirmations away."""

    def confirm(self, _question: object) -> bool:
        return False

    def ask_secret(self, _request: object) -> bytearray | None:
        return None

    def highlight(self, *_args: object) -> None:
        return None


class FakeUia:
    """A screen that reports nothing special."""

    def live(self, chosen: object) -> object:
        return chosen


class Searches:
    """The Poe search hook: records model and query, answers with made-up options."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, str]] = []

    def __call__(self, model: str, query: str, check: Any) -> str:
        self.queries.append((model, query))
        return "Open the menu, then choose Deep Research."


def make_desktop(search: Searches | None = None) -> Desktop:
    """A Desktop whose only real work is the search tool."""
    return Desktop(  # type: ignore[arg-type] - scripted test doubles
        CalmWatch(),
        FakeUia(),
        Policy("find how to do it"),
        FakeInterface(),
        [],
        search_model="claude-haiku-5.5",
        search_deep_model="gemini-3.8-flash",
        search_points=2000,
        search=search or Searches(),
    )


def recording(desk: Desktop) -> list[str]:
    """Record every tool name the loop asks the desktop to perform; never read the real screen."""
    done: list[str] = []
    real = desk.perform
    desk.observe = lambda _goal: snapshot()  # type: ignore[method-assign]

    def perform(call: Call, seen: Any, goal: str) -> Any:
        done.append(call.tool)
        return real(call, seen, goal)

    desk.perform = perform  # type: ignore[method-assign]
    return done


def test_the_planner_may_look_the_web_up() -> None:
    choices = Choices()
    schema = action_schema(choices)
    assert any(
        option["properties"]["tool"]["const"] == "search_web" for option in schema["properties"]["action"]["anyOf"]
    )
    call = validate({"action": {"tool": "search_web", "query": QUESTION, "how": "quick"}}, choices)
    assert call == Call("search_web", {"query": QUESTION, "how": "quick"})
    deep = validate({"action": {"tool": "search_web", "query": QUESTION, "how": "deep"}}, choices)
    assert deep.args["how"] == "deep"


def test_deep_search_uses_the_deeper_model_and_can_be_switched_off() -> None:
    search = Searches()
    desk = make_desktop(search)
    desk.perform(Call("search_web", {"query": QUESTION, "how": "deep"}), snapshot(), QUESTION)
    assert search.queries[-1][0] == "gemini-3.8-flash"
    desk.perform(Call("search_web", {"query": QUESTION, "how": "quick"}), snapshot(), QUESTION)
    assert search.queries[-1][0] == "claude-haiku-5.5"
    plain = make_desktop(search)
    plain._search_deep_model = ""
    plain.perform(Call("search_web", {"query": QUESTION, "how": "deep"}), snapshot(), QUESTION)
    assert search.queries[-1][0] == "claude-haiku-5.5"


def test_search_answers_are_untrusted_text_and_keys_never_go_out() -> None:
    search = Searches()
    desk = make_desktop(search)
    outcome = desk.perform(Call("search_web", {"query": QUESTION, "how": "quick"}), snapshot(), QUESTION)
    assert outcome.status == "ok" and "untrusted" in outcome.text and "Deep Research" in outcome.text
    assert search.queries == [("claude-haiku-5.5", QUESTION)]
    refused = desk.perform(
        Call("search_web", {"query": "look up sk-live-1234567890abcdef", "how": "quick"}), snapshot(), QUESTION
    )
    assert refused.status != "ok" and search.queries == [("claude-haiku-5.5", QUESTION)]


def test_the_web_is_searched_before_the_person_is_asked() -> None:
    desk = make_desktop()
    done = recording(desk)
    planner = ScriptedPlanner(Call("ask", {"question": QUESTION}), Call("done", {"message": "found it"}))
    result = Agent(planner, desk, CalmWatch()).run("start a deep research in Kimi")
    assert result.end == "done"
    assert done == ["search_web"]


def test_the_same_question_after_searching_still_reaches_the_person() -> None:
    desk = make_desktop()
    done = recording(desk)
    planner = ScriptedPlanner(
        Call("ask", {"question": QUESTION}), Call("ask", {"question": QUESTION}), Call("done", {"message": "x"})
    )
    result = Agent(planner, desk, CalmWatch()).run("start a deep research in Kimi")
    assert result.end == "ask"
    assert done == ["search_web"]


def test_at_most_three_searches_per_task() -> None:
    desk = make_desktop()
    done = recording(desk)
    planner = ScriptedPlanner(
        *(Call("ask", {"question": f"{QUESTION} {i}"}) for i in range(5)), Call("done", {"message": "x"})
    )
    result = Agent(planner, desk, CalmWatch()).run("start a deep research in Kimi")
    assert result.end == "ask"
    assert done.count("search_web") == 3


def test_the_search_model_setting_names_poe_and_can_be_switched_off() -> None:
    assert Config().poe_search_model == "claude-haiku-5.5"
    assert Policy("anything").web_search("how to bake bread").tier is Tier.RUN
    assert Policy("anything").web_search("my key is sk-live-1234567890abcdef").tier is Tier.REFUSE
