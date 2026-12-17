"""Tests for the model line-up (CR2): who fits, the brain as request sorter, the memory watch, and Strata start/stop."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from openskydive import chat as chat_module
from openskydive import doctor
from openskydive.chat import Route, Server
from openskydive.config import Config
from openskydive.decider import DeciderError
from openskydive.lineup import (
    AFTER_OUR_MODELS_RESERVE_MIB,
    BRAIN_RAM_MIB,
    BrainDecider,
    BrainProcess,
    MemoryWatch,
    config_with_reserve,
    find_control,
    plan_lineup,
    port_of,
    strata_reserve,
)

GB = 1024


@pytest.mark.parametrize(
    ("gpu_gb", "ram_gb", "start", "sorter"),
    [
        (16, 37, ("holo", "brain"), "brain"),  # this laptop with the desktop open: d1-2B gives way to the brain
        (24, 60, ("holo", "decider", "brain"), "decider"),
        (12, 37, ("holo", "decider"), "decider"),  # not enough for the brain; d1-2B still fits
        (8, 37, ("holo",), ""),
        (16, 16, ("holo", "decider"), "decider"),  # too little RAM for the brain's experts
    ],
)
def test_the_lineup_puts_holo_first_and_the_brain_before_d1(
    gpu_gb: int, ram_gb: int, start: tuple[str, ...], sorter: str
) -> None:
    plan = plan_lineup(gpu_gb * GB - 2430, ram_gb * GB, want_brain=True, want_decider=True)
    assert plan.start == start
    assert plan.sorter == sorter
    assert plan.brain_reserve_mib == (AFTER_OUR_MODELS_RESERVE_MIB if "brain" in start else 0)
    assert all(note for note in plan.notes) and len(plan.notes) == len(plan.off)


def test_without_a_brain_the_lineup_is_as_before() -> None:
    plan = plan_lineup(14_000, 40_000, want_brain=False, want_decider=True)
    assert plan.start == ("holo", "decider") and plan.off == ()


def test_the_reason_for_a_missing_brain_is_named() -> None:
    assert "RAM" in plan_lineup(30_000, BRAIN_RAM_MIB - 1, want_brain=True, want_decider=False).notes[0]
    assert "GPU" in plan_lineup(9000, 60_000, want_brain=True, want_decider=False).notes[0]


def test_a_hand_started_strata_leaves_room_for_holo_and_d1() -> None:
    assert strata_reserve(False) == 4749 + 600 + 2100
    assert strata_reserve(True) == strata_reserve(False) + 3400


@pytest.fixture
def brain_says(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The brain's next replies, in order; records each request body as the last item."""
    answers: list[Any] = []

    def fake(client: httpx.Client, body: dict[str, Any], check: Any = None) -> str:
        answers.append(("sent", body))
        reply = answers.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return str(reply)

    monkeypatch.setattr(chat_module, "chat", fake)
    return answers


def sorter() -> BrainDecider:
    return BrainDecider(Route(Server(httpx.Client(base_url="http://127.0.0.1:1"), "brain")))


def test_the_brain_sorts_requests_like_d1(brain_says: list[Any]) -> None:
    brain_says.append('{"option": "answer", "sure": 0.9}')
    choice = sorter().route("what is the capital of Peru", ["Inbox - Outlook"])
    assert choice.option == "answer" and choice.probability == pytest.approx(0.9)
    assert choice.margin == pytest.approx(0.9 - 0.1 / 3)
    body = brain_says[-1][1]
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["option"]["enum"] == ["act", "answer", "look", "ask"]
    assert "Inbox - Outlook" in body["messages"][1]["content"]


def test_a_yes_no_question_becomes_a_probability(brain_says: list[Any]) -> None:
    brain_says.append('{"option": "no", "sure": 0.8}')
    assert sorter().finished("open paint", [], [], []) == pytest.approx(0.2)


@pytest.mark.parametrize("reply", ['{"option": "dance", "sure": 1}', '{"option": "act"}', "[]", "oops"])
def test_an_unusable_choice_is_an_error(brain_says: list[Any], reply: str) -> None:
    brain_says.append(reply)
    with pytest.raises(DeciderError):
        sorter().route("open paint", [])


def test_the_brain_never_judges_pictures_so_it_cannot_veto_by_sight() -> None:
    with pytest.raises(DeciderError):
        sorter().matches("the save button", b"\xff\xd8jpeg")


def test_the_memory_watch_warns_once_until_memory_is_fine_again() -> None:
    told: list[str] = []
    readings = iter([(2000, 20_000), (1500, 20_000), (9000, 20_000), (9000, 1000)])
    watch = MemoryWatch(told.append, read=lambda: next(readings))
    assert [watch.check() for _ in range(4)] == [True, True, False, True]
    assert len(told) == 2 and "RAM" in told[0] and "commit" in told[1]


