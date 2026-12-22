"""Tests for loopback isolation, engine planning, audit redaction, tips, config, chat, model fetch, and helpers."""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import psutil
import pytest
from PySide6.QtCore import qInstallMessageHandler
from PySide6.QtWidgets import QApplication

from conftest import element, snapshot, window
from openskydive import doctor, engine, theme
from openskydive.agent import Result, Step
from openskydive.audit import Audit
from openskydive.chat import ChatError, chat
from openskydive.config import MAX_INSTRUCTIONS, Config, ConfigError, instructions, load
from openskydive.desktop import (
    EffectStatus,
    Outcome,
    can_set_directly,
    describe_change,
    is_rename_box,
    readable_text,
    with_extension,
)
from openskydive.engine import DECIDER, HOLO, Engine, EngineError, _require_own_listener, plan_models
from openskydive.hud import Bar, Display
from openskydive.loopback import LoopbackTransport, NonLocalAddressError, is_loopback, local_client
from openskydive.tips import MAX_TIP, tip_for
from openskydive.tools import Call

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"


def _load_fetch_models():
    spec = importlib.util.spec_from_file_location("fetch_models", SCRIPTS_DIR / "fetch_models.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fetch_models"] = mod
    spec.loader.exec_module(mod)
    return mod


# --- loopback (R8 / T10) ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("127.0.0.1", True),
        ("127.0.0.42", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", False),
        ("example.com", False),
        ("0.0.0.0", False),  # noqa: S104 - negative test confirming wildcard address is rejected
        ("8.8.8.8", False),
        ("192.168.1.1", False),
        ("", False),
    ],
)
def test_is_loopback_allows_only_literal_loopback(host: str, allowed: bool) -> None:
    assert is_loopback(host) is allowed


def test_loopback_transport_blocks_non_loopback_and_configures_client() -> None:
    transport = LoopbackTransport()
    for url in ("http://example.com/", "http://localhost:8080/v1/chat"):
        with pytest.raises(NonLocalAddressError):
            transport.handle_request(httpx.Request("GET", url))

    with local_client("http://127.0.0.1:9999", api_key="secret-token") as client:
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert client.headers["authorization"] == "Bearer secret-token"


# --- engine (R10 / T11) -------------------------------------------------------------------------------------------


def test_plan_models_splits_by_vram_budget() -> None:
    assert plan_models(0) == ([], [HOLO, DECIDER])
    assert plan_models(6000) == ([HOLO], [DECIDER])
    assert plan_models(10000) == ([HOLO, DECIDER], [])


def test_engine_start_refuses_missing_or_low_vram(monkeypatch, tmp_path: Path) -> None:
    missing_exe = tmp_path / "missing-llama-server.exe"
    monkeypatch.setattr(engine, "SERVER_EXE", missing_exe)
    with pytest.raises(EngineError, match="setup.bat"):
        Engine().start()

    present_exe = tmp_path / "llama-server.exe"
    present_exe.write_bytes(b"exe")
    monkeypatch.setattr(engine, "SERVER_EXE", present_exe)

    monkeypatch.setattr(engine, "free_vram_mib", lambda: 1000)
    with pytest.raises(EngineError, match="GPU memory"):
        Engine().start()

    monkeypatch.setattr(engine, "free_vram_mib", lambda: 10000)
    monkeypatch.setattr(engine.ModelSpec, "missing_files", lambda self: [tmp_path / "missing.gguf"])
    with pytest.raises(EngineError, match="setup.bat"):
        Engine().start()


def test_require_own_listener_checks_listening_port(monkeypatch) -> None:
    fake_conn = SimpleNamespace(laddr=SimpleNamespace(port=4321), status=psutil.CONN_LISTEN)
    monkeypatch.setattr(engine.psutil, "Process", lambda _pid: SimpleNamespace(net_connections=lambda _k: [fake_conn]))
    _require_own_listener(4321, 1234)
    with pytest.raises(EngineError, match="another program"):
        _require_own_listener(9999, 1234)


# --- audit (T9) ---------------------------------------------------------------------------------------------------


