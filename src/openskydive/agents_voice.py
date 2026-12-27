"""Voice for coding agents: Claude Code and Codex in user-listed project folders (CR26).

OpenSkyDive acts as the voice, the queue, the safety gate and the private result viewer for coding agents that the
owner has installed and listed in ``[agent_projects]``. By default every run is read-only (``--permission-mode plan``
and ``--restricted`` for Claude Code, ``--sandbox read-only`` for Codex). Per-project ``agent_write = true`` drops the
read-only restrictions, but the run stays headless (prompt over stdin, output captured): writes happen only where the
agent's own headless configuration already allows them, and no interactive permission prompt is shown.

All OS- and process-specific work (finding executables, probing ``--help``, running subprocesses, reading the active
editor's file path) sits behind small injectable interfaces so unit tests run cleanly with fakes.

Entry points: :class:`AgentVoiceService`, :class:`SubprocessAgentRunner`, :func:`understand`,
:func:`resolve_project_path`, :func:`check_path_inside`, :func:`probe_flags`, :func:`build_command`.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import psutil

from openskydive import language
from openskydive.config import AgentProject
from openskydive.desktop import EffectStatus, Outcome
from openskydive.helpers import holds_secret
from openskydive.redact import mask
from openskydive.state import clean

log = logging.getLogger(__name__)

AgentId = Literal["claude", "codex"]

SUPPORTED_AGENTS: tuple[AgentId, ...] = ("claude", "codex")
AGENT_TITLES: dict[AgentId, str] = {"claude": "Claude Code", "codex": "Codex"}
AGENT_PLACES: dict[AgentId, str] = {"claude": "Anthropic", "codex": "OpenAI"}

DEFAULT_TIMEOUT_S = 600
MAX_OUTPUT_BYTES = 200 * 1024
MAX_STDERR_BYTES = 65_536
MAX_PROMPT_CHARS = 120_000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

# Required CLI flags verified against each agent's ``--help`` output before running (never guessed).
_REQUIRED_FLAGS: dict[AgentId, dict[str, tuple[str, ...]]] = {
    "claude": {
        "always": ("-p",),
        "read_only": ("--permission-mode",),
    },
    "codex": {
        "always": ("exec", "--cd"),
        "read_only": ("--sandbox",),
    },
}
_OPTIONAL_FLAGS: dict[AgentId, tuple[str, ...]] = {
    "claude": ("--no-session-persistence", "--strict-mcp-config", "--restricted"),
    "codex": ("--ephemeral", "--skip-git-repo-check", "--color"),
}

_AGENT_ALIAS = re.compile(r"\b(?:claude(?:\s+code)?|codex)\b", re.IGNORECASE)
_ASK_PATTERN = re.compile(
    r"^(?:please\s+)?(?:ask|have|tell|get)\s+(?P<agent>claude(?:\s+code)?|codex)\s+(?:to\s+)?(?P<body>.+?)[.!?]*$",
    re.IGNORECASE,
)
_IN_PROJECT_TAIL = re.compile(
    r"^(?P<q>.+?)\s+(?:in|on|for|inside)\s+(?:the\s+)?"
    r"(?P<proj>[A-Za-z0-9_.\- ]+?)\s+(?:project|repo|repository|folder)$",
    re.IGNORECASE,
)
_IN_PROJECT_HEAD = re.compile(
    r"^(?:in|on|for|inside)\s+(?:the\s+)?(?:project|repo|repository|folder)\s+(?P<proj>[A-Za-z0-9_.\-]+)[,:]?\s+(?P<q>.+)$",
    re.IGNORECASE,
)
# The natural head form with the project before the question: "in the billing project, why do the tests fail".
_PROJECT_HEAD_BEFORE_QUESTION = re.compile(
    r"^(?:in|on|for|inside)\s+(?:the\s+)?(?P<proj>[A-Za-z0-9_.\- ]+?)\s+"
    r"(?:project|repo|repository|folder)\s*[,:]?\s+(?P<q>.+)$",
    re.IGNORECASE,
)
_PROJECT_AFTER_IN = re.compile(
    r"^(?P<q>.+?)\s+(?:in|on|for)\s+(?:project|repo|repository|folder)\s+(?P<proj>[A-Za-z0-9_.\-]+)$",
    re.IGNORECASE,
)
_LAST_SUMMARY = re.compile(
    r"^(?:what did|what has)\s+(?P<agent>claude(?:\s+code)?|codex|the (?:coding )?agent)\s+say\??$",
    re.IGNORECASE,
)
_LAST_FULL = re.compile(
    r"^(?:show(?: me)?|open|display|read)\s+(?:the\s+)?full\s+(?:answer|reply|response|output)"
    r"(?:\s+from\s+(?P<agent>claude(?:\s+code)?|codex))?[.!?]*$",
    re.IGNORECASE,
)
_THIS_FILE = re.compile(r"\b(?:this file|the open file|the current file)\b", re.IGNORECASE)
_DRIVE_PATH = re.compile(r"([A-Za-z]:[\\/][^\"<>|\r\n*?]+)")
_NETWORK_PREFIXES = ("\\\\", "//")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


class AgentPathError(ValueError):
    """A project or file path failed containment or reparse-point checks."""


@dataclass(frozen=True)
class AskAgentCommand:
    """User asked a coding agent a question about a listed project."""

    agent: AgentId
    project: str
    question: str
    wants_this_file: bool = False
    has_web_text: bool = False


@dataclass(frozen=True)
class LastAgentCommand:
    """User asked to hear the summary again or view the full answer."""

    kind: Literal["summary", "full"]
    agent: AgentId | Literal[""] = ""


AgentCommand = AskAgentCommand | LastAgentCommand


@dataclass(frozen=True)
class FlagReport:
    """Result of inspecting an agent executable's ``--help`` output."""

    agent: AgentId
    ok: bool
    missing: tuple[str, ...]
    supported: frozenset[str]


