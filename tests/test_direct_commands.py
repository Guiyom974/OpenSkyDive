"""Tests for the commands that need no planner: read aloud, dictation, Settings pages, and the config key check."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openskydive import deixis, direct, doctor
from openskydive.desktop import Desktop, verified
from openskydive.geometry import Rect
from openskydive.quick import SETTINGS_PAGES, quick_call
from openskydive.session import Session
from openskydive.state import Element

EDIT = Element(3, "Edit", "Message", Rect(0, 0, 10, 10), 1, focused=True)


class Hands:
    """Stands in for the desktop: records what it is asked to do."""

    def __init__(self, page: object = None, focused: Element | None = EDIT) -> None:
        self.page, self.focused, self.calls = page, focused, []

    def read_front(self):
        return (verified("read the page"), self.page) if self.page else (SimpleNamespace(text="I cannot read it"), None)

    def observe(self, goal: str, **_: object) -> object:
        return SimpleNamespace(focused=self.focused)

    def perform(self, call, seen, goal):
        self.calls.append(call)
        return verified("typed the text")


@pytest.mark.parametrize(
    "said", ["read this page", "Read me the window aloud.", "read this out loud", "please read the document to me"]
)
def test_reading_aloud_is_recognised(said: str) -> None:
    assert direct.wants_reading(said)


@pytest.mark.parametrize("said", ["read my unread mail", "read this file and summarise it", "do not read this page"])
def test_other_requests_are_not_reading_aloud(said: str) -> None:
    assert not direct.wants_reading(said)
    assert direct.run(said, Hands(), lambda step: None) is None


def test_page_is_read_and_cut_at_a_sentence() -> None:
    page = SimpleNamespace(gist=lambda: "One sentence here. " * 200)
    result = direct.run("read this page", Hands(page), lambda step: None)
    assert result.end == "done"
    assert len(result.message) <= direct.MAX_SPOKEN + 40
    assert result.message.endswith("(there is more)")


def test_unreadable_window_is_said() -> None:
    result = direct.run("read this window", Hands(), lambda step: None)
    assert (result.end, result.message) == ("fail", "I cannot read it")


def test_dictation_adds_the_words_as_said_to_the_focused_field() -> None:
    hands, steps = Hands(), []
    result = direct.run("Dictate: Hello Anna, see you at 5 p.m.!", hands, steps.append)
    assert result.end == "done"
    assert hands.calls[0].args == {"element": 3, "text": "Hello Anna, see you at 5 p.m.!", "mode": "add"}
    assert len(steps) == 1


@pytest.mark.parametrize(
    "field",
    [
        None,
        Element(4, "Button", "Send", Rect(0, 0, 1, 1), 1, focused=True),
        Element(5, "Edit", "Password", Rect(0, 0, 1, 1), 1, focused=True, password=True),
    ],
)
def test_dictation_refuses_without_a_text_field(field: Element | None) -> None:
    hands = Hands(focused=field)
    result = direct.run("dictate my secret words", hands, lambda step: None)
    assert result.end == "fail"
    assert hands.calls == []


@pytest.mark.parametrize(
    ("said", "page"),
    [
        ("open bluetooth settings", "bluetooth"),
        ("show me the display settings", "display"),
        ("go to Windows Update settings", "windows update"),
        ("open wi-fi settings please", "wi-fi"),
    ],
)
def test_settings_page_is_opened_without_a_planner(said: str, page: str) -> None:
    found = quick_call(said, SimpleNamespace(active=None, windows=()), lambda name: False)
    assert found is not None
    assert found.call.tool == "open_app"
    assert found.call.args == {"name": f"{page} settings"}


def test_unknown_settings_page_goes_to_the_planner() -> None:
    assert quick_call("open secret settings", SimpleNamespace(active=None, windows=()), lambda name: False) is None


def test_every_settings_address_is_a_fixed_windows_settings_address() -> None:
    assert all(uri.startswith("ms-settings:") for uri in SETTINGS_PAGES.values())


def test_desktop_opens_the_fixed_address(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr("os.startfile", opened.append, raising=False)
    desk = SimpleNamespace(
        _installed=[],
        _background=False,
        _policy=SimpleNamespace(open_app=lambda *a, **k: None),
        _approve=lambda verdict: None,
        _wait_for_user=lambda: None,
        _start=lambda launch, name: (launch(), verified(name))[1],
    )
    outcome = Desktop._do_open_app(desk, SimpleNamespace(args={"name": "bluetooth settings"}), None, "")
    assert outcome.status == "ok"
    assert opened == ["ms-settings:bluetooth"]


def test_doctor_reports_a_key_in_the_config_without_showing_it(tmp_path: Path) -> None:
    key = "sk-" + "a1B2" * 12
    config = tmp_path / "config.toml"
    config.write_text(f'note = "{key}"\n', encoding="utf-8")
    (finding,) = doctor.check_config_keys(config)
    assert finding.level == "problem"
    assert key not in finding.text + finding.fix
    config.write_text('theme = "dark"\n', encoding="utf-8")
    assert [f.level for f in doctor.check_config_keys(config)] == ["ok"]
    assert list(doctor.check_config_keys(tmp_path / "absent.toml")) == []


def test_the_session_reads_aloud_before_anything_is_planned() -> None:
    hands = Hands(SimpleNamespace(gist=lambda: "The page says hello to you."))
    session = SimpleNamespace(
        _workflow=object(), macros=object(), policy=lambda words: None, hands=lambda *a: hands,
        _recorder=lambda on_step: (lambda step: None), _request_origin="",
    )  # fmt: skip
    result = Session._carry_out(session, "read this page", "read this page", None, None, lambda text: None)
    assert (result.end, result.message) == ("done", "The page says hello to you.")


@pytest.mark.parametrize("origin", ["mcp:helper", "phone"])
@pytest.mark.parametrize("request_words", ["read this page", "dictate hello there"])
def test_only_the_person_at_the_pc_gets_a_direct_command(
    monkeypatch: pytest.MonkeyPatch, origin: str, request_words: str
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(direct, "run", lambda request, *rest: ran.append(request))

    class Passed(Exception):
        pass

    def stop(words: str) -> None:
        raise Passed

    monkeypatch.setattr(deixis, "understand", stop)
    session = SimpleNamespace(
        _workflow=object(), macros=object(), policy=lambda words: None, hands=lambda *a: None,
        _recorder=lambda on_step: (lambda step: None), _request_origin=origin,
    )  # fmt: skip
    with pytest.raises(Passed):
        Session._carry_out(session, request_words, request_words, None, None, lambda text: None)
    assert ran == []