def test_audit_redacts_secrets_and_prunes_old_logs(tmp_path: Path, monkeypatch, caplog) -> None:
    stale = tmp_path / "2020-01-01.jsonl"
    today = tmp_path / f"{dt.date.today().isoformat()}.jsonl"
    stale.write_text("{}\n", encoding="utf-8")
    today.write_text('{"event":"prior"}\n', encoding="utf-8")

    audit = Audit(tmp_path)
    assert not stale.exists()
    assert today.exists()

    secret = "hunter2-door-code-4711"
    audit.step(
        Step(
            1,
            Call("write", {"element": 3, "text": secret, "mode": "replace"}),
            Outcome("ok", secret, effect=EffectStatus.OBSERVED),
            12.4,
            3,
        )
    )
    audit.step(
        Step(
            2,
            Call("open_url", {"url": f"https://example.com/?q={secret}"}),
            Outcome("ok", "opened", effect=EffectStatus.OBSERVED),
            5.0,
            2.0,
        )
    )
    audit.confirmation(strict=True, approved=False)
    audit.result(Result("done", f"secret is {secret}", []), 1.26)

    raw = today.read_text(encoding="utf-8")
    assert secret not in raw
    lines = [json.loads(line) for line in raw.splitlines()[1:]]
    assert lines[0]["args"] == {"element": 3, "text": f"{len(secret)} chars", "mode": "replace"}
    assert lines[1]["args"]["url"].endswith(" chars")
    assert lines[2]["event"] == "confirm"
    assert lines[3] == {**lines[3], "event": "end", "end": "done", "steps": 0, "seconds": 1.3}

    monkeypatch.setattr(Path, "open", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    audit.confirmation(strict=False, approved=True)
    assert "cannot write the step log" in caplog.text


# --- tips & config ------------------------------------------------------------------------------------------------


def test_tips_lookup_and_user_override() -> None:
    assert "ctrl+s" in tip_for("Notepad.EXE").casefold()
    assert "ctrl+s" in tip_for("notepad").casefold()
    assert tip_for("unknown-program.exe") == ""
    assert tip_for("notepad.exe", {"notepad": "  Custom   tip  "}) == "Custom tip"
    assert len(tip_for("notepad.exe", {"notepad": "x" * (MAX_TIP + 50)})) == MAX_TIP


def test_config_load_and_instructions(tmp_path: Path) -> None:
    defaults = load(tmp_path / "missing.toml")
    assert defaults == Config()

    good = tmp_path / "config.toml"
    good.write_text('talk_key = "Pause"\nspeak = false\nspeech_speed = 1.5\n', encoding="utf-8")
    loaded = load(good)
    assert (loaded.talk_key, loaded.speak, loaded.speech_speed) == ("pause", False, 1.5)

    for bad_text in ("unknown_key = 1\n", 'talk_key = "f99"\n', "speech_speed = 9.0\n", "not = [valid toml\n"):
        bad = tmp_path / "bad.toml"
        bad.write_text(bad_text, encoding="utf-8")
        with pytest.raises(ConfigError):
            load(bad)

    assert instructions(tmp_path / "missing.md") == ""
    note = tmp_path / "instructions.md"
    note.write_text(
        "<!-- ignore -->\n  <!-- indented -->\nPrefer metric.\n" + ("a" * MAX_INSTRUCTIONS), encoding="utf-8"
    )
    out = instructions(note)
    assert "ignore" not in out
    assert out.startswith("Prefer metric.")
    assert len(out) == MAX_INSTRUCTIONS


# --- chat ---------------------------------------------------------------------------------------------------------


def test_chat_streams_and_aborts_cleanly() -> None:
    def stream_ok(_request: httpx.Request) -> httpx.Response:
        body = (
            'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            'data: {"choices":[]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body.encode("utf-8"))

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(stream_ok)) as client:
        assert chat(client, {"messages": []}) == "Hello"

        class Aborted(RuntimeError):
            pass

        def abort_immediately() -> None:
            raise Aborted("stopped")

        with pytest.raises(Aborted):
            chat(client, {"messages": []}, check=abort_immediately)

    for status, payload in (
        (500, b"boom"),
        (200, b'data: {"error":{"message":"bad"}}\n\n'),
        (200, b"data: {not-json}\n\n"),
    ):
        transport = httpx.MockTransport(lambda _req, s=status, p=payload: httpx.Response(s, content=p))
        with httpx.Client(base_url="http://127.0.0.1", transport=transport) as client, pytest.raises(ChatError):
            chat(client, {"messages": []})


# --- scripts/fetch_models.py (T12) --------------------------------------------------------------------------------


def test_fetch_models_verification_and_security(tmp_path: Path, monkeypatch) -> None:
    fm = _load_fetch_models()
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    monkeypatch.setattr(fm, "MODELS_DIR", models_dir)
    monkeypatch.setattr(fm.time, "sleep", lambda _s: None)

    assert fm.safe_target("holo/model.gguf") == (models_dir / "holo" / "model.gguf").resolve()
    with pytest.raises(ValueError, match="escapes"):
        fm.safe_target("../escape.gguf")
    with pytest.raises(ValueError, match="escapes"):
        fm.safe_target(str(tmp_path / "outside.gguf"))

    payload = b"hello model weights"
    digest = hashlib.sha256(payload).hexdigest()
    entry = {"path": "holo/model.gguf", "url": "https://example.invalid/m", "size": len(payload), "sha256": digest}
    target = fm.safe_target(entry["path"])

    assert fm.verify(entry, target) == "missing"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"short")
    assert "size" in (fm.verify(entry, target) or "")
    target.write_bytes(payload)
    assert fm.verify({**entry, "sha256": ""}, target) == "no sha256 in the lock file"
    assert fm.verify({**entry, "sha256": "0" * 64}, target) == "sha256 mismatch"
    assert fm.verify(entry, target) is None

    # Oversize server response is rejected before filling disk.
    oversize_entry = {**entry, "path": "holo/over.gguf", "size": 4}
    over_transport = httpx.MockTransport(lambda _r: httpx.Response(200, content=b"123456789"))
    with httpx.Client(transport=over_transport) as client, pytest.raises(fm.OversizeError):
        fm.download(client, oversize_entry, fm.safe_target(oversize_entry["path"]))

    # Bad bytes on attempt 1 are discarded, clean bytes on attempt 2 succeed atomically without .part leftover.
    attempts = 0

    def flaky(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(200, content=b"X" * len(payload) if attempts == 1 else payload)

    dl_target = fm.safe_target("holo/clean.gguf")
    with httpx.Client(transport=httpx.MockTransport(flaky)) as client:
        fm.download(client, entry, dl_target)
    assert dl_target.read_bytes() == payload
    assert not dl_target.with_name(dl_target.name + ".part").exists()

    # Engine unpack strips ../ zip-slip paths and detects missing/tampered/foreign DLLs.
    archive = tmp_path / "engine.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../../evil/llama-server.exe", b"server-bin")
        bundle.writestr("sub/ggml.dll", b"dll-bin")
    bin_dir = models_dir / "engine" / "bin"
    fm.unpack_engine([archive], bin_dir)
    assert fm.engine_problems([archive], bin_dir) == []
    (bin_dir / "foreign.dll").write_bytes(b"bad")
    assert "foreign.dll: does not belong here" in fm.engine_problems([archive], bin_dir)
    (bin_dir / "foreign.dll").unlink()
    (bin_dir / "ggml.dll").write_bytes(b"tampered")
    assert "ggml.dll: differs from the verified archive" in fm.engine_problems([archive], bin_dir)


