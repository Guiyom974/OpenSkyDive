"""Tests for CR21: owner-entered secrets never reach models, logs, history, or the clipboard."""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import element, snapshot, window
from openskydive.agent import Agent
from openskydive.audit import Audit
from openskydive.config import Config
from openskydive.desktop import Desktop
from openskydive.history import describe_entry
from openskydive.policy import Policy, Tier
from openskydive.state import SecretRequest
from openskydive.tools import Call, Choices, InvalidCallError, action_schema, validate
from test_agent import CalmWatch, ScriptedPlanner

MARKER = "unit-test-secret-7f29c85d"
PASSWORD = element("Edit", "Password", id=7, password=True, focused=True, patterns=frozenset({"Value"}))
SIGN_IN = window("Sign in - Example", "chrome.exe", hwnd=100, pid=42)
ADDRESS = "https://example.org/login"


class Guard(CalmWatch):
    """A guard that also permits the guarded input fallback."""

    def check(self, _since: float) -> None:
        return None

    def seen(self) -> int:
        return 0

    def confirm_seen(self, _before: int, _events: int) -> None:
        return None


class FakeUia:
    """Controllable UIA state for secret-target revalidation."""

    def __init__(self, current=PASSWORD) -> None:
        self.current = current
        self.written: list[str] = []
        self.focus_ok = True
        self.value_supported = True
        self.current_address = ADDRESS

    def live(self, _chosen):
        return self.current

    def set_value(self, _chosen, text: str) -> bool:
        if not self.value_supported:
            return False
        self.written.append(text)
        return True

    def has_focus(self, _chosen) -> bool:
        return self.focus_ok

    def address(self, _hwnd: int) -> str:
        return self.current_address


class FakeInputs:
    """Records guarded SendInput fallback text without touching Windows."""

    def __init__(self) -> None:
        self.typed: list[str] = []

    def type_text(self, text: str, _hwnd: int, _since: float) -> None:
        self.typed.append(text)


class FakeInterface:
    """Returns one synthetic owner-entered value and records every panel request."""

    def __init__(self, value: bytearray | None = None) -> None:
        self.value = value
        self.requests: list[SecretRequest] = []
        self.confirmations: list[object] = []
        self.on_ask: Callable[[], None] | None = None

    def ask_secret(self, request: SecretRequest) -> bytearray | None:
        self.requests.append(request)
        if callable(self.on_ask):
            self.on_ask()
        return self.value

    def confirm(self, question: object) -> bool:
        self.confirmations.append(question)
        return False

    def highlight(self, *_args) -> None:
        return None


def make_desktop(
    monkeypatch: pytest.MonkeyPatch,
    *,
    said: str = "sign in to example.org",
    value: bytearray | None = None,
    enabled: bool = True,
    current=PASSWORD,
    active=SIGN_IN,
):
    """Build a Desktop with fake UIA, owner panel, and window functions."""
    uia = FakeUia(current)
    ui = FakeInterface(value)
    desk = Desktop(Guard(), uia, Policy(said), ui, [], secret_box=enabled)  # type: ignore[arg-type]
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment]
    monkeypatch.setattr("openskydive.desktop.windows.exists", lambda _hwnd: True)
    monkeypatch.setattr("openskydive.desktop.windows.describe", lambda _hwnd: active)
    monkeypatch.setattr("openskydive.desktop.windows.foreground", lambda _own: active.hwnd)
    return desk, uia, ui, inputs


def secret_call() -> Call:
    """Return the planner action that asks the owner for a secret."""
    return Call("ask_secret", {"element": PASSWORD.id})


def test_secret_box_is_opt_in_and_off_by_default(tmp_path: Path) -> None:
    assert Config().secret_box is False
    path = tmp_path / "config.toml"
    from openskydive import config as cfg

    saved = cfg.save({"secret_box": True}, path=path)
    assert saved.secret_box is True
    assert "secret_box = true" in path.read_text(encoding="utf-8")


def test_planner_can_request_a_secret_but_cannot_write_a_password() -> None:
    fields = {PASSWORD.key(): PASSWORD.id}
    choices = Choices(elements=fields, secret_fields=fields)
    call = validate({"action": {"tool": "ask_secret", "element": PASSWORD.key()}}, choices)
    assert call == secret_call()
    schema = action_schema(choices)
    assert any(
        option["properties"]["tool"]["const"] == "ask_secret" for option in schema["properties"]["action"]["anyOf"]
    )
    with pytest.raises(InvalidCallError):
        validate({"action": {"tool": "write", "element": PASSWORD.key(), "text": MARKER, "mode": "replace"}}, choices)


