""" "Create a folder called Recipes on my desktop": the name, the place, and what never happens."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openskydive import newfolder, shell, wishes
from openskydive.everyday import Everyday
from openskydive.machine import Machine, MachineError
from pretend_pc import Later, PretendPC, Screen


@pytest.mark.parametrize(
    ("said", "name", "place", "opens"),
    [
        ("create a folder called Recipes on my desktop", "Recipes", "desktop", False),
        ("Make a new folder on the desktop called Recipes", "Recipes", "desktop", False),
        ("could you make me a folder named Taxes 2026 in my documents please", "Taxes 2026", "documents", False),
        ("make a Holiday Photos folder in Pictures", "Holiday Photos", "pictures", False),
        ("new folder called Recipes", "Recipes", "", False),
        ("create a folder for my recipes on the desktop", "Recipes", "desktop", False),
        ("create a folder called R&D in downloads", "R&D", "downloads", False),
        ('make a folder called "To print"', "To print", "", False),
        ("create a folder", "", "", False),
        ("make a new folder on my desktop", "", "desktop", False),
        ("create a folder called Recipes and open it", "Recipes", "", True),
        ("create a new folder called reports, then open it", "reports", "", True),
        ("create a folder called 2025 in the folder Invoices", "2025", "invoices", False),
        ("crée un dossier Recettes sur le bureau", "Recettes", "desktop", False),
        ("Crée-moi un nouveau dossier appelé Été 2026 dans mes documents", "Été 2026", "documents", False),
        ("crée un dossier sur le bureau appelé Recettes", "Recettes", "desktop", False),
        ("tu peux faire un dossier pour mes factures dans mes documents ?", "Factures", "documents", False),
        ("nouveau dossier Recettes", "Recettes", "", False),
        ("crée un dossier nommé Recettes et ouvre-le", "Recettes", "", True),
        ("crée un dossier 2025 dans le dossier Factures", "2025", "factures", False),
    ],
)
def test_name_and_place(said: str, name: str, place: str, opens: bool) -> None:
    found = newfolder.understand(said)
    assert found is not None
    assert (found.name, found.place, found.opens) == (name, place, opens)
    wanted = wishes.meant(said)
    assert wanted is not None and [wish.do for wish in wanted] == ["new_folder"]


@pytest.mark.parametrize(
    "said",
    [
        "create a file called notes",
        "create a folder in my mailbox called Bills",
        "make a folder in Outlook called Bills",
        "create a folder here",
        "create a folder in this folder called Bills",
        "create a folder called Bills and move the invoices into it",
        "create three folders called a, b and c",
        "how do I create a folder",
        "don't create a folder",
        "open the folder Recipes",
        "open a folder called Recipes",
        "delete the folder Recipes",
        "rename the folder to Recipes",
        "put it in a new folder",
        "crée un dossier et mets les photos dedans",
        "comment créer un dossier",
        "crée un document appelé dossier médical",
        "create a folder structure for the project",
    ],
)
def test_more_or_something_else_is_left_alone(said: str) -> None:
    assert newfolder.understand(said) is None
    assert not wishes.meant(said)


@pytest.mark.parametrize(
    "name", ["a/b", "..", r"..\..\Windows", "CON", "nul.txt", "x" * 200, "a:b", "what?", "a\x00b", " . ", "C:", "LPT1"]
)
def test_names_that_windows_or_common_sense_forbids(name: str) -> None:
    assert newfolder.problem(name)


@pytest.mark.parametrize("name", ["Recipes", "Été 2026", "R&D", "To print", "conference", "料理", "v1.2"])
def test_ordinary_names(name: str) -> None:
    assert not newfolder.problem(name)


# --- on a pretend computer ------------------------------------------------------------------------------


def run(pc: PretendPC, said: str, everyday: Everyday | None = None) -> Any:
    it = everyday or Everyday(pc, later=Later())  # type: ignore[arg-type]
    screen = Screen()
    return it.handle((said,), screen, screen, lambda _step: None), screen


def test_it_is_made_told_and_taken_back() -> None:
    pc = PretendPC()
    everyday = Everyday(pc, later=Later())  # type: ignore[arg-type]
    result, screen = run(pc, "create a folder called Recipes", everyday)
    assert (result.end, result.message) == ("done", 'I made the folder "Recipes" on the desktop.')
    assert pc.folders == [("desktop", "Recipes")]
    assert screen.opened == []
    undone, _ = run(pc, "undo that", everyday)
    assert undone.message == "The folder is gone again." and pc.folders == []


def test_french_and_opening_it() -> None:
    pc = PretendPC()
    result, screen = run(pc, "crée un dossier Recettes dans mes documents et ouvre-le")
    assert result.message == "J'ai créé le dossier « Recettes » dans Documents."
    assert pc.folders == [("documents", "Recettes")]
    assert len(screen.opened) == 1 and screen.opened[0].endswith("Recettes")


def test_one_that_exists_is_not_touched() -> None:
    pc = PretendPC(folders=[("desktop", "Recipes")])
    result, _ = run(pc, "create a folder called Recipes")
    assert (result.end, result.message) == ("fail", 'There is already something called "Recipes" on the desktop.')
    assert pc.folders == [("desktop", "Recipes")]


def test_a_bad_name_is_explained() -> None:
    pc = PretendPC()
    result, _ = run(pc, 'create a folder called "CON"')
    assert result.end == "fail" and "CON" in result.message
    assert pc.folders == []


def test_without_a_name_it_gets_the_one_windows_gives() -> None:
    pc = PretendPC()
    assert run(pc, "make a new folder on my desktop")[0].message == 'I made the folder "New folder" on the desktop.'
    assert run(pc, "make a new folder on my desktop")[0].message == 'I made the folder "New folder (2)" on the desktop.'
    assert (
        run(pc, "crée un dossier sur le bureau")[0].message == "J'ai créé le dossier « Nouveau dossier » sur le bureau."
    )


def test_a_folder_that_is_not_known_is_said_so() -> None:
    pc = PretendPC()
    result, _ = run(pc, "create a folder called 2025 in the folder Zanzibar")
    assert (result.end, result.message) == ("fail", 'I found no folder called "zanzibar".')


# --- on the real disk, in a temporary folder ------------------------------------------------------------


def test_the_real_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell, "folder_of", {"desktop": tmp_path}.get)
    machine = Machine()
    made = machine.new_folder(tmp_path, "Recipes")
    assert made == tmp_path / "Recipes" and made.is_dir()
    with pytest.raises(FileExistsError):
        machine.new_folder(tmp_path, "recipes")
    with pytest.raises(MachineError):
        machine.new_folder(tmp_path, r"..\outside")
    assert not (tmp_path.parent / "outside").exists()
    (made / "cake.txt").write_text("eggs", encoding="utf-8")
    with pytest.raises(MachineError):
        machine.remove_empty_folder(made)
    assert (made / "cake.txt").exists(), "taking it back never deletes what was put into it"
    (made / "cake.txt").unlink()
    machine.remove_empty_folder(made)
    assert not made.exists()