@dataclass(frozen=True)
class AgentRunResult:
    """Raw output and termination state returned by an :class:`AgentRunner`."""

    out: str
    err: str
    code: int
    timed_out: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class AgentAnswer:
    """Stored result of the most recent coding agent run (in memory only)."""

    agent: AgentId
    agent_title: str
    project: str
    question: str
    summary: str
    full_text: str
    write: bool
    elapsed_s: float
    timed_out: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class ScreenPicture:
    """A masked picture of the active window sent with a request, with the controls it shows (R11)."""

    title: str
    controls: str
    # PIL image shown on the bar while the owner is asked; never sent as it is.
    image: Any
    # JPEG saved to a short-lived file the coding agent reads.
    jpeg: bytes


class AgentRunner(Protocol):
    """Small process-execution interface replaced with fakes in unit tests."""

    def run(
        self,
        args: list[str],
        *,
        cwd: Path,
        stdin: bytes,
        timeout_s: float,
        max_output_bytes: int,
        check: Callable[[], None] | None = None,
    ) -> AgentRunResult:
        """Execute ``args`` in ``cwd`` and return captured output with timeout and cap flags."""


def _is_reparse_or_link(path: Path) -> bool:
    """Return True if ``path`` is a symlink or a Windows reparse point (including NTFS junctions)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        with contextlib.suppress(OSError):
            if is_junction(path):
                return True
    if os.name == "nt":
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        except (AttributeError, OSError):
            return False
        if attrs != -1 and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


def _has_network_or_device_prefix(raw: str) -> bool:
    if "\x00" in raw:
        return True
    normalized = raw.replace("/", "\\")
    return normalized.startswith("\\\\")


def _check_no_links_in_chain(path: Path, *, stop_at: Path | None = None) -> None:
    """Reject any symlink or junction along ``path`` down to ``stop_at`` (or the root)."""
    current = path
    resolved_stop = stop_at.resolve() if stop_at is not None else None
    while True:
        if _is_reparse_or_link(current):
            raise AgentPathError(f"path contains a symlink or junction: {current.name}")
        parent = current.parent
        if parent == current:
            break
        if resolved_stop is not None:
            with contextlib.suppress(OSError):
                if current.resolve() == resolved_stop:
                    break
        current = parent


def resolve_project_path(raw_path: str) -> Path:
    """Validate and canonicalise a configured project directory.

    Rejects empty paths, relative paths, ``..`` segments, network/device paths, symlinks/junctions, and missing or
    non-directory targets. The network/device check runs again after ``realpath``, because a mapped or ``subst`` drive
    can resolve to a UNC path.
    """
    cleaned = raw_path.strip()
    if not cleaned:
        raise AgentPathError("project path is empty")
    if _has_network_or_device_prefix(cleaned):
        raise AgentPathError("network and device paths are not allowed for coding agents")
    raw = Path(cleaned)
    if not raw.is_absolute():
        raise AgentPathError("project path must be absolute")
    if ".." in raw.parts:
        raise AgentPathError("project path must not contain parent traversal ('..')")
    _check_no_links_in_chain(raw)
    try:
        real = Path(os.path.realpath(raw))
    except OSError as exc:
        raise AgentPathError(f"project path cannot be resolved: {exc}") from exc
    if _has_network_or_device_prefix(str(real)):
        raise AgentPathError("network and device paths are not allowed for coding agents")
    if not real.is_dir():
        raise AgentPathError(f"project folder does not exist: {cleaned}")
    return real


def check_path_inside(candidate: Path, root: Path) -> Path:
    """Verify ``candidate`` stays strictly inside ``root`` without ``..``, symlink, or junction escapes."""
    raw_text = str(candidate)
    if not raw_text.strip() or _has_network_or_device_prefix(raw_text):
        raise AgentPathError("file path is empty or uses a disallowed network/device prefix")
    if ".." in candidate.parts:
        raise AgentPathError("file path must not contain parent traversal ('..')")
    real_root = resolve_project_path(str(root))
    abs_candidate = candidate if candidate.is_absolute() else (real_root / candidate)
    _check_no_links_in_chain(abs_candidate, stop_at=real_root)
    try:
        real_candidate = Path(os.path.realpath(abs_candidate))
    except OSError as exc:
        raise AgentPathError(f"file path cannot be resolved: {exc}") from exc
    if real_candidate != real_root and not real_candidate.is_relative_to(real_root):
        raise AgentPathError("file path is outside the listed project folder")
    return real_candidate


def find_agent_exe(agent: AgentId) -> Path | None:
    """Locate the real native executable for ``agent`` (never ``.cmd``, ``.bat``, or ``.ps1`` wrappers)."""
    if agent == "claude":
        found = shutil.which("claude")
        if not found:
            return None
        path = Path(found)
        return path if path.suffix.casefold() == ".exe" else None
    found = os.environ.get("CODEX_CLI") or shutil.which("codex")
    if not found:
        return None
    path = Path(found)
    if path.suffix.casefold() == ".exe":
        return path
    # The Codex native binary ships in a platform package that npm may nest inside @openai/codex or hoist next to it.
    npm_root = path.parent / "node_modules"
    matches = sorted(npm_root.glob("@openai/codex/node_modules/@openai/codex-win32-*/vendor/*/codex/codex.exe"))
    if not matches:
        matches = sorted(npm_root.glob("@openai/codex-win32-*/vendor/*/codex/codex.exe"))
    return matches[0] if matches else None


def probe_flags(
    agent: AgentId,
    exe: Path,
    runner: AgentRunner,
    *,
    write: bool = False,
) -> FlagReport:
    """Read ``--help`` from ``exe`` and confirm required flags exist instead of guessing."""
    help_args = [str(exe), "--help"] if agent == "claude" else [str(exe), "exec", "--help"]
    res = runner.run(help_args, cwd=Path.cwd(), stdin=b"", timeout_s=15.0, max_output_bytes=MAX_OUTPUT_BYTES)
    text = f"{res.out}\n{res.err}"
    required = list(_REQUIRED_FLAGS[agent]["always"])
    if not write:
        required.extend(_REQUIRED_FLAGS[agent]["read_only"])
    supported: set[str] = set()
    missing: list[str] = []
    for flag in required:
        if _flag_present(text, flag):
            supported.add(flag)
        else:
            missing.append(flag)
    for flag in _OPTIONAL_FLAGS[agent]:
        if _flag_present(text, flag):
            supported.add(flag)
    return FlagReport(agent=agent, ok=not missing, missing=tuple(missing), supported=frozenset(supported))


def _flag_present(help_text: str, flag: str) -> bool:
    if flag.startswith("-"):
        return re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text) is not None
    return re.search(rf"\b{re.escape(flag)}\b", help_text) is not None


def build_command(
    agent: AgentId,
    exe: Path,
    project_path: Path,
    *,
    write: bool = False,
    model: str = "",
    flags: FlagReport | None = None,
) -> list[str]:
    """Build the command-line argument list for ``agent`` in ``project_path``.

    Read-only mode is the default. ``write=True`` omits read-only restrictions: the run stays headless (prompt over
    stdin, output captured), so writes happen only where the agent's own headless configuration already allows them,
    and no interactive permission prompt is shown. Prompts are always supplied via stdin so they never appear in
    process arguments.
    """
    supported = flags.supported if flags is not None else frozenset()
    if agent == "claude":
        args = [str(exe), "-p"]
        if not write:
            args.extend(["--permission-mode", "plan"])
            if flags is None or "--restricted" in supported:
                args.append("--restricted")
        if flags is None or "--no-session-persistence" in supported:
            args.append("--no-session-persistence")
        if flags is None or "--strict-mcp-config" in supported:
            args.append("--strict-mcp-config")
        if model:
            args.extend(["--model", model])
        return args
    args = [str(exe), "exec"]
    if not write:
        args.extend(["--sandbox", "read-only"])
    args.extend(["--cd", str(project_path)])
    if flags is None or "--ephemeral" in supported:
        args.append("--ephemeral")
    if flags is None or "--color" in supported:
        args.extend(["--color", "never"])
    if flags is None or "--skip-git-repo-check" in supported:
        args.append("--skip-git-repo-check")
    if model:
        args.extend(["--model", model])
    args.append("-")
    return args


class SubprocessAgentRunner:
    """Runs a coding agent headlessly in a project directory with deadline, tree kill, partial output and caps."""

    def run(
        self,
        args: list[str],
        *,
        cwd: Path,
        stdin: bytes,
        timeout_s: float,
        max_output_bytes: int,
        check: Callable[[], None] | None = None,
    ) -> AgentRunResult:
        """Run ``args`` without a shell and return captured output (truncated at ``max_output_bytes``).

        The run is always headless: prompt over stdin, stdout and stderr captured to files, and
        ``CREATE_NO_WINDOW`` so no console ever pops up. Stdout stops the run at ``max_output_bytes``; a stderr flood
        is drained and marked truncated without stopping it.
        """
        timed_out = False
        truncated = False
        err_truncated = False
        err_cap = min(max_output_bytes, MAX_STDERR_BYTES)
        with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as out:
            src.write(stdin)
            src.seek(0)
            err_buf = bytearray()
            err_state = {"truncated": False}

            def _drain_stderr(stream: Any) -> None:
                try:
                    while True:
                        chunk = stream.read(_DRAIN_CHUNK)
                        if not chunk:
                            break
                        room = err_cap - len(err_buf)
                        if room > 0:
                            err_buf.extend(chunk[:room])
                            if len(chunk) > room:
                                err_state["truncated"] = True
                        else:
                            err_state["truncated"] = True
                except OSError:
                    return

            try:
                proc = subprocess.Popen(
                    args,
                    stdin=src,
                    stdout=out,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError as exc:
                return AgentRunResult(out="", err=f"{Path(args[0]).stem} could not be started: {exc}", code=-1)
            err_reader = threading.Thread(target=_drain_stderr, args=(proc.stderr,), name="agent-stderr", daemon=True)
            err_reader.start()
            deadline = time.monotonic() + timeout_s
            try:
                while True:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(0.1)
                        break
                    if check is not None:
                        check()
                    if _file_size(out) >= max_output_bytes:
                        truncated = True
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
            finally:
                if proc.poll() is None:
                    _kill_tree(proc)
                err_reader.join(timeout=1.0)
                if proc.stderr is not None:
                    with contextlib.suppress(OSError):
                        proc.stderr.close()
            if _file_size(out) > max_output_bytes:
                truncated = True
            err_truncated = err_state["truncated"]
            out.seek(0)
            raw_out = out.read(max_output_bytes)
            raw_err = bytes(err_buf)
            code = proc.returncode if proc.returncode is not None else -1
            return AgentRunResult(
                out=raw_out.decode("utf-8", errors="replace"),
                err=raw_err.decode("utf-8", errors="replace"),
                code=code,
                timed_out=timed_out,
                truncated=truncated or err_truncated,
            )


def _file_size(handle: object) -> int:
    fileno = getattr(handle, "fileno", None)
    if fileno is None:
        return 0
    return os.fstat(fileno()).st_size


_DRAIN_CHUNK = 65_536


def _drain_past(handle: Any, keep: int) -> None:
    """Discard everything past ``keep`` bytes in a temp capture file, so a flood cannot grow it on disk."""
    handle.seek(keep)
    while handle.read(_DRAIN_CHUNK):
        pass
    handle.truncate(keep)
    handle.seek(0)


_KILL_PASSES = 3
_KILL_WAIT_S = 1.0


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate ``proc`` and any child processes it spawned.

    The descendants are re-enumerated and killed again for a few bounded passes, so processes that appeared (or
    survived) while the first pass ran do not outlive the run. No Job Object is created.
    """
    for _ in range(_KILL_PASSES):
        children: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error):
            children = psutil.Process(proc.pid).children(recursive=True)
        # Nothing left behind and the process itself is gone: the tree is dead, no further pass is needed.
        if not children and proc.poll() is not None:
            return
        for child in children:
            with contextlib.suppress(psutil.Error):
                child.kill()
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(_KILL_WAIT_S)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(5)


