"""From "open Blue Heron" to the open thing: what is asked, what is remembered, and what is left to the planner."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive.agent import Step
from openskydive.app import App
from openskydive.desktop import EffectStatus, Outcome
from openskydive.finder import Finder, LearnedNames
from openskydive.opening import Opener
from openskydive.places import Place
from openskydive.session import Session

HERON = Place("Blue Heron", "shortcut", r"C:\D\Blue Heron.lnk", on_desktop=True)
BUDGETS = [Place("Budget 2025", "folder", r"C:\B\25"), Place("Budget 2026", "folder", r"C:\B\26")]
CHROME = Place("Google Chrome", "app", "Chrome", also=("chrome",))


class Hands:
    """Opens nothing and remembers what it should have opened."""

    def __init__(self, outcome: Outcome | None = None, names: tuple[str, ...] = (), exe: str = "firefox.exe") -> None:
        self.opened: list[tuple[str, bool]] = []
        self.outcome = outcome or Outcome("ok", "opened", effect=EffectStatus.VERIFIED)
        elements = [SimpleNamespace(name=n, type="Hyperlink", enabled=True) for n in names]
        self.seen = SimpleNamespace(active=SimpleNamespace(exe=exe), elements=elements)

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        self.opened.append((place.name, named))
        return self.outcome

    def observe(self, _goal: str, *, beyond: bool = True) -> Any:
        return self.seen


def opener(*things: Place, files: tuple[Path, ...] = (), learned: LearnedNames | None = None) -> Opener:
    finder = Finder(lambda: list(things), lambda: list(files), learned=learned)
    return Opener(finder)


def run(it: Opener, said: str, hands: Hands | None = None, **more: Any) -> Any:
    steps: list[Step] = []
    return it.handle(said, hands or Hands(), steps.append, **more)


def test_a_shortcut_on_the_desktop_is_opened_at_once() -> None:
    hands, it = Hands(), opener(HERON, CHROME)
    result = run(it, "Open the Blue Heron shortcut on my desktop", hands)
    assert (result.end, result.message) == ("done", "Blue Heron is open.")
    assert hands.opened == [("Blue Heron", True)]
    assert [s.call.tool for s in result.steps] == ["open_app"]


def test_the_answer_is_in_the_language_of_the_request() -> None:
    assert run(opener(HERON), "Lance le raccourci Blue Heron").message == "Blue Heron est ouvert."
    # A French command that the language pack already turned into English.
    assert run(opener(HERON), "open Blue Heron", french=True).message == "Blue Heron est ouvert."


def test_a_start_without_a_window_is_not_called_open() -> None:
    hands = Hands(Outcome("unverified", "no window", effect=EffectStatus.OBSERVED))
    result = run(opener(HERON), "open Blue Heron", hands)
    assert result.end == "done"
    assert result.message == "I started Blue Heron, but no window has appeared yet."


def test_a_refusal_is_told_as_it_is() -> None:
    hands = Hands(Outcome("failed", "Windows could not start Blue Heron", effect=EffectStatus.NOT_DISPATCHED))
    result = run(opener(HERON), "open Blue Heron", hands)
    assert result.end == "fail"
    assert "could not start" in result.message


def test_when_several_fit_the_answer_opens_the_one_that_was_meant() -> None:
    hands, it = Hands(), opener(*BUDGETS)
    asked = run(it, "open the budget folder", hands)
    assert (asked.end, asked.message) == ("ask", "Which one: Budget 2025 or Budget 2026?")
    assert hands.opened == []
    merged = f'open the budget folder. (You asked: "{asked.message}" The user answered: "the second one")'
    done = run(it, merged, hands)
    assert done.end == "done"
    assert hands.opened == [("Budget 2026", True)]


def test_no_opens_nothing_and_a_new_name_is_looked_for() -> None:
    hands, it = Hands(), opener(*BUDGETS, HERON)
    asked = run(it, "open the budget folder", hands).message
    start = f'open the budget folder. (You asked: "{asked}" The user answered: '
    left = run(it, f'{start}"no, never mind")', hands)
    assert (left.end, hands.opened) == ("done", [])
    asked = run(it, "open the budget folder", hands).message
    assert run(it, f'{start}"no, open Blue Heron")', hands).end == "done"
    assert hands.opened == [("Blue Heron", True)]


def test_an_answer_to_somebody_elses_question_is_left_alone() -> None:
    it = opener(HERON)
    assert run(it, 'write a letter. (You asked: "To whom?" The user answered: "Blue Heron")') is None


@pytest.mark.parametrize(
    "said",
    [
        "open Zanzibar",
        "write a letter",
        "open a new tab",
        "open gmail",
        "open bbc.co.uk",
        "open youtube in a new tab",
        "open the Wikipedia website",
    ],
)
def test_what_is_not_on_this_pc_goes_on_to_the_planner(said: str) -> None:
    hands = Hands()
    assert run(opener(HERON, CHROME, Place("Mail", "app", "Mail")), said, hands) is None
    assert hands.opened == []


def test_a_shortcut_that_does_not_exist_is_said_to_be_missing_with_what_is_near() -> None:
    result = run(opener(HERON, CHROME), "open the Zanzibar shortcut on my desktop")
    assert result.end == "fail"
    assert "Zanzibar" in result.message and "desktop" in result.message
    french = run(opener(HERON, CHROME), "ouvre le raccourci Zanzibar sur le bureau")
    assert french.message.startswith("Je n'ai rien trouvé")


def test_what_stands_on_the_page_in_front_is_clicked_and_not_a_folder_of_that_name() -> None:
    invoices = Place("Invoices", "folder", r"C:\Docs\Invoices")
    hands = Hands(names=("Invoices", "Settings"))
    assert run(opener(invoices), "open Invoices", hands) is None
    assert run(opener(invoices), "open the Invoices folder", hands).end == "done"
    in_explorer = Hands(names=("Invoices",), exe="explorer.exe")
    assert run(opener(invoices), "open Invoices", in_explorer).end == "done"


def test_files_are_found_by_name_when_nothing_else_has_it() -> None:
    hands = Hands()
    result = run(opener(HERON, files=(Path(r"C:\Docs\Lease agreement.pdf"),)), "open the lease agreement", hands)
    assert result.message == "Lease agreement.pdf is open."


def test_a_program_installed_meanwhile_is_found() -> None:
    things: list[Place] = [CHROME]
    looked: list[int] = []

    def refresh() -> bool:
        looked.append(1)
        things.append(Place("Kdenlive", "app", "K"))
        return True

    it = Opener(Finder(lambda: things, lambda: [], refresh=refresh))
    assert run(it, "open Kdenlive").end == "done"
    assert run(it, "open Kdenlive").end == "done"
    assert looked == [1], "the list is read again only when a name is missing"


def test_a_confirmed_name_is_remembered_and_can_be_forgotten(tmp_path: Path) -> None:
    learned = LearnedNames(tmp_path / "names.json")
    things = (HERON, Place("Blue Hornet", "shortcut", r"C:\D\Blue Hornet.lnk", on_desktop=True))
    it, hands = opener(*things, learned=learned), Hands()
    asked = run(it, "open the blue hurn shortcut", hands)
    assert asked.end == "ask", asked
    run(it, f'open the blue hurn shortcut. (You asked: "{asked.message}" The user answered: "Blue Heron")', hands)
    assert hands.opened == [("Blue Heron", True)]

    again = opener(*things, learned=LearnedNames(tmp_path / "names.json"))
    assert run(again, "open the blue hurn shortcut", hands).end == "done", "it asks only once"
    assert hands.opened[-1] == ("Blue Heron", True)
    assert LearnedNames(tmp_path / "names.json").clear() == 1
    unsure = opener(*things, learned=LearnedNames(tmp_path / "names.json"))
    assert run(unsure, "open the blue hurn shortcut").end == "ask"


def test_a_broken_or_foreign_file_of_names_does_no_harm(tmp_path: Path) -> None:
    path = tmp_path / "names.json"
    path.write_text("{ not json", encoding="utf-8")
    assert LearnedNames(path).load() == {}
    path.write_text(json.dumps({"names": {"x": 3, "blue": r"C:\Windows\System32\cmd.exe"}}), encoding="utf-8")
    it = opener(HERON, learned=LearnedNames(path))
    hands = Hands()
    run(it, "open blue", hands)
    assert all(name == "Blue Heron" for name, _ in hands.opened), "only what is on the list can ever be opened"


def test_a_secret_is_not_kept_as_a_name(tmp_path: Path) -> None:
    learned = LearnedNames(tmp_path / "names.json")
    learned.learn("my password is hunter2", HERON)
    assert learned.load() == {}


def test_finding_for_the_planner_names_what_is_near() -> None:
    finder = Finder(lambda: [HERON, *BUDGETS], lambda: [])
    assert finder.called("Blue Heron").sure == HERON
    assert finder.called("budget").near_names == "Budget 2025, Budget 2026"


def test_a_name_that_only_sounds_right_is_left_to_the_page_that_shows_the_words(tmp_path: Path) -> None:
    """ "Open the report" with two reports listed in the window in front is about those."""
    folder = Place("Reports", "folder", r"C:\Docs\Reports")
    hands = Hands(names=("Report 2025", "Report 2026"))
    assert run(opener(folder), "open the report", hands) is None
    assert run(opener(folder), "open the report", Hands()).end == "done"
    assert run(opener(folder), "open the reports folder", hands).end == "done"


def test_wiping_the_data_also_forgets_the_names_that_were_learnt(tmp_path: Path) -> None:
    learned = LearnedNames(tmp_path / "names.json")
    learned.learn("open the heron thing", Place("Blue Heron", "shortcut", "C:/Example/Blue Heron.lnk"))
    session = object.__new__(Session)
    session._opener = opener(HERON, learned=learned)
    app = object.__new__(App)
    app.session = session

    app._forget_what_was_kept()

    assert learned.load() == {}
