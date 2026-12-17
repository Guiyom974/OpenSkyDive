"""Writing programs with other models: what may be sent, what it may cost, and when a program counts as working."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from openskydive import helpers
from openskydive.coder import MAX_ROUNDS, Coder, CoderError, read_answer
from openskydive.config import Config
from openskydive.guard import Stopped
from openskydive.helpers import HelperError, MimoHelper, PoeHelper, holds_secret, read_mimo_events
from openskydive.processes import ProcessError, run
from openskydive.sandbox import Run
from openskydive.skills import find_skills, named_skills

# Put together here, so that no scanner takes this file for a leak.
FAKE_KEY = "sk-" + "a1B2" * 8
FILE = "<<<file app.py>>>\nprint(1)\n<<<end>>>\n"
RUN = "<<<run>>>\npython app.py\n<<<end>>>\n"
FINISHED = "<<<finished>>>\nIt prints one.\n<<<end>>>"


def nothing() -> None:
    """Stand in for the stop check."""


# --- replies of the model ---------------------------------------------------------------------------------------------


def test_read_answer_takes_blocks_and_ignores_talk() -> None:
    answer = read_answer(f"Sure!\n<<<file src/a.py>>>\n```python\nx = 1\n```\n<<<end>>>\n{RUN}Done.")
    assert answer.files == {"src/a.py": "x = 1\n"}
    assert answer.command == "python app.py"
    assert answer.finished == ""


@pytest.mark.parametrize("end", ["<<<end>>", "<<<end file>>>", ""])
def test_read_answer_accepts_sloppy_ends(end: str) -> None:
    answer = read_answer(f"<<<file a.py>>>\nx = 1\n{end}\n<<<run>>>\npython a.py\n{end}")
    assert answer.files["a.py"].strip() == "x = 1"
    assert answer.command == "python a.py"


@pytest.mark.parametrize("name", ["../a.py", "/etc/passwd", "C:/Windows/a.py", "a.txt:hidden", "nul", ""])
def test_files_outside_of_the_work_folder_are_refused(name: str) -> None:
    with pytest.raises(CoderError, match="not allowed"):
        read_answer(f"<<<file {name}>>>\nx\n<<<end>>>")


def test_too_much_code_is_refused() -> None:
    with pytest.raises(CoderError, match="more code"):
        read_answer(f"<<<file a.py>>>\n{'x' * 200_001}\n<<<end>>>")


# --- the rounds -------------------------------------------------------------------------------------------------------


class FakeHelper:
    """Gives prepared replies; an error among them is raised."""

    name, place = "claude", "Anthropic"

    def __init__(self, *replies: str | Exception) -> None:
        self.replies, self.prompts = list(replies), []

    def new_task(self) -> None:
        """Nothing to do."""

    def problem(self) -> str:
        return ""

    def ask(self, prompt: str, _check: Callable[[], None]) -> str:
        self.prompts.append(prompt)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeSandbox:
    """Keeps the files and answers every command with the next prepared status."""

    def __init__(self, *codes: int) -> None:
        self.codes, self.files, self.skills, self.commands = list(codes), {}, {}, []

    def __enter__(self) -> FakeSandbox:
        return self

    def __exit__(self, *_exc: object) -> None:
        """Nothing to remove."""

    def put(self, files: dict[str, bytes], folder: str = "/work") -> None:
        (self.files if folder == "/work" else self.skills).update(files)

    def run(self, command: str) -> Run:
        self.commands.append(command)
        return Run(self.codes.pop(0) if len(self.codes) > 1 else self.codes[0], "output")

    def take(self) -> dict[str, bytes]:
        return dict(self.files)


def coder(helper: FakeHelper, box: FakeSandbox, folder: Path, skills: dict | None = None) -> Coder:
    """Connect a coder with the fakes."""
    return Coder(helper, skills or {}, nothing, sandbox=lambda _check: box, workshop=folder)


def test_a_program_that_ran_is_finished(tmp_path: Path) -> None:
    program = coder(FakeHelper(FILE + RUN, FINISHED), FakeSandbox(0), tmp_path).make("print one")
    assert (program.works, program.message, program.rounds) == (True, "It prints one.", 2)
    assert (program.folder / "app.py").read_text(encoding="utf-8") == "print(1)\n"
    assert program.folder.parent == tmp_path


def test_the_models_word_is_not_enough(tmp_path: Path) -> None:
    helper = FakeHelper(FILE + RUN, FINISHED)
    program = coder(helper, FakeSandbox(1), tmp_path).make("print one")
    assert not program.works
    assert "still failed" in program.message
    assert program.rounds == MAX_ROUNDS == len(helper.prompts)
    assert "Not finished" in helper.prompts[2]


def test_a_changed_file_without_a_new_check_is_checked_again(tmp_path: Path) -> None:
    box = FakeSandbox(1, 0)
    changed = FILE.replace("print(1)", "print(2)")
    program = coder(FakeHelper(FILE + RUN, changed, FINISHED), box, tmp_path).make("print two")
    assert program.works
    assert box.commands == ["python app.py", "python app.py"]


def test_the_same_program_again_is_not_run_again(tmp_path: Path) -> None:
    box = FakeSandbox(0)
    helper = FakeHelper(FILE + RUN, FILE + RUN, FINISHED)
    assert coder(helper, box, tmp_path).make("print one").rounds == 3
    assert len(box.commands) == 1
    assert "changed nothing" in helper.prompts[2]


def test_a_helper_that_fails_later_does_not_cost_the_work(tmp_path: Path) -> None:
    program = coder(FakeHelper(FILE + RUN, HelperError("over the limit")), FakeSandbox(0), tmp_path).make("print one")
    assert program.works
    assert "over the limit" in program.message
    with pytest.raises(HelperError):
        coder(FakeHelper(HelperError("not signed in")), FakeSandbox(0), tmp_path).make("print one")


def test_no_program_at_all(tmp_path: Path) -> None:
    with pytest.raises(CoderError, match="no program"):
        coder(FakeHelper("I would rather not."), FakeSandbox(0), tmp_path).make("print one")
    assert list(tmp_path.iterdir()) == []


# --- skills -----------------------------------------------------------------------------------------------------------


def make_skill(root: Path, name: str, extra: dict[str, str] | None = None, text: str = "Do it well.") -> None:
    """Write a skill folder."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: >\n  Helps with\n  {name}.\n---\n{text}", "utf-8"
    )
    for path, content in (extra or {}).items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(content, encoding="utf-8")


