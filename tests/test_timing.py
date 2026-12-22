"""Timing counters and the chat metadata callback (round 3, R15)."""

from __future__ import annotations

import pytest

from openskydive.chat import chat
from openskydive.policy import Tier, Verdict
from openskydive.timing import Timings
from test_modes import Board, ScriptedPlanner, click, done, still_desktop


def test_timings_count_measure_and_merge_without_keeping_content() -> None:
    own = Timings()
    with own.measure("layout"):
        pass
    with pytest.raises(ValueError), own.measure("windows"):
        raise ValueError("the measurement failed")
    own.count("goal_check")
    assert own.counts["layout"] == 1 and own.counts["windows"] == 1 and own.counts["goal_check"] == 1
    assert own.milliseconds("layout") >= 0.0
    assert own.milliseconds("never") == 0.0
    other = Timings()
    other.count("layout")
    with other.measure("goal_check"):
        pass
    own.merge(other)
    assert own.counts["layout"] == 2 and own.counts["goal_check"] == 2
    assert not other.counts and not other.elapsed_ns, "a merged record must be empty afterwards"
    # The record carries numbers and names only: no screen, prompt or reply content can leak into it.
    assert all(isinstance(key, str) for key in own.counts)


def test_observing_records_layout_windows_foreground_and_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _uia, _world = still_desktop(monkeypatch, ui=Board())
    desk.observe("save the file")
    counts = desk.timings.counts
    assert counts["layout"] == 1 and counts["foreground"] == 1
    assert counts["windows"] == 1 and counts["controls"] == 1
    assert desk.timings.milliseconds("controls") >= 0.0
    desk.observe("save the file")
    assert desk.timings.counts["controls"] == 2, "a second observation was not counted"


def test_asking_the_owner_is_timed_as_await_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _uia, _world = still_desktop(monkeypatch, ui=Board(answer=True))
    verdict = Verdict(tier=Tier.ASK, why="this clicks a button", question="Click Save?")
    assert desk._approve(verdict) is None, "the owner answered yes and the action may run"
    assert desk.timings.counts["await_approval"] == 1
    assert desk.timings.milliseconds("await_approval") >= 0.0


def test_a_task_merges_its_observations_and_goal_checks_into_the_session_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_route_contract import _acting, _Judge, _session, _traced

    contract, recorder = _traced("planned")
    ui, events = Board(), []
    planner = ScriptedPlanner(click(1), done("Saved."))
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        planner,
        decider=_Judge(),
    )
    result = session.run_task("save the file", ui)
    assert result.end == "done"
    assert session.timings.counts["controls"] >= 1, "the hands observations were not merged"
    assert session.timings.counts["layout"] >= 1
    assert session.timings.counts["goal_check"] >= 1, "the goal check was not merged"
    contract.assert_complete()


def _meta_client(lines: list[str]):
    """A loopback chat client whose stream serves exactly ``lines`` as server-sent events."""

    class _Stream:
        def __enter__(self) -> _Stream:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self):
            return iter(lines)

    class _Client:
        def stream(self, *_args: object, **_kwargs: object) -> _Stream:
            return _Stream()

    return _Client()


def test_chat_hands_the_server_statistics_and_local_timings_to_the_callback() -> None:
    meta: list[dict] = []
    lines = [
        'data: {"choices":[{"delta":{"content":"Hi"}}]}',
        'data: {"choices":[],"usage":{"total_tokens":7}}',
        'data: {"choices":[{"delta":{"content":"!"}}],"timings":{"prompt_ms":12}}',
        "data: [DONE]",
    ]
    text = chat(_meta_client(lines), {"messages": []}, on_meta=meta.append)  # type: ignore[arg-type]
    assert text == "Hi!"
    usage = next(item for item in meta if item.get("usage") is not None)
    timings = next(item for item in meta if item.get("timings") is not None)
    assert usage == {"usage": {"total_tokens": 7}, "timings": None}, "an absent field must arrive as None"
    assert timings == {"usage": None, "timings": {"prompt_ms": 12}}
    local = meta[-1]
    assert local["first_token_ms"] is not None and local["first_token_ms"] >= 0.0
    assert local["total_ms"] >= local["first_token_ms"]
    # Neither the prompt nor the reply text may ever reach the callback.
    assert all("messages" not in str(item) and "Hi" not in str(item) for item in meta)


def test_chat_without_a_metadata_callback_is_unchanged() -> None:
    lines = ['data: {"choices":[{"delta":{"content":"ok"}}]}', "data: [DONE]"]
    assert chat(_meta_client(lines), {"messages": []}) == "ok"  # type: ignore[arg-type]
