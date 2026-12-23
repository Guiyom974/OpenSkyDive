"""Tests for CR26: voice for coding agents (Claude Code, Codex) in listed project folders."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox

from openskydive import agents_voice, doctor, language, theme
from openskydive import config as cfg
from openskydive.agents_voice import (
    MAX_OUTPUT_BYTES,
    AgentAnswer,
    AgentPathError,
    AgentRunResult,
    AgentVoiceService,
    AskAgentCommand,
    FlagReport,
    LastAgentCommand,
    SubprocessAgentRunner,
    build_command,
    check_path_inside,
    extract_file_path,
    find_agent_exe,
    probe_flags,
    resolve_project_path,
    summarize_fallback,
    understand,
)
from openskydive.audit import Audit
from openskydive.cli import main as cli_main
from openskydive.cli import parser as cli_parser
from openskydive.config import AgentProject, Config
from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.panels import AgentResultWindow
from openskydive.policy import Policy, Tier
from openskydive.settings_panel import SettingsWindow


def _qt() -> QApplication:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    if app.platformName() == "offscreen":
        QFont.insertSubstitution(theme.TEXT_FONT, "Segoe UI Variable")
    return app


def _write_fake_agent(folder: Path, body: str) -> Path:
    """Write a small Python fake agent script into ``folder`` and return its path."""
    script = folder / "fake_agent.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return script


class _FakeRunner:
    """In-memory runner recording calls without spawning any subprocess."""

    def __init__(
        self,
        *,
        help_text: str = "",
        result: AgentRunResult | None = None,
        on_run: Any = None,
    ) -> None:
        self.help_text = help_text
        self.result = result or AgentRunResult(out="First sentence. Second sentence. Third sentence.", err="", code=0)
        self.on_run = on_run
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        args: list[str],
        *,
        cwd: Path,
        stdin: bytes,
        timeout_s: float,
        max_output_bytes: int,
        check: Any = None,
    ) -> AgentRunResult:
        self.calls.append(
            {
                "args": list(args),
                "cwd": cwd,
                "stdin": stdin,
                "timeout_s": timeout_s,
                "max_output_bytes": max_output_bytes,
            }
        )
        if "--help" in args:
            return AgentRunResult(out=self.help_text, err="", code=0)
        if self.on_run is not None:
            return self.on_run(args, cwd, stdin, timeout_s, max_output_bytes, check)
        return self.result


CLAUDE_HELP = """\
Options:
  -p, --print
  --permission-mode <mode>  (choices: "acceptEdits", "plan")
  --no-session-persistence
  --strict-mcp-config
  --restricted
"""

CODEX_HELP = """\
Usage: codex exec [OPTIONS] [PROMPT]
Options:
  -s, --sandbox <SANDBOX_MODE>  [possible values: read-only, workspace-write]
  -C, --cd <DIR>
      --ephemeral
      --skip-git-repo-check
      --color <COLOR>
