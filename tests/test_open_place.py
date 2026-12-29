"""Opening a shortcut, folder or drive through the desktop: what runs at once, what asks and what is refused."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from openskydive import apps, desktop, shell
from openskydive.desktop import EffectStatus, Outcome
from openskydive.finder import Finder
from openskydive.geometry import Layout, Monitor, Rect
from openskydive.places import Place
from openskydive.policy import Policy, Tier
from openskydive.state import Window
from openskydive.tools import Call
from test_safety_parity import Asker, fake_desktop, snapshot


@pytest.fixture
def launcher(tmp_path: Path) -> Place:
    """Return a shortcut to a batch file, as people make for their own tools."""
    script = tmp_path / "launcher.bat"
    script.write_text("@echo off\n", encoding="utf-8")
    link = tmp_path / "Blue Heron.lnk"
    shell.write_link(link, script)
    return Place("Blue Heron", "shortcut", str(link), on_desktop=True)


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect what would be opened instead of opening it."""
    paths: list[str] = []
    monkeypatch.setattr(shell, "open_path", lambda path: paths.append(str(path)))
    monkeypatch.setattr(shell, "open_place", lambda name: paths.append(name))
    monkeypatch.setattr(apps, "launch", lambda app: paths.append(app.target))
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: False)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda own, **_: [])
    return paths


def hands_for(said: str, asker: Any, *things: Place, origin: str = "") -> Any:
    hands = fake_desktop(Policy(said, origin=origin), asker, [])
    hands._finder = Finder(lambda: list(things), lambda: [])
    hands._start = lambda launch, name: launch() or Outcome("ok", f"{name} opened", effect=EffectStatus.VERIFIED)
    return hands


def test_a_named_shortcut_opens_without_a_question_as_a_double_click_does(launcher: Place, opened: list[str]) -> None:
    asker = Asker(answer=False)
    outcome = hands_for("open Blue Heron", asker).open_place(launcher, named=True)
    assert outcome.status == "ok"
    assert opened == [launcher.target], "the shortcut itself, so that its start folder and arguments count"
    assert asker.asked == []


def test_a_planned_step_reaches_shortcuts_and_folders_too(launcher: Place, opened: list[str]) -> None:
    folder = Place("Invoices", "folder", r"C:\Docs\Invoices")
    hands = hands_for("open blue heron and then the invoices", Asker(answer=False), launcher, folder)
    assert hands.perform(Call("open_app", {"name": "Blue Heron"}), snapshot(), "").status == "ok"
    assert hands.perform(Call("open_app", {"name": "Invoices"}), snapshot(), "").status == "ok"
    assert opened == [launcher.target, folder.target]


def test_a_program_that_the_owner_did_not_name_is_asked_about(launcher: Place, opened: list[str]) -> None:
    asker = Asker(answer=False)
    hands = hands_for("get my things ready", asker, launcher)
    assert hands.perform(Call("open_app", {"name": "Blue Heron"}), snapshot(), "").status == "declined"
    assert opened == []
    assert asker.asked[0].text == 'Open "Blue Heron"?'


def test_a_misheard_name_counts_as_said(launcher: Place, opened: list[str]) -> None:
    hands = hands_for("please open blew herron for me", Asker(answer=False), launcher)
    assert hands.perform(Call("open_app", {"name": "Blue Heron"}), snapshot(), "").status == "ok"
    assert opened == [launcher.target]


def test_a_failed_search_names_what_is_near(launcher: Place, opened: list[str]) -> None:
    budgets = [Place("Budget 2025", "folder", "C:\\25"), Place("Budget 2026", "folder", "C:\\26")]
    hands = hands_for("open the budget", Asker(), launcher, *budgets)
    outcome = hands.perform(Call("open_app", {"name": "Budget"}), snapshot(), "")
    assert outcome.status == "failed"
    assert "Budget 2025, Budget 2026" in outcome.text
    nothing = hands.perform(Call("open_app", {"name": "Zanzibar"}), snapshot(), "")
    assert nothing.text == 'no installed app matches "Zanzibar"'
    assert opened == []