def test_an_unknown_reading_is_not_a_warning() -> None:
    told: list[str] = []
    assert not MemoryWatch(told.append, read=lambda: (0, 0)).check()
    assert told == []


def test_the_reserve_is_set_in_a_copy_of_the_run_config(tmp_path: Path) -> None:
    source = tmp_path / "run-config.json"
    source.write_text(
        json.dumps(
            {"args": ["--kv", "int8", "--vram-reserve-mib", "7000"], "args_written": ["--vram-reserve-mib", "7000"]}
        ),
        encoding="utf-8",
    )
    copy = config_with_reserve(source, 2700, tmp_path / "copy.json")
    data = json.loads(copy.read_text(encoding="utf-8"))
    assert data["args"][-1] == "2700" and data["args_written"][-1] == "2700"
    assert "7000" in source.read_text(encoding="utf-8")
    source.write_text(json.dumps({"args": ["--kv", "int8"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        config_with_reserve(source, 2700, tmp_path / "copy.json")


def test_the_newest_strata_control_is_found(tmp_path: Path) -> None:
    for version in ("0.1.83", "0.1.100", "0.1.9", "notes"):
        (tmp_path / version / "python").mkdir(parents=True)
    assert find_control(tmp_path) == tmp_path / "0.1.100"
    assert find_control(tmp_path / "missing") is None


def test_ports_are_read_from_loopback_addresses() -> None:
    assert port_of("http://127.0.0.1:8080") == 8080 and port_of("http://[::1]:9000/") == 9000
    with pytest.raises(ValueError):
        port_of("http://127.0.0.1")


def test_a_brain_that_cannot_start_says_why(tmp_path: Path) -> None:
    process = BrainProcess(tmp_path, tmp_path / "run-config.json", 8080, tmp_path / "brain.log")
    assert "Strata Control" in process.problem()
    (tmp_path / "python").mkdir()
    (tmp_path / "python" / "python.exe").write_bytes(b"")
    assert "run config" in process.problem()
    assert process.start(2700) is False


def test_stop_ends_only_the_process_that_was_started(tmp_path: Path) -> None:
    process = BrainProcess(tmp_path, tmp_path / "x.json", 8080, tmp_path / "brain.log")
    process.stop()  # nothing started: nothing happens
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    mine = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        process._process = mine
        process.stop()
        assert mine.poll() is not None
        assert other.poll() is None
    finally:
        other.kill()
        mine.kill()


def test_doctor_shows_the_lineup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 13_900)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (37_000, 50_000))
    monkeypatch.setattr(doctor, "probe", lambda client: None)
    findings = list(doctor.check_lineup(Config(brain="strata", brain_start="auto")))
    assert "holo, brain" in findings[1].text and "the brain" in findings[1].text
    findings = list(doctor.check_lineup(Config(brain="strata")))
    assert str(strata_reserve(True)) in findings[1].text
    assert len(list(doctor.check_lineup(Config()))) == 1


def test_doctor_does_not_plan_a_start_for_a_brain_that_already_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    # The running brain holds GPU memory itself; planning a start from what is left said "the brain stays off".
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 5_500)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (13_000, 17_000))
    monkeypatch.setattr(doctor, "probe", lambda client: "swift")
    findings = list(doctor.check_lineup(Config(brain="strata", brain_start="auto")))
    assert findings[1].level == "ok"
    assert "already answers" in findings[1].text and "stays off" not in findings[1].text
    assert "holo" in findings[1].text


def test_a_brain_that_already_runs_is_used_and_never_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import session as module
    from openskydive.engine import ALL_MODELS
    from openskydive.session import Session

    monkeypatch.setattr(module, "probe", lambda _client: "Qwen4")
    session = Session.__new__(Session)
    session.config = Config(brain="strata", brain_start="auto")
    session._status = lambda _text: None
    assert session._lineup() == (ALL_MODELS, None)
    monkeypatch.setattr(module, "probe", lambda _client: "")
    monkeypatch.setattr(module, "free_vram_mib", lambda: 13_900)
    monkeypatch.setattr(module, "memory_mib", lambda: (37_000, 50_000))
    wanted, lineup = session._lineup()
    assert [spec.name for spec in wanted] == ["holo"] and lineup is not None and lineup.sorter == "brain"


def test_paths_given_to_the_server_are_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server runs in Strata Control's folder; a relative path would point elsewhere (found in the live test)."""
    monkeypatch.chdir(tmp_path)
    process = BrainProcess(Path("control"), Path("run.json"), 8080, Path("log/brain.log"))
    assert all(p.is_absolute() for p in (process._control, process._config, process._log_file))
