"""Runs code that a model wrote in a container that can reach nothing: no network, no files of the user, no keys.

Nothing from this computer is mounted into the container. Files go in and come out as archives through its input and
output, and what comes out is checked name by name, so the code cannot place anything outside its own result folder.
The container ends by itself after :data:`LIFETIME_S`, even if this app crashes.
"""

from __future__ import annotations

import io
import logging
import re
import shutil
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from openskydive.paths import APP_DIR
from openskydive.processes import Finished, ProcessError, run

log = logging.getLogger(__name__)

IMAGE = "openskydive-sandbox:1"
RECIPE = APP_DIR / "sandbox"
LIFETIME_S = 900
RUN_TIMEOUT_S = 30
MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES = 200, 10_000_000, 40_000_000
# Written by the tools themselves; nobody wants them back.
_LITTER = frozenset({"__pycache__", ".pytest_cache", ".cache", ".config", "node_modules", ".npm"})
_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?$", re.IGNORECASE)


class SandboxError(RuntimeError):
    """The sandbox is missing or failed. The message is written for the user."""


@dataclass(frozen=True)
class Run:
    """What a command in the sandbox led to."""

    code: int
    output: str

    @property
    def ok(self) -> bool:
        """Whether the command ended without an error."""
        return self.code == 0


def safe_name(name: str) -> str | None:
    """Return ``name`` as a plain relative path, or ``None`` if it could point outside or means a Windows device.

    Colons are refused because ``file.txt:hidden`` writes to a hidden part of a file on Windows.
    """
    path = PurePosixPath(name.strip().replace("\\", "/"))
    parts = [part for part in path.parts if part != "."]
    if not parts or path.is_absolute() or len(parts) > 6 or len(name) > 150:
        return None
    for part in parts:
        if part == ".." or not re.fullmatch(r"[\w .()+@-]+", part) or part[-1] in ". " or _RESERVED.match(part):
            return None
    return "/".join(parts)


