"""Finding what "open ..." means among everything on the PC: apps, shortcuts, folders, drives and files."""

from __future__ import annotations

from pathlib import Path

import pytest

from openskydive import places, shell
from openskydive.apps import App
from openskydive.places import Place

# A made-up computer. "Blue Heron" is the kind of name people give their own things, which no dictionary holds.
PC = [
    Place("Google Chrome", "app", "Chrome"),
    Place("Visual Studio Code", "app", "VSCode", also=("vs code",)),
    Place("Visual Studio Installer", "app", "VSInstaller"),
    Place("Photos", "app", "Photos"),
    Place("Word", "app", "Word"),
    Place("Calculator", "app", "Calc", also=("calculatrice",)),
    Place("DaVinci Resolve", "app", "Resolve"),
    Place("Ableton Live", "app", "Ableton"),
    Place("Uninstall Kdenlive", "app", "Unins"),
    Place("Blue Heron", "shortcut", r"C:\D\Blue Heron.lnk", on_desktop=True),
    Place("Kdenlive", "shortcut", r"C:\D\Kdenlive.lnk", on_desktop=True),
    Place("KiCad", "shortcut", r"C:\D\KiCad.lnk", on_desktop=True),
    Place("Google Chrome", "shortcut", r"C:\D\Google Chrome.lnk", on_desktop=True),
    Place("Holiday photos", "folder", r"C:\D\Holiday photos", on_desktop=True),
    Place("Budget 2025", "folder", r"C:\Docs\Budget 2025"),
    Place("Budget 2026", "folder", r"C:\Docs\Budget 2026"),
    Place("Downloads", "folder", r"C:\Dl", also=("telechargements",), windows=True),
    Place("Recycle Bin", "place", "recycle bin", also=("corbeille", "trash", "bin"), windows=True),
    Place("D:", "drive", "D:\\", also=("d drive", "drive d", "disque d", "lecteur d"), windows=True),
    Place("Reading list.txt", "file", r"C:\D\Reading list.txt", on_desktop=True),
]


def found(text: str) -> tuple[str, str] | None:
    """Return the name and kind that ``text`` surely means."""
    wish = places.understand(text)
    if wish is None:
        return None
    place = places.find(wish, PC).sure
    return (place.name, place.kind) if place else None


@pytest.mark.parametrize(
    ("text", "name", "kind"),
    [
        ("open Blue Heron", "Blue Heron", "shortcut"),
        ("Open the Blue Heron shortcut on my desktop.", "Blue Heron", "shortcut"),
        ("Can you please launch blue-heron for me?", "Blue Heron", "shortcut"),
        ("double click on Blue Heron", "Blue Heron", "shortcut"),
        ("open the shortcut on my desktop called Blue Heron", "Blue Heron", "shortcut"),
        ('open a shortcut on my desktop ("Blue Heron")', "Blue Heron", "shortcut"),
        ("I want you to open the desktop icon named blue heron", "Blue Heron", "shortcut"),
        ("lance le raccourci Blue Heron sur le bureau", "Blue Heron", "shortcut"),
        ("ouvre le raccourci qui s'appelle Blue Heron", "Blue Heron", "shortcut"),
        ("Peux-tu démarrer Blue Heron s'il te plaît ?", "Blue Heron", "shortcut"),
        # What the recogniser really made of such names.
        ("Open Caden live.", "Kdenlive", "shortcut"),
        ("open the Kai cad shortcut", "KiCad", "shortcut"),
        ("open D'Avinci Resolve", "DaVinci Resolve", "app"),
        # Kinds decide between things of one name.
        ("open photos", "Photos", "app"),
        ("open the holiday photos folder", "Holiday photos", "folder"),
        ("open google chrome", "Google Chrome", "app"),
        ("open the google chrome shortcut on the desktop", "Google Chrome", "shortcut"),
        ("open budget 2026", "Budget 2026", "folder"),
        ("open my downloads folder", "Downloads", "folder"),
        ("ouvre le dossier téléchargements", "Downloads", "folder"),
        ("open the recycle bin", "Recycle Bin", "place"),
        ("ouvre la corbeille", "Recycle Bin", "place"),
        ("open the D drive", "D:", "drive"),
        ("open drive D", "D:", "drive"),
        ("ouvre le disque D", "D:", "drive"),
        ("open reading list", "Reading list.txt", "file"),
        # Part of a name is enough when nothing else has it.
        ("open resolve", "DaVinci Resolve", "app"),
        ("open heron", "Blue Heron", "shortcut"),
        ("ouvre la calculatrice", "Calculator", "app"),
    ],
)
def test_the_right_thing_is_found(text: str, name: str, kind: str) -> None:
    assert found(text) == (name, kind)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("open visual studio", {"Visual Studio Code", "Visual Studio Installer"}),
        ("open the budget folder", {"Budget 2025", "Budget 2026"}),
        ("open blue hair on", {"Blue Heron"}),
    ],
)
def test_what_could_be_several_or_is_not_certain_is_asked(text: str, expected: set[str]) -> None:
    wish = places.understand(text)
    assert wish is not None
    match = places.find(wish, PC)
    if match.sure is not None:
        assert {match.sure.name} == expected
    else:
        assert expected <= {p.name for p in match.maybe}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "what time is it",
        "close Blue Heron",
        "write an email about the blue heron",
        "open Blue Heron and then write a letter",
        "open the file menu",
        "how do I open a jar",
        "don't open Blue Heron",
        "n'ouvre pas Blue Heron",
        "open",
        "ouvre",
        "open it",
        "open that",
    ],
)
def test_other_requests_are_left_alone(text: str) -> None:
    assert found(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "open a new tab",
        "open the last email from Sam",
        "open the second link",
        "start a new document",
        "open the settings menu",
        "open the attachment",
        "start recording",
        "open the first result",
        "ouvre le dernier message",
        "ouvre un nouvel onglet",
    ],
)
def test_what_is_inside_a_program_is_never_guessed_to_be_a_thing_on_the_pc(text: str) -> None:
    wish = places.understand(text)
    if wish is not None:
        match = places.find(wish, PC)
        assert match.sure is None
        assert match.maybe == ()


