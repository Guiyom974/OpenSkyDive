""" "Where did I put the insurance letter?": what is looked for, where it is said to be, and what is not a file."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import seeking, shell
from openskydive.agent import Step
from openskydive.desktop import EffectStatus, Outcome
from openskydive.finder import Finder
from openskydive.opening import Opener
from openskydive.places import Place
from openskydive.policy import Policy
from openskydive.scope import Scope
from test_safety_parity import Asker, fake_desktop

DOCS = Path(r"C:\U\Documents")
FILES = (
    DOCS / "Work" / "CV 2026.pdf",
    DOCS / "Insurance letter.docx",
    Path(r"C:\U\Downloads") / "Boarding pass.pdf",
    DOCS / "Budget 2025.xlsx",
    DOCS / "Budget 2026.xlsx",
)
CHROME = Place("Google Chrome", "app", "Chrome", also=("chrome",))
HERON = Place("Blue Heron", "shortcut", r"C:\U\Desktop\Blue Heron.lnk", on_desktop=True)


class Hands:
    """Shows nothing and remembers what it should have shown."""

    def __init__(self) -> None:
        self.shown: list[str] = []
        self.opened: list[str] = []
        self.outcome = Outcome("ok", "shown", effect=EffectStatus.VERIFIED)
        self.seen = SimpleNamespace(active=None, elements=[])

    def show_place(self, place: Place) -> Outcome:
        self.shown.append(place.name)
        return self.outcome

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        self.opened.append(place.name)
        return self.outcome

    def observe(self, _goal: str, *, beyond: bool = True) -> Any:
        return self.seen


@pytest.fixture(autouse=True)
def folders(monkeypatch: pytest.MonkeyPatch) -> None:
    roots = {"documents": DOCS, "downloads": Path(r"C:\U\Downloads")}
    monkeypatch.setattr(shell, "folder_of", roots.get)
    monkeypatch.setattr(shell, "desktops", lambda: [Path(r"C:\U\Desktop")])


def run(said: str, hands: Hands, it: Opener | None = None) -> Any:
    steps: list[Step] = []
    opener = it or Opener(Finder(lambda: [CHROME, HERON], lambda: list(FILES)))
    return opener.handle(said, hands, steps.append)


@pytest.mark.parametrize(
    ("said", "name", "answer"),
    [
        ("find my CV", "CV 2026.pdf", "CV 2026.pdf is in the folder Work in Documents."),
        ("where is my CV?", "CV 2026.pdf", "CV 2026.pdf is in the folder Work in Documents."),
        ("Where did I put the insurance letter?", "Insurance letter.docx", "Insurance letter.docx is in Documents."),
        ("where have I saved the insurance letter", "Insurance letter.docx", "Insurance letter.docx is in Documents."),
        ("can you find the file boarding pass", "Boarding pass.pdf", "Boarding pass.pdf is in Downloads."),
        ("search for the boarding pass in my downloads", "Boarding pass.pdf", "Boarding pass.pdf is in Downloads."),
        ("look for my boarding pass on this computer", "Boarding pass.pdf", "Boarding pass.pdf is in Downloads."),
        ("trouve mon CV", "CV 2026.pdf", "CV 2026.pdf est dans le dossier Work de Documents."),
        ("il est où mon CV", "CV 2026.pdf", "CV 2026.pdf est dans le dossier Work de Documents."),
        ("où est-ce que j'ai mis mon CV ?", "CV 2026.pdf", "CV 2026.pdf est dans le dossier Work de Documents."),
        ("cherche le fichier boarding pass", "Boarding pass.pdf", "Boarding pass.pdf est dans Téléchargements."),
        ("where's the Blue Heron shortcut", "Blue Heron", "Blue Heron is on the desktop."),
    ],
)
def test_it_is_shown_and_said_where_it_is(said: str, name: str, answer: str) -> None:
    hands = Hands()
    result = run(said, hands)
    assert (result.end, result.message) == ("done", answer)
    assert (hands.shown, hands.opened) == ([name], []), "it is shown in its folder, not opened"


# Papers by nature need no "my": nobody looks for a button called "the invoice from March".
@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("find the invoice from March", "Invoice March.pdf"),
        ("find the March invoice", "Invoice March.pdf"),
        ("find the March invoice", "March invoice.pdf"),
        ("Can you find the invoice for March?", "Invoice March 2026.pdf"),
        ("where is the invoice from March", "invoice_march.pdf"),
        ("trouve la facture de mars", "Facture mars.pdf"),
        ("retrouve-moi la facture", "Facture.pdf"),
        ("où est le contrat de Marek", "Contrat Marek.docx"),
    ],
)
def test_a_paper_is_found_without_saying_my(said: str, name: str) -> None:
    hands = Hands()
    result = run(said, hands, Opener(Finder(lambda: [CHROME], lambda: [*FILES, DOCS / name])))
    assert result is not None and result.end == "done", result
    assert (hands.shown, hands.opened) == ([name], [])


@pytest.mark.parametrize(
    "said",
    [
        "find the invoice from March",
        "find the invoice number",
        "find the report button",
        "find the invoice on this page",
        "find the contract about the lease",
        "find an invoice template",
        "find the letter A",
        "trouve le numéro de facture",
        "trouve une lettre de motivation",
    ],
)
def test_a_paper_that_is_no_file_here_is_left_to_the_other_ways(said: str) -> None:
    hands = Hands()
    assert run(said, hands) is None
    assert hands.shown == hands.opened == []


@pytest.mark.parametrize("said", ["Where's my CV? Open it", "find my CV and open it", "Il est où mon CV ? Ouvre-le"])
def test_and_open_it(said: str) -> None:
    hands = Hands()
    assert run(said, hands).end == "done"
    assert (hands.shown, hands.opened) == ([], ["CV 2026.pdf"])


def test_several_are_asked_about_and_the_answer_shows_one() -> None:
    hands, it = Hands(), Opener(Finder(lambda: [], lambda: list(FILES)))
    asked = run("where did I put the budget file", hands, it)
    assert asked.end == "ask" and "Budget 2025.xlsx" in asked.message
    done = run(f'where did I put the budget file. (You asked: "{asked.message}" The user answered: "2026")', hands, it)
    assert done.message == "Budget 2026.xlsx is in Documents."
    assert (hands.shown, hands.opened) == (["Budget 2026.xlsx"], [])


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("where did I put the zanzibar pictures", 'I found nothing called "zanzibar pictures" on this computer.'),
        ("où j'ai mis mon testament", "Je n'ai rien trouvé qui s'appelle « testament » sur cet ordinateur."),
        ("find the file quarterly zebra", 'I found nothing called "quarterly zebra" on this computer.'),
    ],
)
def test_what_is_not_there_is_admitted(said: str, answer: str) -> None:
    hands = Hands()
    result = run(said, hands)
    assert (result.end, result.message, hands.shown) == ("fail", answer, [])


@pytest.mark.parametrize(
    "said",
    [
        "find the save button",
        "where is the save button",
        "where are the settings",
        "find and replace red with blue",
        "find the word contract",
        "find the document about the lease",
        "trouve le document qui parle du bail",
        "find red in this document",
        "where is Berlin",
        "where are you",
        "where am I",
        "find me a cheap flight",
        "find my phone",
        "find the nearest pharmacy",
        "find my orders on Amazon",
        "where did I park the car",
        "find out who called",
        "where is Google Chrome",
        "where's my mouse pointer",
        "cherche le mot contrat",
        "où est le bouton enregistrer",
        "où est la gare",
        "cherche une recette",
        "find my CV and send it to Anna",
        "search for insurance",
    ],
)
def test_other_things_are_left_to_the_other_ways(said: str) -> None:
    hands = Hands()
    assert run(said, hands) is None
    assert hands.shown == hands.opened == []


def test_a_folder_that_does_not_open_is_told() -> None:
    hands = Hands()
    hands.outcome = Outcome("failed", "Windows could not start Work", effect=EffectStatus.NOT_DISPATCHED)
    result = run("find my CV", hands)
    assert result.end == "fail"
    assert result.message == "CV 2026.pdf is in the folder Work in Documents. Windows could not start Work."


def test_a_place_elsewhere_is_named_with_its_drive() -> None:
    far = Place("Plan.pdf", "file", r"D:\Projects\Garden\Plan.pdf")
    assert seeking.whereabouts(far, french=False) == "in the folder Garden on drive D"
    assert seeking.whereabouts(far, french=True) == "dans le dossier Garden sur le disque D"
    assert seeking.whereabouts(Place("Plan.pdf", "file", r"D:\Plan.pdf"), french=False) == "on drive D"


# --- the desktop ----------------------------------------------------------------------------------------


def test_the_desktop_shows_it_in_its_folder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shown: list[Path] = []
    monkeypatch.setattr(shell, "show_path", shown.append)
    hands: Any = fake_desktop(Policy("find my CV"), Asker(answer=False), [])
    hands._start = lambda launch, name: launch() or Outcome("ok", f"{name} opened", effect=EffectStatus.VERIFIED)
    paper = tmp_path / "CV.pdf"
    paper.write_bytes(b"%PDF")
    assert hands.show_place(Place("CV.pdf", "file", str(paper))).status == "ok"
    assert shown == [paper]
    paper.unlink()
    gone = hands.show_place(Place("CV.pdf", "file", str(paper)))
    assert gone.status == "failed" and "no longer there" in gone.text
    hands._scope = Scope("program", "winword.exe", "Word")
    assert hands.show_place(Place("CV.pdf", "file", str(paper))).status == "failed"
    assert shown == [paper]


@pytest.mark.parametrize("path", ["CV.pdf", r"\\server\share\CV.pdf", "C:\\CV\x00.pdf"])
def test_only_full_paths_on_this_computer_are_shown(path: str) -> None:
    with pytest.raises(PermissionError):
        shell.show_path(Path(path))