def test_a_shortcut_that_runs_as_administrator_asks_first(launcher: Place, opened: list[str]) -> None:
    data = bytearray(Path(launcher.target).read_bytes())
    data[0x15] |= 0x20
    Path(launcher.target).write_bytes(data)
    asker = Asker(answer=False)
    assert hands_for("open Blue Heron", asker).open_place(launcher, named=True).status == "declined"
    assert "administrator rights" in asker.asked[0].why
    assert opened == []


def test_a_shortcut_that_leads_to_another_computer_asks_first(tmp_path: Path, opened: list[str]) -> None:
    link = tmp_path / "Team tool.lnk"
    # Windows looks for the computer while it writes the shortcut, so the name here is one that needs no network.
    shell.write_link(link, Path(r"\\127.0.0.1\no-share\tool.exe"))
    asker = Asker(answer=False)
    place = Place("Team tool", "shortcut", str(link), on_desktop=True)
    assert hands_for("open the team tool", asker).open_place(place, named=True).status == "declined"
    assert "another computer" in asker.asked[0].why
    assert opened == []


def test_a_program_from_the_internet_asks_first(tmp_path: Path, opened: list[str]) -> None:
    program = tmp_path / "setup.exe"
    program.write_bytes(b"MZ")
    Path(f"{program}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    asker = Asker(answer=False)
    place = Place("setup.exe", "program", str(program), on_desktop=True)
    assert hands_for("open setup", asker).open_place(place, named=True).status == "declined"
    assert "internet" in asker.asked[0].why
    assert opened == []


def test_a_shortcut_whose_program_is_gone_is_said_to_be_broken(tmp_path: Path, opened: list[str]) -> None:
    link = tmp_path / "Old game.lnk"
    shell.write_link(link, tmp_path / "gone" / "game.exe")
    place = Place("Old game", "shortcut", str(link), on_desktop=True)
    outcome = hands_for("open old game", Asker()).open_place(place, named=True)
    assert outcome.status == "failed"
    assert "game.exe" in outcome.text and "no longer" in outcome.text
    assert opened == []


@pytest.mark.parametrize("origin", ["mcp:some-agent", "remote:phone"])
def test_another_agent_or_a_phone_never_starts_a_program_by_itself(
    origin: str, launcher: Place, opened: list[str]
) -> None:
    asker = Asker(answer=False)
    hands = hands_for("open Blue Heron", asker, launcher, origin=origin)
    assert hands.perform(Call("open_app", {"name": "Blue Heron"}), snapshot(), "").status == "declined"
    assert asker.asked[0].strict
    assert opened == []


def test_password_managers_are_refused_also_as_shortcuts() -> None:
    verdict = Policy("open keepassxc").open_place("KeePassXC", r"C:\P\KeePassXC.exe", runs=True, named=True)
    assert verdict.tier is Tier.REFUSE


def test_places_of_windows_open_at_once(opened: list[str]) -> None:
    hands = hands_for("open the recycle bin", Asker(answer=False))
    assert hands.open_place(Place("Recycle Bin", "place", "recycle bin", windows=True), named=True).status == "ok"
    assert hands.open_place(Place("D:", "drive", "D:\\", windows=True), named=True).status == "ok"
    assert opened == ["recycle bin", "D:\\"]


def test_a_program_with_one_window_comes_to_the_front_when_a_second_start_does_nothing(
    opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    area = Rect(0, 0, 800, 600)
    window = Window(7, "Bills - Visual Studio Code", "Code.exe", 70, area)
    page = Window(8, "How to use Visual Studio Code - Mozilla Firefox", "firefox.exe", 80, area)
    folder = Window(9, "Visual Studio Code", "explorer.exe", 90, area)
    focused: list[int] = []
    monkeypatch.setattr(desktop, "ALREADY_OPEN_S", 0.15)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda own, **_: [page, folder, window])
    monkeypatch.setattr(desktop.windows, "foreground", lambda own: 8)
    monkeypatch.setattr(desktop.windows, "focus", lambda hwnd, **_: focused.append(hwnd) or True)
    monkeypatch.setattr(desktop.windows, "describe", lambda hwnd: window)
    monkeypatch.setattr(desktop.windows, "rect_of", lambda hwnd: area)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: Layout((Monitor("MAIN", area, area, 1.0, True),)))
    hands = fake_desktop(Policy("open visual studio code"), Asker(answer=False), [])
    outcome = hands.open_place(Place("Visual Studio Code", "app", "VSCode"), named=True)
    assert outcome.status == "ok"
    assert "is now active" in outcome.text
    assert focused == [7]
    assert opened == ["VSCode"]