def test_an_uninstaller_is_opened_only_when_named() -> None:
    assert found("open Kdenlive") == ("Kdenlive", "shortcut")
    assert found("open uninstall Kdenlive") == ("Uninstall Kdenlive", "app")


def test_a_wrong_name_opens_nothing_but_names_what_is_near() -> None:
    wish = places.understand("open the shortcut Zanzibar")
    assert wish is not None
    match = places.find(wish, PC)
    assert match.sure is None
    assert wish.named_kind, "the request said that it is a shortcut, so the planner cannot help"


def test_things_with_the_same_name_in_two_folders_are_asked_about() -> None:
    twice = [
        Place("Invoices", "folder", r"C:\Docs\2025\Invoices", where="2025"),
        Place("Invoices", "folder", r"C:\Docs\2026\Invoices", where="2026"),
    ]
    wish = places.understand("open the invoices folder")
    assert wish is not None
    match = places.find(wish, twice)
    assert match.sure is None
    assert len(match.maybe) == 2
    assert places.question(match.maybe, french=False) == "Which one: Invoices in 2025 or Invoices in 2026?"


@pytest.mark.parametrize(
    ("answer", "name"),
    [
        ("yes", "Budget 2025"),
        ("the first one", "Budget 2025"),
        ("the second", "Budget 2026"),
        ("the second one", "Budget 2026"),
        ("number 2", "Budget 2026"),
        ("2026", "Budget 2026"),
        ("budget 2026", "Budget 2026"),
        ("le deuxième", "Budget 2026"),
        ("no", None),
        ("neither", None),
        ("what is the weather", None),
    ],
)
def test_an_answer_picks_one_of_what_was_offered(answer: str, name: str | None) -> None:
    offered = tuple(p for p in PC if p.name.startswith("Budget"))
    if answer == "yes":
        offered = offered[:1]
    chosen = places.choose(answer, offered)
    assert (chosen.name if chosen else None) == name


def test_yes_to_several_picks_none() -> None:
    assert places.choose("yes", tuple(p for p in PC if p.name.startswith("Budget"))) is None


def test_questions_read_well_in_both_languages() -> None:
    one, two = PC[9], PC[10]
    assert places.question((one,), french=False) == "Did you mean Blue Heron?"
    assert places.question((one,), french=True) == "Tu veux dire Blue Heron ?"
    assert places.question((one, two), french=False) == "Which one: Blue Heron or Kdenlive?"
    assert places.question((one, two, PC[11]), french=True) == "Lequel : Blue Heron, Kdenlive ou KiCad ?"