"""


# --- 1. Path containment, .. traversal, symlink and junction escapes -------------------------------------------------


def test_resolve_project_path_accepts_existing_directory(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    assert resolve_project_path(str(project)) == project.resolve()


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "relative/path",
        r"\\server\share\repo",
        r"\\?\C:\temp",
        r"\\.\pipe\something",
    ],
)
def test_resolve_project_path_refuses_bad_and_network_paths(bad_path: str) -> None:
    with pytest.raises(AgentPathError):
        resolve_project_path(bad_path)


def test_resolve_project_path_refuses_dotdot_escape(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    outside = tmp_path / "secrets"
    project.mkdir()
    outside.mkdir()
    with pytest.raises(AgentPathError, match=r"\.\.|outside|escape|parent"):
        resolve_project_path(f"{project}/../secrets")


def test_check_path_inside_refuses_dotdot_and_sibling_prefix(tmp_path: Path) -> None:
    root = tmp_path / "bill"
    sibling = tmp_path / "billing"
    root.mkdir()
    sibling.mkdir()
    inside = root / "app.py"
    inside.write_text("x = 1\n", encoding="utf-8")

    assert check_path_inside(inside, root) == inside.resolve()
    with pytest.raises(AgentPathError):
        check_path_inside(root / ".." / "billing" / "secret.py", root)
    with pytest.raises(AgentPathError):
        check_path_inside(sibling / "secret.py", root)


def test_check_path_inside_refuses_windows_junction_escape(tmp_path: Path) -> None:
    """Create a real Windows junction (or symlink fallback) inside project pointing outside and verify refusal."""
    project = tmp_path / "billing"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("do not read", encoding="utf-8")

    link = project / "escape_link"
    created = False
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        created = proc.returncode == 0
    if not created:
        try:
            link.symlink_to(outside, target_is_directory=True)
            created = True
        except OSError:
            pytest.skip("cannot create junction or symlink in this environment")

    try:
        with pytest.raises(AgentPathError, match=r"junction|symlink|reparse|outside|escape"):
            check_path_inside(link / "secret.txt", project)
        with pytest.raises(AgentPathError, match=r"junction|symlink|reparse|outside|escape"):
            resolve_project_path(str(link))
    finally:
        # Unlink the junction/symlink itself without recursively deleting the target.
        if link.exists() or link.is_symlink():
            try:
                link.rmdir()
            except OSError:
                link.unlink(missing_ok=True)


def test_check_path_inside_refuses_file_symlink_escape(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    target = outside / "secret.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")
    link = project / "leak.py"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks require developer mode or elevated rights")
    try:
        with pytest.raises(AgentPathError, match=r"symlink|junction|reparse|outside|escape"):
            check_path_inside(link, project)
    finally:
        link.unlink(missing_ok=True)


# --- 2. Config parsing & round-trip --------------------------------------------------------------------------------


def test_config_agent_projects_accepts_string_and_table_forms_and_saves(tmp_path: Path) -> None:
    billing = tmp_path / "billing"
    portal = tmp_path / "portal"
    billing.mkdir()
    portal.mkdir()

    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        "# User config\n"
        f"agent_timeout_s = 300\n"
        "[agent_projects]\n"
        f'billing = "{billing.as_posix()}"\n'
        f'portal = {{ path = "{portal.as_posix()}", agent_write = true }}\n',
        encoding="utf-8",
    )
    loaded = cfg.load(toml_path)
    assert loaded.agent_timeout_s == 300
    assert loaded.agent_projects["billing"] == AgentProject(path=billing.as_posix(), agent_write=False)
    assert loaded.agent_projects["portal"] == AgentProject(path=portal.as_posix(), agent_write=True)

    saved = cfg.save(
        {
            "agent_projects": {
                "billing": AgentProject(path=billing.as_posix(), agent_write=False),
                "portal": AgentProject(path=portal.as_posix(), agent_write=True),
            },
            "agent_timeout_s": 420,
        },
        path=toml_path,
    )
    assert saved.agent_timeout_s == 420
    assert saved.agent_projects["portal"].agent_write is True
    assert "# User config" in toml_path.read_text(encoding="utf-8")
    assert cfg.load(toml_path) == saved


def test_config_agent_projects_rejects_bad_timeout_and_empty_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Config(agent_timeout_s=5)
    with pytest.raises(ValueError):
        Config(agent_timeout_s=9999)
    with pytest.raises(ValueError):
        Config(agent_projects={"": AgentProject(path="D:/code/billing")})
    with pytest.raises(ValueError):
        Config(agent_projects={"billing": AgentProject(path="")})


# --- 3. Help flag probing & read-only / write command building ------------------------------------------------------


def test_probe_flags_detects_supported_and_missing_flags() -> None:
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    report = probe_flags("claude", Path("claude.exe"), runner)
    assert report.ok is True
    assert report.missing == ()
    assert "--restricted" in report.supported

    bad_runner = _FakeRunner(help_text="Usage: claude [OPTIONS]\n  -p, --print\n")
    bad_report = probe_flags("claude", Path("claude.exe"), bad_runner)
    assert bad_report.ok is False
    assert "--permission-mode" in bad_report.missing

    codex_report = probe_flags("codex", Path("codex.exe"), _FakeRunner(help_text=CODEX_HELP))
    assert codex_report.ok is True
    assert codex_report.missing == ()


def test_build_command_read_only_vs_write(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    claude_flags = FlagReport(
        "claude",
        True,
        (),
        frozenset({"-p", "--permission-mode", "--no-session-persistence", "--strict-mcp-config", "--restricted"}),
    )
    ro_claude = build_command("claude", Path("claude.exe"), project, write=False, flags=claude_flags)
    assert "-p" in ro_claude
    assert "--permission-mode" in ro_claude
    assert ro_claude[ro_claude.index("--permission-mode") + 1] == "plan"
    assert "--restricted" in ro_claude
    assert "--no-session-persistence" in ro_claude
    assert "--strict-mcp-config" in ro_claude

    rw_claude = build_command("claude", Path("claude.exe"), project, write=True, flags=claude_flags)
    assert "--permission-mode" not in rw_claude
    assert "--restricted" not in rw_claude

    codex_flags = FlagReport(
        "codex", True, (), frozenset({"exec", "--sandbox", "--cd", "--ephemeral", "--skip-git-repo-check", "--color"})
    )
    ro_codex = build_command("codex", Path("codex.exe"), project, write=False, flags=codex_flags)
    assert ro_codex[1] == "exec"
    assert ro_codex[ro_codex.index("--sandbox") + 1] == "read-only"
    assert ro_codex[-1] == "-"

    rw_codex = build_command("codex", Path("codex.exe"), project, write=True, flags=codex_flags)
    assert "--sandbox" not in rw_codex


# --- 4. Subprocess runner: real fake agent program, timeout + partial output, 200 KB cap ---------------------------


def test_subprocess_runner_executes_in_project_dir_and_reads_stdin(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import os, sys
        prompt = sys.stdin.read()
        print("CWD=" + os.getcwd())
        print("PROMPT=" + prompt)
        print("Answer line one. Answer line two.")
        """,
    )
    runner = SubprocessAgentRunner()
    res = runner.run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"why do tests fail?",
        timeout_s=10,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.code == 0
    assert res.timed_out is False
    assert res.truncated is False
    assert str(project.resolve()) in res.out
    assert "why do tests fail?" in res.out


def test_subprocess_runner_stops_on_timeout_and_returns_partial_answer(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import sys, time
        print("Partial finding: test_invoice fails on line 42.", flush=True)
        time.sleep(30)
        print("Should never appear.", flush=True)
        """,
    )
    runner = SubprocessAgentRunner()
    started = time.monotonic()
    res = runner.run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"explain failure",
        timeout_s=0.6,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    elapsed = time.monotonic() - started
    assert res.timed_out is True
    assert elapsed < 10.0
    assert "Partial finding: test_invoice fails on line 42." in res.out
    assert "Should never appear." not in res.out


def test_subprocess_runner_caps_output_at_200_kb(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import sys
        chunk = "A" * 1024 + "\\n"
        for _ in range(320):
            sys.stdout.write(chunk)
        sys.stdout.flush()
        """,
    )
    runner = SubprocessAgentRunner()
    res = runner.run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"dump",
        timeout_s=10,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.truncated is True
    assert len(res.out.encode("utf-8")) <= MAX_OUTPUT_BYTES


# --- 5. End-to-end AgentVoiceService: acceptance criteria & safety --------------------------------------------------