def test_policy_secret_box_requires_enabled_user_origin_and_secret_field() -> None:
    assert Policy("sign in").ask_secret(PASSWORD, SIGN_IN, enabled=False, address=ADDRESS).tier is Tier.REFUSE
    assert Policy.for_agent("Codex").ask_secret(PASSWORD, SIGN_IN, enabled=True, address=ADDRESS).tier is Tier.REFUSE
    ordinary = element("Edit", "Display name", id=8)
    assert Policy("sign in").ask_secret(ordinary, SIGN_IN, enabled=True, address=ADDRESS).tier is Tier.REFUSE
    key_field = element("Edit", "API token", id=9)
    local = window("Settings", "settings.exe")
    assert Policy("add an API token").ask_secret(key_field, local, enabled=True).tier is Tier.RUN
    assert Policy("add an API token").write(key_field, local, MARKER, "replace").tier is Tier.REFUSE


@pytest.mark.parametrize(
    "blocked",
    [
        window("Example Bank", "chrome.exe"),
        window("Vault", "1password.exe"),
        window("Administrator", "app.exe", elevated=True),
    ],
)
def test_policy_secret_box_keeps_sensitive_windows_refused(blocked) -> None:
    field = element("Edit", "Password", password=True, hwnd=blocked.hwnd)
    verdict = Policy("sign in to example.org", ("bank",)).ask_secret(field, blocked, enabled=True, address=ADDRESS)
    assert verdict.tier is Tier.REFUSE


def test_policy_browser_address_must_be_one_the_owner_named() -> None:
    assert (
        Policy("sign in to example.org").ask_secret(PASSWORD, SIGN_IN, enabled=True, address=ADDRESS).tier is Tier.RUN
    )
    for bad in ("", "https://example.org.evil.test/login", "https://user:pass@example.org/login", "file:///etc/passwd"):
        verdict = Policy("sign in to example.org").ask_secret(PASSWORD, SIGN_IN, enabled=True, address=bad)
        assert verdict.tier is Tier.REFUSE, bad


def test_named_key_field_value_never_reaches_model_or_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    field = element("Edit", "API token", id=7, value=MARKER, focused=True, patterns=frozenset({"Value"}))
    local = window("Settings", "settings.exe", hwnd=100, pid=42)
    secret = bytearray(MARKER, "utf-8")
    desk, _uia, ui, _inputs = make_desktop(
        monkeypatch, said="add an API token", value=secret, current=field, active=local
    )
    assert MARKER not in field.line()
    outcome = desk.perform(secret_call(), snapshot(field, active=local), "add an API token")
    assert outcome.status == "ok"
    assert ui.requests[0].element.value == ""
    assert MARKER not in str(ui.requests)


def test_desktop_disabled_or_cancelled_never_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    for enabled, value in ((False, bytearray(MARKER, "utf-8")), (True, None)):
        desk, uia, ui, inputs = make_desktop(monkeypatch, enabled=enabled, value=value)
        outcome = desk.perform(secret_call(), snapshot(PASSWORD, active=SIGN_IN), "sign in")
        assert outcome.status in {"failed", "declined"}
        assert not uia.written and not inputs.typed
        if enabled:
            assert len(ui.requests) == 1
        else:
            assert not ui.requests