def test_everything_on_the_pc_is_collected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = tmp_path / "Bureau"
    (desktop / "Holiday photos").mkdir(parents=True)
    shell.write_link(desktop / "Blue Heron.lnk", tmp_path / "launcher.bat")
    (desktop / "Reading list.txt").write_text("", encoding="utf-8")
    (desktop / "run me.bat").write_text("", encoding="utf-8")
    monkeypatch.setattr(shell, "desktops", lambda: [desktop])
    monkeypatch.setattr(shell, "drives", lambda: [shell.Drive("C:\\"), shell.Drive("E:\\", "BACKUP")])
    monkeypatch.setattr(shell, "folder_of", lambda name: desktop if name == "desktop" else None)

    everything = places.collect([App("Word", "WordId")])
    everything += places.of_folders([tmp_path / "Docs" / "Budget 2026"])

    named = {(p.name, p.kind, p.on_desktop) for p in everything}
    assert ("Word", "app", False) in named
    assert ("Blue Heron", "shortcut", True) in named
    assert ("Holiday photos", "folder", True) in named
    assert ("Reading list.txt", "file", True) in named
    assert ("run me.bat", "program", True) in named
    assert ("Budget 2026", "folder", False) in named
    assert ("Recycle Bin", "place", False) in named
    backup = next(p for p in everything if p.target == "E:\\")
    assert "backup" in backup.also


def test_finding_among_thousands_of_things_is_quick() -> None:
    import time

    many = [Place(f"Folder about subject {n}", "folder", f"C:\\{n}") for n in range(3000)] + PC
    wish = places.understand("open the blue heron shortcut on my desktop")
    assert wish is not None
    started = time.perf_counter()
    match = places.find(wish, many)
    assert time.perf_counter() - started < 0.5
    assert match.sure is not None and match.sure.name == "Blue Heron"


@pytest.mark.parametrize("said", ["open my CV", "ouvre mon CV", "open CV", "open my CV file"])
def test_a_name_of_two_letters_is_found_in_a_longer_one(said: str) -> None:
    files = places.of_files([Path("C:/U/Documents/Work/CV 2026.pdf"), Path("C:/U/Documents/Civic plan.pdf")])
    wish = places.understand(said)
    assert wish is not None
    match = places.find(wish, files)
    assert match.sure is not None and match.sure.name == "CV 2026.pdf"


def test_two_letters_must_be_a_word_of_the_name() -> None:
    wish = places.understand("open my CV")
    assert wish is not None
    assert places.find(wish, places.of_files([Path("C:/U/Documents/Civic plan.pdf")])) == places.Match()


def test_several_names_with_the_two_letters_are_asked_about() -> None:
    wish = places.understand("open my CV")
    assert wish is not None
    match = places.find(wish, places.of_files([Path("C:/U/CV 2025.pdf"), Path("C:/U/CV 2026.pdf")]))
    assert match.sure is None and len(match.maybe) == 2


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("open the March invoice", "Invoice March.pdf"),
        ("open the 2026 budget", "Budget 2026.xlsx"),
        ("open the insurance contract", "Contract car insurance.pdf"),
        ("ouvre le contrat assurance", "Assurance auto contrat.pdf"),
    ],
)
def test_the_words_of_a_name_may_come_in_another_order(said: str, name: str) -> None:
    others = [Path("C:/U/Invoice April.pdf"), Path("C:/U/Budget 2025.xlsx"), Path("C:/U/Insurance letter.docx")]
    wish = places.understand(said)
    assert wish is not None
    match = places.find(wish, places.of_files([*others, Path("C:/U") / name]))
    assert match.sure is not None and match.sure.name == name


def test_the_same_words_in_the_order_said_come_first() -> None:
    wish = places.understand("open boat house")
    assert wish is not None
    match = places.find(wish, places.of_files([Path("C:/U/House boat.pdf"), Path("C:/U/Boat house.pdf")]))
    assert match.sure is not None and match.sure.name == "Boat house.pdf"


def test_half_of_the_words_are_not_enough() -> None:
    wish = places.understand("open the March invoice")
    assert wish is not None
    assert places.find(wish, places.of_files([Path("C:/U/March holiday plan.pdf")])).sure is None