def test_skills_are_read_without_secrets_and_hidden_files(tmp_path: Path) -> None:
    extra = {"a.py": "x = 1", ".env": "A=1", "keys.txt": FAKE_KEY, "picture.png": "x", ".git/config.txt": "x"}
    make_skill(tmp_path, "good-style", extra)
    make_skill(tmp_path, "leaky", text=FAKE_KEY)
    make_skill(tmp_path, "poe-model-access")
    (tmp_path / "no-skill").mkdir()
    skills = find_skills((str(tmp_path), str(tmp_path / "missing")))
    assert list(skills) == ["good-style"]
    assert skills["good-style"].description == "Helps with good-style."
    assert set(skills["good-style"].files()) == {"good-style/SKILL.md", "good-style/a.py"}


def test_the_newest_version_of_a_plugin_is_used(tmp_path: Path) -> None:
    make_skill(tmp_path / "1.0" / "skills", "design", text="old")
    make_skill(tmp_path / "1.1" / "skills", "design", text="new")
    assert find_skills((str(tmp_path / "*" / "skills"),))["design"].text().endswith("new")


def test_a_skill_that_the_user_names_is_there_from_the_start(tmp_path: Path) -> None:
    make_skill(tmp_path / "skills", "frontend-design")
    make_skill(tmp_path / "skills", "other")
    skills = find_skills((str(tmp_path / "skills"),))
    assert list(named_skills("a page, use the frontend design skill", skills)) == ["frontend-design"]
    assert named_skills("a frontend design page", skills) == {}
    helper, box = FakeHelper(FILE + RUN, FINISHED), FakeSandbox(0)
    coder(helper, box, tmp_path / "out", skills).make("a page, use the frontend design skill")
    assert "Do it well." in helper.prompts[0]
    assert "frontend-design/SKILL.md" in box.skills


def test_the_model_can_ask_for_a_skill(tmp_path: Path) -> None:
    make_skill(tmp_path / "skills", "style")
    helper, box = FakeHelper("<<<skill style>>><<<end>>>", FILE + RUN, FINISHED), FakeSandbox(0)
    skills = find_skills((str(tmp_path / "skills"),))
    assert coder(helper, box, tmp_path / "out", skills).make("print one").works
    assert "- style: Helps with style." in helper.prompts[0]
    assert "Do it well." in helper.prompts[1]


# --- helpers ----------------------------------------------------------------------------------------------------------


def test_keys_are_recognised() -> None:
    assert holds_secret(f"use {FAKE_KEY} please")
    assert holds_secret("-----BEGIN RSA PRIVATE KEY-----")
    assert not holds_secret("a task about sk-learn and hf_hub")


def test_mimo_events() -> None:
    text = "\n".join(
        [
            "some banner",
            json.dumps({"type": "step_start", "part": {}}),
            json.dumps({"type": "text", "part": {"text": "Hello"}}),
            json.dumps({"type": "text", "part": {"text": " there"}}),
            "[1]",
        ]
    )
    assert read_mimo_events(text) == ("Hello there", 0)
    assert read_mimo_events(json.dumps({"type": "error", "error": {"data": {"statusCode": 401}}})) == ("", 401)
    assert read_mimo_events(json.dumps({"type": "error", "error": {}})) == ("", 1)


def test_mimo_gets_no_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helpers, "_mimo_tool_servers", lambda: ["files"])
    environment = helpers._mimo_environment("xiaomi/mimo-v2.6-flash")
    settings = json.loads(environment["MIMOCODE_CONFIG_CONTENT"])
    assert settings["permission"] == {"*": "deny"}
    assert settings["agent"]["writer"]["tools"] == {"*": False}
    assert settings["mcp"] == {"files": {"enabled": False}}
    assert environment["MIMOCODE_DANGEROUSLY_SKIP_PERMISSIONS"] == ""


