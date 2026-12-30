"""Tests for the model line-up: who fits, the brain as request sorter, the memory watch, and Magnitude start/stop."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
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
    brain_reserve,
    find_magnitude,
    plan_lineup,
    port_of,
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


def test_a_hand_started_brain_leaves_room_for_holo_and_d1() -> None:
    assert brain_reserve(False) == 4749 + 600 + 2100
    assert brain_reserve(True) == brain_reserve(False) + 3400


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


def test_the_magnitude_command_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = tmp_path / "Programs" / "Magnitude CLI" / "magnitude.exe"
    cli.parent.mkdir(parents=True)
    cli.write_bytes(b"")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "nobody"))
    monkeypatch.setattr("openskydive.lineup.shutil.which", lambda _name: None)
    assert find_magnitude() == cli
    cli.unlink()
    assert find_magnitude() is None


def test_ports_are_read_from_loopback_addresses() -> None:
    assert port_of("http://127.0.0.1:8080") == 8080 and port_of("http://[::1]:9000/") == 9000
    with pytest.raises(ValueError):
        port_of("http://127.0.0.1")


def test_a_brain_that_cannot_start_says_why(tmp_path: Path) -> None:
    process = BrainProcess(tmp_path / "missing" / "magnitude.exe", 10100, tmp_path / "brain.log")
    assert "Magnitude" in process.problem()
    assert process.start(2700, ready=lambda: False) is False


def test_an_already_running_brain_is_used_but_never_started_or_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_popen(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a brain that already answers must not be spawned")

    monkeypatch.setattr("openskydive.lineup.subprocess.Popen", no_popen)
    monkeypatch.setattr("openskydive.lineup.subprocess.run", no_popen)
    process = BrainProcess(tmp_path / "magnitude.exe", 10100, tmp_path / "brain.log")
    (tmp_path / "magnitude.exe").write_bytes(b"")
    assert process.start(2700, ready=lambda: True) is True
    process.stop()  # nothing of ours is running: nothing happens


def test_start_serves_on_the_configured_port_sets_the_reserve_and_adopts_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    adopted: list[Any] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = 1234
            self.returncode = None

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> None:
            return None

    def fake_popen(command: Any, **kwargs: Any) -> FakeProcess:
        calls.append(("popen", list(command), kwargs))
        return FakeProcess()

    def fake_run(command: Any, **kwargs: Any) -> Any:
        calls.append(("run", list(command), kwargs))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("openskydive.lineup.subprocess.Popen", fake_popen)
    monkeypatch.setattr("openskydive.lineup.subprocess.run", fake_run)
    monkeypatch.setattr("openskydive.lineup.time.sleep", lambda _seconds: None)
    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    process = BrainProcess(exe, 10100, tmp_path / "brain.log", adopt=adopted.append)
    ready_calls = iter([False, True])
    assert process.start(2700, wait_s=5, ready=lambda: next(ready_calls)) is True
    popen = calls[0]
    assert popen[1] == [str(exe), "serve"]
    assert popen[2]["env"]["MAGNITUDE_PORT"] == "10100"
    assert adopted and adopted[0].pid == 1234
    memory = calls[1]
    assert memory[1] == [str(exe), "memory", "set", "--vram-reserve", "2700MiB"]
    process.stop()


def test_starting_the_brain_pins_its_model_to_the_32k_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class FakeProcess:
        pid = 1234
        returncode = None

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> None:
            return None

    def fake_popen(command: Any, **_kwargs: Any) -> FakeProcess:
        return FakeProcess()

    def fake_run(command: Any, **_kwargs: Any) -> Any:
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("openskydive.lineup.subprocess.Popen", fake_popen)
    monkeypatch.setattr("openskydive.lineup.subprocess.run", fake_run)
    monkeypatch.setattr("openskydive.lineup.time.sleep", lambda _seconds: None)
    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    process = BrainProcess(exe, 10100, tmp_path / "brain.log")
    assert not process.owned
    # A brain that already answers is left exactly as it is: nothing spawned, reserve and context untouched.
    assert process.start(2700, wait_s=5, ready=lambda: True) is True
    assert not process.owned and calls == []
    ready_calls = iter([False, True])
    assert process.start(2700, wait_s=5, ready=lambda: next(ready_calls)) is True
    assert process.owned
    process.fit_context("hf:model")
    assert calls[0] == [str(exe), "memory", "set", "--vram-reserve", "2700MiB"]
    assert calls[1] == [str(exe), "models", "context", "hf:model", "32k"]


def test_fitting_the_context_survives_a_refusing_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: Any, **_kwargs: Any) -> Any:
        calls.append(list(command))
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"no")

    monkeypatch.setattr("openskydive.lineup.subprocess.run", fake_run)
    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    process = BrainProcess(exe, 10100, tmp_path / "brain.log")
    process.fit_context("")
    assert calls == []
    process.fit_context("hf:model")  # logs a warning, raises nothing
    assert calls == [[str(exe), "models", "context", "hf:model", "32k"]]


def test_the_app_pins_the_context_only_for_a_brain_it_started(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import session as module
    from openskydive.session import Session

    fitted: list[str] = []
    preloaded: list[str] = []

    class FakeBrainProcess:
        owned = True

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def problem(self) -> str:
            return ""

        def start(self, _reserve: int, wait_s: float = 120.0, ready: Any = None) -> bool:
            return True

        def fit_context(self, model_id: str) -> None:
            fitted.append(model_id)

        def preload(self, model_id: str) -> None:
            preloaded.append(model_id)

        def stop(self, timeout: float = 10.0) -> None:
            return None

    monkeypatch.setattr(module, "find_magnitude", lambda: Path("magnitude.exe"))
    monkeypatch.setattr(module, "BrainProcess", FakeBrainProcess)
    monkeypatch.setattr(module, "probe", lambda _client: "hf:model")
    session = Session.__new__(Session)
    session.config = Config(brain="magnitude", brain_start="auto")
    session._status = lambda _text: None
    session._brain_client = lambda: SimpleNamespace()  # type: ignore[method-assign]
    session.engine = SimpleNamespace(adopt=lambda _process: None)  # type: ignore[assignment]
    session._start_brain(2700)
    assert fitted == ["hf:model"] and preloaded == ["hf:model"]


def test_an_answering_brain_planned_in_is_preloaded_but_not_repinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Magnitude service that was already running is used as it is, but its model is asked to load now (CR65)."""
    from openskydive import session as module
    from openskydive.session import Session

    fitted: list[str] = []
    preloaded: list[str] = []

    class FakeBrainProcess:
        owned = False

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def problem(self) -> str:
            return ""

        def start(self, _reserve: int, wait_s: float = 120.0, ready: Any = None) -> bool:
            return True

        def fit_context(self, model_id: str) -> None:
            fitted.append(model_id)

        def preload(self, model_id: str) -> None:
            preloaded.append(model_id)

        def stop(self, timeout: float = 10.0) -> None:
            return None

    monkeypatch.setattr(module, "find_magnitude", lambda: Path("magnitude.exe"))
    monkeypatch.setattr(module, "BrainProcess", FakeBrainProcess)
    monkeypatch.setattr(module, "probe", lambda _client: "hf:model")
    session = Session.__new__(Session)
    session.config = Config(brain="magnitude", brain_start="auto")
    session._status = lambda _text: None
    session._brain_client = lambda: SimpleNamespace()  # type: ignore[method-assign]
    session.engine = SimpleNamespace(adopt=lambda _process: None)  # type: ignore[assignment]
    session._start_brain(2700)
    assert fitted == [] and preloaded == ["hf:model"]


