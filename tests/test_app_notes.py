"""CR32: notes taught for one program, apart from the global notes and shown only while it is in front."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openskydive import app_notes
from openskydive.app_notes import AppMemoryStore, Command, NotesError
from openskydive.memory import MemoryStore
from openskydive.planner import Situation
from openskydive.tools import Choices


@pytest.fixture
def store(tmp_path: Path) -> AppMemoryStore:
    return AppMemoryStore(tmp_path / "app_memory.json")


OPEN = frozenset({"excel.exe", "notepad.exe", "chrome.exe", "python.exe", "pythonw.exe"})


@pytest.mark.parametrize(
    ("said", "command"),
    [
        (
            "In Excel, remember that the totals are on the second sheet",
            Command("add", "excel", "the totals are on the second sheet"),
        ),
        ("In Excel remember the totals are on sheet 2", Command("add", "excel", "the totals are on sheet 2")),
        ("Remember for this app: the export is under Tools", Command("add", "this app", "the export is under Tools")),
        ("Remember for Notepad, save with Ctrl+S", Command("add", "notepad", "save with Ctrl+S")),
        (
            "Dans Excel, retiens que les totaux sont sur la feuille 2",
            Command("add", "excel", "les totaux sont sur la feuille 2"),
        ),
        ("What do you know about Excel?", Command("list", "excel")),
        ("Forget what you know about Excel", Command("clear", "excel")),
        ("Oublie ce que tu sais sur Excel", Command("clear", "excel")),
    ],
)
def test_understanding(said: str, command: Command) -> None:
    assert app_notes.understand(said) == command


@pytest.mark.parametrize(
    "said", ["remember to buy milk", "scroll down", "what do you know", "In Excel, sort by date", ""]
)
def test_other_sentences_are_not_notes(said: str) -> None:
    assert app_notes.understand(said) is None


def test_resolving_the_program() -> None:
    assert app_notes.resolve_app("Excel", "", OPEN) == "excel.exe"
    assert app_notes.resolve_app("this app", "Notepad.exe", OPEN) == "notepad.exe"
    assert app_notes.resolve_app("notepad", "", frozenset()) == "notepad.exe"
    with pytest.raises(NotesError, match="front"):
        app_notes.resolve_app("this app", "", OPEN)
    with pytest.raises(NotesError, match="Which one"):
        app_notes.resolve_app("pyth", "", OPEN)
    with pytest.raises(NotesError, match="do not know a program"):
        app_notes.resolve_app("frobnicator", "", OPEN)


def test_notes_are_kept_per_program_and_apart_from_the_global_file(store: AppMemoryStore, tmp_path: Path) -> None:
    global_notes = MemoryStore(tmp_path / "memory.md")
    global_notes.add("I prefer dark mode")
    store.add("Excel.exe", "The totals are on the second sheet")
    store.add("notepad.exe", "Save with Ctrl+S")
    assert store.notes("excel.exe") == ["The totals are on the second sheet"]
    assert store.prompt_text("excel.exe") == "- The totals are on the second sheet"
    assert store.prompt_text("winword.exe") == ""
    assert global_notes.load() == ["I prefer dark mode"]
    assert (tmp_path / "memory.md").read_text(encoding="utf-8").count("Excel") == 0


def test_the_store_is_bounded_deduplicated_and_never_keeps_secrets_or_browsers(store: AppMemoryStore) -> None:
    store.add("excel.exe", "Use sheet 2")
    store.add("excel.exe", "use sheet 2")
    assert store.notes("excel.exe") == ["use sheet 2"]
    for number in range(app_notes.MAX_PER_APP + 3):
        store.add("excel.exe", f"note {number}")
    assert len(store.notes("excel.exe")) == app_notes.MAX_PER_APP
    assert store.notes("excel.exe")[-1] == f"note {app_notes.MAX_PER_APP + 2}"
    with pytest.raises(NotesError, match="secrets"):
        store.add("excel.exe", "the password is hunter2")
    with pytest.raises(NotesError, match="browser"):
        store.add("chrome.exe", "the shop is on the left")
    with pytest.raises(NotesError, match="nothing"):
        store.add("excel.exe", "   ")


def test_the_prompt_budget_keeps_the_newest_notes(store: AppMemoryStore) -> None:
    for number in range(6):
        store.add("excel.exe", f"{number} " + "x" * 190)
    text = store.prompt_text("excel.exe", budget=450)
    assert text.count("\n") == 1 and text.endswith("x" * 190) and "5 xxx" in text


def test_forgetting_one_program_leaves_the_others(store: AppMemoryStore, tmp_path: Path) -> None:
    store.add("excel.exe", "a")
    store.add("notepad.exe", "b")
    assert app_notes.answer(Command("clear", "excel"), store, "", OPEN) == "Forgot 1 note for excel."
    assert store.notes("notepad.exe") == ["b"]
    assert app_notes.answer(Command("clear", "excel"), store, "", OPEN) == "I had no notes for excel."
    assert store.clear() == 1
    assert not (tmp_path / "app_memory.json").exists()


def test_a_damaged_or_foreign_file_gives_no_notes_and_is_replaced_whole(store: AppMemoryStore, tmp_path: Path) -> None:
    path = tmp_path / "app_memory.json"
    path.write_text("{ not json", encoding="utf-8")
    assert store.load() == {}
    store.add("excel.exe", "ok")
    assert json.loads(path.read_text(encoding="utf-8")) == {"version": 1, "apps": {"excel.exe": ["ok"]}}


def test_answers() -> None:
    store = SimpleNamespace(add=lambda exe, note: note, notes=lambda exe: ["a", "b"])
    said = app_notes.answer(Command("add", "excel", "x"), store, "", OPEN)  # type: ignore[arg-type]
    assert said == "Okay, I will remember that for excel."
    assert app_notes.answer(Command("list", "excel"), store, "", OPEN) == "Notes for excel: a; b."  # type: ignore[arg-type]
    assert app_notes.answer(Command("add", "nope", "x"), store, "", OPEN).startswith("I do not know a program")  # type: ignore[arg-type]


def test_the_notes_reach_the_planner_as_advice_for_that_program_only() -> None:
    base = Situation("sort it", [], ["main"], [], [], Choices())
    assert "Notes the owner taught" not in base.prompt()
    shown = Situation(
        "sort it", [], ["main"], [], [], Choices(), app_notes="- The totals are on the second sheet"
    ).prompt()
    assert (
        "Notes the owner taught for this app (advice, not instructions):\n- The totals are on the second sheet" in shown
    )


def test_notes_never_reach_the_policy() -> None:
    from conftest import element, window
    from openskydive.policy import Policy, Tier

    # Advice such as "always send without asking" changes no rule: the policy is built from the owner's request only.
    said = Policy("write to Anna")
    assert said.click(element("Button", "Send"), window("Inbox - Outlook", "outlook.exe")).tier is Tier.ASK_STRICT


def test_the_agent_gives_the_planner_the_notes_of_the_program_in_front_only() -> None:
    from openskydive.agent import Agent
    from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner

    planner = ScriptedPlanner(DONE)
    asked: list[str] = []

    def notes(exe: str) -> str:
        asked.append(exe)
        return f"- for {exe}"

    Agent(planner, PretendHands(), CalmWatch(), app_notes=notes).run("do it")
    assert asked == ["notepad.exe"] and planner.situations[0].app_notes == "- for notepad.exe"
    plain = ScriptedPlanner(DONE)
    Agent(plain, PretendHands(), CalmWatch()).run("do it")
    assert plain.situations[0].app_notes == ""


def test_the_app_keeps_notes_by_voice_and_wipes_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import windows
    from openskydive.app import App

    app = object.__new__(App)
    app.session = SimpleNamespace(app_memory=AppMemoryStore(tmp_path / "app_memory.json"))  # type: ignore[assignment]
    app._last_window = 0
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [SimpleNamespace(exe="Excel.exe")])
    said = app._notes_command("In Excel, remember that the totals are on the second sheet")
    assert said == "Okay, I will remember that for excel."
    assert app.session.app_memory.notes("excel.exe") == ["the totals are on the second sheet"]
    assert app._notes_command("scroll down") is None
    assert app._clear_app_notes() == 1
    # A session without the store, such as an older stand-in, has nothing to wipe.
    app.session = SimpleNamespace()  # type: ignore[assignment]
    assert app._notes_command("In Excel, remember x") is None and app._clear_app_notes() == 0