def test_a_key_is_refused_before_any_program_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    started = []
    monkeypatch.setattr(helpers, "find_mimo", lambda: ["mimo.exe"])
    monkeypatch.setattr(helpers, "run", lambda *_a, **_k: started.append(1))
    with pytest.raises(HelperError, match="looks like a key"):
        MimoHelper("xiaomi/x").ask(f"my key is {FAKE_KEY}", nothing)
    assert started == []


class FakePoe:
    """Plays Poe: one model with a price, and a prepared answer to chats."""

    def __init__(self, status: int = 200, price: object = "0.000001") -> None:
        self.status, self.price, self.chats = status, price, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.poe.com"
        if request.url.path == "/v1/models":
            pricing = {"prompt": self.price, "completion": self.price}
            return httpx.Response(200, json={"data": [{"id": "Small", "pricing": pricing}]})
        self.chats += 1
        usage = {"prompt_tokens": 1000, "completion_tokens": 1000}
        reply = {"choices": [{"message": {"content": "Hi"}}], "usage": usage}
        return httpx.Response(self.status, json=reply if self.status == 200 else {"error": "x"})


def poe(server: FakePoe, budget: int = 2000, model: str = "small") -> PoeHelper:
    """Return a helper that talks to ``server``."""
    return PoeHelper(model, budget, httpx.MockTransport(server))


@pytest.fixture
def _poe_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POE_API_KEY_PRIMARY", "not-a-real-key")


@pytest.mark.usefixtures("_poe_key")
def test_poe_counts_what_was_spent_and_starts_anew_per_task() -> None:
    server = FakePoe()
    # One answer is expected to cost up to 267 points and then costs 67.
    helper = poe(server, budget=300)
    assert helper.ask("Hello", nothing) == "Hi"
    with pytest.raises(HelperError, match="Poe points, more than"):
        helper.ask("Hello", nothing)
    helper.new_task()
    assert helper.ask("Hello", nothing) == "Hi"
    assert server.chats == 2


@pytest.mark.usefixtures("_poe_key")
@pytest.mark.parametrize(
    ("status", "message"),
    [(402, "points are used up"), (401, "did not accept"), (429, "could not answer"), (529, "could")],
)
def test_poe_is_never_asked_twice(status: int, message: str) -> None:
    server = FakePoe(status)
    with pytest.raises(HelperError, match=message):
        poe(server).ask("Hello", nothing)
    assert server.chats == 1


@pytest.mark.usefixtures("_poe_key")
def test_poe_without_a_known_price_is_not_used() -> None:
    for server, model in ((FakePoe(price=None), "small"), (FakePoe(), "unknown")):
        with pytest.raises(HelperError):
            poe(server, model=model).ask("Hello", nothing)
        assert server.chats == 0


def test_the_poe_key_can_go_nowhere_else() -> None:
    transport = helpers._OnlyPoe()
    for url in ("https://evil.example/v1/models", "http://api.poe.com/v1/models", "https://api.poe.com.evil.example/"):
        with pytest.raises(HelperError, match="not Poe"):
            transport.handle_request(httpx.Request("GET", url))


def test_poe_key_comes_from_the_users_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("POE_API_KEY_PRIMARY", "POE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert helpers.poe_key() == ""
    (tmp_path / ".poe.env").write_text("# mine\nexport POE_API_KEY_PRIMARY='abc'\n", encoding="utf-8")
    assert helpers.poe_key() == "abc"


# --- programs and settings --------------------------------------------------------------------------------------------


def test_programs_are_ended_at_the_deadline_and_on_stop() -> None:
    forever = [sys.executable, "-c", "import time; time.sleep(30)"]
    with pytest.raises(ProcessError, match="did not finish"):
        run(forever, timeout=0.5)

    def stop() -> None:
        raise Stopped

    with pytest.raises(Stopped):
        run(forever, check=stop)
    with pytest.raises(ProcessError, match="could not be started"):
        run(["no-such-program-here"])


def test_programs_get_input_and_return_output() -> None:
    done = run([sys.executable, "-c", "import sys; print(sys.stdin.read()[::-1]); sys.exit(3)"], given=b"abc")
    assert (done.code, done.out.strip()) == (3, b"cba")


def test_nothing_leaves_the_computer_by_default() -> None:
    assert Config().helpers == ()
    assert Config().coder == "local"


@pytest.mark.parametrize(
    "wrong",
    [
        {"coder": "claude"},
        {"helpers": ["somebody"]},
        {"contacts": {"taeko": "not an address"}},
        {"claude_model": "x --dangerously-skip-permissions"},
        {"poe_points": -1},
    ],
)
def test_wrong_settings_are_refused(wrong: dict) -> None:
    with pytest.raises(ValidationError):
        Config(**wrong)
