"""Taking back what a task typed over in a field of another app (CR59), after the competitor's undo log.

A verified write keeps the field's complete value before and after; "undo that" with nothing else to take back puts
the old value back, only while the field still shows exactly what was typed.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import desktop, typed_undo
from openskydive.desktop import EffectStatus, Outcome
from openskydive.everyday import Everyday
from openskydive.geometry import Point
from openskydive.policy import Policy
from openskydive.tools import Call
from openskydive.typed_undo import TypedField, TypedUndo
from openskydive.uia import UiaError
from pretend_pc import Later, PretendPC, Screen
from test_safety_parity import Asker, FixedGrounder, fake_desktop

NOTEPAD = window("Untitled - Notepad", "notepad.exe")
NOW = dt.datetime(2026, 12, 29, 21, 15, tzinfo=dt.UTC)


def field(**changes: object) -> TypedField:
    """One field that was typed over in Notepad."""
    base = {
        "hwnd": 100,
        "pid": 1,
        "exe": "notepad.exe",
        "title": "Untitled - Notepad",
        "runtime_id": (7,),
        "automation_id": "nameBox",
        "type": "Edit",
        "name": "Name",
        "before": "old text",
        "after": "new text",
        "at": time.monotonic(),
    }
    return TypedField(**{**base, **changes})  # type: ignore[arg-type]


class FieldUia:
    """Accessibility with editable fields; setting a value is what the provider would show afterwards."""

    def __init__(self, rows: dict[int, tuple[object, ...]]) -> None:
        self.rows = {hwnd: list(els) for hwnd, els in rows.items()}
        self.set: list[tuple[int, str]] = []
        # What the fake desktop's hands read to know what was sent.
        self.events: list[tuple[str, object]] = []

    def snapshot(self, hwnd: int, _popups: list[int], _goal: str, *, beyond: bool = True) -> tuple[tuple, int]:
        rows = tuple(self.rows.get(hwnd, ()))
        return rows, len(rows)

    def live(self, chosen: object) -> object:
        for found in self.rows.get(chosen.hwnd, ()):  # type: ignore[attr-defined]
            if found.id == chosen.id:  # type: ignore[attr-defined]
                return found
        raise UiaError("element gone")

    def set_value(self, chosen: object, text: str) -> bool:
        self.set.append((chosen.id, text))  # type: ignore[attr-defined]
        rows = self.rows[chosen.hwnd]  # type: ignore[attr-defined]
        rows[rows.index(next(e for e in rows if e.id == chosen.id))] = replace(  # type: ignore[attr-defined]
            chosen,
            value=text,
            value_complete=True,  # type: ignore[attr-defined]
        )
        return True

    def scroll_into_view(self, _chosen: object) -> None: ...
    def has_focus(self, _chosen: object) -> bool:
        return False

    def focused(self) -> None:
        return None

    def at_point(self, _point: Point, _hwnd: int) -> None:
        return None


def prepared(monkeypatch: pytest.MonkeyPatch, uia: FieldUia, listed: list, policy: str = "write the name") -> object:
    """A desktop in front of ``listed`` windows, whose fields ``uia`` holds."""
    hands = fake_desktop(Policy(policy), Asker(answer=True), grounder=FixedGrounder(Point(0, 0)), uia=uia)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _own=frozenset(): listed)
    monkeypatch.setattr(desktop.windows, "foreground", lambda _own=frozenset(): listed[0].hwnd if listed else 0)
    monkeypatch.setattr(desktop.windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(desktop.win32, "wake_accessibility", lambda _hwnd: False)
    return hands


@pytest.fixture(autouse=True)
def _empty_store() -> None:
    typed_undo.clear()


# --- the store --------------------------------------------------------------------------------------------------------


def test_entries_expire_and_are_taken_once() -> None:
    now = [100.0]
    store = TypedUndo(limit=5, ttl=10.0, clock=lambda: now[0])
    store.remember(field(at=100.0))
    assert store.take() == field(at=100.0)
    assert store.take() is None
    store.remember(field(at=100.0))
    now[0] = 111.0
    assert store.take() is None
    assert len(store) == 0


def test_the_newest_entry_is_taken_and_the_oldest_beyond_the_limit_are_dropped() -> None:
    store = TypedUndo(limit=2, ttl=10.0, clock=lambda: 0.0)
    for after in ("one", "two", "three"):
        store.remember(field(after=after, at=0.0))
    assert store.take() is not None and store.take() is not None and store.take() is None


def test_threads_may_remember_at_once_and_clear_empties_the_store() -> None:
    store = TypedUndo(limit=500, ttl=10.0, clock=lambda: 0.0)

    def remember_many(number: int) -> None:
        for i in range(50):
            store.remember(field(after=f"{number}-{i}", at=0.0))

    threads = [threading.Thread(target=remember_many, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(store) == 200
    store.clear()
    assert len(store) == 0 and store.take() is None


# --- what is kept -----------------------------------------------------------------------------------------------------


def write(hands: object, chosen, seen, text: str, mode: str = "replace", goal: str = "write it") -> Outcome:
    return hands.perform(Call("write", {"element": chosen.id, "text": text, "mode": mode}), seen, goal)  # type: ignore[attr-defined]


def test_a_verified_write_is_kept_and_put_back(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="old text", runtime_id=(7,), automation_id="nameBox")
    uia = FieldUia({100: (box,)})
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    outcome = write(hands, box, snapshot(box, active=NOTEPAD), "new text")
    assert outcome.status == "ok" and outcome.effect is EffectStatus.VERIFIED
    assert typed_undo.count() == 1

    back = hands.undo_typed()  # type: ignore[attr-defined]
    assert back is not None and back.status == "ok"
    assert uia.rows[100][0].value == "old text"
    assert '"old text"' in back.text and typed_undo.take() is None


def test_appending_is_undone_as_the_whole_previous_value(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="old text", runtime_id=(7,), automation_id="nameBox")
    uia = FieldUia({100: (box,)})
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    assert write(hands, box, snapshot(box, active=NOTEPAD), " more", mode="add").status == "ok"
    assert hands.undo_typed().status == "ok"  # type: ignore[attr-defined]
    assert uia.rows[100][0].value == "old text"


def test_nothing_is_kept_for_a_secret_an_outward_app_a_rename_or_an_unread_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases: list[tuple[str, object]] = []
    password = element("Edit", "Password", id=1, hwnd=100, password=True, value="", runtime_id=(1,))
    cases.append(("password", password))
    chrome = window("Gmail - Chrome", "chrome.exe", hwnd=200)
    cases.append(("outward", (chrome, element("Edit", "Message", id=1, hwnd=200, value="hi", runtime_id=(2,)))))
    explorer = window("Documents - File Explorer", "explorer.exe", hwnd=300)
    rename = element("Edit", "report.pdf", id=1, hwnd=300, value="report.pdf", focused=True, runtime_id=(3,))
    cases.append(("rename", (explorer, rename)))
    cut = element("Edit", "Name", id=1, hwnd=100, value="old", value_complete=False, runtime_id=(4,))
    cases.append(("incomplete", cut))
    secret = element("Edit", "Notes", id=1, hwnd=100, value="api key sk-abcdefghijklmnop123456", runtime_id=(5,))
    cases.append(("secret", secret))
    for name, case in cases:
        typed_undo.clear()
        active, box = (NOTEPAD, case) if not isinstance(case, tuple) else case
        hands = prepared(monkeypatch, FieldUia({active.hwnd: (box,)}), [active])
        hands._remember_typed(  # type: ignore[attr-defined]
            Outcome("ok", "the field now contains the text", effect=EffectStatus.VERIFIED), box, active, "new text"
        )
        assert typed_undo.count() == 0, name


# --- putting it back --------------------------------------------------------------------------------------------------


def test_a_field_changed_since_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="old text", runtime_id=(7,))
    uia = FieldUia({100: (box,)})
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    assert write(hands, box, snapshot(box, active=NOTEPAD), "new text").status == "ok"
    uia.rows[100][0] = replace(box, value="new text edited by the owner")
    back = hands.undo_typed()  # type: ignore[attr-defined]
    assert back is not None and back.status == "failed"
    assert "other text" in back.text and uia.rows[100][0].value == "new text edited by the owner"


def test_a_closed_window_or_another_programs_window_is_not_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="old text", runtime_id=(7,))
    uia = FieldUia({100: (box,)})
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    assert write(hands, box, snapshot(box, active=NOTEPAD), "new text").status == "ok"
    typed_undo.remember(field())
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _own=frozenset(): [])
    gone = hands.undo_typed()  # type: ignore[attr-defined]
    assert gone is not None and gone.status == "failed" and "gone" in gone.text

    typed_undo.remember(field())
    other = window("Other - Notepad", "notepad.exe", hwnd=100, pid=9)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _own=frozenset(): [other])
    assert "another program" in hands.undo_typed().text  # type: ignore[attr-defined]


def test_the_field_is_found_again_by_automation_id_or_by_a_unique_name(monkeypatch: pytest.MonkeyPatch) -> None:
    typed_undo.remember(field(runtime_id=()))
    box = element("Edit", "Name", id=1, hwnd=100, value="new text", runtime_id=(), automation_id="nameBox")
    uia = FieldUia({100: (box,)})
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    assert hands.undo_typed().status == "ok"  # type: ignore[attr-defined]
    assert uia.rows[100][0].value == "old text"

    typed_undo.remember(field(runtime_id=(), automation_id=""))
    uia.rows[100] = [
        element("Edit", "Name", id=1, hwnd=100, value="new text", runtime_id=()),
        element("Edit", "Name", id=2, hwnd=100, value="other", runtime_id=()),
    ]
    back = hands.undo_typed()  # type: ignore[attr-defined]
    assert back is not None and back.status == "failed" and "could not find" in back.text


def test_nothing_typed_leaves_the_store_empty_and_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    uia = FieldUia({100: (element("Edit", "Name", id=1, hwnd=100, value="x", runtime_id=(7,)),)})
    assert prepared(monkeypatch, uia, [NOTEPAD]).undo_typed() is None  # type: ignore[attr-defined]


# --- "undo that" ------------------------------------------------------------------------------------------------------


def test_undo_that_puts_back_typed_text_when_nothing_of_ours_is_left() -> None:
    class Hands:
        def __init__(self) -> None:
            self.asked = 0

        def undo_typed(self) -> Outcome:
            self.asked += 1
            return Outcome("ok", 'put back "old text" in Edit "Name"')

    hands = Hands()
    everyday = Everyday(PretendPC(), later=Later())  # type: ignore[arg-type]
    result = everyday.handle(("undo that",), hands, Screen(), lambda _step: None)  # type: ignore[arg-type]
    assert result is not None and result.message == 'Put back "old text" in Edit "Name".'
    assert hands.asked == 1


def test_undo_that_falls_through_when_nothing_was_typed_or_nothing_could_be_put_back() -> None:
    class Nothing:
        def undo_typed(self) -> None:
            return None

    class Refused:
        def undo_typed(self) -> Outcome:
            return Outcome("failed", "the window where I typed is gone, so nothing was changed")

    everyday = Everyday(PretendPC(), later=Later())  # type: ignore[arg-type]
    assert everyday.handle(("undo that",), Nothing(), Screen(), lambda _step: None) is None  # type: ignore[arg-type]
    said = everyday.handle(("undo that",), Refused(), Screen(), lambda _step: None, french=True)  # type: ignore[arg-type]
    assert said is not None and said.end == "fail"
    assert "Je n'ai pas pu remettre le texte d'avant" in said.message
    told = everyday.handle(("undo that",), Refused(), Screen(), lambda _step: None)  # type: ignore[arg-type]
    assert told is not None and "I did not take that back" in told.message


def test_our_own_change_is_taken_back_before_typed_text() -> None:
    class Hands:
        asked = 0

        def undo_typed(self) -> Outcome:
            self.asked += 1
            return Outcome("ok", "should not be called")

    everyday = Everyday(PretendPC(), clock=lambda: 1.0, now=lambda: NOW, later=Later())  # type: ignore[arg-type]
    taken = []
    everyday.did("turn it down", "Volume 30 percent.", lambda: taken.append(True) or True)
    hands = Hands()
    result = everyday.handle(("undo that",), hands, Screen(), lambda _step: None)  # type: ignore[arg-type]
    assert result is not None and "took that back" in result.message
    assert taken == [True] and hands.asked == 0


def test_deleting_the_history_forgets_what_was_typed() -> None:
    from openskydive.session import Session

    typed_undo.remember(field())
    fake = SimpleNamespace(_finished=[1], _resume_note="note", recent=SimpleNamespace(hide=lambda: None))
    Session.clear_recent_requests(fake)  # type: ignore[arg-type]
    assert typed_undo.count() == 0 and fake._finished == [] and fake._resume_note is None
