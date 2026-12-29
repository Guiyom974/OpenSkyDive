"""What Windows' shell knows: desktops, shortcuts, drives and special folders. Shortcuts are made in a test folder."""

from __future__ import annotations

import ctypes
from pathlib import Path
from types import SimpleNamespace

import pytest

from openskydive import shell


def test_a_shortcut_tells_what_it_starts(tmp_path: Path) -> None:
    target = tmp_path / "launcher.bat"
    target.write_text("@echo off\n", encoding="utf-8")
    link = tmp_path / "Blue Heron.lnk"
    shell.write_link(link, target, arguments="--fast", start_in=tmp_path)

    found = shell.read_link(link)

    assert Path(found.target) == target
    assert found.arguments == "--fast"
    assert not found.admin


def test_a_shortcut_that_runs_as_administrator_says_so(tmp_path: Path) -> None:
    link = tmp_path / "Admin tool.lnk"
    shell.write_link(link, tmp_path / "tool.exe")
    data = bytearray(link.read_bytes())
    data[0x15] |= 0x20  # LinkFlags bit 13, RunAsUser, as Explorer's "Run as administrator" sets it
    link.write_bytes(data)
    assert shell.read_link(link).admin


def test_a_broken_shortcut_is_an_error_and_not_a_guess(tmp_path: Path) -> None:
    link = tmp_path / "Broken.lnk"
    link.write_bytes(b"this is no shortcut")
    with pytest.raises(OSError):
        shell.read_link(link)
    with pytest.raises(OSError):
        shell.read_link(tmp_path / "Missing.lnk")


def test_the_entries_of_a_desktop_are_listed_without_the_hidden_ones(tmp_path: Path) -> None:
    (tmp_path / "desktop.ini").write_text("", encoding="utf-8")
    (tmp_path / "~$draft.docx").write_text("", encoding="utf-8")
    (tmp_path / ".hidden").write_text("", encoding="utf-8")
    (tmp_path / "Invoices").mkdir()
    (tmp_path / "Blue Heron.lnk").write_bytes(b"")
    listed = {(e.path.name, e.folder) for e in shell.entries([tmp_path, tmp_path / "does not exist"])}
    assert listed == {("Invoices", True), ("Blue Heron.lnk", False)}


def test_the_desktops_are_real_folders() -> None:
    found = shell.desktops()
    assert found, "every Windows user has a desktop"
    assert all(folder.is_dir() for folder in found)


def test_the_windows_drive_is_among_the_drives() -> None:
    found = shell.drives()
    assert any(drive.root == "C:\\" for drive in found)
    assert all(len(drive.root) == 3 for drive in found)


def test_what_a_browser_saved_is_known_to_come_from_the_web(tmp_path: Path) -> None:
    program = tmp_path / "setup.exe"
    program.write_bytes(b"MZ")
    assert not shell.is_from_the_web(program)
    Path(f"{program}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    assert shell.is_from_the_web(program)


@pytest.mark.parametrize("path", [r"\\server\share\tool.lnk", r"\\?\C:\tool.lnk", "relative.lnk", "C:\\a\x00b.lnk"])
def test_only_full_paths_on_this_computer_are_opened(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(shell.os, "startfile", lambda *a: opened.append(a[0]), raising=False)
    with pytest.raises(PermissionError):
        shell.open_path(Path(path))
    assert opened == []


def test_a_known_place_opens_by_its_fixed_address_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    opened: list[str] = []
    monkeypatch.setattr(shell.os, "startfile", lambda *a: opened.append(str(a[0])), raising=False)
    shell.open_place("recycle bin")
    assert opened == ["shell:RecycleBinFolder"]
    with pytest.raises(KeyError):
        shell.open_place("shell:startup")
    shell.open_path(tmp_path)
    assert opened[-1] == str(tmp_path)


def _shown_by_explorer(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Collect what Explorer would show, without opening it: Windows' own look-up of the path stays real."""
    shown: list[Path] = []
    real = shell.shell32

    def show(item: ctypes.c_void_p, _count: int, _children: None, _flags: int) -> None:
        path = ctypes.create_unicode_buffer(1024)
        assert real.SHGetPathFromIDListW(item, path)
        shown.append(Path(path.value))

    monkeypatch.setattr(
        shell,
        "shell32",
        SimpleNamespace(SHParseDisplayName=real.SHParseDisplayName, SHOpenFolderAndSelectItems=show),
    )
    return shown


def test_a_file_is_shown_selected_in_its_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shown = _shown_by_explorer(monkeypatch)
    file = tmp_path / "Été, 100% Łódź & co.txt"
    file.write_text("", encoding="utf-8")
    shell.show_path(file)
    assert len(shown) == 1 and shown[0].samefile(file)


def test_a_file_that_is_gone_cannot_be_shown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shown = _shown_by_explorer(monkeypatch)
    with pytest.raises(OSError):
        shell.show_path(tmp_path / "gone.txt")
    assert not shown


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ("[InternetShortcut]\nURL=https://example.org/a\n", "https://example.org/a"),
        ("[InternetShortcut]\r\nurl = https://example.org/a\r\nIconIndex=0\r\n", "https://example.org/a"),
        ("[Notes]\nURL=https://example.org/\n[InternetShortcut]\nURL=file:///C:/x.exe\n", "file:///C:/x.exe"),
        ("[InternetShortcut]\nURL=https://example.org/\nURL=file:///C:/x.exe\n", ""),
        ("[InternetShortcut]\nURL=file:///C:/x.exe\n[InternetShortcut]\nURL=https://example.org/\n", ""),
        ("URL=https://example.org/\n", ""),
        ("", ""),
        # What Windows reads as its section or its key although it looks a little odd: found by the second review.
        ("[InternetShortcut ]\nURL=file:///C:/x.exe\n[InternetShortcut]\nURL=https://example.org/\n", ""),
        ("[ InternetShortcut]\nURL=file:///C:/x.exe\n[InternetShortcut]\nURL=https://example.org/\n", ""),
        ("[InternetShortcut] x\nURL=file:///C:/x.exe\n[InternetShortcut]\nURL=https://example.org/\n", ""),
        ("[InternetShortcut]\n\x01URL=file:///C:/x.exe\nURL=https://example.org/\n", ""),
        ("[InternetShortcut]\nURL=https://example.org/\n[InternetShortcut.W]\nURL=+AGYAaQ\n", ""),
        (
            "[DEFAULT]\nBASEURL=https://example.org/a\n[InternetShortcut]\nURL=https://example.org/a\n",
            "https://example.org/a",
        ),
        ("[InternetShortcut]\nURL=steam://rungameid/1\n", "steam://rungameid/1"),
    ],
)
def test_the_address_of_an_internet_shortcut_is_the_one_that_windows_uses(
    tmp_path: Path, text: str, address: str
) -> None:
    link = tmp_path / "a.url"
    link.write_text(text, encoding="utf-8", newline="")
    assert shell.read_address(link) == address
