"""Everyday jobs with files: charts, contracts, spreadsheets, minutes, links, sorting, photos and weekly reports.

Every test starts from a sentence that a user would say and looks at the files that come out of it.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

import openpyxl
import pytest
from docx import Document
from openpyxl.chart import BarChart, Reference
from PIL import Image
from pptx import Presentation

from jobs_world import NOW, Computer, Model
from openskydive.desktop import Question
from openskydive.jobs import contracts, minutes, photos, report, tabular, tidy
from openskydive.jobs.base import (
    Job,
    JobError,
    Journal,
    NeedAnswer,
    UndoList,
    last_undo,
    picked,
    split_answers,
    yes_or_no,
)
from openskydive.jobs.world import BrowserError, View


@pytest.fixture
def pc(tmp_path: Path) -> Computer:
    """Return an empty made-up computer."""
    return Computer(tmp_path)


# --- the five habits --------------------------------------------------------------------------------------------------


def test_a_question_and_its_answer_come_back_from_the_request() -> None:
    first = 'Compare them. (You asked: "Which one?" The user answered: "the second")'
    goal = f'{first}. (You asked: "Sure?" The user answered: "yes")'
    assert split_answers(goal) == ("Compare them", {"Which one?": "the second", "Sure?": "yes"})


@pytest.mark.parametrize(
    ("answer", "agrees"),
    [("go ahead", True), ("yes please", True), ("do it", True), ("don't do it", False), ("no", False), ("oui", True),
     ("yes and no", None), ("maybe", None), ("", None)],
)  # fmt: skip
def test_yes_and_no_are_told_apart(answer: str, agrees: bool | None) -> None:
    assert yes_or_no(answer) is agrees


@pytest.mark.parametrize(
    ("answer", "number"),
    [
        ("2", 1),
        ("the first one", 0),
        ("the last one", 2),
        ("sales november", 1),
        ("sales", None),
        ("7", None),
        ("", None),
    ],
)
def test_an_answer_names_one_option_or_none(answer: str, number: int | None) -> None:
    assert picked(answer, ["sales october.csv", "sales november.csv", "sales december.csv"]) == number


def test_no_question_is_asked_after_the_first_change(pc: Computer) -> None:
    job = Job("x", pc.world())
    with pytest.raises(NeedAnswer):
        job.ask("Which one?")
    job.changing()
    with pytest.raises(RuntimeError, match="before its first change"):
        job.ask("Which one?")


def test_an_answer_that_makes_no_sense_is_asked_again_and_then_given_up(pc: Computer) -> None:
    pc.put(pc.downloads / "sales a.csv", "date,amount\n2026-11-01,1\n")
    pc.put(pc.downloads / "sales b.csv", "date,amount\n2026-11-01,1\n")
    with pytest.raises(JobError, match="could not make out your answer"):
        pc.ask("Take last month's sales from the CSV in Downloads and make a chart in PowerPoint", {"Which one": "hm"})
    assert len(pc.questions) == 3


def test_a_failed_check_ends_the_job_as_failed(pc: Computer) -> None:
    job = Job("x", pc.world())
    job.check("the total is right", ok=False)
    ended = job.done("The chart is ready.")
    assert (ended.end, "CHECK FAILED: the total is right" in ended.detail) == ("fail", True)


def test_a_journal_survives_a_crash_and_holds_no_names(pc: Computer) -> None:
    path = pc.data / "journal-x.json"
    Journal(path).mark("anna@example.com", "started")
    again = Journal(path)
    assert (again.state("Anna@example.com"), again.state("bob@example.com")) == ("started", "new")
    assert "anna" not in path.read_text(encoding="utf-8")
    path.write_text("{broken", encoding="utf-8")
    assert Journal(path).state("anna@example.com") == "new"


def test_an_undo_list_never_overwrites(pc: Computer) -> None:
    old, new = pc.put(pc.downloads / "a.txt", "a"), pc.put(pc.downloads / "b.txt", "b")
    undo = UndoList(pc.data, "test", NOW)
    with pytest.raises(FileExistsError):
        undo.move(old, new)
    assert (old.read_text(), new.read_text(), last_undo(pc.data)) == ("a", "b", None)


def test_a_request_from_elsewhere_is_approved_at_the_bar_and_not_by_its_text(pc: Computer) -> None:
    pc.origin, pc.says = "phone", False
    pc.put(pc.downloads / "a.pdf")
    ended = pc.ask("Sort my Downloads folder by type", {"": "go ahead"})
    assert (pc.downloads / "a.pdf").exists() and "moved nothing" in ended.message
    assert [q.strict for q in pc.approvals] == [True]


# --- 1. the sales chart -----------------------------------------------------------------------------------------------

SALES = "Take last month's sales from the CSV in Downloads and make a chart in PowerPoint"
ROWS = (
    "Order;Date;Category;Amount\n1;31/10/2026;Bikes;999,00\n2;01/11/2026;Bikes;1.200,50\n3;15/11/2026;Helmets;80,00\n"
    "4;30/11/2026;Bikes;99,50\n5;01/12/2026;Helmets;500,00\nTotal;;;2.879,00\n"
)


def _chart(path: Path) -> tuple[str, dict[str, float]]:
    slide = Presentation(str(path)).slides[0]
    chart = next(shape.chart for shape in slide.shapes if shape.has_chart)
    plot = chart.plots[0]
    return slide.shapes.title.text, dict(zip(plot.categories, plot.series[0].values, strict=True))


def test_last_months_sales_become_a_chart(pc: Computer) -> None:
    pc.put(pc.downloads / "sales_2026.csv", ROWS)
    pc.put(pc.documents / "sales_old.csv", "not this one")
    ended = pc.ask(SALES)
    assert (ended.end, pc.questions) == ("done", [])
    title, bars = _chart(pc.opened[0])
    assert title == "Sales November 2026"
    assert bars == {"Bikes": 1300.0, "Helmets": 80.0}
    assert "1,380.00" in ended.message and "Checked: the total" in ended.detail


def test_several_sales_files_are_asked_about(pc: Computer) -> None:
    pc.put(pc.downloads / "sales north.csv", ROWS, 1)
    pc.put(pc.downloads / "sales south.csv", ROWS.replace("80,00", "90,00"), 5)
    assert pc.ask(SALES).end == "ask"
    assert "1. sales north.csv (Downloads, yesterday)" in pc.questions[0][1]
    assert pc.ask(SALES, {"Which one has the sales": "south"}).end == "done"
    assert _chart(pc.opened[0])[1]["Helmets"] == 90.0


def test_dates_that_can_be_read_two_ways_are_asked_about(pc: Computer) -> None:
    pc.put(pc.downloads / "sales.csv", "date,product,amount\n03/11/2026,A,5\n11/04/2026,B,7\n")
    ended = pc.ask(SALES, {"can be read two ways": "03 November 2026"})
    assert "can be read two ways" in pc.questions[0][0]
    assert (ended.end, _chart(pc.opened[0])[1]) == ("done", {"A": 5.0})


def test_a_month_without_sales_makes_no_chart(pc: Computer) -> None:
    pc.put(pc.downloads / "sales.csv", "date,product,amount\n2026-09-13,A,5\n2026-09-14,A,5\n")
    with pytest.raises(JobError, match="no rows dated November 2026"):
        pc.ask(SALES)
    assert not list(pc.documents.iterdir())


def test_two_currencies_are_not_added_up(pc: Computer) -> None:
    pc.put(pc.downloads / "sales.csv", "date,product,amount\n2026-11-13,A,5 EUR\n2026-11-14,A,5 USD\n")
    with pytest.raises(JobError, match="different currencies"):
        pc.ask(SALES)


# --- 2. the contracts -------------------------------------------------------------------------------------------------

CONTRACTS = "Compare these two contracts and list what changed"
OLD = ["1. Rent is 900 euros a month.", "2. The tenant may keep a cat.", "3. Notice is three months."]
NEW = ["1. Rent is 950 euros a month.", "2. Notice is three months.", "3. Smoking is forbidden in all rooms."]


def _word(path: Path, lines: list[str]) -> Path:
    document = Document()
    for line in lines:
        document.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))
    return path


def _pdf(path: Path, lines: list[str]) -> Path:
    minutes.make_pdf("".join(f"<p>{line}</p>" for line in lines), path)
    return path


def test_two_contracts_are_compared_clause_by_clause(pc: Computer) -> None:
    old = pc.age(_word(pc.documents / "lease 2025.docx", OLD), 300)
    new = pc.age(_word(pc.documents / "lease 2026.docx", NEW), 2)
    pc.windows.marked = [new, old]
    ended = pc.ask(CONTRACTS)
    assert ended.end == "done"
    assert "1 reworded, 1 added, 1 removed, 1 renumbered" in ended.message
    text = "\n".join(c.text for t in Document(str(pc.opened[0])).tables for r in t.rows for c in r.cells) + "\n".join(
        p.text for p in Document(str(pc.opened[0])).paragraphs
    )
    assert all(part in text for part in ("900 euros", "950 euros", "keep a cat", "Smoking is forbidden"))


def test_a_pdf_contract_is_quoted_with_its_page(pc: Computer) -> None:
    old = pc.age(_pdf(pc.documents / "contract a.pdf", OLD), 9)
    new = pc.age(_pdf(pc.documents / "contract b.pdf", NEW), 1)
    pc.windows.marked = [old, new]
    ended = pc.ask(CONTRACTS)
    assert ended.end == "done"
    written = "\n".join(p.text for p in Document(str(pc.opened[0])).paragraphs)
    assert "page 1" in written


def test_equal_contracts_have_no_differences(pc: Computer) -> None:
    pc.windows.marked = [_word(pc.documents / f"contract {n}.docx", OLD) for n in "ab"]
    assert "no differences" in pc.ask(CONTRACTS).message


def test_one_contract_is_not_enough(pc: Computer) -> None:
    _word(pc.documents / "contract.docx", OLD)
    with pytest.raises(JobError, match="fewer than two contracts"):
        pc.ask(CONTRACTS)


def test_a_moved_clause_is_not_called_added_and_removed() -> None:
    old = [contracts.Clause(str(i), text, "page 1") for i, text in enumerate(OLD, 1)]
    assert {c.kind for c in contracts.compare(old, [old[2], old[0], old[1]])} <= {"renumbered"}


# --- 3. the spreadsheet -----------------------------------------------------------------------------------------------

CLEAN = "Clean up this spreadsheet: remove duplicates, fix the dates, sort by client"


def _book(path: Path, rows: list[list[object]]) -> Path:
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    book.save(path)
    return path


def _read(path: Path) -> list[list[object]]:
    return [list(r) for r in openpyxl.load_workbook(path).active.iter_rows(values_only=True)]


TABLE: list[list[object]] = [
    ["Client", "Date", "Amount"],
    ["Zoe", "25/04/2026", 10],
    ["adam", "2026-01-02", 20],
    ["Zoe", "25/04/2026", 10],
    ["Bea", "03/04/2026", 30],
]


def test_a_spreadsheet_is_cleaned_with_whole_rows(pc: Computer) -> None:
    path = _book(pc.documents / "orders.xlsx", TABLE)
    pc.windows.marked = [path]
    ended = pc.ask(CLEAN)
    assert ended.end == "done", ended
    rows = [r for r in _read(path) if any(v is not None for v in r)]
    assert [r[0] for r in rows] == ["Client", "adam", "Bea", "Zoe"]
    assert [r[2] for r in rows] == ["Amount", 20, 30, 10]
    assert rows[3][1] == dt.datetime(2026, 4, 25)
    assert rows[2][1] == "03/04/2026", "a date with two readings is flagged, not guessed"
    assert openpyxl.load_workbook(path).active["B3"].comment is not None
    assert "Delete 1 duplicate rows from orders.xlsx? row 4 is the same as row 2" in pc.approvals[0].text
    assert "4 rows before, minus 1 deleted, are 3 rows now" in ended.detail
    backup = next(pc.documents.glob("*.backup-*"))
    assert _read(backup) == TABLE


def test_duplicates_stay_if_the_user_says_no(pc: Computer) -> None:
    path = _book(pc.documents / "orders.xlsx", TABLE)
    pc.windows.marked, pc.says = [path], False
    ended = pc.ask(CLEAN)
    assert [r[0] for r in _read(path)] == ["Client", "adam", "Bea", "Zoe", "Zoe"]
    assert "You did not want rows deleted" in ended.detail


def test_a_csv_keeps_its_delimiter_and_encoding(pc: Computer) -> None:
    path = pc.put(
        pc.documents / "clients.csv", "Client;Ville\r\nZoé;Nîmes\r\nÉric;Lyon\r\nZoé;Nîmes\r\n".encode("cp1252")
    )
    pc.windows.marked = [path]
    assert pc.ask("Clean up this spreadsheet: remove duplicates, sort by client").end == "done"
    assert path.read_bytes() == "Client;Ville\r\nÉric;Lyon\r\nZoé;Nîmes\r\n".encode("cp1252")


def test_a_workbook_with_a_chart_is_left_alone(pc: Computer) -> None:
    path = _book(pc.documents / "orders.xlsx", TABLE)
    book = openpyxl.load_workbook(path)
    chart = BarChart()
    chart.add_data(Reference(book.active, min_col=3, min_row=1, max_row=5), titles_from_data=True)
    book.active.add_chart(chart, "F2")
    book.save(path)
    before = path.read_bytes()
    pc.windows.marked = [path]
    with pytest.raises(JobError, match="it has charts"):
        pc.ask(CLEAN)
    assert path.read_bytes() == before


def test_a_formula_that_points_at_one_row_stops_the_job(pc: Computer) -> None:
    path = _book(pc.documents / "orders.xlsx", [*TABLE, [], ["Best", "=C3"]])
    before = path.read_bytes()
    pc.windows.marked = [path]
    with pytest.raises(JobError, match="points at single rows"):
        pc.ask(CLEAN)
    assert path.read_bytes() == before


def test_an_open_spreadsheet_is_waited_for(pc: Computer) -> None:
    path = _book(pc.documents / "orders.xlsx", TABLE)
    pc.windows.marked, pc.windows.busy = [path], {path}
    assert pc.ask(CLEAN).end == "ask"
    assert "open in another program" in pc.questions[0][0]
    assert _read(path) == TABLE


def test_a_file_outside_the_users_folders_is_refused(pc: Computer) -> None:
    path = _book(pc.outside / "elsewhere" / "orders.xlsx", TABLE)
    pc.windows.marked = [path]
    with pytest.raises(JobError):
        pc.ask(CLEAN)
    assert _read(path) == TABLE


# --- 4. the minutes ---------------------------------------------------------------------------------------------------

MINUTES = "Turn my meeting notes into minutes and save them as a PDF"
NOTES = """Project sync
22 December 2026
We decided to launch on 1 March.
Anna will send the budget by Friday.
Someone has to book the room.
"""


def _notes_model(system: str, _user: str) -> list[dict[str, str]]:
    if "one entry for each decision" in system:
        return [{"what": "launch on 1 March", "owner": "", "due": ""}]
    return [
        {"what": "send the budget", "owner": "Anna", "due": "Friday"},
        {"what": "book the room", "owner": "Tom", "due": ""},
        {"what": "buy a boat", "owner": "Anna", "due": ""},
    ]


def test_notes_become_minutes_without_invented_owners(pc: Computer) -> None:
    pc.note, pc.model = ("notes", NOTES), Model(_notes_model)
    ended = pc.ask(MINUTES)
    assert ended.end == "done", ended
    text = " ".join(minutes._pdf_text(pc.opened[0]).split())
    assert pc.opened[0].name == "Minutes Project sync 2026-12-24.pdf"
    assert "launch on 1 March" in text and "Anna" in text and "Friday" in text
    assert "no owner named" in text and "Tom" not in text and "boat" not in text


def test_marked_notes_need_no_model(pc: Computer) -> None:
    pc.note = ("notes", "Decision: we launch in March\nAction: send the <b>budget</b>\n")
    ended = pc.ask(MINUTES)
    assert "1 decisions, 1 actions" in ended.message
    assert "<b>budget</b>" in minutes._pdf_text(pc.opened[0])


def test_no_notes_make_no_minutes(pc: Computer) -> None:
    with pytest.raises(JobError, match="no meeting notes"):
        pc.ask(MINUTES)


# --- 13. the links ----------------------------------------------------------------------------------------------------

LINKS = "Check these 50 links and mark the broken ones in the sheet"


def test_every_link_gets_a_result_and_failures_a_second_try(pc: Computer) -> None:
    rows: list[list[object]] = [["Name", "Website"], *([f"n{i}", f"https://site{i}.example/page"] for i in range(50))]
    path = _book(pc.documents / "links.xlsx", rows)
    pc.windows.marked = [path]
    tries: dict[str, int] = {}

    def page(address: str, came: View | Exception, after: int = 1) -> None:
        def show() -> View:
            tries[address] = tries.get(address, 0) + 1
            if isinstance(came, Exception) or tries[address] < after:
                raise came if isinstance(came, Exception) else BrowserError("it did not load in time")
            return came

        pc.site.pages[address] = show

    for i in range(50):
        page(f"https://site{i}.example/page", View("Fine", f"https://site{i}.example/page", "Welcome"))
    page("https://site3.example/page", BrowserError("the page returned 404"))
    page("https://site4.example/page", BrowserError("it did not load in time"))
    page("https://site5.example/page", View("New home", "https://other.example/", "Welcome"))
    page("https://site6.example/page", View("Fine", "https://site6.example/page", "Welcome"), after=2)
    ended = pc.ask(LINKS)
    assert ended.end == "done", ended
    result = {r[0]: r[2] for r in _read(path)}
    assert result["Name"] == "Link check"
    assert (result["n3"], result["n4"], result["n6"]) == ("broken, status 404", "timeout", "ok")
    assert result["n5"] == "ok, redirects to https://other.example/"
    assert sum(1 for name, text in result.items() if name != "Name" and text) == 50
    assert (tries["https://site3.example/page"], tries["https://site0.example/page"]) == (2, 1)
    assert "2 are broken" in ended.message and "all 50 rows have a result" in ended.detail
    assert len(pc.approvals) == 1


def test_links_are_not_opened_without_a_yes(pc: Computer) -> None:
    path = pc.put(pc.documents / "links.csv", "Site,Url\na,https://a.example/\n")
    pc.windows.marked, pc.says = [path], False
    with pytest.raises(JobError, match="Nothing was changed"):
        pc.ask(LINKS)
    assert (pc.site.opened, path.read_text()) == ([], "Site,Url\na,https://a.example/\n")


def test_an_address_inside_this_network_is_never_opened(pc: Computer) -> None:
    path = pc.put(pc.documents / "links.csv", "Url,N\nhttps://a.example/,1\nhttp://192.168.1.1/reset,2\n")
    pc.windows.marked = [path]
    pc.site.pages["https://a.example/"] = View("A", "https://a.example/", "Hello")
    pc.ask(LINKS)
    assert set(pc.site.opened) == {"https://a.example/"}
    assert "not a public web address" in path.read_text()


# --- 14. Downloads ----------------------------------------------------------------------------------------------------

SORT = "Sort my Downloads folder by type and delete old installers"


def test_downloads_are_sorted_and_old_installers_recycled(pc: Computer) -> None:
    for name, days in (
        ("a.pdf", 1),
        ("b.jpg", 1),
        ("setup.exe", 90),
        ("new.msi", 2),
        ("half.crdownload", 0),
        ("open.docx", 1),
    ):
        pc.put(pc.downloads / name, name, days)
    pc.put(pc.downloads / "Documents" / "a.pdf", "other")
    pc.windows.busy = {pc.downloads / "open.docx"}
    ended = pc.ask(SORT, {"Sort 3 files": "go ahead"})
    assert ended.end == "done", ended
    assert (pc.downloads / "Documents" / "a.pdf").read_text() == "other"
    assert (pc.downloads / "Documents" / "a (2).pdf").read_text() == "a.pdf"
    assert (pc.downloads / "Installers" / "new.msi").exists() and (pc.downloads / "open.docx").exists()
    assert [p.name for p in pc.windows.bin] == ["setup.exe"]
    assert "setup.exe (90 days, 0 MB)" in pc.approvals[0].text and pc.approvals[0].lasting
    assert "a.pdf -> Documents/a (2).pdf" in pc.questions[0][1]

    back = pc.ask("Undo the sorting", {"Undo sorting Downloads": "yes"})
    assert back.end == "done" and (pc.downloads / "a.pdf").read_text() == "a.pdf"
    assert not (pc.downloads / "Installers").exists() and (pc.downloads / "Documents").exists()


def test_moving_and_deleting_are_approved_apart(pc: Computer) -> None:
    pc.put(pc.downloads / "a.pdf")
    pc.put(pc.downloads / "setup.exe", "", 90)
    pc.says = False
    ended = pc.ask(SORT, {"Sort 1 files": "yes"})
    assert (pc.downloads / "Documents" / "a.pdf").exists() and (pc.downloads / "setup.exe").exists()
    assert "You kept the old installers" in ended.detail


def test_only_the_moves_that_were_shown_are_made(pc: Computer) -> None:
    pc.put(pc.downloads / "a.pdf")
    late = pc.downloads / "late.pdf"
    world = pc.world()
    memo: dict[str, object] = {}

    with pytest.raises(NeedAnswer) as asked:
        tidy.run(Job("sort my downloads", world, memo=memo))
    pc.put(late)
    tidy.run(Job("sort my downloads", world, "", {asked.value.question: "yes"}, memo))
    assert late.exists() and not (pc.downloads / "a.pdf").exists()


# --- 15. the photos ---------------------------------------------------------------------------------------------------

PHOTOS = "Rename these holiday photos by date and place, but show me first"


def _photo(path: Path, taken: str = "", position: tuple[float, float] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image, exif = Image.new("RGB", (8, 8)), Image.Exif()
    if taken:
        exif.get_ifd(0x8769)[0x9003] = taken
    if position:
        exif.get_ifd(0x8825).update(
            {1: "N" if position[0] >= 0 else "S", 2: (abs(position[0]), 0.0, 0.0),
             3: "E" if position[1] >= 0 else "W", 4: (abs(position[1]), 0.0, 0.0)}
        )  # fmt: skip
    image.save(path, exif=exif)
    return path


def test_photos_are_renamed_after_a_preview(pc: Computer) -> None:
    folder = pc.pictures / "Portugal"
    lisbon = (38.72, -9.14)
    pc.windows.marked = [
        _photo(folder / "IMG_2.jpg", "2026:08:14 12:00:00", lisbon),
        _photo(folder / "IMG_1.jpg", "2026:08:14 09:00:00", lisbon),
        _photo(folder / "IMG_3.jpg", "2026:08:15 09:00:00"),
        _photo(folder / "scan.jpg"),
    ]
    taken = _photo(folder / "2026-08-14 Lisbon 01.jpg")
    assert pc.ask(PHOTOS).end == "ask"
    assert (folder / "IMG_1.jpg").exists(), "nothing happens before the answer"
    assert "IMG_1.jpg -> 2026-08-14 Lisbon 02.jpg" in pc.questions[0][1]
    ended = pc.ask(PHOTOS, {"Rename 3 photos": "go ahead"})
    assert ended.end == "done", ended
    assert taken.exists()
    assert sorted(p.name for p in folder.iterdir()) == [
        "2026-08-14 Lisbon 01.jpg", "2026-08-14 Lisbon 02.jpg", "2026-08-14 Lisbon 03.jpg", "2026-08-15 01.jpg",
        "scan.jpg",
    ]  # fmt: skip
    assert "the number of files is unchanged (5)" in ended.detail
    pc.ask("Undo the renaming", {"Undo renaming": "yes"})
    assert (folder / "IMG_2.jpg").exists()


def test_a_no_renames_nothing(pc: Computer) -> None:
    pc.windows.marked = [_photo(pc.pictures / "IMG_1.jpg", "2026:08:14 09:00:00")]
    assert pc.ask(PHOTOS, {"Rename": "no"}).message == "I renamed nothing."
    assert (pc.pictures / "IMG_1.jpg").exists()


def test_photos_in_pictures_are_found_without_a_selection(pc: Computer) -> None:
    _photo(pc.pictures / "Trip" / "IMG_1.jpg", "2026:08:14 09:00:00")
    pc.ask(PHOTOS, {"Rename 1": "yes"})
    assert (pc.pictures / "Trip" / "2026-08-14 01.jpg").exists()


@pytest.mark.parametrize(
    ("position", "name"), [((48.8566, 2.3522), "Paris"), ((-33.87, 151.21), "Sydney"), ((0.0, -30.0), "")]
)
def test_places_come_from_the_list_that_ships_with_the_app(position: tuple[float, float], name: str) -> None:
    assert photos.place(*position) == name


# --- 20. the weekly report --------------------------------------------------------------------------------------------

REPORT = "Every Friday at 4, make the weekly report from these three files"


def _week(pc: Computer, date: str, days_old: float, scale: int = 1) -> list[Path]:
    folder = pc.documents / "weekly"
    return [
        pc.put(folder / f"sales {date}.csv", f"Region,Amount\nNorth,{10 * scale}\nSouth,{5 * scale}\n", days_old),
        pc.put(folder / f"costs_{date}.csv", f"Item,Cost\nRent,{7 * scale}\n", days_old),
        pc.age(_book(folder / f"hours {date}.xlsx", [["Name", "Hours"], ["Anna", 8 * scale]]), days_old),
    ]


def test_a_weekly_report_is_built_tested_and_scheduled(pc: Computer) -> None:
    _week(pc, "2026-12-11", 13)
    pc.windows.marked = _week(pc, "2026-12-18", 6)
    ended = pc.ask(REPORT)
    assert ended.end == "done", ended
    assert pc.planned == [("make the weekly report", "Every Friday at 4 pm")]
    assert "it also works on the files of an earlier week" in ended.detail
    totals = {
        r[2]: r[3] for r in openpyxl.load_workbook(pc.opened[0])["Summary"].iter_rows(min_row=4, values_only=True)
    }
    assert totals == {"Cost": 7, "Hours": 8, "Amount": 15}

    # The next week: one file is missing at first, and the old one does not take its place.
    pc.now = NOW + dt.timedelta(days=1)
    fresh = _week(pc, "2026-12-25", 0, scale=2)
    fresh[1].unlink()
    with pytest.raises(JobError, match=r"1 of 3 files are not there: costs_\(date\)\.csv: the newest is still"):
        pc.ask("make the weekly report")
    _week(pc, "2026-12-25", 0, scale=2)
    assert pc.ask("make the weekly report").end == "done"
    totals = {
        r[2]: r[3] for r in openpyxl.load_workbook(pc.opened[-1])["Summary"].iter_rows(min_row=4, values_only=True)
    }
    assert totals == {"Cost": 14, "Hours": 16, "Amount": 30}
    with pytest.raises(JobError, match="3 of 3 files are not there"):
        pc.ask("make the weekly report")


def test_a_report_that_was_not_approved_is_not_scheduled(pc: Computer) -> None:
    pc.windows.marked, pc.says = _week(pc, "2026-12-18", 6), False
    assert "I saved no schedule" in pc.ask(REPORT).message
    assert (pc.planned, (pc.data / "reports.json").exists()) == ([], False)


def test_a_formula_in_a_source_stays_text_in_the_report(pc: Computer) -> None:
    paths = _week(pc, "2026-12-18", 6)
    pc.put(paths[0], 'Region,Amount\n"=HYPERLINK(""http://x"")",10\n', 6)
    pc.windows.marked = paths
    pc.ask(REPORT)
    cells = [c for s in openpyxl.load_workbook(pc.opened[0]) for r in s.iter_rows() for c in r]
    assert not [c.value for c in cells if c.data_type == "f"]


def test_a_damaged_list_of_reports_counts_as_none(pc: Computer) -> None:
    pc.put(pc.data / "reports.json", json.dumps({"weekly report": [{"folder": 1}]}))

    assert report.names(pc.data) == []


# --- reading tables ---------------------------------------------------------------------------------------------------


def test_dates_and_amounts_are_not_guessed() -> None:
    assert tabular.date_order(["03/04/2026", "25/04/2026"]) == "dmy"
    assert tabular.date_order(["03/04/2026", "04/25/2026"]) == "mdy"
    assert tabular.date_order(["03/04/2026"]) is None
    assert tabular.is_ambiguous("03/04/2026") and not tabular.is_ambiguous("03/03/2026")
    assert tabular.read_date("29/02/2026", "dmy") is None
    assert tabular.decimal_point(["1.234"]) is None
    assert tabular.decimal_point(["1.234,50"]) == ","
    assert str(tabular.read_amount("(1,234.50)", ".")) == "-1234.50"


def _never(question: Question) -> bool:
    raise AssertionError(f"asked: {question.text}")


def test_a_chart_needs_no_approval_because_it_only_makes_a_new_file(pc: Computer) -> None:
    pc.says = _never
    pc.put(pc.downloads / "sales.csv", ROWS)
    first = pc.ask(SALES)
    second = pc.ask(SALES)
    assert first.end == second.end == "done"
    assert len({p.name for p in pc.opened}) == 2, "an existing file is never overwritten"
    assert re.search(r"\(2\)", pc.opened[1].name)