def test_service_runs_listed_agent_read_only_and_speaks_two_sentence_summary(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(
            out=(
                "The billing tests fail because the tax rate fixture is outdated. "
                "Update conftest.py to 0.2. There are 14 lines of stack trace."
            ),
            err="",
            code=0,
        ),
    )
    asked_questions: list[str] = []
    summaries_in: list[str] = []

    def may_send(
        agent: str,
        place: str,
        prompt: str,
        has_web_text: bool,
        write: bool,
        project_name: str,
        _picture: object = None,
    ) -> Outcome | None:
        asked_questions.append(f"{agent}|{place}|{has_web_text}|{write}|{project_name}")
        return None

    def summarize(text: str, question: str) -> str:
        summaries_in.append(question)
        return "The tax rate fixture in conftest.py is outdated. Update it from 0.19 to 0.20 to fix the tests."

    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project), agent_write=False)},
        timeout_s=600,
        runner=runner,
        find_exe=lambda agent: Path("claude.exe") if agent == "claude" else None,
        may_send=may_send,
        summarizer=summarize,
    )

    progress: list[str] = []
    outcome, answer = service.ask(
        AskAgentCommand(agent="claude", project="billing", question="why do the tests fail"),
        on_progress=progress.append,
    )
    assert outcome.status == "ok"
    assert answer is not None
    assert answer.write is False
    assert answer.project == "billing"
    assert (
        answer.summary
        == "The tax rate fixture in conftest.py is outdated. Update it from 0.19 to 0.20 to fix the tests."
    )
    assert "14 lines of stack trace" in answer.full_text
    assert progress[0] == "Claude Code is working on billing"
    assert len(asked_questions) == 1
    assert asked_questions[0].startswith("Claude Code|Anthropic|False|False|billing")

    # Verify read-only flags passed on the actual run (second call after --help).
    run_call = [c for c in runner.calls if "--help" not in c["args"]][0]
    assert run_call["cwd"] == project.resolve()
    assert "--permission-mode" in run_call["args"]
    assert run_call["args"][run_call["args"].index("--permission-mode") + 1] == "plan"
    assert "new_console" not in run_call

    # Second use of the same agent does not ask again when there is no web text or write mode.
    outcome2, _ = service.ask(
        AskAgentCommand(agent="claude", project="billing", question="what is main.py"),
    )
    assert outcome2.status == "ok"
    assert len(asked_questions) == 1


def test_service_unlisted_project_starts_nothing(tmp_path: Path) -> None:
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    service = AgentVoiceService(
        projects={},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(
        AskAgentCommand(agent="claude", project="secret", question="why do tests fail"),
    )
    assert outcome.status == "failed"
    assert answer is None
    assert "Settings" in outcome.text
    assert runner.calls == []


def test_service_refuses_when_consent_declined_and_reasks_for_web_text(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    prompts: list[bool] = []

    def decline(_a: str, _p: str, _q: str, web: bool, _w: bool, _proj: str, _picture: object = None) -> Outcome | None:
        prompts.append(web)
        return Outcome("declined", "cancelled", effect=EffectStatus.NOT_DISPATCHED)

    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
        may_send=decline,
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "explain billing"))
    assert outcome.status == "declined"
    assert answer is None
    assert [c for c in runner.calls if "--help" not in c["args"]] == []

    # Now allow first call, then ensure web text triggers a fresh question.
    allow_calls: list[bool] = []

    def allow_then_track(
        _a: str, _p: str, _q: str, web: bool, _w: bool, _proj: str, _picture: object = None
    ) -> Outcome | None:
        allow_calls.append(web)
        return None

    service._may_send = allow_then_track
    ok1, _ = service.ask(AskAgentCommand("claude", "billing", "explain billing"))
    assert ok1.status == "ok"
    assert allow_calls == [False]
    ok2, _ = service.ask(AskAgentCommand("claude", "billing", "check this", has_web_text=True))
    assert ok2.status == "ok"
    assert allow_calls == [False, True]


