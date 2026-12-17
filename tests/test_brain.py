"""Tests for the bigger local model ("brain", CR1): which model serves a job, falling back to Holo, and the settings.

No model server is needed: ``openskydive.chat.chat`` is replaced by a fake that answers per client.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from openskydive import chat as chat_module
from openskydive import doctor
from openskydive.chat import BIG, FAILURES_TO_DOWN, RETRY_AFTER_S, SMALL, ChatError, Route, Server, probe
from openskydive.config import Config
from openskydive.errands import Note, Writer
from openskydive.helpers import LocalHelper
from openskydive.macro_maker import Maker
from openskydive.session import Session

BRAIN, HOLO = httpx.Client(base_url="http://127.0.0.1:1"), httpx.Client(base_url="http://127.0.0.1:2")


class Clock:
    """A clock that only moves when told."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def replies(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Answer per server: a string, or an exception to raise. Records every request."""
    state: dict[str, Any] = {"brain": "{}", "holo": "{}", "sent": []}

    def fake(client: httpx.Client, body: dict[str, Any], check: Any = None) -> str:
        who = "brain" if client is BRAIN else "holo"
        state["sent"].append((who, body))
        answer = state[who]
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    monkeypatch.setattr(chat_module, "chat", fake)
    return state


def routes(clock: Clock, served: list[tuple[str, str]], told: list[str], brain_up: bool = True) -> Route:
    small = Server(HOLO, "Holo")
    big = Server(
        BRAIN,
        "Qwen4",
        BIG,
        {"reasoning_effort": "none"},
        up=brain_up,
        probe=lambda: "Qwen4",
        clock=clock,
        on_down=told.append,
    )
    holo = Route(small, 1, "write", on_served=lambda job, name: served.append((job, name)))
    return Route(big, -1, "write", fallback=holo, on_served=lambda job, name: served.append((job, name)))


def test_the_brain_serves_and_gets_its_own_fields(replies: dict[str, Any]) -> None:
    served: list[tuple[str, str]] = []
    route = routes(Clock(), served, [])
    assert route.chat({"messages": []}) == "{}"
    who, body = replies["sent"][0]
    assert who == "brain" and body["reasoning_effort"] == "none" and body["id_slot"] == -1
    assert served == [("write", "Qwen4")]
    assert route.budget == BIG


def test_a_failing_brain_hands_the_job_to_holo_and_says_so_once(replies: dict[str, Any]) -> None:
    clock, served, told = Clock(), [], []
    route = routes(clock, served, told)
    replies["brain"] = ChatError("down")
    for _ in range(FAILURES_TO_DOWN + 2):
        assert route.chat({"messages": []}) == "{}"
    asked = [who for who, _ in replies["sent"]]
    # Tried until it counted as down, then left alone.
    assert asked.count("brain") == FAILURES_TO_DOWN
    assert asked.count("holo") == FAILURES_TO_DOWN + 2
    assert replies["sent"][1][1]["id_slot"] == 1 and "reasoning_effort" not in replies["sent"][1][1]
    assert len(told) == 1 and "Qwen4" in told[0]
    assert route.budget == SMALL


def test_the_brain_is_tried_again_after_a_while(replies: dict[str, Any]) -> None:
    clock, served, told = Clock(), [], []
    route = routes(clock, served, told)
    replies["brain"] = ChatError("down")
    for _ in range(FAILURES_TO_DOWN):
        route.chat({"messages": []})
    replies["brain"] = "{}"
    clock.now += RETRY_AFTER_S + 1
    route.chat({"messages": []})
    assert replies["sent"][-1][0] == "brain"
    assert served[-1] == ("write", "Qwen4")


def test_a_brain_that_was_down_at_the_start_is_probed_later(replies: dict[str, Any]) -> None:
    clock = Clock()
    route = routes(clock, [], [], brain_up=False)
    route.chat({"messages": []})
    assert replies["sent"][-1][0] == "holo"
    clock.now += RETRY_AFTER_S + 1
    route.chat({"messages": []})
    assert replies["sent"][-1][0] == "brain"


def test_an_unusable_reply_goes_to_holo(replies: dict[str, Any]) -> None:
    replies["brain"] = "not json"
    route = routes(Clock(), [], [])
    assert route.chat({"messages": []}, accept=lambda text: text.startswith("{")) == "{}"
    assert [who for who, _ in replies["sent"]] == ["brain", "holo"]