def _normalize_agent(raw: str) -> AgentId:
    low = raw.casefold()
    return "codex" if "codex" in low else "claude"


def understand(text: str) -> AgentCommand | None:
    """Recognise English coding-agent requests (French commands are translated first by ``language.to_english``)."""
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return None
    if match := _LAST_SUMMARY.fullmatch(cleaned):
        raw_agent = match["agent"].casefold()
        summary_agent: AgentId | Literal[""] = "" if "agent" in raw_agent else _normalize_agent(raw_agent)
        return LastAgentCommand(kind="summary", agent=summary_agent)
    if match := _LAST_FULL.fullmatch(cleaned):
        full_agent: AgentId | Literal[""] = _normalize_agent(match["agent"]) if match["agent"] else ""
        return LastAgentCommand(kind="full", agent=full_agent)
    match = _ASK_PATTERN.fullmatch(cleaned)
    if match is None:
        return None
    agent = _normalize_agent(match["agent"])
    body = match["body"].strip()
    project = ""
    question = body
    if tail := _IN_PROJECT_TAIL.fullmatch(body):
        question, project = tail["q"].strip(), tail["proj"].strip()
    elif (head := _IN_PROJECT_HEAD.fullmatch(body)) or (head := _PROJECT_HEAD_BEFORE_QUESTION.fullmatch(body)):
        project, question = head["proj"].strip(), head["q"].strip()
    elif mid := _PROJECT_AFTER_IN.fullmatch(body):
        question, project = mid["q"].strip(), mid["proj"].strip()
    question = question.rstrip("?.! ").strip()
    if not question:
        return None
    wants_this_file = bool(_THIS_FILE.search(question))
    return AskAgentCommand(agent=agent, project=project, question=question, wants_this_file=wants_this_file)