def test_service_refuses_secret_key_in_prompt(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(
        AskAgentCommand("claude", "billing", "debug sk-1234567890abcdefghijklmnop"),
    )
    assert outcome.status == "failed"
    assert answer is None
    assert "key" in outcome.text.casefold()
    assert runner.calls == []


def test_service_enforces_single_run_at_a_time(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    started = threading.Event()
    release = threading.Event()

    def slow_run(*_args: Any) -> AgentRunResult:
        started.set()
        release.wait(timeout=5)
        return AgentRunResult(out="Done.", err="", code=0)

    runner = _FakeRunner(help_text=CLAUDE_HELP, on_run=slow_run)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    first_result: list[Outcome] = []
    t = threading.Thread(
        target=lambda: first_result.append(service.ask(AskAgentCommand("claude", "billing", "first"))[0])
    )
    t.start()
    assert started.wait(timeout=3)
    try:
        second_outcome, second_answer = service.ask(AskAgentCommand("claude", "billing", "second"))
        assert second_outcome.status == "failed"
        assert second_answer is None
        assert "already running" in second_outcome.text.casefold()
    finally:
        release.set()
        t.join(timeout=5)
    assert first_result[0].status == "ok"


def test_service_timeout_returns_partial_answer_and_reports_it(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(
            out="Partial answer: billing.py catches ValueError too broadly.",
            err="",
            code=-1,
            timed_out=True,
        ),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        timeout_s=10,
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "review billing.py"))
    assert outcome.status == "ok"
    assert answer is not None
    assert answer.timed_out is True
    assert "time limit" in outcome.text.casefold() or "stopped" in outcome.text.casefold()
    assert "Partial answer" in answer.full_text
    assert service.last_answer is answer


def test_service_this_file_only_attaches_path_inside_project(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    outside = tmp_path / "other"
    project.mkdir()
    outside.mkdir()
    inside_file = project / "invoice.py"
    inside_file.write_text("x = 1\n", encoding="utf-8")
    outside_file = outside / "private.txt"
    outside_file.write_text("secret\n", encoding="utf-8")

    runner = _FakeRunner(help_text=CODEX_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("codex.exe"),
    )
    ok_in, _ = service.ask(
        AskAgentCommand("codex", "billing", "explain what this file does", wants_this_file=True),
        front_file=lambda: inside_file,
    )
    assert ok_in.status == "ok"
    in_call = [c for c in runner.calls if "--help" not in c["args"]][0]
    assert str(inside_file.resolve()) in in_call["stdin"].decode("utf-8")

    ok_out, _ = service.ask(
        AskAgentCommand("codex", "billing", "explain what this file does", wants_this_file=True),
        front_file=lambda: outside_file,
    )
    assert ok_out.status == "failed"
    assert "outside" in ok_out.text.casefold() or "inside" in ok_out.text.casefold()
    assert len([c for c in runner.calls if "--help" not in c["args"]]) == 1


def test_service_reports_missing_flags_instead_of_guessing(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(help_text="Usage: claude [OPTIONS]\n  -p, --print\n")
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "hello"))
    assert outcome.status == "failed"
    assert answer is None
    assert "--permission-mode" in outcome.text
    assert [c for c in runner.calls if "--help" not in c["args"]] == []


def test_service_write_mode_uses_normal_flags_headless(tmp_path: Path) -> None:
    """Write mode drops read-only flags only; the run stays headless and never opens a console (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project), agent_write=True)},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "fix the test"))
    assert outcome.status == "ok"
    assert answer is not None and answer.write is True
    run_call = [c for c in runner.calls if "--help" not in c["args"]][0]
    assert "--permission-mode" not in run_call["args"]
    assert "--restricted" not in run_call["args"]
    assert "new_console" not in run_call


# --- 6. Voice commands (EN & FR), fallback summary, front file extraction -------------------------------------------


def test_understand_english_and_french_commands() -> None:
    cmd1 = understand("Ask Claude Code why the tests fail in the billing project.")
    assert cmd1 == AskAgentCommand(
        agent="claude", project="billing", question="why the tests fail", wants_this_file=False
    )

    cmd2 = understand("Have Codex explain what this file does")
    assert cmd2 == AskAgentCommand(
        agent="codex", project="", question="explain what this file does", wants_this_file=True
    )

    cmd3 = understand("What did Claude Code say?")
    assert cmd3 == LastAgentCommand(kind="summary", agent="claude")

    cmd4 = understand("Show me the full answer.")
    assert cmd4 == LastAgentCommand(kind="full", agent="")

    fr1 = language.to_english("Demande à Claude Code pourquoi les tests échouent dans le projet billing")
    assert fr1 is not None and fr1.code == "fr"
    assert understand(fr1.text) == AskAgentCommand(
        agent="claude", project="billing", question="pourquoi les tests échouent", wants_this_file=False
    )

    fr2 = language.to_english("Demande à Codex d'expliquer ce fichier dans le projet billing")
    assert fr2 is not None and fr2.code == "fr"
    parsed_fr2 = understand(fr2.text)
    assert isinstance(parsed_fr2, AskAgentCommand)
    assert parsed_fr2.agent == "codex"
    assert parsed_fr2.project == "billing"
    assert parsed_fr2.wants_this_file is True

    fr3 = language.to_english("Qu'a dit Claude Code ?")
    assert fr3 is not None and understand(fr3.text) == LastAgentCommand(kind="summary", agent="claude")

    fr4 = language.to_english("Montre-moi la réponse complète")
    assert fr4 is not None and understand(fr4.text) == LastAgentCommand(kind="full", agent="")


def test_understand_ignores_ordinary_requests() -> None:
    assert understand("open Notepad") is None
    assert understand("scroll down") is None
    assert understand("what did Marek say in Outlook") is None


def test_extract_file_path_from_editor_title(tmp_path: Path) -> None:
    f = tmp_path / "billing.py"
    f.write_text("pass\n", encoding="utf-8")
    assert extract_file_path(f"{f} - Visual Studio Code") == f
    assert extract_file_path("Untitled - Notepad") is None


def test_summarize_fallback_keeps_two_sentences() -> None:
    text = "First sentence here. Second sentence follows! Third sentence is extra."
    assert summarize_fallback(text) == "First sentence here. Second sentence follows!"
    assert summarize_fallback("") == "The agent returned no text."


# --- 7. Policy, Audit, Doctor & CLI ---------------------------------------------------------------------------------


def test_policy_ask_coding_agent_tiers() -> None:
    pol = Policy("ask claude code about billing")
    v_first = pol.ask_coding_agent("Claude Code", "Anthropic", "billing", "why tests fail")
    assert v_first.tier == Tier.ASK_STRICT
    assert "Claude Code" in v_first.question and "Anthropic" in v_first.question

    v_again = pol.ask_coding_agent("Claude Code", "Anthropic", "billing", "why tests fail", already_consented=True)
    assert v_again.tier == Tier.RUN

    v_web = pol.ask_coding_agent(
        "Claude Code", "Anthropic", "billing", "why tests fail", already_consented=True, has_web_text=True
    )
    assert v_web.tier == Tier.ASK_STRICT

    v_write = pol.ask_coding_agent("Claude Code", "Anthropic", "billing", "fix it", already_consented=True, write=True)
    assert v_write.tier == Tier.ASK_STRICT

    mcp_pol = Policy("ask claude code about billing", origin="other-agent")
    assert (
        mcp_pol.ask_coding_agent("Claude Code", "Anthropic", "billing", "hi", already_consented=True).tier
        == Tier.REFUSE
    )


def test_doctor_check_coding_agents_reports_ok_note_and_problem(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()

    empty_findings = list(doctor.check_coding_agents(Config()))
    assert empty_findings[0].level == "note"

    cfg_ok = Config(agent_projects={"billing": AgentProject(path=str(project), agent_write=True)})
    findings = list(
        doctor.check_coding_agents(
            cfg_ok,
            find_exe=lambda a: Path(f"{a}.exe") if a == "claude" else None,
            runner=_FakeRunner(help_text=CLAUDE_HELP),
        )
    )
    texts = "\n".join(f.text for f in findings)
    assert "billing" in texts
    assert "write allowed" in texts
    assert any(f.subject == "Coding agent claude" and f.level == "ok" for f in findings)

    cfg_bad = Config(agent_projects={"missing": AgentProject(path=str(tmp_path / "nope"))})
    bad_findings = list(doctor.check_coding_agents(cfg_bad, find_exe=lambda _a: None))
    assert any(f.level == "problem" and "missing" in f.text for f in bad_findings)


def test_cli_agents_lists_projects(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'[agent_projects]\nbilling = "{project.as_posix()}"\n', encoding="utf-8")
    monkeypatch.setattr("openskydive.cli.CONFIG_PATH", config_file, raising=False)
    monkeypatch.setattr("openskydive.cli.load", lambda: cfg.load(config_file))
    parsed = cli_parser().parse_args(["agents"])
    assert parsed.command == "agents"
    code = cli_main(["agents"])
    out = capsys.readouterr().out
    assert code == 0
    assert "billing" in out
    assert "read-only" in out


def test_audit_omits_agent_full_answer_body(tmp_path: Path) -> None:
    audit = Audit(tmp_path / "logs")
    audit.begin("ask claude code about billing")
    ans = AgentAnswer(
        agent="claude",
        agent_title="Claude Code",
        project="billing",
        question="why fail",
        summary="One line summary.",
        full_text="SECRET_FULL_BODY_LINE_THAT_MUST_NOT_APPEAR_IN_AUDIT",
        write=False,
        elapsed_s=1.2,
    )
    audit.note_agent_run(ans)
    raw = next((tmp_path / "logs").glob("*.jsonl")).read_text(encoding="utf-8")
    assert "Claude Code" in raw or "claude" in raw
    assert "billing" in raw
    assert "SECRET_FULL_BODY_LINE_THAT_MUST_NOT_APPEAR_IN_AUDIT" not in raw


# --- 8. UI: AgentResultWindow & SettingsWindow coding agent projects ------------------------------------------------


def test_check_path_inside_refuses_reparse_point_junction_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify junction/reparse-point refusal even in sandboxes that disallow ``mklink /J``."""
    project = tmp_path / "billing"
    project.mkdir()
    junction_child = project / "linked_dir"
    junction_child.mkdir()
    target = junction_child / "secret.py"
    target.write_text("SECRET = 1\n", encoding="utf-8")

    real_check = agents_voice._is_reparse_or_link

    def fake_reparse(path: Path) -> bool:
        if path.name == "linked_dir":
            return True
        return real_check(path)

    monkeypatch.setattr(agents_voice, "_is_reparse_or_link", fake_reparse)
    with pytest.raises(AgentPathError, match=r"symlink|junction"):
        check_path_inside(target, project)
    with pytest.raises(AgentPathError, match=r"symlink|junction"):
        resolve_project_path(str(junction_child))


def test_agent_result_window_plain_text_copy_and_escape() -> None:
    qt = _qt()
    ans = AgentAnswer(
        agent="claude",
        agent_title="Claude Code",
        project="billing",
        question="why tests fail",
        summary="The tax fixture is stale. Update it to 0.20.",
        full_text="<script>alert(1)</script>\nFull plain answer line.",
        write=False,
        elapsed_s=4.5,
        timed_out=True,
        truncated=True,
    )
    win = AgentResultWindow(theme.NIGHT, ans)
    win.show()
    qt.processEvents()
    try:
        assert "Claude Code" in win.windowTitle()
        assert "billing" in win.header_label.text()
        assert "Read-only" in win.mode_badge.text()
        assert "Timed out" in win.status_label.text()
        assert "size limit" in win.status_label.text()
        assert "<script>alert(1)</script>" in win.body.toPlainText()
        assert win.copy_button.height() >= 24
        assert win.close_button.height() >= 24
        # Esc hides the window cleanly.
        QTest.keyClick(win, Qt.Key.Key_Escape)
        qt.processEvents()
        assert not win.isVisible()
    finally:
        win.close()


def test_settings_window_edits_and_saves_agent_projects(tmp_path: Path) -> None:
    qt = _qt()
    project = tmp_path / "billing"
    project.mkdir()
    cfg_path = tmp_path / "config.toml"
    win = SettingsWindow(
        theme.DAY,
        Config(agent_projects={"billing": AgentProject(path=str(project), agent_write=False)}, agent_timeout_s=300),
        config_path=cfg_path,
        marker_path=tmp_path / "setup-done",
    )
    try:
        win.select_section("helpers")
        qt.processEvents()
        assert win.agent_projects_table.rowCount() == 1
        assert win.agent_projects_table.item(0, 0).text() == "billing"
        assert win.agent_timeout_spin.value() == 300
        # Toggle write checkbox on billing and save.
        write_box = win.agent_projects_table.cellWidget(0, 2)
        assert isinstance(write_box, QCheckBox)
        write_box.setChecked(True)
        win.agent_timeout_spin.setValue(450)
        win._save()
        loaded = cfg.load(cfg_path)
        assert loaded.agent_projects["billing"].agent_write is True
        assert loaded.agent_timeout_s == 450
    finally:
        win.close()


def test_session_coding_agent_flow_consent_summary_and_full_answer(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from openskydive.session import Session

    project = tmp_path / "billing"
    project.mkdir()
    guard = SimpleNamespace(check_running=lambda: None, clear_stop=lambda *_a: None, stops=0)
    cfg_obj = Config(agent_projects={"billing": AgentProject(path=str(project), agent_write=False)})
    sess = Session(cfg_obj, guard)  # type: ignore[arg-type] - test fake
    sess.coding_agents = AgentVoiceService(
        projects=cfg_obj.agent_projects,
        runner=_FakeRunner(
            help_text=CLAUDE_HELP,
            result=AgentRunResult(
                out="Invoice rounding uses float instead of Decimal. Switch to Decimal for exact totals. Extra line.",
                err="",
                code=0,
            ),
        ),
        find_exe=lambda _a: Path("claude.exe"),
    )
    opened: list[AgentAnswer] = []
    sess.on_agent_result = opened.append
    questions: list[Question] = []

    class FakeUI:
        def __init__(self, answer: bool) -> None:
            self.answer = answer

        def confirm(self, q: Question) -> bool:
            questions.append(q)
            return self.answer

    # First ask is declined -> nothing runs, no answer stored.
    res_declined = sess._coding_agent(
        "Ask Claude Code why tests fail in the billing project", FakeUI(False), lambda _m: None
    )
    assert res_declined is not None and res_declined.end == "fail"
    assert len(questions) == 1 and questions[0].strict is True
    assert "Claude Code" in questions[0].text and "Anthropic" in questions[0].text
    assert sess.coding_agents.last_answer is None

    # Approved ask -> runs read-only, speaks summary, remembers answer.
    progress: list[str] = []
    res_ok = sess._coding_agent("Ask Claude Code why tests fail in the billing project", FakeUI(True), progress.append)
    assert res_ok is not None and res_ok.end == "done"
    assert progress[0] == "Claude Code is working on billing"
    assert "Invoice rounding" in res_ok.message
    assert sess.coding_agents.last_answer is not None

    # Follow-up: summary & full answer.
    res_sum = sess._coding_agent("What did Claude Code say?", FakeUI(True), lambda _m: None)
    assert res_sum is not None and res_sum.end == "done"
    assert "Invoice rounding" in res_sum.message

    res_full = sess._coding_agent("Show me the full answer.", FakeUI(True), lambda _m: None)
    assert res_full is not None and res_full.end == "done"
    assert len(opened) == 1 and "Extra line." in opened[0].full_text


# --- 9. Review-fix round: stop/guard results, origin, secret mask, project inference, runner cleanup -----------------


class _AskUI:
    """Interface fake that records questions and answers every confirmation with one fixed answer."""

    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.questions: list[Question] = []

    def confirm(self, question: Question) -> bool:
        self.questions.append(question)
        return self.answer


def _agent_session(tmp_path: Path, runner: _FakeRunner, *, agent: str = "claude") -> Any:
    """Build a Session with a fake guard and a coding-agent service backed by ``runner``."""
    from types import SimpleNamespace

    from openskydive.session import Session

    project = tmp_path / "billing"
    project.mkdir()
    guard = SimpleNamespace(check_running=lambda: None, clear_stop=lambda *_a: None, stops=0)
    cfg_obj = Config(agent_projects={"billing": AgentProject(path=str(project))})
    sess = Session(cfg_obj, guard)  # type: ignore[arg-type] - test fake
    sess.coding_agents = AgentVoiceService(
        projects=cfg_obj.agent_projects,
        runner=runner,
        find_exe=lambda _a: Path(f"{agent}.exe"),
    )
    return sess


def test_session_coding_agent_user_stop_returns_stopped_result(tmp_path: Path) -> None:
    """A user stop while a coding agent runs ends the task cleanly, not as an internal error (CR26 review)."""
    from types import SimpleNamespace

    from openskydive.guard import Stopped

    def raise_stopped() -> None:
        raise Stopped("stopped by the user")

    def run_until_check(args: Any, cwd: Any, stdin: Any, timeout_s: Any, max_bytes: Any, check: Any) -> AgentRunResult:
        if check is not None:
            check()
        return AgentRunResult(out="Partial answer before the stop.", err="", code=0)

    runner = _FakeRunner(help_text=CLAUDE_HELP)
    runner.on_run = run_until_check
    sess = _agent_session(tmp_path, runner)
    sess.guard = SimpleNamespace(check_running=raise_stopped, clear_stop=lambda *_a: None, stops=0)
    res = sess._coding_agent("Ask Claude Code why tests fail in the billing project", _AskUI(True), lambda _m: None)
    assert res is not None
    assert res.end == "stopped"
    assert res.message == "Stopped."
    assert sess.coding_agents.last_answer is None


def test_session_coding_agent_guard_dead_returns_fail_result(tmp_path: Path) -> None:
    """A dead input guard while a coding agent runs ends the task as a spoken failure, not a traceback (CR26 review)."""
    from types import SimpleNamespace

    from openskydive.guard import GuardDead

    def raise_dead() -> None:
        raise GuardDead("the input guard stopped working, so I will not touch the mouse or keyboard")

    def run_until_check(args: Any, cwd: Any, stdin: Any, timeout_s: Any, max_bytes: Any, check: Any) -> AgentRunResult:
        if check is not None:
            check()
        return AgentRunResult(out="", err="", code=0)

    runner = _FakeRunner(help_text=CLAUDE_HELP)
    runner.on_run = run_until_check
    sess = _agent_session(tmp_path, runner)
    sess.guard = SimpleNamespace(check_running=raise_dead, clear_stop=lambda *_a: None, stops=0)
    res = sess._coding_agent("Ask Claude Code why tests fail in the billing project", _AskUI(True), lambda _m: None)
    assert res is not None
    assert res.end == "fail"
    assert "I had to stop" in res.message
    assert sess.coding_agents.last_answer is None


def test_session_coding_agent_refuses_non_user_origin(tmp_path: Path) -> None:
    """A request not from the user is refused at the call site; nothing is probed or run (CR26 review)."""
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    sess = _agent_session(tmp_path, runner)
    sess._request_origin = "mcp:other-agent"
    ui = _AskUI(True)
    res = sess._coding_agent("Ask Claude Code why tests fail in the billing project", ui, lambda _m: None)
    assert res is not None and res.end == "fail"
    assert "only you" in res.message.casefold()
    assert ui.questions == []
    assert runner.calls == []


def test_session_front_file_excludes_own_process_by_real_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The foreground lookup excludes OpenSkyDive's own windows by the real current PID (CR26 review)."""
    runner = _FakeRunner(help_text=CODEX_HELP)
    sess = _agent_session(tmp_path, runner, agent="codex")
    seen: dict[str, frozenset[int]] = {}

    def fake_foreground(own_pids: frozenset[int]) -> int:
        seen["own"] = own_pids
        return 0

    monkeypatch.setattr("openskydive.session.windows.foreground", fake_foreground)
    res = sess._coding_agent("Have Codex explain what this file does", _AskUI(True), lambda _m: None)
    assert res is not None and res.end == "fail"
    assert "which file" in res.message.casefold()
    assert seen["own"] == frozenset({os.getpid()})


@pytest.mark.parametrize(
    "prompt",
    [
        "summarize this bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.AbCdEf123456",
        "call the api with authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "set header authorization = Basic dXNlcjpwYXNzd29yZA==",
    ],
)
def test_service_refuses_prompt_that_redaction_would_mask(tmp_path: Path, prompt: str) -> None:
    """Prompts that redact.mask would rewrite (bearer/JWT, header and scheme credentials) are never sent (CR26)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(help_text=CLAUDE_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", prompt))
    assert outcome.status == "failed"
    assert answer is None
    assert "key" in outcome.text.casefold()
    assert runner.calls == []


def test_resolve_project_path_refuses_network_target_after_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mapped/subst project that resolves to a UNC path is refused, not silently accepted (CR26 review)."""
    project = tmp_path / "billing"
    project.mkdir()
    monkeypatch.setattr(agents_voice.os.path, "realpath", lambda _p: Path("//fileserver/share/billing"))
    monkeypatch.setattr(agents_voice.Path, "is_dir", lambda _self: True)
    with pytest.raises(AgentPathError, match="network"):
        resolve_project_path(str(project))


def test_subprocess_runner_caps_stderr_and_marks_truncated(tmp_path: Path) -> None:
    """A flood on stderr stops the run and is marked as truncated like stdout (CR26 review)."""
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import sys
        sys.stderr.write("E" * 70000)
        sys.stderr.flush()
        print("ok")
        """,
    )
    res = SubprocessAgentRunner().run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"go",
        timeout_s=10,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.code == 0
    assert res.truncated is True
    assert len(res.err.encode("utf-8")) <= 65536


def test_kill_tree_reenumerates_descendants_after_first_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process-tree kill re-enumerates descendants after the first pass instead of enumerating once (CR26)."""
    import psutil

    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import time
        print("working", flush=True)
        time.sleep(30)
        """,
    )
    counted = {"enumerations": 0}
    real_process = psutil.Process

    class CountingProcess(real_process):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            counted["enumerations"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(psutil, "Process", CountingProcess)
    res = SubprocessAgentRunner().run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"go",
        timeout_s=0.5,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.timed_out is True
    assert counted["enumerations"] >= 2


def test_subprocess_runner_kills_spawned_grandchild_on_timeout(tmp_path: Path) -> None:
    """A grandchild spawned by the agent process does not outlive the run (CR26 review)."""
    import psutil

    project = tmp_path / "billing"
    project.mkdir()
    pidfile = tmp_path / "grandchild.pid"
    script = _write_fake_agent(
        tmp_path,
        f"""\
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        with open(r"{pidfile.as_posix()}", "w", encoding="utf-8") as handle:
            handle.write(str(child.pid))
        print("grandchild started", flush=True)
        time.sleep(30)
        """,
    )
    res = SubprocessAgentRunner().run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"go",
        timeout_s=2.0,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.timed_out is True
    grandchild = int(pidfile.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and psutil.pid_exists(grandchild):
        time.sleep(0.1)
    assert not psutil.pid_exists(grandchild)


def test_find_codex_exe_supports_nested_and_hoisted_layouts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both the nested and the hoisted npm layout of the Codex native binary are found (CR26 review)."""
    nested_base = (
        tmp_path
        / "npm"
        / "node_modules"
        / "@openai"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "codex"
    )
    hoisted_base = (
        tmp_path
        / "npm"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "codex"
    )
    monkeypatch.delenv("CODEX_CLI", raising=False)
    monkeypatch.setattr(agents_voice.shutil, "which", lambda _name: str(tmp_path / "npm" / "codex.cmd"))
    assert find_agent_exe("codex") is None
    nested = nested_base / "codex.exe"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(b"MZ")
    assert find_agent_exe("codex") == nested
    nested.unlink()
    hoisted = hoisted_base / "codex.exe"
    hoisted.parent.mkdir(parents=True)
    hoisted.write_bytes(b"MZ")
    assert find_agent_exe("codex") == hoisted


def test_service_surfaces_nonzero_exit_with_stderr_only_as_error(tmp_path: Path) -> None:
    """A nonzero exit whose only output is stderr is reported as a failure, not spoken as an answer (CR26 review)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="", err="Error: the model server refused the connection", code=1),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "why do tests fail"))
    assert outcome.status == "failed"
    assert answer is None
    assert "refused the connection" in outcome.text
    assert service.last_answer is None


def test_service_stderr_flood_with_nonzero_exit_is_not_spoken_as_answer(tmp_path: Path) -> None:
    """A drained stderr flood on a failed run with no stdout answer is a failure, never spoken (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="", err="E" * 70_000, code=1, truncated=True),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "why do tests fail"))
    assert outcome.status == "failed"
    assert answer is None
    assert "failed" in outcome.text.casefold()
    assert service.last_answer is None