def test_preload_asks_magnitude_to_load_the_model_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: Any, **_kwargs: Any) -> Any:
        calls.append(list(command))
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("openskydive.lineup.subprocess.run", fake_run)
    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    process = BrainProcess(exe, 10100, tmp_path / "brain.log")
    process.preload("")
    assert calls == []
    process.preload("hf:model")
    assert calls == [[str(exe), "models", "load", "hf:model"]]
    monkeypatch.setattr(
        "openskydive.lineup.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=b"", stderr=b"no"),
    )
    process.preload("hf:model")  # logs a warning, raises nothing


def test_stop_ends_only_the_process_that_was_started(tmp_path: Path) -> None:
    process = BrainProcess(tmp_path / "magnitude.exe", 10100, tmp_path / "brain.log")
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
    findings = list(doctor.check_lineup(Config(brain="magnitude", brain_start="auto")))
    assert "holo, brain" in findings[1].text and "the brain" in findings[1].text
    findings = list(doctor.check_lineup(Config(brain="magnitude")))
    assert "magnitude memory set --vram-reserve" in findings[1].text
    assert str(brain_reserve(True)) in findings[1].text
    assert len(list(doctor.check_lineup(Config()))) == 1


def test_doctor_does_not_plan_a_start_for_a_brain_that_already_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    # The running brain holds GPU memory itself; planning a start from what is left said "the brain stays off".
    monkeypatch.setattr(doctor, "free_vram_mib", lambda: 5_500)
    monkeypatch.setattr(doctor, "memory_mib", lambda: (13_000, 17_000))
    monkeypatch.setattr(doctor, "probe", lambda client: "swift")
    monkeypatch.setattr(doctor, "brain_holds_memory", lambda _model: True)
    findings = list(doctor.check_lineup(Config(brain="magnitude", brain_start="auto")))
    assert findings[1].level == "ok"
    assert "already answers" in findings[1].text and "stays off" not in findings[1].text
    assert "holo" in findings[1].text