_TITLE_SEP = re.compile(r"\s+[-—|]\s+")


def extract_file_path(window_title: str) -> Path | None:
    """Best-effort extraction of an existing absolute file path from the active editor's window title."""
    if not window_title:
        return None
    for part in _TITLE_SEP.split(window_title):
        for match in _DRIVE_PATH.finditer(part):
            candidate_text = match[1].strip(" -•*[]()")
            if not candidate_text:
                continue
            candidate = Path(candidate_text)
            with contextlib.suppress(OSError):
                if candidate.is_file():
                    return candidate
    return None


def summarize_fallback(text: str) -> str:
    """Return a plain two-sentence fallback summary when no local brain is configured."""
    compact = " ".join(text.split())
    if not compact:
        return "The agent returned no text."
    parts = [part.strip() for part in _SENTENCE_SPLIT.split(compact) if part.strip()]
    summary = " ".join(parts[:2])
    return clean(summary, 360)


def _speak(text: str, lang: str) -> str:
    """Translate one fixed user-facing piece with the language packs; no or unknown code keeps the English text."""
    return language.reply(text, lang) if lang else text


def _path_inside_root(root: Path, file_path: Path) -> bool:
    """Return whether ``file_path`` lies strictly inside ``root``, compared case-insensitively."""
    prefix = str(root).casefold().rstrip("\\/") + os.sep
    return str(file_path).casefold().startswith(prefix)


