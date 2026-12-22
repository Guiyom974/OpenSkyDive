"""Tests for named-site steps in longer requests (a live report: a search was repeated instead of opening the site)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from conftest import element, snapshot, window
from openskydive.agent import Agent
from openskydive.desktop import EffectStatus, Outcome
from openskydive.geometry import Rect
from openskydive.quick import first_site
from openskydive.state import Snapshot, rank, unseen
from openskydive.tools import Call
from test_agent import CalmWatch, ScriptedPlanner

GOAL = "Open kimi.ai then perform a deep research about climate change in Singapore"


class Hands:
    """Runs nothing: records the calls and hands out one synthetic screen per round."""

    def __init__(self, screens: list[Snapshot] | None = None) -> None:
        self.calls: list[Call] = []
        self._screens = list(
            screens or [snapshot(element("Edit", "page"), active=window("kimi.ai", "firefox.exe", hwnd=5))]
        )
        self._at = 0

    def observe(self, goal: str) -> Snapshot:
        self._at += 1
        return self._screens[min(self._at - 1, len(self._screens) - 1)]

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        self.calls.append(call)
        return Outcome("ok", "did it", effect=EffectStatus.OBSERVED)

    def is_app(self, name: str) -> bool:
        return False


def run(goal: str, planner: ScriptedPlanner, hands: Hands) -> Any:
    """Run the loop with the fake hands; nothing on the real screen is touched."""
    return Agent(planner, hands, CalmWatch()).run(goal)


def test_a_named_site_is_the_first_step_of_a_longer_request() -> None:
    assert first_site(GOAL) == "https://kimi.ai"
    assert first_site("go to bbc.co.uk, then summarize it") == "https://bbc.co.uk"
    assert first_site("search for kimi") is None
    assert first_site("open report.docx then print it") is None


def test_the_site_is_opened_directly_before_the_planner_decides_anything() -> None:
    hands = Hands()
    planner = ScriptedPlanner(Call("done", {"message": "Kimi is open."}))
    result = run(GOAL, planner, hands)
    assert result.end == "done"
    assert hands.calls[0] == Call("open_url", {"url": "https://kimi.ai"})
    # The planner continues afterwards with the rest of the request and what happened.
    assert planner.situations and any("kimi" in str(item).casefold() for item in planner.situations[0].history or [])


def test_the_same_page_is_not_opened_a_third_time_when_each_try_looks_like_a_new_screen() -> None:
    # Each round the title or a control differs (a new tab), so the per-screen repeat counter alone cannot see it.
    screens = [
        snapshot(element("Edit", f"q{i}"), active=window(f"Search {i} - Google", "firefox.exe", hwnd=5))
        for i in range(6)
    ]
    hands = Hands(screens)
    planner = ScriptedPlanner(Call("open_url", {"url": "https://kimi.ai"}))
    result = run("open kimi.ai and tell me the headlines on it", planner, hands)
    assert result.end == "fail"
    # The page is opened once; a repeat on a "new screen" is skipped, and a second repeat stops the task.
    assert len(hands.calls) == 1


def test_a_result_link_is_kept_in_a_full_page_and_when_it_is_scrolled_out() -> None:
    busy = [element("Text", f"noise {i} of the results page", hwnd=5) for i in range(70)]
    wanted = element(
        "Hyperlink",
        "Kimi.ai - your AI assistant",
        hwnd=5,
        rect=Rect(50, 500, 300, 530),
    )
    chosen = rank(busy + [wanted], GOAL)
    assert any(e.name.startswith("Kimi.ai") for e in chosen)
    hidden_link = replace(wanted, id=99, name="Kimi.ai - open the assistant", offscreen=True)
    found = unseen(GOAL, busy, [hidden_link])
    assert [e.name for e in found] == ["Kimi.ai - open the assistant"]