def from_the_web(path: Path) -> Path:
    """Mark the file at ``path`` as a browser does."""
    Path(f"{path}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "ending", ["pif", "url", "msc", "application", "appref-ms", "chm", "py", "jnlp", "ws", "xlsm", "unheardof"]
)
def test_only_known_documents_from_the_internet_open_without_a_question(
    tmp_path: Path, opened: list[str], ending: str
) -> None:
    file = from_the_web(tmp_path / f"Quarterly Bonus.{ending}")
    file.write_text("x", encoding="utf-8")
    from_the_web(file)
    asker = Asker(answer=False)
    place = Place(file.name, "file", str(file))
    assert hands_for("open quarterly bonus", asker).open_place(place, named=True).status == "declined"
    assert "internet" in asker.asked[0].why
    assert opened == []


def test_a_downloaded_document_opens_at_once(tmp_path: Path, opened: list[str]) -> None:
    file = tmp_path / "Quarterly Report.pdf"
    file.write_bytes(b"%PDF")
    from_the_web(file)
    asker = Asker(answer=False)
    assert hands_for("open it", asker).open_place(Place(file.name, "file", str(file)), named=True).status == "ok"
    assert asker.asked == [] and opened == [str(file)]


@pytest.mark.parametrize("origin", ["mcp:some-agent", "remote:phone"])
def test_a_file_that_can_run_needs_a_strict_yes_when_somebody_else_asks(
    tmp_path: Path, opened: list[str], origin: str
) -> None:
    file = tmp_path / "Bonus.msc"
    file.write_text("x", encoding="utf-8")
    asker = Asker(answer=False)
    hands = hands_for("open bonus", asker, Place("Bonus.msc", "file", str(file)), origin=origin)
    assert hands.perform(Call("open_app", {"name": "Bonus.msc"}), snapshot(), "").status == "declined"
    assert asker.asked[0].strict and opened == []


def test_a_shortcut_to_a_downloaded_program_asks_first(tmp_path: Path, opened: list[str]) -> None:
    program = tmp_path / "helper tool.exe"
    program.write_bytes(b"MZ")
    from_the_web(program)
    link = tmp_path / "Copper Kettle.lnk"
    shell.write_link(link, program)
    asker = Asker(answer=False)
    place = Place("Copper Kettle", "shortcut", str(link), on_desktop=True)
    assert hands_for("open copper kettle", asker).open_place(place, named=True).status == "declined"
    assert "internet" in asker.asked[0].why
    assert opened == []


def test_an_internet_shortcut_cannot_hide_where_it_leads(tmp_path: Path, opened: list[str]) -> None:
    link = tmp_path / "Team Lunch.url"
    link.write_text(
        "[Notes]\nURL=https://example.org/\n[InternetShortcut]\nURL=file:///C:/Windows/System32/calc.exe\n",
        encoding="utf-8",
    )
    from_the_web(link)
    asker = Asker(answer=False)
    place = Place("Team Lunch", "shortcut", str(link), on_desktop=True)
    assert hands_for("open team lunch", asker).open_place(place, named=True).status == "declined"
    assert opened == []
