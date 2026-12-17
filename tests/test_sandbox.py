"""The sandbox: what may go in and come out, and, with Docker, whether code can get out."""

from __future__ import annotations

import io
import shutil
import sys
import tarfile
import time

import pytest

from openskydive import sandbox
from openskydive.processes import ProcessError, run
from openskydive.sandbox import Sandbox, SandboxError, pack, safe_name, save, unpack


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("main.py", "main.py"),
        ("./src/app.js", "src/app.js"),
        ("src\\app.js", "src/app.js"),
        ("My notes (1).txt", "My notes (1).txt"),
        ("../evil.py", None),
        ("a/../../evil.py", None),
        ("/etc/passwd", None),
        ("C:/Windows/x.txt", None),
        ("notes.txt:hidden", None),
        ("con", None),
        ("sub/NUL.txt", None),
        ("trailing.", None),
        ("trailing ", "trailing"),
        ("a\x00b", None),
        ("", None),
        (".", None),
        ("a/b/c/d/e/f/g", None),
    ],
)
def test_only_plain_relative_names_are_allowed(name: str, expected: str | None) -> None:
    assert safe_name(name) == expected


def test_files_survive_packing() -> None:
    files = {"a.py": b"print(1)", "sub/b.txt": "é".encode()}
    assert unpack(pack(files)) == files


def test_links_and_outside_names_do_not_come_out() -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, kind, target in (
            ("link", tarfile.SYMTYPE, "/etc/passwd"),
            ("hard", tarfile.LNKTYPE, "../x"),
            ("pipe", tarfile.FIFOTYPE, ""),
        ):
            entry = tarfile.TarInfo(name)
            entry.type, entry.linkname = kind, target
            archive.addfile(entry)
        for name in ("../../outside.txt", "/absolute.txt", "__pycache__/x.pyc", "good.txt"):
            entry = tarfile.TarInfo(name)
            entry.size = 2
            archive.addfile(entry, io.BytesIO(b"hi"))
    assert unpack(buffer.getvalue()) == {"good.txt": b"hi"}


def test_too_much_or_broken_output_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(sandbox, "MAX_FILES", 2)
    with pytest.raises(SandboxError, match="too many"):
        unpack(pack({f"{i}.txt": b"x" for i in range(3)}))
    monkeypatch.setattr(sandbox, "MAX_FILE_BYTES", 10)
    with pytest.raises(SandboxError, match="too many or too large"):
        unpack(pack({"big.txt": b"x" * 11}))
    with pytest.raises(SandboxError, match="read back"):
        unpack(b"this is no archive" * 100)


def test_saving_stays_inside_and_never_overwrites(tmp_path) -> None:
    save({"a/b.txt": b"1"}, tmp_path / "result")
    assert (tmp_path / "result" / "a" / "b.txt").read_bytes() == b"1"
    with pytest.raises(FileExistsError):
        save({"c.txt": b"1"}, tmp_path / "result")
    with pytest.raises(SandboxError):
        save({"../c.txt": b"1"}, tmp_path / "other")
    assert not (tmp_path / "c.txt").exists()


def test_a_missing_docker_is_explained(monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert "Docker Desktop" in sandbox.status()
    with pytest.raises(SandboxError, match="Docker Desktop"), Sandbox():
        pass


def test_programs_end_at_the_deadline_and_on_stop() -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    started = time.monotonic()
    with pytest.raises(ProcessError, match="did not finish"):
        run(sleeper, timeout=0.5)

    def stop() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(sleeper, check=stop)
    assert time.monotonic() - started < 10
    with pytest.raises(ProcessError, match="could not be started"):
        run(["no-such-program-here"])


def test_input_and_output_of_programs() -> None:
    done = run([sys.executable, "-c", "import sys; print(sys.stdin.read()[::-1]); sys.exit(3)"], given=b"abc")
    assert (done.code, done.out.strip()) == (3, b"cba")


# --- with Docker ------------------------------------------------------------------------------------------------------

needs_sandbox = pytest.mark.skipif(sandbox.status() != "ready", reason="the sandbox is not built or Docker is off")


@pytest.fixture(scope="module")
def box():
    with Sandbox() as opened:
        yield opened


@needs_sandbox
@pytest.mark.parametrize(
    "command",
    [
        "python -c \"import urllib.request as u; u.urlopen('https://example.com', timeout=5)\"",
        "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"",
        "python -c \"import socket; socket.create_connection(('host.docker.internal', 80), 3)\"",
        "touch /etc/evil",
        "touch /usr/local/bin/python",
        "ls /mnt/c /host_mnt /run/desktop",
        "ls /var/run/docker.sock",
        "mount -t tmpfs none /mnt",
        "pip install --no-cache-dir requests",
        'test "$(id -u)" = 0',
    ],
)
def test_code_cannot_reach_anything(box: Sandbox, command: str) -> None:
    assert not box.run(command).ok


@needs_sandbox
def test_secrets_of_this_computer_are_not_passed_on(monkeypatch) -> None:
    monkeypatch.setenv("POE_API_KEY_PRIMARY", "marker-of-a-secret")
    with Sandbox() as opened:
        ran = opened.run("env; cat /proc/*/environ | tr '\\0' '\\n'")
    assert "PATH=" in ran.output
    assert "marker-of-a-secret" not in ran.output


@needs_sandbox
def test_code_runs_and_files_come_back(box: Sandbox) -> None:
    box.put({"hello.py": b"open('out.txt', 'w').write('done'); print('it ran')"})
    ran = box.run("python hello.py && node -e 'console.log(6*7)' && python -c 'import pandas, matplotlib, pytest'")
    assert ran.ok, ran.output
    assert "it ran" in ran.output and "42" in ran.output
    assert box.take()["out.txt"] == b"done"


@needs_sandbox
def test_status_and_quotes_of_a_command_are_kept(box: Sandbox) -> None:
    assert box.run("exit 7").code == 7
    assert box.run("""echo "it's" '"fine"'; false""").output == 'it\'s "fine"'
    assert not box.run("false | cat; exit $((${PIPESTATUS[0]}))").ok


@needs_sandbox
def test_endless_code_is_stopped(box: Sandbox, monkeypatch) -> None:
    monkeypatch.setattr(sandbox, "RUN_TIMEOUT_S", 2)
    ran = box.run("while true; do echo x; done")
    assert not ran.ok
    assert "stopped after 2 seconds" in ran.output
    assert len(ran.output) < 7000
    # Too many processes fail inside and leave the container usable.
    box.run("python -c 'import os\nwhile True: os.fork()'")
    assert box.run("echo alive").output.endswith("alive")


@needs_sandbox
def test_the_container_is_gone_afterwards() -> None:
    with Sandbox() as opened:
        name = opened._name
        assert name in run([sandbox.docker(), "ps", "--format", "{{.Names}}"]).out.decode()
    assert name not in run([sandbox.docker(), "ps", "--all", "--format", "{{.Names}}"]).out.decode()