MaySendFn = Callable[[str, str, str, bool, bool, str, ScreenPicture | None], Outcome | None]
SummarizerFn = Callable[[str, str], str]
ScreenPictureFn = Callable[[], ScreenPicture | None]
AfterScreenFn = Callable[[], str]


class AgentVoiceService:
    """Runs one coding agent request at a time in a listed project folder with consent, limits and summary."""

    def __init__(
        self,
        *,
        projects: Mapping[str, AgentProject] | None = None,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = MAX_OUTPUT_BYTES,
        runner: AgentRunner | None = None,
        find_exe: Callable[[AgentId], Path | None] = find_agent_exe,
        may_send: MaySendFn | None = None,
        summarizer: SummarizerFn | None = None,
        picture: ScreenPictureFn | None = None,
        after_screen: AfterScreenFn | None = None,
    ) -> None:
        """Create the service with injected process/consent/summary hooks."""
        self._projects: dict[str, AgentProject] = {k.casefold(): v for k, v in (projects or {}).items()}
        self._project_names: dict[str, str] = {k.casefold(): k for k in (projects or {})}
        self._timeout_s = max(10, int(timeout_s))
        self._max_output_bytes = max(1024, int(max_output_bytes))
        self._runner: AgentRunner = runner or SubprocessAgentRunner()
        self._find_exe = find_exe
        self._may_send = may_send
        self._summarizer = summarizer
        # Optional hooks for the visual handoff (R11): one takes the masked active-window picture, one looks briefly
        # at the screen after the agent finished.
        self._picture = picture
        self._after_screen = after_screen
        self._lock = threading.Lock()
        self._consented: set[AgentId] = set()
        self._flag_cache: dict[tuple[AgentId, Path, bool], FlagReport] = {}
        self.last_answer: AgentAnswer | None = None

    def configure(self, projects: Mapping[str, AgentProject], timeout_s: int) -> None:
        """Apply updated ``[agent_projects]`` and ``agent_timeout_s`` live."""
        self._projects = {k.casefold(): v for k, v in projects.items()}
        self._project_names = {k.casefold(): k for k in projects}
        self._timeout_s = max(10, int(timeout_s))

    def project_names(self) -> tuple[str, ...]:
        """Return configured spoken project names in display order."""
        return tuple(self._project_names.values())

    def ask(
        self,
        cmd: AskAgentCommand,
        *,
        front_file: Callable[[], Path | None] | None = None,
        on_progress: Callable[[str], None] | None = None,
        check: Callable[[], None] | None = None,
        lang: str = "",
    ) -> tuple[Outcome, AgentAnswer | None]:
        """Validate, consent-check, run ``cmd`` in its listed folder, summarize, and store the full answer.

        ``lang`` is the language of the user's request (CR10); the fixed notes and progress lines are translated
        piece by piece with it, while the dynamic summary stays as the brain produced it.
        """
        if not self._lock.acquire(blocking=False):
            return Outcome(
                "failed",
                "A coding agent is already running; wait for it to finish.",
                effect=EffectStatus.NOT_DISPATCHED,
            ), None
        try:
            return self._ask_locked(cmd, front_file=front_file, on_progress=on_progress, check=check, lang=lang)
        finally:
            self._lock.release()

    def _ask_locked(
        self,
        cmd: AskAgentCommand,
        *,
        front_file: Callable[[], Path | None] | None,
        on_progress: Callable[[str], None] | None,
        check: Callable[[], None] | None,
        lang: str = "",
    ) -> tuple[Outcome, AgentAnswer | None]:
        title = AGENT_TITLES[cmd.agent]
        place = AGENT_PLACES[cmd.agent]

        project_key = cmd.project.strip().casefold()
        if not project_key:
            inferred = self._infer_project(cmd, front_file)
            if isinstance(inferred, Outcome):
                return inferred, None
            project_key = inferred
        project = self._projects.get(project_key)
        if project is None:
            return (
                Outcome(
                    "failed",
                    f'Project "{clean(cmd.project, 60)}" is not listed. Add it under [agent_projects] in Settings.',
                    effect=EffectStatus.NOT_DISPATCHED,
                ),
                None,
            )
        display_project = self._project_names[project_key]

        try:
            root = resolve_project_path(project.path)
        except AgentPathError as exc:
            return Outcome(
                "failed", f'Project "{display_project}" cannot be used: {exc}.', effect=EffectStatus.NOT_DISPATCHED
            ), None

        prompt = cmd.question.strip()
        if cmd.wants_this_file and front_file is not None:
            current = front_file()
            if current is None:
                return Outcome(
                    "failed", "I could not tell which file is open in front.", effect=EffectStatus.NOT_DISPATCHED
                ), None
            try:
                safe_file = check_path_inside(current, root)
            except AgentPathError as exc:
                return Outcome(
                    "failed", f"That file cannot be shared with {title}: {exc}.", effect=EffectStatus.NOT_DISPATCHED
                ), None
            prompt = f"{prompt}\n\nFile: {safe_file}"

        if len(prompt) > MAX_PROMPT_CHARS:
            return Outcome(
                "failed", "The prompt is too long to send to the coding agent.", effect=EffectStatus.NOT_DISPATCHED
            ), None
        # The redaction rewrite catches bearer/JWT tokens and Authorization/scheme credentials that holds_secret misses;
        # anything the prompt would ship masked is not sent at all.
        if holds_secret(prompt) or mask(prompt) != prompt:
            return Outcome(
                "failed",
                "The prompt looks like it contains a key, so I did not send it.",
                effect=EffectStatus.NOT_DISPATCHED,
            ), None

        exe = self._find_exe(cmd.agent)
        if exe is None:
            return Outcome(
                "failed", f"{title} is not installed as a native executable.", effect=EffectStatus.NOT_DISPATCHED
            ), None

        # A masked picture of the active window and the controls it shows go with the request when the hooks allow
        # it (R11). The owner is always asked anew when a picture is attached.
        shot: ScreenPicture | None = None
        if self._picture is not None:
            try:
                shot = self._picture()
            except Exception as exc:  # noqa: BLE001 - no picture is better than no answer
                log.info("no screen picture for the coding agent: %s", exc)
                shot = None
        shot_file: Path | None = None
        base_prompt = prompt
        if shot is not None:
            try:
                from openskydive.paths import DATA_DIR
                from openskydive.remote import _restrict_windows_acl

                private_tmp = DATA_DIR / "tmp"
                private_tmp.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    private_tmp.chmod(0o700)
                _restrict_windows_acl(private_tmp)
                with tempfile.NamedTemporaryFile(
                    prefix="openskydive-screen-", suffix=".jpg", dir=private_tmp, delete=False
                ) as temp_shot:
                    temp_shot.write(shot.jpeg)
                    shot_file = Path(temp_shot.name)
                with contextlib.suppress(OSError):
                    shot_file.chmod(0o600)
                _restrict_windows_acl(shot_file)
            except OSError as exc:
                log.info("could not save the screen picture: %s", exc)
                shot, shot_file = None, None
        if shot is not None and shot_file is not None:
            control_note = f" Visible controls: {clean(shot.controls, 600)}." if shot.controls else ""
            prompt = (
                f'{base_prompt}\n\nA screenshot of the active window "{clean(shot.title, 120)}" is attached as '
                f"{shot_file}.{control_note} Blocked windows and password fields are painted over."
            )
            if len(prompt) > MAX_PROMPT_CHARS:
                with contextlib.suppress(OSError):
                    shot_file.unlink()
                return Outcome(
                    "failed", "The prompt is too long to send to the coding agent.", effect=EffectStatus.NOT_DISPATCHED
                ), None
            # Re-run secret detection after appending window title and control names so screen text never leaks keys.
            if holds_secret(prompt) or mask(prompt) != prompt:
                with contextlib.suppress(OSError):
                    shot_file.unlink()
                return Outcome(
                    "failed",
                    "The screen title or controls look like they contain a key, so I did not send it.",
                    effect=EffectStatus.NOT_DISPATCHED,
                ), None

        needs_ask = cmd.agent not in self._consented or cmd.has_web_text or project.agent_write or shot is not None
        if needs_ask and self._may_send is not None:
            verdict = self._may_send(title, place, prompt, cmd.has_web_text, project.agent_write, display_project, shot)
            if verdict is not None:
                if shot_file is not None:
                    with contextlib.suppress(OSError):
                        shot_file.unlink()
                return verdict, None
            self._consented.add(cmd.agent)
        elif needs_ask:
            self._consented.add(cmd.agent)

        cache_key = (cmd.agent, exe, project.agent_write)
        report = self._flag_cache.get(cache_key)
        if report is None:
            report = probe_flags(cmd.agent, exe, self._runner, write=project.agent_write)
            if report.ok:
                self._flag_cache[cache_key] = report
        if not report.ok:
            if shot_file is not None:
                with contextlib.suppress(OSError):
                    shot_file.unlink()
            missing = ", ".join(report.missing)
            return (
                Outcome(
                    "failed",
                    f"{title} does not advertise required flag(s): {missing}. Check its version instead of guessing.",
                    effect=EffectStatus.NOT_DISPATCHED,
                ),
                None,
            )

        args = build_command(cmd.agent, exe, root, write=project.agent_write, flags=report)
        if on_progress is not None:
            on_progress(_speak(f"{title} is working on {display_project}", lang))

        started = time.monotonic()
        try:
            run_res = self._runner.run(
                args,
                cwd=root,
                stdin=prompt.encode("utf-8"),
                timeout_s=float(self._timeout_s),
                max_output_bytes=self._max_output_bytes,
                check=check,
            )
        finally:
            if shot_file is not None:
                with contextlib.suppress(OSError):
                    shot_file.unlink()
        elapsed = time.monotonic() - started
        full_text = mask(run_res.out.strip())
        if not full_text and run_res.err.strip():
            full_text = mask(run_res.err.strip())

        if run_res.code != 0 and not run_res.timed_out and not run_res.out.strip():
            # The agent answered nothing on stdout: stderr-only output (or none at all) is a failure, never a spoken
            # answer — even when the stderr flood was drained and marked truncated. Stderr detail is masked and cut,
            # and never reaches a stored answer.
            if not full_text:
                # Nothing was sent to the desktop either way: this answers about an external run (round 3, R09).
                return Outcome(
                    "failed", f"{title} failed without returning an answer.", effect=EffectStatus.NOT_DISPATCHED
                ), None
            return Outcome(
                "failed", f"{title} failed: {clean(full_text, 300)}.", effect=EffectStatus.NOT_DISPATCHED
            ), None

        summary = self._summarize(full_text, cmd.question)
        answer = AgentAnswer(
            agent=cmd.agent,
            agent_title=title,
            project=display_project,
            question=cmd.question,
            summary=summary,
            full_text=full_text or "(no output)",
            write=project.agent_write,
            elapsed_s=elapsed,
            timed_out=run_res.timed_out,
            truncated=run_res.truncated,
        )
        self.last_answer = answer

        notes: list[str] = []
        if run_res.timed_out:
            notes.append(_speak(f"{title} hit the time limit and was stopped; showing the partial answer.", lang))
        if run_res.truncated:
            notes.append(_speak("The output was cut at the size limit.", lang))
        if shot is not None and self._after_screen is not None:
            # Watch the screen briefly after the agent finishes and say whether it changed (R11).
            try:
                watched = self._after_screen().strip()
            except Exception as exc:  # noqa: BLE001 - a failed look must not lose the answer
                log.info("screen check after the coding agent failed: %s", exc)
                watched = ""
            if watched:
                notes.append(_speak(watched, lang))
        spoken = f"{' '.join(notes)} {summary}".strip()
        log.info(
            "coding agent %s finished on %s in %.1fs (write=%s, timed_out=%s, truncated=%s, chars=%d)",
            cmd.agent,
            display_project,
            elapsed,
            project.agent_write,
            run_res.timed_out,
            run_res.truncated,
            len(answer.full_text),
        )
        return Outcome("ok", spoken, effect=EffectStatus.NOT_DISPATCHED), answer

    def _infer_project(self, cmd: AskAgentCommand, front_file: Callable[[], Path | None] | None) -> Outcome | str:
        """Return the listed project to use when none was said, a failure :class:`Outcome`, or the project key.

        With "this file" and the path of the open editor file, exactly one listed project must contain that file
        (compared case-insensitively, after canonicalisation); otherwise the request is refused instead of guessed.
        """
        title = AGENT_TITLES[cmd.agent]
        if not (cmd.wants_this_file and front_file is not None):
            return Outcome(
                "failed",
                f"Say which project to use with {title}, or add one in Settings.",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        current = front_file()
        if current is None:
            return Outcome(
                "failed", "I could not tell which file is open in front.", effect=EffectStatus.NOT_DISPATCHED
            )
        try:
            active = current.resolve()
        except OSError:
            return Outcome(
                "failed", "I could not tell which file is open in front.", effect=EffectStatus.NOT_DISPATCHED
            )
        matches: list[str] = []
        for key, candidate in self._projects.items():
            try:
                root = resolve_project_path(candidate.path)
            except AgentPathError:
                continue
            if _path_inside_root(root, active):
                matches.append(key)
        if len(matches) != 1:
            return Outcome(
                "failed",
                "I could not tell which listed project contains the open file; say its name.",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        return matches[0]

    def _summarize(self, full_text: str, question: str) -> str:
        if self._summarizer is not None and full_text.strip():
            try:
                summary = self._summarizer(full_text, question).strip()
                if summary:
                    return clean(summary, 400)
            except Exception as exc:  # noqa: BLE001 - fall back to deterministic summary if brain fails
                log.warning("brain summary failed for coding agent: %s", exc)
        return summarize_fallback(full_text)