def test_desktop_writes_once_with_value_pattern_then_zeroizes(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = bytearray(MARKER, "utf-8")
    desk, uia, ui, inputs = make_desktop(monkeypatch, value=secret)
    outcome = desk.perform(secret_call(), snapshot(PASSWORD, active=SIGN_IN), "sign in")
    assert outcome.status == "ok"
    assert uia.written == [MARKER]
    assert not inputs.typed
    assert secret == bytearray(len(secret))
    assert len(ui.requests) == 1
    request = ui.requests[0]
    assert request.address == ADDRESS
    assert MARKER not in outcome.text

    second = desk.perform(secret_call(), snapshot(PASSWORD, active=SIGN_IN), "sign in")
    assert second.status == "failed"
    assert uia.written == [MARKER]


def test_desktop_sendinput_fallback_is_guarded_and_zeroized(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = bytearray(MARKER, "utf-8")
    desk, uia, _ui, inputs = make_desktop(monkeypatch, value=secret)
    uia.value_supported = False
    outcome = desk.perform(secret_call(), snapshot(PASSWORD, active=SIGN_IN), "sign in")
    assert outcome.status == "ok"
    assert inputs.typed == [MARKER]
    assert secret == bytearray(len(secret))


@pytest.mark.parametrize("change", ["title", "pid", "runtime", "focus", "password", "foreground"])
def test_desktop_field_or_window_swap_discards_secret(monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from dataclasses import replace

    secret = bytearray(MARKER, "utf-8")
    active = SIGN_IN
    if change == "title":
        active = window("Changed", SIGN_IN.exe, hwnd=SIGN_IN.hwnd, pid=SIGN_IN.pid)
    elif change == "pid":
        active = window(SIGN_IN.title, SIGN_IN.exe, hwnd=SIGN_IN.hwnd, pid=999)
    desk, uia, ui, inputs = make_desktop(monkeypatch, value=secret, active=active)
    if change == "runtime":
        ui.on_ask = lambda: setattr(uia, "current", replace(PASSWORD, runtime_id=(1, 2, 3)))
    elif change == "password":
        ui.on_ask = lambda: setattr(uia, "current", replace(PASSWORD, password=False, name="Display name"))
    elif change == "focus":
        uia.focus_ok = False
    elif change == "foreground":
        monkeypatch.setattr("openskydive.desktop.windows.foreground", lambda _own: 555)
    outcome = desk.perform(secret_call(), snapshot(PASSWORD, active=SIGN_IN), "sign in")
    assert outcome.status == "failed"
    assert not uia.written and not inputs.typed
    assert secret == bytearray(len(secret))


def test_model_requests_and_audit_history_never_contain_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = bytearray(MARKER, "utf-8")
    desk, _uia, _ui, _inputs = make_desktop(monkeypatch, value=secret)
    seen = snapshot(PASSWORD, active=SIGN_IN)
    monkeypatch.setattr(desk, "observe", lambda _goal, **_kwargs: seen)
    planner = ScriptedPlanner(secret_call(), Call("done", {"message": "Signed in."}))
    result = Agent(planner, desk, Guard()).run("sign in to example.org")  # type: ignore[arg-type] - scripted test planner
    assert result.end == "done"
    assert MARKER not in str([vars(situation) for situation in planner.situations])

    audit = Audit(tmp_path)
    audit.begin("sign in")
    for step in result.steps:
        audit.step(step)
    raw = "\n".join(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.jsonl"))
    assert MARKER not in raw
    entries = [json.loads(line) for line in raw.splitlines()]
    secret_entries = [entry for entry in entries if entry.get("tool") == "ask_secret"]
    assert secret_entries and secret_entries[0]["status"] == "ok"
    assert describe_entry(secret_entries[0], "en")
    assert MARKER not in describe_entry(secret_entries[0], "en")


def test_secret_value_repr_and_ui_cancel_never_expose_marker() -> None:
    module = importlib.import_module("openskydive.secret_box")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from openskydive import theme

    request = module.SecretRequest(SIGN_IN, PASSWORD, ADDRESS)
    panel = module.SecretBoxWindow(theme.DAY, request)
    assert panel.input.echoMode().name == "Password"
    panel.input.setText(MARKER)
    panel.cancel()
    assert panel.input.text() == ""
    assert MARKER not in repr(panel)
    app.processEvents()


def test_secret_ui_submit_transfers_one_bytearray_and_clears_input() -> None:
    module = importlib.import_module("openskydive.secret_box")
    from openskydive import theme

    panel = module.SecretBoxWindow(theme.NIGHT, module.SecretRequest(SIGN_IN, PASSWORD, ADDRESS))
    accepted: list[bytearray] = []
    panel.accepted.connect(accepted.append)
    panel.input.setText(MARKER)
    panel.submit()
    assert len(accepted) == 1
    assert accepted[0] == bytearray(MARKER, "utf-8")
    assert panel.input.text() == ""
    accepted[0][:] = b"\0" * len(accepted[0])
    assert accepted[0] == bytearray(len(accepted[0]))


def test_settings_safety_page_round_trips_secret_box() -> None:
    from PySide6.QtWidgets import QApplication

    from openskydive import theme
    from openskydive.settings_panel import SettingsWindow

    QApplication.instance() or QApplication([])
    panel = SettingsWindow(theme.DAY, Config())
    assert panel.secret_box_check.isChecked() is False
    panel.secret_box_check.setChecked(True)
    assert panel._collect_changes()["secret_box"] is True
    panel.refresh_from_config(Config(secret_box=True))
    assert panel.secret_box_check.isChecked() is True


def test_app_secret_panel_runs_in_ui_relay_and_returns_only_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    app_module = importlib.import_module("openskydive.app")
    secret_module = importlib.import_module("openskydive.secret_box")
    from openskydive import theme

    class Signals:
        def __init__(self) -> None:
            self.callbacks = []

        def connect(self, callback) -> None:
            self.callbacks.append(callback)

    class Panel:
        def __init__(self, _palette, _request, *, lang: str = "") -> None:
            self.accepted = Signals()
            self.cancelled = Signals()
            self.done = False

        def bring(self) -> None:
            self.done = True
            for callback in self.accepted.callbacks:
                callback(bytearray(MARKER, "utf-8"))

        def cancel(self) -> None:
            self.done = True
            for callback in self.cancelled.callbacks:
                callback()

    controller = app_module.App.__new__(app_module.App)
    controller._relay = SimpleNamespace(now=SimpleNamespace(emit=lambda function: function()))
    controller._palette = theme.DAY
    controller._language = ""
    controller.guard = Guard()
    monkeypatch.setattr(app_module, "SecretBoxWindow", Panel)
    result = controller.ask_secret(secret_module.SecretRequest(SIGN_IN, PASSWORD, ADDRESS))
    assert result == bytearray(MARKER, "utf-8")
    assert controller._secret_box is None
    result[:] = b"\0" * len(result)