def pack(files: Mapping[str, bytes]) -> bytes:
    """Return ``files`` as an archive; the names must come from :func:`safe_name`."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content in files.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(content), 0o644
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


def unpack(data: bytes) -> dict[str, bytes]:
    """Return the ordinary files in an archive that came out of the sandbox, in memory.

    Links, devices and names that point elsewhere are left out.

    Raises:
        SandboxError: if the archive is broken or too large.
    """
    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for entry in archive:
                name = safe_name(entry.name)
                if not entry.isreg() or name is None or _LITTER & set(name.split("/")):
                    continue
                total += entry.size
                if entry.size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
                    raise SandboxError("the code made too many or too large files")
                content = archive.extractfile(entry)
                files[name] = content.read() if content else b""
    except tarfile.TarError as exc:
        raise SandboxError("the files could not be read back from the sandbox") from exc
    return files


def docker() -> str:
    """Return the path of the Docker program.

    Raises:
        SandboxError: if Docker is not installed.
    """
    found = shutil.which("docker")
    if not found:
        raise SandboxError("the sandbox needs Docker Desktop, which is not installed")
    return found


def status() -> str:
    """Return ``ready``, or what is missing, for ``openskydive doctor``."""
    try:
        if run([docker(), "version", "--format", "{{.Server.Version}}"], timeout=20).code:
            return "Docker is installed but not running; it is started when needed"
        if run([docker(), "image", "inspect", IMAGE], timeout=20).code:
            return "not built yet; run: openskydive sandbox"
    except (SandboxError, ProcessError) as exc:
        return str(exc)
    return "ready"


def build(show: Callable[[str], None] = print) -> None:
    """Build the sandbox from ``sandbox/Dockerfile``. Needs the internet once.

    Raises:
        SandboxError: if Docker is missing or the build fails.
    """
    _start_docker(lambda: None)
    uv = shutil.which("uv")
    if not uv:
        raise SandboxError("uv is missing; see the requirements in README.md")
    show("Building the sandbox; the first time takes a few minutes.")
    with tempfile.TemporaryDirectory(prefix="openskydive-") as folder:
        context = Path(folder)
        for name in ("Dockerfile", "requirements.txt"):
            shutil.copy(RECIPE / name, context / name)
        wheels = [
            uv, "tool", "run", "--system-certs", "pip", "download", "--no-deps", "--require-hashes",
            "--only-binary", ":all:",
            "--platform", "manylinux_2_28_x86_64", "--platform", "manylinux2014_x86_64", "--python-version", "3.12",
            "--implementation", "cp", "--dest", str(context / "wheels"),
            "--requirement", str(context / "requirements.txt"),
        ]  # fmt: skip
        try:
            done = run(wheels, timeout=900)
            if done.code == 0:
                done = run([docker(), "build", "--tag", IMAGE, str(context)], timeout=1500)
        except ProcessError as exc:
            raise SandboxError(str(exc)) from exc
    if done.code:
        raise SandboxError("the sandbox could not be built: " + done.err.decode("utf-8", errors="replace")[-800:])
    show("The sandbox is ready.")


def _start_docker(check: Callable[[], None]) -> None:
    try:
        if run([docker(), "version", "--format", "{{.Server.Version}}"], timeout=20, check=check).code == 0:
            return
        log.info("starting Docker Desktop")
        started = run([docker(), "desktop", "start", "--timeout", "120"], timeout=130, check=check)
    except ProcessError as exc:
        raise SandboxError("Docker Desktop does not answer") from exc
    if started.code:
        raise SandboxError("Docker Desktop did not start")


class Sandbox:
    """One container for one task. Use as a context manager."""

    def __init__(self, check: Callable[[], None] = lambda: None) -> None:
        """Prepare a container; ``check`` raises when the user wants to stop."""
        self._check = check
        self._name = f"openskydive-{uuid.uuid4().hex[:12]}"

    def __enter__(self) -> Sandbox:
        """Start the container.

        Raises:
            SandboxError: if Docker or the image is missing.
        """
        _start_docker(self._check)
        limits = [
            "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "1000:1000", "--memory", "1g", "--memory-swap", "1g", "--cpus", "2", "--pids-limit", "128",
            "--tmpfs", "/work:rw,exec,nosuid,nodev,size=256m,mode=1777", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",  # noqa: S108 # nosec B108 - inside the container
            "--tmpfs", "/skills:rw,nosuid,nodev,noexec,size=32m,mode=1777", "--workdir", "/work",
        ]  # fmt: skip
        # "never": a missing image must not be looked up on the internet, where anybody could have published one.
        start = ["run", "--detach", "--rm", "--init", "--pull", "never", "--name", self._name]
        done = self._docker([*start, *limits, IMAGE, "sleep", str(LIFETIME_S)])
        if done.code:
            log.warning("sandbox did not start: %s", done.err.decode("utf-8", errors="replace")[-300:])
            raise SandboxError("the sandbox is not set up; run: openskydive sandbox")
        return self

    def __exit__(self, *_exc: object) -> None:
        """Remove the container."""
        try:
            # Without the check: this must also happen after a stop.
            run([docker(), "rm", "--force", self._name], timeout=30)
        except (ProcessError, SandboxError) as exc:
            log.warning("the sandbox was not removed, it ends by itself: %s", exc)

    def _docker(self, args: list[str], given: bytes = b"", timeout: float = 60) -> Finished:
        try:
            return run([docker(), *args], given=given, timeout=timeout, check=self._check)
        except ProcessError as exc:
            raise SandboxError(str(exc)) from exc

    def put(self, files: Mapping[str, bytes], folder: str = "/work") -> None:
        """Copy files into the container.

        Raises:
            SandboxError: if that fails, for example because they are too large.
        """
        if files and self._docker(["exec", "-i", self._name, "tar", "-x", "-C", folder], pack(files)).code:
            raise SandboxError("the files could not be copied into the sandbox")

    def run(self, command: str, limit: int = 6000) -> Run:
        """Run a shell command inside the container and return the end of what it printed."""
        # The command is an argument of its own, so no quoting can break out of it. Its status counts, not tail's.
        script = 'set -o pipefail; bash -c "$1" 2>&1 | tail -c 100000'
        inner = ["timeout", "--kill-after=2", str(RUN_TIMEOUT_S), "bash", "-c", script, "sandbox", command]
        done = self._docker(["exec", self._name, *inner], timeout=RUN_TIMEOUT_S + 20)
        output = done.out.decode("utf-8", errors="replace").strip()
        if done.code in {124, 137}:
            output += f"\n(stopped after {RUN_TIMEOUT_S} seconds: a timer, a server or a loop kept it running)"
        return Run(done.code, output[-limit:])

    def take(self) -> dict[str, bytes]:
        """Return all files that are in the work folder now.

        Raises:
            SandboxError: if they cannot be read or are too large.
        """
        done = self._docker(["exec", self._name, "tar", "-c", "-C", "/work", "."])
        if done.code:
            raise SandboxError("the files could not be read back from the sandbox")
        return unpack(done.out)


def save(files: Mapping[str, bytes], folder: Path) -> None:
    """Write files that came out of the sandbox into ``folder``, which must not exist yet.

    Raises:
        SandboxError: if a name would leave the folder.
    """
    folder.mkdir(parents=True)
    root = folder.resolve()
    for name, content in files.items():
        target = (root / name).resolve()
        if safe_name(name) != name or not target.is_relative_to(root):
            raise SandboxError("a file name from the sandbox is not allowed")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