def test_without_a_fallback_a_failure_is_passed_on(replies: dict[str, Any]) -> None:
    replies["holo"] = ChatError("down")
    with pytest.raises(ChatError):
        Route(Server(HOLO, "Holo")).chat({"messages": []})


def test_the_writer_gives_the_brain_more_of_a_page(replies: dict[str, Any]) -> None:
    replies["brain"] = "A summary."
    long_page = Note("this page", "\n".join(f"line {i} " + "x" * 300 for i in range(400)))
    Writer(routes(Clock(), [], [])).text("summarize this page", "a summary", [long_page])
    big_prompt = replies["sent"][-1][1]["messages"][1]["content"]
    replies["holo"] = "A summary."
    Writer(HOLO).text("summarize this page", "a summary", [long_page])
    small_prompt = replies["sent"][-1][1]["messages"][1]["content"]
    assert len(big_prompt) > 4 * len(small_prompt)
    assert len(big_prompt) <= BIG.notes * 2 + 500


def test_a_broken_draft_from_the_brain_is_drafted_by_holo(replies: dict[str, Any]) -> None:
    replies["brain"] = "oops"
    replies["holo"] = '{"name": "x"}'
    route = routes(Clock(), [], [])
    assert Maker(route)._ask("system", "user", {}, 10) == {"name": "x"}


def test_the_local_coder_gets_a_bigger_prompt_and_answer_from_the_brain(replies: dict[str, Any]) -> None:
    replies["brain"] = "print('hi')"
    LocalHelper(routes(Clock(), [], [])).ask("y" * 100_000, lambda: None)
    body = replies["sent"][-1][1]
    assert len(body["messages"][0]["content"]) == BIG.prompt and body["max_tokens"] == BIG.answer
    replies["holo"] = "print('hi')"
    LocalHelper(HOLO).ask("y" * 100_000, lambda: None)
    body = replies["sent"][-1][1]
    assert len(body["messages"][0]["content"]) == SMALL.prompt and body["max_tokens"] == SMALL.answer


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://[::1]:9000/"])
def test_the_brain_address_must_be_this_computer(url: str) -> None:
    assert Config(brain="strata", brain_url=url).brain_url == url.rstrip("/")


@pytest.mark.parametrize(
    "url", ["http://localhost:8080", "http://10.0.0.5:8080", "https://127.0.0.1:8080", "http://127.0.0.1", "ftp://x"]
)
def test_other_addresses_are_refused(url: str) -> None:
    with pytest.raises(ValueError):
        Config(brain="strata", brain_url=url)


def test_unknown_brain_jobs_are_refused() -> None:
    with pytest.raises(ValueError):
        Config(brain_jobs=("click",))  # type: ignore[arg-type]


def session_with(config: Config, monkeypatch: pytest.MonkeyPatch, answers: str) -> Session:
    """A session with only what the routing needs."""
    from openskydive import session as module

    monkeypatch.setattr(module, "probe", lambda _client: answers)
    session = Session.__new__(Session)
    session.config = config
    session.audit = SimpleNamespace(served=lambda job, model: None)  # type: ignore[assignment]
    session.on_news = lambda text: None
    session._status = lambda text: None
    return session


def test_jobs_go_to_the_brain_only_when_switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    route = session_with(Config(), monkeypatch, "Qwen4")._routes(HOLO)
    assert route("write").fallback is None and route("write").server.client is HOLO
    config = Config(brain="strata", brain_jobs=("draft",))
    route = session_with(config, monkeypatch, "Qwen4")._routes(HOLO)
    assert route("draft").server.name == "Qwen4" and route("draft").fallback is not None
    assert route("write").fallback is None


def test_a_brain_that_is_not_running_leaves_everything_to_holo_for_now(monkeypatch: pytest.MonkeyPatch) -> None:
    route = session_with(Config(brain="strata"), monkeypatch, "")._routes(HOLO)("split")
    assert route.budget == SMALL


def test_probe_reads_the_model_name() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "qwen4-heretic"}]})

    assert probe(httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(answer))) == "qwen4-heretic"
    broken = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert probe(broken) == ""


def test_doctor_reports_the_brain(monkeypatch: pytest.MonkeyPatch) -> None:
    assert next(doctor.check_brain(Config())).level == "ok"
    monkeypatch.setattr(doctor, "probe", lambda _client: "")
    finding = next(doctor.check_brain(Config(brain="strata")))
    assert finding.level == "note" and "Holo writes" in finding.text
    monkeypatch.setattr(doctor, "probe", lambda _client: "Qwen4")
    assert "Qwen4" in next(doctor.check_brain(Config(brain="strata"))).text