def test_service_nonzero_exit_with_stdout_answer_still_spoken(tmp_path: Path) -> None:
    """A nonzero exit that still returned an answer on stdout keeps the existing spoken-answer behavior."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="The fix is on line 12. Apply it and rerun.", err="", code=3),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "fix the test"))
    assert outcome.status == "ok"
    assert answer is not None and "line 12" in answer.full_text


def test_service_infers_listed_project_containing_active_file(tmp_path: Path) -> None:
    """With no spoken project, the listed project that contains the active file is used (CR26 review)."""
    billing = tmp_path / "billing"
    other = tmp_path / "other"
    billing.mkdir()
    other.mkdir()
    active = billing / "invoice.py"
    active.write_text("x = 1\n", encoding="utf-8")
    runner = _FakeRunner(help_text=CODEX_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(billing)), "other": AgentProject(path=str(other))},
        runner=runner,
        find_exe=lambda _agent: Path("codex.exe"),
    )
    outcome, answer = service.ask(
        AskAgentCommand("codex", "", "explain what this file does", wants_this_file=True),
        front_file=lambda: active,
    )
    assert outcome.status == "ok"
    assert answer is not None and answer.project == "billing"
    run_call = [c for c in runner.calls if "--help" not in c["args"]][0]
    assert run_call["cwd"] == billing.resolve()
    assert str(active.resolve()) in run_call["stdin"].decode("utf-8")


def test_service_refuses_when_no_listed_project_contains_active_file(tmp_path: Path) -> None:
    """With no spoken project and no unique listed project containing the file, nothing runs (CR26 review)."""
    loose = tmp_path / "loose"
    billing = tmp_path / "billing"
    other = tmp_path / "other"
    loose.mkdir()
    billing.mkdir()
    other.mkdir()
    active = loose / "notes.txt"
    active.write_text("x = 1\n", encoding="utf-8")
    runner = _FakeRunner(help_text=CODEX_HELP)
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(billing)), "other": AgentProject(path=str(other))},
        runner=runner,
        find_exe=lambda _agent: Path("codex.exe"),
    )
    outcome, answer = service.ask(
        AskAgentCommand("codex", "", "explain what this file does", wants_this_file=True),
        front_file=lambda: active,
    )
    assert outcome.status == "failed"
    assert answer is None
    assert "which listed project" in outcome.text.casefold()
    assert runner.calls == []


def test_understand_natural_project_head_form() -> None:
    """The natural head form "ask <agent> in the <project> project, <question>" is understood (CR26 review)."""
    cmd = understand("Ask Claude Code in the billing project, why do the tests fail?")
    assert isinstance(cmd, AskAgentCommand)
    assert cmd.agent == "claude"
    assert cmd.project == "billing"
    assert cmd.question == "why do the tests fail"
    cmd2 = understand("Have Codex in the billing project: list the failing tests")
    assert isinstance(cmd2, AskAgentCommand)
    assert cmd2.agent == "codex"
    assert cmd2.project == "billing"
    assert cmd2.question == "list the failing tests"


def test_cli_agents_reports_installed_cli_availability(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``openskydive agents`` lists installed CLI availability through native discovery, running nothing (CR26)."""
    from openskydive.cli import _agents

    del tmp_path
    exes: dict[str, Path | None] = {"claude": Path("C:/tools/claude.exe"), "codex": None}
    code = _agents(Config(), find_exe=lambda a: exes.get(a))
    out = capsys.readouterr().out
    assert code == 0
    assert "Claude Code" in out and "claude.exe" in out
    assert "Codex" in out and "not installed" in out