# --- desktop helpers & doctor -------------------------------------------------------------------------------------


def test_desktop_pure_helpers() -> None:
    assert with_extension("bill", "invoice.txt") == "bill.txt"
    assert with_extension("bill.md", "invoice.txt") == "bill.md"
    assert is_rename_box(element("Edit", "Name", focused=True), window("Docs", "explorer.exe"))
    assert not is_rename_box(element("Edit", "Search", focused=True), window("Docs", "explorer.exe"))

    assert can_set_directly(element("Edit", "Body", value="hi"), outward=True, mode="replace")
    assert not can_set_directly(element("Edit", "Body", value="hi", multiline=True), outward=True, mode="add")

    w1 = window("Notes", "notepad.exe", hwnd=1)
    w2 = window("Dialog", "notepad.exe", hwnd=2)
    e1 = element("Button", "Play", id=1, runtime_id=(1, 1), on=False)
    e1_on = element("Button", "Play", id=1, runtime_id=(1, 1), on=True)
    snap1 = snapshot(e1, active=w1)
    assert 'window "Dialog" opened' in describe_change(snap1, snapshot(e1, active=w1, others=(w2,)), None)
    assert describe_change(snap1, snapshot(e1_on, active=w1), e1) == "it is now on"
    assert describe_change(snap1, snapshot(e1, active=w1), e1) == ""
    assert "Play" in readable_text(snap1)


