"""Tests for the bigger local model ("brain"): which model serves a job, falling back to Holo, and the settings.

The brain runs on Magnitude (``brain = "magnitude"``; ``brain = "strata"`` is a deprecated alias). No model server is
needed: ``openskydive.chat.chat`` is replaced by a fake that answers per client.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from openskydive import chat as chat_module
from openskydive import doctor
from openskydive.chat import (
    BIG,
    FAILURES_TO_DOWN,
    RETRY_AFTER_S,
    SMALL,
    ChatError,
    Route,
    Server,
    chat,
    probe,
    probe_context,
)
from openskydive.config import Config
from openskydive.errands import Note, Writer
from openskydive.helpers import LocalHelper
from openskydive.loopback import brain_base_url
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


def brain_server(clock: Clock, told: list[str], brain_up: bool = True) -> Server:
    """The brain server as the app builds it: one reasoning control, Magnitude body shaping."""
    return Server(
        BRAIN,
        "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/UD-IQ4_XS.gguf",
        BIG,
        {"reasoning_effort": "none"},
        up=brain_up,
        probe=lambda: "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/UD-IQ4_XS.gguf",
        clock=clock,
        on_down=told.append,
        drop=("chat_template_kwargs",),
        send_model=True,
    )


def routes(clock: Clock, served: list[tuple[str, str]], told: list[str], brain_up: bool = True) -> Route:
    small = Server(HOLO, "Holo")
    holo = Route(small, 1, "write", on_served=lambda job, name: served.append((job, name)))
    return Route(
        brain_server(clock, told, brain_up),
        -1,
        "write",
        fallback=holo,
        on_served=lambda job, name: served.append((job, name)),
    )


def test_the_brain_serves_and_gets_its_own_fields(replies: dict[str, Any]) -> None:
    served: list[tuple[str, str]] = []
    route = routes(Clock(), served, [])
    assert route.chat({"messages": []}) == "{}"
    who, body = replies["sent"][0]
    assert who == "brain" and body["reasoning_effort"] == "none" and body["id_slot"] == -1
    assert served == [("write", "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/UD-IQ4_XS.gguf")]
    assert route.budget == BIG


def test_the_brain_body_is_shaped_for_magnitude_and_holo_keeps_its_fields(replies: dict[str, Any]) -> None:
    # Magnitude rejects reasoning_effort beside chat_template_kwargs (verified live), and needs the model id.
    route = routes(Clock(), [], [])
    route.chat({"messages": [], "chat_template_kwargs": {"enable_thinking": False}})
    body = replies["sent"][0][1]
    assert "chat_template_kwargs" not in body and body["reasoning_effort"] == "none"
    assert body["model"] == "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/UD-IQ4_XS.gguf"
    replies["holo"] = "{}"
    Route(Server(HOLO, "Holo"), 1, "write").chat({"messages": [], "chat_template_kwargs": {"enable_thinking": False}})
    holo_body = replies["sent"][-1][1]
    assert holo_body["chat_template_kwargs"] == {"enable_thinking": False} and "model" not in holo_body


def test_the_brain_api_root_is_magnitude_inference() -> None:
    assert brain_base_url("http://127.0.0.1:10100") == "http://127.0.0.1:10100/inference"
    assert brain_base_url("http://[::1]:9000/") == "http://[::1]:9000/inference"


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
    assert len(told) == 1 and "Swift-Qwen4" in told[0]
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
    assert served[-1][0] == "write"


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


def test_the_magnitude_defaults_are_this_computer_and_the_right_port() -> None:
    config = Config(brain="magnitude")
    assert config.brain_url == "http://127.0.0.1:10100"
    assert config.brain_model == "OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF:UD-IQ4_XS"
    assert config.brain_drafter == "auto"


def test_strata_is_a_deprecated_alias_that_still_loads() -> None:
    config = Config(brain="strata", brain_url="http://127.0.0.1:8080", brain_config="x.json", strata_control="y")
    assert config.brain == "strata" and config.brain_config == "x.json"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://[::1]:9000/"])
def test_the_brain_address_must_be_this_computer(url: str) -> None:
    assert Config(brain="magnitude", brain_url=url).brain_url == url.rstrip("/")


@pytest.mark.parametrize(
    "url", ["http://localhost:8080", "http://10.0.0.5:8080", "https://127.0.0.1:8080", "http://127.0.0.1", "ftp://x"]
)
def test_other_addresses_are_refused(url: str) -> None:
    with pytest.raises(ValueError):
        Config(brain="magnitude", brain_url=url)


def test_unknown_brain_jobs_are_refused() -> None:
    with pytest.raises(ValueError):
        Config(brain_jobs=("click",))  # type: ignore[arg-type]


def test_model_and_drafter_names_carry_no_shell_or_url_shapes() -> None:
    with pytest.raises(ValueError):
        Config(brain_model="x && calc.exe")
    with pytest.raises(ValueError):
        Config(brain_drafter="auto; rm -rf")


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
    config = Config(brain="magnitude", brain_jobs=("draft",))
    route = session_with(config, monkeypatch, "Qwen4")._routes(HOLO)
    assert route("draft").server.name == "Qwen4" and route("draft").fallback is not None
    assert route("write").fallback is None


def test_a_brain_that_is_not_running_leaves_everything_to_holo_for_now(monkeypatch: pytest.MonkeyPatch) -> None:
    route = session_with(Config(brain="magnitude"), monkeypatch, "")._routes(HOLO)("split")
    assert route.budget == SMALL


def test_the_strata_alias_says_once_that_it_is_magnitude_now(monkeypatch: pytest.MonkeyPatch) -> None:
    told: list[str] = []
    session = session_with(Config(brain="strata", brain_url="http://127.0.0.1:8080"), monkeypatch, "Qwen4")
    session.on_news = told.append
    session._brain()
    assert len(told) == 1 and "magnitude" in told[0].lower() and "10100" in told[0]
    session2 = session_with(Config(brain="magnitude"), monkeypatch, "Qwen4")
    session2.on_news = told.append
    session2._brain()
    assert len(told) == 1


def test_probe_reads_the_model_name() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "qwen4-heretic"}]})

    assert probe(httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(answer))) == "qwen4-heretic"
    broken = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert probe(broken) == ""


def test_probe_context_reads_the_served_context_length() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "qwen4", "context_length": 32768}]})

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(answer))
    assert probe_context(client) == 32768
    plain = httpx.Response(200, json={"data": [{"id": "qwen4"}]})
    assert (
        probe_context(httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(lambda r: plain))) == 0
    )
    broken = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert probe_context(broken) == 0


def test_doctor_reports_the_brain(monkeypatch: pytest.MonkeyPatch) -> None:
    assert next(doctor.check_brain(Config())).level == "ok"
    monkeypatch.setattr(doctor, "probe", lambda _client: "")
    finding = next(doctor.check_brain(Config(brain="magnitude")))
    assert finding.level == "note" and "Holo writes" in finding.text and "Magnitude" in finding.text
    monkeypatch.setattr(
        doctor, "probe", lambda _client: "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/x.gguf"
    )
    monkeypatch.setattr(doctor, "probe_context", lambda _client: 32_768)
    findings = list(doctor.check_brain(Config(brain="magnitude")))
    assert "Swift-Qwen4" in findings[0].text and "UD-IQ4_XS" in findings[0].text
    assert all("pull" not in finding.text for finding in findings)
    assert not any("context" in finding.text for finding in findings)


def test_doctor_names_the_pull_command_when_another_model_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "probe", lambda _client: "hf:other/model.gguf")
    monkeypatch.setattr(doctor, "probe_context", lambda _client: 0)
    findings = list(doctor.check_brain(Config(brain="magnitude")))
    assert any(
        "magnitude models pull OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF:UD-IQ4_XS" in f.text
        for f in findings
    )


def test_doctor_warns_when_the_brain_context_is_larger_than_32k(monkeypatch: pytest.MonkeyPatch) -> None:
    model = "hf:OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF/x.gguf"
    monkeypatch.setattr(doctor, "probe", lambda _client: model)
    monkeypatch.setattr(doctor, "probe_context", lambda _client: 786_432)
    findings = list(doctor.check_brain(Config(brain="magnitude", brain_start="auto")))
    notes = [f for f in findings if f.level == "note" and "context" in f.text]
    assert len(notes) == 1
    assert "768K" in notes[0].text and f"magnitude models context {model} 32k" in notes[0].text


def test_doctor_recognises_a_running_brain_at_the_inference_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """A running brain holds GPU memory itself; probing the bare port said it did not answer (CR64)."""
    seen: list[str] = []

    def fake_probe(client: Any) -> str:
        seen.append(str(client.base_url))
        return "swift"

    monkeypatch.setattr(doctor, "probe", fake_probe)
    monkeypatch.setattr(doctor, "brain_holds_memory", lambda _model: True)
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 5_500)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (13_000, 17_000))
    findings = list(doctor.check_lineup(Config(brain="magnitude", brain_start="auto")))
    assert findings[1].level == "ok" and "already answers" in findings[1].text
    assert seen and all(url.rstrip("/").endswith("/inference") for url in seen)


def test_doctor_plans_from_free_memory_when_the_answering_brain_is_not_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Magnitude lists a model on /v1/models while it is stopped: such a brain still has to load (CR65)."""
    monkeypatch.setattr(doctor, "probe", lambda _client: "hf:model.gguf")
    monkeypatch.setattr(doctor, "brain_holds_memory", lambda _model: False)
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 5_500)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (13_000, 17_000))
    findings = list(doctor.check_lineup(Config(brain="magnitude", brain_start="auto")))
    assert findings[1].level == "note"
    assert "stays off" in findings[1].text and "GPU memory" in findings[1].text
    assert "already answers" not in findings[1].text
    # With the memory free again, the same unloaded brain is planned in beside Holo.
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 13_900)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (37_000, 50_000))
    findings = list(doctor.check_lineup(Config(brain="magnitude", brain_start="auto")))
    assert "holo, brain" in findings[1].text and "the brain stays off" not in findings[1].text


def test_a_memory_shortage_from_the_brain_is_named_in_the_fallback_message(replies: dict[str, Any]) -> None:
    clock, served, told = Clock(), [], []
    route = routes(clock, served, told)
    replies["brain"] = ChatError("HTTP 409 Not enough GPU memory (VRAM) right now. This model needs 3.4 GB")
    for _ in range(FAILURES_TO_DOWN):
        assert route.chat({"messages": []}) == "{}"
    assert len(told) == 1 and "no room in GPU memory" in told[0] and "does not answer" not in told[0]
    replies["brain"] = ChatError("down")
    route2 = routes(Clock(), [], told)
    for _ in range(FAILURES_TO_DOWN):
        route2.chat({"messages": []})
    assert "does not answer" in told[-1]


def test_chat_error_keeps_the_http_status_and_server_message() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"message": "Not enough GPU memory (VRAM) right now."})

    client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(answer))
    with pytest.raises(ChatError) as caught:
        chat(client, {"messages": []})
    assert "409" in str(caught.value) and "GPU memory" in str(caught.value)


def test_doctor_says_strata_is_deprecated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "probe", lambda _client: "")
    findings = list(doctor.check_brain(Config(brain="strata")))
    assert any("deprecated" in f.text for f in findings)