def test_french_replies_cover_coding_agent_strings() -> None:
    """Fixed CR26 user-facing strings have French replies; dynamic proper names pass through (CR26 review)."""
    fixed = (
        "The prompt looks like it contains a key, so I did not send it.",
        "The prompt is too long to send to the coding agent.",
        "I could not tell which file is open in front.",
        "I could not tell which listed project contains the open file; say its name.",
        "Okay, I left it.",
    )
    for message in fixed:
        assert language.reply(message, "fr") != message, message
    templated = (
        ("Claude Code has not answered yet.", "Claude Code"),
        ("Say which project to use with Codex, or add one in Settings.", "Codex"),
        ('Project "billing" is not listed. Add it under [agent_projects] in Settings.', "billing"),
        ("Codex is not installed as a native executable.", "Codex"),
        ('Project "billing" cannot be used: project folder does not exist.', "billing"),
    )
    for message, proper in templated:
        translated = language.reply(message, "fr")
        assert translated != message, message
        assert proper in translated, message


def test_settings_window_rejects_duplicate_agent_project_names(tmp_path: Path) -> None:
    """Duplicate spoken project names that differ only in case are refused with a visible error (CR26 review)."""
    qt = _qt()
    project = tmp_path / "billing"
    project.mkdir()
    cfg_path = tmp_path / "config.toml"
    win = SettingsWindow(
        theme.DAY,
        Config(agent_projects={"billing": AgentProject(path=str(project))}),
        config_path=cfg_path,
        marker_path=tmp_path / "setup-done",
    )
    try:
        win.select_section("helpers")
        qt.processEvents()
        win._add_agent_project_row("Billing", str(project), False)
        win._save()
        assert "already" in win.status_label.text().casefold()
        assert not cfg_path.exists()
    finally:
        win.close()