def test_doctor_run_checks_counts_problems(monkeypatch) -> None:
    ok_check = lambda: iter([doctor.Finding("ok", "Test", "good"), doctor.Finding("note", "Note", "ok")])  # noqa: E731
    bad_check = lambda: iter([doctor.Finding("problem", "GPU", "full")])  # noqa: E731
    boom_check = lambda: (_ for _ in ()).throw(OSError("boom"))  # noqa: E731

    monkeypatch.setattr(doctor, "check_models", ok_check)
    monkeypatch.setattr(doctor, "check_gpu", ok_check)
    monkeypatch.setattr(doctor, "check_audio", lambda _c: ok_check())
    monkeypatch.setattr(doctor, "check_screens", ok_check)
    monkeypatch.setattr(doctor, "check_guard", lambda _c: ok_check())
    monkeypatch.setattr(doctor, "check_rights", ok_check)
    # It reads the real input desktop, which is not "Default" while the screen is locked or UAC asks.
    monkeypatch.setattr(doctor, "check_prompts", ok_check)
    # It reads the ways learnt from the owner's tasks (CR18), which a test must not.
    monkeypatch.setattr(doctor, "check_experience", lambda _c: ok_check())
    # It asks the owner's running app over its pipe (CR11), which a test must never connect to.
    monkeypatch.setattr(doctor, "check_mcp", lambda _c: ok_check())
    assert doctor.run_checks(Config()) == 0

    monkeypatch.setattr(doctor, "check_gpu", bad_check)
    assert doctor.run_checks(Config()) == 1

    monkeypatch.setattr(doctor, "check_gpu", boom_check)
    assert doctor.run_checks(Config()) == 1


def test_bar_show_display_emits_no_negative_size_warnings() -> None:
    qt = QApplication.instance() or QApplication([])
    assert qt is not None
    warnings: list[str] = []
    previous = qInstallMessageHandler(lambda _kind, _ctx, message: warnings.append(message))
    try:
        bar = Bar(theme.NIGHT)
        for display in (
            Display("loading", "Getting ready", "Loading the models."),
            Display("ready", "Ready", "Hold Right Alt and speak."),
            Display("confirm", 'Click "Delete"?', "This may not be undone.", seconds=15),
            Display("done", "Done"),
        ):
            bar.show_display(display)
        bar.close()
    finally:
        qInstallMessageHandler(previous)
    assert not [w for w in warnings if "Negative sizes" in w]


def test_the_bar_moves_to_a_spot_that_covers_nothing_in_use(monkeypatch) -> None:
    """Found live: moving off the sheet put the bar on top of Paint's colours, so the green button was "covered"."""
    from openskydive import app as application
    from openskydive.geometry import Rect

    spots = {
        "bottom": Rect(800, 1300, 1700, 1480),
        "top": Rect(800, 20, 1700, 200),
        "top right": Rect(1640, 20, 2540, 200),
    }
    bar = type("PretendBar", (), {"isVisible": lambda _: True, "winId": lambda _: 1, "spot": "bottom"})()
    bar.place = lambda _monitor, spot: setattr(bar, "spot", spot)
    app = object.__new__(application.App)
    app.bar, app._monitor = bar, None
    monkeypatch.setattr(application.windows, "rect_of", lambda _hwnd: spots.get(bar.spot, Rect(0, 0, 2560, 1600)))
    sheet, colours = Rect(300, 300, 2300, 1400), Rect(1178, 108, 1540, 180)
    app._targets = ()
    app._keep_clear()
    assert bar.spot == "bottom"
    app._targets = (sheet,)
    app._keep_clear()
    assert bar.spot == "top"
    app._targets = (sheet, colours)
    app._keep_clear()
    assert bar.spot == "top right"
    app._targets = (Rect(0, 0, 2560, 1600),)
    app._keep_clear()
    assert bar.spot == "top"
