"""Tests for local files (CR7): Excel and CSV tables for macros, and opening files by name."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook, load_workbook

from openskydive import files
from openskydive.files import FileIndex, FileRequest, clear_winner, open_file, understand
from openskydive.macro_run import MacroRunner, MacroTools
from openskydive.macros import make
from openskydive.tables import FileRef, LocalFiles, TableError, local_ref
from test_macros import FakeDesk, FakeWatch


@pytest.fixture
def home(tmp_path: Path) -> dict[str, Path]:
    places = {name: tmp_path / name for name in ("Documents", "Downloads", "Desktop")}
    for place in places.values():
        place.mkdir()
    return places


def roots(home: dict[str, Path]) -> list[Path]:
    return list(home.values())


# --- tables ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "encoding"),
    [
        ("Website;Status\r\nä.example;\r\nb.example;done\r\n", "cp1252"),
        ("﻿Website,Status\na.example,\nb.example,done\n", "utf-8"),
        ("Website\tStatus\na.example\t\nb.example\tdone\n", "utf-8"),
    ],
)
def test_csv_files_are_read_in_their_encoding_and_delimiter(home: dict[str, Path], content: str, encoding: str) -> None:
    path = home["Documents"] / "links.csv"
    path.write_bytes(content.encode(encoding))
    table = LocalFiles().read(FileRef(path))
    assert table.names() == ["Website", "Status"]
    assert table.cell(3, "B").text == "done" and table.last_row == 3


def test_a_csv_write_keeps_the_rest_and_the_format_and_makes_a_backup(home: dict[str, Path]) -> None:
    path = home["Documents"] / "links.csv"
    path.write_bytes("﻿Website;Status\r\na.example;\r\n".encode())
    files_ = LocalFiles()
    ref = FileRef(path)
    files_.read(ref)
    files_.write(ref, 2, "B", "checked")
    assert path.read_bytes() == "﻿Website;Status\r\na.example;checked\r\n".encode()
    backup = files_.backups[path]
    assert backup.read_bytes() == "﻿Website;Status\r\na.example;\r\n".encode()


def test_excel_values_are_read_and_written_and_formulas_kept(home: dict[str, Path]) -> None:
    path = home["Documents"] / "prices.xlsx"
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Links"
    sheet.append(["Website", "Price", "Total"])
    sheet.append(["a.example", None, "=1+1"])
    book.save(path)
    files_ = LocalFiles()
    ref = FileRef(path, "Links")
    table = files_.read(ref)
    assert table.title == "Links" and table.letter("Price") == "B"
    files_.write(ref, 2, "B", "€39.90")
    again = load_workbook(path)
    assert again["Links"]["B2"].value == "€39.90" and again["Links"]["C2"].value == "=1+1"


def test_a_file_open_in_excel_or_changed_meanwhile_is_not_written(home: dict[str, Path]) -> None:
    path = home["Documents"] / "links.csv"
    path.write_text("Website,Status\na.example,\n", encoding="utf-8")
    files_, ref = LocalFiles(), FileRef(path)
    files_.read(ref)
    lock = home["Documents"] / "~$links.csv"
    lock.write_text("x", encoding="utf-8")
    with pytest.raises(TableError, match="open in another program"):
        files_.write(ref, 2, "B", "x")
    lock.unlink()
    time.sleep(0.01)
    path.write_text("Website,Status\na.example,edited by hand\n", encoding="utf-8")
    os.utime(path, None)
    with pytest.raises(TableError, match="changed while the macro ran"):
        files_.write(ref, 2, "B", "x")


def test_local_tables_must_be_inside_the_allowed_folders(home: dict[str, Path], tmp_path: Path) -> None:
    (home["Documents"] / "links.xlsx").write_bytes(b"")
    assert local_ref("links.xlsx", roots(home)) == FileRef((home["Documents"] / "links.xlsx").resolve())
    assert local_ref("Documents/links.xlsx#Links", roots(home)) == FileRef(
        (home["Documents"] / "links.xlsx").resolve(), "Links"
    )
    assert local_ref("https://docs.google.com/spreadsheets/d/x", roots(home)) is None
    for bad, reason in (("Documents/missing.csv", "no file"), (str(tmp_path / "x.csv"), "outside"),
                        ("macros.xlsm", "only .xlsx and .csv")):  # fmt: skip
        with pytest.raises(TableError, match=reason):
            local_ref(bad, roots(home))


def test_a_macro_runs_over_a_local_csv_and_checks_what_it_wrote(home: dict[str, Path]) -> None:
    path = home["Documents"] / "links.csv"
    path.write_text("Website,Status\na.example,\nb.example,done\nc.example,\n", encoding="utf-8")
    macro = make({
        "name": "local_check",
        "inputs": [{"name": "sheet", "type": "sheet", "default": "links.csv"}, {"name": "rows", "type": "number"}],
        "steps": [{"do": "loop", "sheet": "{sheet}", "start": "2", "count": "{rows}",
                   "skip_when": {"value": "{row.Status}", "test": "is not empty"},
                   "steps": [{"do": "set_cell", "column": "Status", "value": "checked {index}"}]}],
    })  # fmt: skip
    desk = FakeDesk([])
    runner = MacroRunner(
        desk, lambda _r: None, FakeWatch(), lambda _t: None, tools=MacroTools(roots=lambda: roots(home))
    )
    result = runner.run(macro, {"sheet": "links.csv", "rows": "3"})
    assert result.end == "done", result.message
    assert path.read_text(encoding="utf-8").splitlines() == [
        "Website,Status",
        "a.example,checked 1",
        "b.example,done",
        "c.example,checked 3",
    ]
    assert "checked the 2 cells" in result.message and "backup" in result.message
    assert "read sheet" not in desk.did  # the browser was not needed


# --- opening files by name -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "name_words", "endings"),
    [
        ("open the budget spreadsheet", {"budget"}, {"xlsx", "xls", "csv", "ods"}),
        ("open the PDF I downloaded yesterday", set(), {"pdf"}),
        ("show me the holiday photos", {"holiday"}, {"jpg", "jpeg", "png", "heic", "webp", "gif"}),
        ("open report.docx", {"report"}, {"docx"}),
    ],
)
def test_file_requests(said: str, name_words: set[str], endings: set[str]) -> None:
    wanted = understand(said)
    assert wanted is not None and wanted.name_words == name_words and wanted.endings == endings


@pytest.mark.parametrize(
    "said", ["open excel", "open paint", "open a document", "close the spreadsheet", "open run.exe"]
)
def test_programs_and_vague_requests_are_not_files(said: str) -> None:
    wanted = understand(said)
    assert wanted is None or not wanted.endings


def test_search_ranks_by_name_kind_and_time(home: dict[str, Path]) -> None:
    now = time.time()
    for name, age_days in (("budget 2026.xlsx", 3), ("budget old.xlsx", 400), ("budget.docx", 1), ("notes.pdf", 1),
                           ("tool.exe", 0), ("~$budget 2026.xlsx", 0)):  # fmt: skip
        path = home["Documents"] / name
        path.write_bytes(b"x")
        os.utime(path, (now - age_days * 86_400, now - age_days * 86_400))
    index = FileIndex(lambda: roots(home))
    found = index.search(understand("open the budget spreadsheet"))  # type: ignore[arg-type]
    assert [f.path.name for f in found] == ["budget 2026.xlsx", "budget old.xlsx"]
    assert clear_winner(found, understand("open the budget spreadsheet")) is None  # type: ignore[arg-type]
    assert files.describe(found).startswith("1. budget 2026.xlsx (Documents, ")
    newest = understand("open the latest budget spreadsheet")
    assert newest is not None and clear_winner(index.search(newest), newest).path.name == "budget 2026.xlsx"  # type: ignore[union-attr]
    yesterday = index.search(FileRequest(frozenset(), frozenset({"pdf"}), days=2))
    assert [f.path.name for f in yesterday] == ["notes.pdf"]
    assert all(f.path.suffix != ".exe" and not f.path.name.startswith("~$") for f in index.files())


def test_choices_are_numbers() -> None:
    assert files.choice("open 2") == 1 and files.choice("number 3") == 2 and files.choice("the 1st one") == 0
    assert files.choice("open 2 files") is None


def test_programs_and_files_outside_are_never_opened(home: dict[str, Path], tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(path), raising=False)
    (home["Documents"] / "a.pdf").write_bytes(b"x")
    (home["Documents"] / "b.exe").write_bytes(b"x")
    (tmp_path / "c.pdf").write_bytes(b"x")
    open_file(home["Documents"] / "a.pdf", roots(home))
    for bad in (home["Documents"] / "b.exe", tmp_path / "c.pdf"):
        with pytest.raises(PermissionError):
            open_file(bad, roots(home))
    assert opened == [str((home["Documents"] / "a.pdf").resolve())]


def test_the_session_offers_a_list_and_opens_the_chosen_one(home: dict[str, Path],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    from openskydive.config import Config
    from openskydive.session import Session

    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(Path(path).name), raising=False)
    for name in ("budget 2026.xlsx", "budget old.xlsx"):
        (home["Documents"] / name).write_bytes(b"x")
    session: Any = Session.__new__(Session)
    session.config = Config()
    session._folders = lambda: roots(home)
    session.file_index = FileIndex(lambda: roots(home))
    asked = session._open_file("open the budget spreadsheet")
    assert asked.message == "Which one? Say open 1 to 2." and "budget" in asked.detail
    done = session._open_file("open 2")
    assert done.end == "done" and opened == [done.message.removeprefix("Opened ").rstrip(".")]
    assert session._open_file("open 2") is None  # the list is used up
    assert session._open_file("open notepad") is None


def test_what_can_run_is_not_among_the_files_and_not_opened_from_the_internet(
    home: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(path), raising=False)
    for name in ("bonus.pif", "bonus.url", "bonus.msc", "bonus.application", "bonus.chm"):
        file = home["Downloads"] / name
        file.write_bytes(b"x")
        with pytest.raises(PermissionError):
            open_file(file, roots(home))
    script = home["Downloads"] / "bonus.py"
    script.write_bytes(b"x")
    Path(f"{script}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    with pytest.raises(PermissionError, match="internet"):
        open_file(script, roots(home))
    assert opened == []
    index = files.FileIndex(lambda: roots(home))
    assert [found.path.name for found in index.files()] == ["bonus.py"]