def test_subprocess_runner_keeps_running_when_stderr_floods(tmp_path: Path) -> None:
    """A chatty stderr never aborts a healthy run: the answer continues and stderr stays capped (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        import sys, time
        sys.stderr.write("E" * 70000)
        sys.stderr.flush()
        print("still working", flush=True)
        time.sleep(0.5)
        print("Final answer line one. Final answer line two.", flush=True)
        """,
    )
    res = SubprocessAgentRunner().run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"go",
        timeout_s=10,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.code == 0
    assert res.timed_out is False
    assert "still working" in res.out
    assert "Final answer line one." in res.out
    assert res.truncated is True
    assert len(res.err.encode("utf-8")) <= 65536


def test_subprocess_runner_never_creates_a_console(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run is headless with redirected handles, so Popen never asks for a new console (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    script = _write_fake_agent(
        tmp_path,
        """\
        print("ok")
        """,
    )
    captured: dict[str, int] = {}
    real_popen = agents_voice.subprocess.Popen

    def popen(*args: Any, **kwargs: Any) -> Any:
        captured["creationflags"] = kwargs.get("creationflags", 0)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(agents_voice.subprocess, "Popen", popen)
    res = SubprocessAgentRunner().run(
        [sys.executable, str(script)],
        cwd=project,
        stdin=b"go",
        timeout_s=10,
        max_output_bytes=MAX_OUTPUT_BYTES,
    )
    assert res.code == 0
    assert captured["creationflags"] == subprocess.CREATE_NO_WINDOW


def test_service_truncation_note_is_truthful_about_output(tmp_path: Path) -> None:
    """The truncation note says the output was cut at the size limit, not that the answer hit 200 KB (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="Answer one. Answer two.", err="", code=0, truncated=True),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    outcome, answer = service.ask(AskAgentCommand("claude", "billing", "why do tests fail"))
    assert outcome.status == "ok"
    assert answer is not None and answer.truncated is True
    assert "size limit" in outcome.text.casefold()
    assert "200 KB" not in outcome.text


def test_service_translates_agent_notes_and_progress_in_french(tmp_path: Path) -> None:
    """With a French request, the timeout note and the progress line are translated piece by piece (CR26 review 2)."""
    project = tmp_path / "billing"
    project.mkdir()
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="Partial answer before the limit.", err="", code=0, timed_out=True),
    )
    service = AgentVoiceService(
        projects={"billing": AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
    )
    progress: list[str] = []
    outcome, answer = service.ask(
        AskAgentCommand("claude", "billing", "pourquoi les tests échouent"),
        on_progress=progress.append,
        lang="fr",
    )
    assert outcome.status == "ok"
    assert answer is not None and answer.timed_out is True
    assert progress and progress[0] == "Claude Code travaille sur billing"
    assert "limite de temps" in outcome.text
    assert "Claude Code" in outcome.text

    outcome_en, _ = service.ask(
        AskAgentCommand("claude", "billing", "why do tests fail"),
        on_progress=progress.append,
    )
    assert outcome_en.status == "ok"
    assert progress[-1] == "Claude Code is working on billing"
    assert "time limit" in outcome_en.text.casefold()


def test_session_coding_agent_passes_request_language_to_notes(tmp_path: Path) -> None:
    """A French request reaches the coding-agent notes, so the spoken pieces are French (CR26 review 2)."""
    runner = _FakeRunner(
        help_text=CLAUDE_HELP,
        result=AgentRunResult(out="Partial answer before the limit.", err="", code=0, timed_out=True),
    )
    sess = _agent_session(tmp_path, runner)
    sess._request_lang = "fr"
    progress: list[str] = []
    res = sess._coding_agent("Ask Claude Code why tests fail in the billing project", _AskUI(True), progress.append)
    assert res is not None and res.end == "done"
    assert progress and progress[0] == "Claude Code travaille sur billing"
    assert "limite de temps" in res.message