def test_a_brain_that_already_runs_is_used_and_never_started_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import session as module
    from openskydive.engine import ALL_MODELS
    from openskydive.session import Session

    monkeypatch.setattr(module, "probe", lambda _client: "Qwen4")
    monkeypatch.setattr(module, "brain_holds_memory", lambda _model: True)
    session = Session.__new__(Session)
    session.config = Config(brain="magnitude", brain_start="auto")
    session._status = lambda _text: None
    assert session._lineup() == (ALL_MODELS, None)
    monkeypatch.setattr(module, "probe", lambda _client: "")
    monkeypatch.setattr(module, "free_vram_mib", lambda: 13_900)
    monkeypatch.setattr(module, "memory_mib", lambda: (37_000, 50_000))
    wanted, lineup = session._lineup()
    assert [spec.name for spec in wanted] == ["holo"] and lineup is not None and lineup.sorter == "brain"


def test_an_answering_brain_whose_model_is_not_loaded_is_planned_from_free_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Magnitude answers on /v1/models while its model is stopped or failed; it still has to load (CR65)."""
    from openskydive import session as module
    from openskydive.session import Session

    monkeypatch.setattr(module, "probe", lambda _client: "hf:model.gguf")
    monkeypatch.setattr(module, "brain_holds_memory", lambda _model: False)
    session = Session.__new__(Session)
    session.config = Config(brain="magnitude", brain_start="auto")
    session._status = lambda _text: None
    # Another app holds the GPU: Holo fits, the brain does not. It is neither started nor routed to, so no job is
    # sent to a model that can only fail on memory (and be logged as "does not answer").
    monkeypatch.setattr(module, "free_vram_mib", lambda: 5_500)
    monkeypatch.setattr(module, "memory_mib", lambda: (27_000, 40_000))
    wanted, lineup = session._lineup()
    assert [spec.name for spec in wanted] == ["holo"], "the brain does not fit: not started, not routed to"
    assert lineup is not None and "brain" not in lineup.start and lineup.sorter == ""
    assert session._brain_off is True and session._brain() is None
    # With the card free again, the same unloaded brain is planned in beside Holo and may load on first use.
    monkeypatch.setattr(module, "free_vram_mib", lambda: 13_900)
    monkeypatch.setattr(module, "memory_mib", lambda: (37_000, 50_000))
    wanted, lineup = session._lineup()
    assert [spec.name for spec in wanted] == ["holo"] and lineup is not None and "brain" in lineup.start
    assert session._brain_off is False


@pytest.mark.parametrize(
    ("tag", "expected"),
    [("Ready", True), ("Loading", True), ("Stopped", False), ("Failed", False)],
)
def test_magnitude_residency_tells_a_loaded_brain_from_an_unloaded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tag: str, expected: bool
) -> None:
    from openskydive import lineup

    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    calls: list[list[str]] = []

    def fake_run(command: Any, **_kwargs: Any) -> Any:
        calls.append(list(command))
        payload = {"models": [{"modelId": "hf:model", "acquisitionState": {"residencyState": {"_tag": tag}}}]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode("utf-8"), stderr=b"")

    monkeypatch.setattr("openskydive.lineup.find_magnitude", lambda: exe)
    monkeypatch.setattr("openskydive.lineup.subprocess.run", fake_run)
    assert lineup.brain_holds_memory("hf:model") is expected
    assert calls == [[str(exe), "models", "list", "--json"]]


def test_residency_is_unknown_without_cli_model_or_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import lineup

    exe = tmp_path / "magnitude.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr("openskydive.lineup.find_magnitude", lambda: None)
    assert lineup.brain_holds_memory("hf:model") is None
    monkeypatch.setattr("openskydive.lineup.find_magnitude", lambda: exe)
    monkeypatch.setattr(
        "openskydive.lineup.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=b"", stderr=b"no"),
    )
    assert lineup.model_residency(exe, "hf:model") == "" and lineup.brain_holds_memory("hf:model") is None
    monkeypatch.setattr(
        "openskydive.lineup.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=b'{"models": []}', stderr=b""),
    )
    assert lineup.brain_holds_memory("hf:model") is None


def test_paths_given_to_the_server_are_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A relative log path would land wherever the server happens to run."""
    monkeypatch.chdir(tmp_path)
    process = BrainProcess(Path("bin/magnitude.exe"), 10100, Path("log/brain.log"))
    assert all(p.is_absolute() for p in (process._exe, process._log_file))
