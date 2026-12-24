"""What stands between a sentence and a job: recognising it, asking and answering, the rules of the browser, the app."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import TWO_SCREENS, element
from jobs_world import Computer
from openskydive.agent import Result
from openskydive.approval import QuestionExpired
from openskydive.desktop import Question
from openskydive.geometry import Rect
from openskydive.guard import Stopped
from openskydive.jobs import intent, runner
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.browser import JobDesk, find_control
from openskydive.jobs.runner import JobRunner
from openskydive.jobs.world import BrowserError
from openskydive.pages import Page
from openskydive.policy import Policy
from openskydive.state import Element, Snapshot, Window
from test_background import FakeGuard, FakeUi, FakeUia
from test_modes import bare_app as bar_of_the_app
from test_route_contract import Board, ScriptedPlanner, _acting, _session, _traced, done

# --- recognising ------------------------------------------------------------------------------------------------------

SENTENCES = {
    "Take last month's sales from the CSV in Downloads and make a chart in PowerPoint.": "sales chart",
    "Compare these two contracts and list what changed.": "compare contracts",
    "Clean up this spreadsheet: remove duplicates, fix the dates, sort by client.": "clean up a spreadsheet",
    "Turn my meeting notes into minutes and save them as a PDF.": "minutes",
    "Fill in this form with the details from my CV.": "fill in a form",
    "Reply to Marek that Thursday works, and put it in my calendar.": "reply and enter in the calendar",
    "Save all invoices from this month's mail into one folder.": "save invoices",
    "Find a slot next week for a one-hour call with Anna and draft the invitation.": "find a slot",
    "Summarise my unread mail and tell me what needs an answer today.": "unread mail",
    "Find three hotels in Lisbon under 150 euros for these dates and put them in a table.": "hotels",
    "Put the same groceries as last week in the basket, but don't buy.": "groceries",
    "Look up what changed in the new version of this software and tell me if it affects us.": "release notes",
    "Check these 50 links and mark the broken ones in the sheet.": "check links",
    "Sort my Downloads folder by type and delete old installers.": "sort Downloads",
    "Rename these holiday photos by date and place, but show me first.": "rename photos",
    "Set my laptop up for a presentation.": "set up a presentation",
    "My printer isn't working, fix it.": "printer",
    "When the build finishes, tell the team in chat and open the report.": "watch a build",
    "Copy the new customers from this website into our CRM.": "copy customers",
    "Every Friday at 4, make the weekly report from these three files.": "set up a report",
}


@pytest.mark.parametrize(("sentence", "name"), SENTENCES.items())
def test_every_one_of_the_twenty_sentences_is_recognised(sentence: str, name: str) -> None:
    for said in (sentence, sentence.lower().rstrip(".") if name != "hotels" else sentence, f"Please {sentence}"):
        found = intent.recognise(said)
        assert found is not None and found.name == name, said


@pytest.mark.parametrize(
    "said",
    [
        # Asking about a thing or forbidding it is no order.
        "How do I clean up a spreadsheet?", "Don't sort my Downloads folder", "Why is my printer not working?",
        "Should I rename these photos by date?", "What is the difference between these two contracts versions?",
        # Everyday requests that other parts of the app answer.
        "Open my Downloads folder", "Open the spreadsheet", "Print this page", "Save this", "Open the calendar",
        "Tell me when the build finishes", "Make a chart", "Every Friday at 4 run the backup macro", "Rename this file",
        "Read my unread notifications", "Reply to Marek", "Send Marek a mail", "Find the hotel booking mail",
        "Paste this table into PowerPoint", "Go to the next page", "Click Sort", "Sort by date", "Check my mail",
        "Undo", "Undo the last change", "Add milk to the basket", "What changed?", "Make the weekly report",
        # More than the job does: the planner must not lose the second half.
        "Sort my Downloads folder and email the list to Anna",
        "Compare these two contracts and list what changed, then send it to Marek",
        "",
    ],
)  # fmt: skip
def test_everything_else_goes_the_way_it_always_went(said: str) -> None:
    assert intent.recognise(said) is None


def test_a_report_is_made_by_the_name_it_was_saved_under() -> None:
    found = intent.recognise("Make the weekly report", ["weekly report"])
    assert found is not None and found.name == "make a report"
    assert intent.recognise("Make the monthly report", ["weekly report"]) is None


# --- asking and answering through the runner --------------------------------------------------------------------------


@pytest.fixture
def pc(tmp_path: Path) -> Computer:
    """Return an empty made-up computer."""
    return Computer(tmp_path)


@pytest.fixture
def jobs(pc: Computer, monkeypatch: pytest.MonkeyPatch) -> JobRunner:
    """Return a runner whose jobs work on the made-up computer."""
    made = JobRunner(SimpleNamespace(), pc.data)  # type: ignore[arg-type] # the world is replaced below

    def world(_said: str, limits: str, _ui: object, _tell: object, _carry: object, origin: str) -> object:
        pc.origin = origin
        return pc.world(limits)

    monkeypatch.setattr(made, "_world", world)
    return made


def handle(jobs: JobRunner, goal: str, origin: str = "") -> Result | None:
    return jobs.handle(goal, goal, None, lambda _t: None, lambda _g, _w: Result("fail", ""), origin)  # type: ignore[arg-type]


def test_a_question_is_answered_with_the_next_request(jobs: JobRunner, pc: Computer) -> None:
    pc.put(pc.downloads / "a.pdf")
    asked = handle(jobs, "Sort my Downloads folder")
    assert asked is not None and asked.end == "ask" and "a.pdf -> Documents/a.pdf" in asked.detail
    assert jobs.waiting
    ended = handle(jobs, f'Sort my Downloads folder. (You asked: "{asked.message}" The user answered: "go ahead")')
    assert ended is not None and ended.end == "done" and not jobs.waiting
    assert (pc.downloads / "Documents" / "a.pdf").exists()


def test_another_request_forgets_the_question(jobs: JobRunner, pc: Computer) -> None:
    pc.put(pc.downloads / "a.pdf")
    handle(jobs, "Sort my Downloads folder")
    assert handle(jobs, "open Notepad") is None and not jobs.waiting


@pytest.mark.parametrize(
    ("error", "end", "part"),
    [
        (JobError("the file is gone"), "fail", "The file is gone."), (Stopped("x"), "stopped", "Stopped."),
        (BrowserError("no page"), "fail", "No page."), (PermissionError(13, "Access denied"), "fail", "Access denied"),
    ],
)  # fmt: skip
def test_what_goes_wrong_is_said_with_what_was_done(
    jobs: JobRunner, monkeypatch: pytest.MonkeyPatch, error: Exception, end: str, part: str
) -> None:
    def run(job: Job) -> Result:
        job.note("Moved 3 files.")
        raise error

    monkeypatch.setattr(runner.intent, "recognise", lambda *_a: intent.Recipe("x", run, ()))
    ended = handle(jobs, "x")
    assert ended is not None and ended.end == end and part in ended.message and "Moved 3 files." in ended.detail


def test_a_question_nobody_answers_counts_as_no(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def expired(_q: Question) -> bool:
        raise QuestionExpired("nobody there")

    desk = SimpleNamespace(check_links_with=lambda *_a: None)
    session: Any = SimpleNamespace(
        policy=lambda _w, _l: Policy("x"), hands=lambda *_a: desk, controls=lambda: None, _window_text=lambda _h: None,
        guard=SimpleNamespace(check_running=lambda: None), recorded=lambda ui: ui, _writer=None, _folders=lambda: [],
        config=SimpleNamespace(contacts={}, your_name=""),
    )  # fmt: skip
    monkeypatch.setattr(runner, "time_zone", lambda: "Europe/Paris")
    made = JobRunner(session, tmp_path)
    ui: Any = SimpleNamespace(confirm=expired)
    world = made._world("delete old files", "", ui, lambda _t: None, lambda _g, _w: Result("fail", ""), "")
    assert world.confirm(Question("Delete?", "", strict=False)) is False


def test_words_from_a_phone_are_not_the_owners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    desk = SimpleNamespace(check_links_with=lambda *_a: None)

    def policy(words: str, _limits: str) -> Policy:
        seen.append(words)
        return Policy(words)

    session: Any = SimpleNamespace(
        policy=policy, hands=lambda *_a: desk, controls=lambda: None, _window_text=lambda _h: None, _writer=None,
        guard=SimpleNamespace(check_running=lambda: None), recorded=lambda ui: ui, _folders=lambda: [],
        config=SimpleNamespace(contacts={}, your_name=""),
    )  # fmt: skip
    monkeypatch.setattr(runner, "time_zone", lambda: "")
    made = JobRunner(session, tmp_path)
    made._world("send it", "", None, lambda _t: None, lambda _g, _w: Result("fail", ""), "remote:phone")  # type: ignore[arg-type]
    assert seen == [""]


def test_old_undo_lists_are_forgotten(jobs: JobRunner, pc: Computer) -> None:
    old = pc.put(pc.data / "undo-20261001-000000.json", "{}", 60)
    new = pc.put(pc.data / "undo-20261220-000000.json", "{}", 3)
    handle(jobs, "Sort my Downloads folder")
    assert (old.exists(), new.exists()) == (False, True)


# --- the browser under the rules --------------------------------------------------------------------------------------

BROWSER = Window(hwnd=7, title="Page", exe="chrome.exe", pid=1, rect=Rect(0, 0, 900, 700))


class PageUia(FakeUia):
    """A page with controls that changes when one of them is pressed."""

    def __init__(self, *controls: Element) -> None:
        super().__init__({BROWSER.hwnd: controls})
        self.text, self.pressed = "before", list[str]()

    def controls(self, hwnd: int) -> tuple[tuple[Element, ...], frozenset[int]]:
        """Return all controls."""
        return tuple(self.snapshots[hwnd]), frozenset()

    def page(self, _hwnd: int) -> Page:
        """Return the page."""
        return Page("Page", (), self.text)

    def address(self, _hwnd: int) -> str:
        """Return its address."""
        return "https://shop.example/"

    def links(self, _hwnd: int) -> tuple[tuple[Element, ...], int]:
        """Return no links."""
        return (), 0

    def activate(self, el: Element, *, background: bool = False) -> str | None:
        """Press a control."""
        self.pressed.append(el.name)
        self.text = f"after {el.name}"
        return "Invoke"


class Desk(JobDesk):
    """The job's browser on a page that exists only in the test."""

    def observe(self, goal: str, *, beyond: bool = True, window: int = 0) -> Snapshot:
        """Return the page."""
        controls = tuple(self._uia.snapshots[BROWSER.hwnd])  # type: ignore[attr-defined]
        return Snapshot(TWO_SCREENS, (BROWSER,), BROWSER, controls, len(controls))

    def _ready(self, window: Window) -> float:
        return time.perf_counter()

    def _require_same_window(self, window: Window) -> None:
        """The window never changes."""

    def settle(self) -> None:
        """The page is still at once."""

    def open_address(self, url: str) -> str:
        """Judge the address as usual, and open nothing."""
        from openskydive.webdesk import _need

        _need(self._approve(self._policy.open_url(url)))
        return "Page"


def desk(*controls: Element, said: str = "do the job", yes: bool = True) -> tuple[Desk, PageUia, FakeUi]:
    ui, uia = FakeUi(answer=yes), PageUia(*controls)
    made = Desk(FakeGuard(), uia, Policy(said), ui, [])  # type: ignore[arg-type] # test fakes
    made._send_grace_s = 0
    return made, uia, ui


def control(name: str, number: int = 1, kind: str = "Button", top: int = 0) -> Element:
    return element(kind, name, id=number, hwnd=BROWSER.hwnd, rect=Rect(0, top, 80, top + 20),
                   patterns=frozenset({"Value"} if kind == "Edit" else {"Invoke"}))  # fmt: skip


def test_a_control_is_found_by_its_whole_name() -> None:
    send, more = control("Send (Ctrl-Enter)"), control("Send feedback", 2, top=50)
    assert find_control([more, send], "Send") is send
    assert find_control([more], "Send") is None
    assert find_control([more], "Send", starts=True) is more
    with pytest.raises(BrowserError, match="2 controls"):
        find_control([control("Add"), control("Add", 2, top=50)], "Add")
    assert find_control([control("Add"), control("Add", 2, top=5)], "Add") is not None, "a cell inside its row"


def test_a_named_control_is_pressed_without_a_question() -> None:
    made, uia, ui = desk(control("Reply"))
    assert made.click("Reply").text == "after Reply"
    assert (uia.pressed, ui.questions) == (["Reply"], [])


@pytest.mark.parametrize("name", ["Send", "Buy now", "Checkout"])
def test_sending_and_buying_ask_even_when_a_job_names_them(name: str) -> None:
    made, uia, ui = desk(control(name), yes=False)
    with pytest.raises(BrowserError):
        made.click(name)
    assert (uia.pressed, len(ui.questions)) == ([], 1)


def test_buying_is_refused_when_it_was_ruled_out() -> None:
    made, uia, ui = desk(control("Checkout"), said="fill the basket. do not buy anything")
    with pytest.raises(BrowserError):
        made.click("Checkout")
    assert (uia.pressed, ui.questions) == ([], [])


def test_send_asks_one_strict_question_with_the_text() -> None:
    made, uia, ui = desk(control("Send"))
    assert made.send("Send", "Send this to Marek? Thursday works") is True
    assert uia.pressed == ["Send"]
    assert [(q.text, q.strict) for q in ui.questions] == [("Send this to Marek? Thursday works", True)]


def test_send_does_nothing_after_a_no_and_is_refused_when_forbidden() -> None:
    made, uia, _ = desk(control("Send"), yes=False)
    assert made.send("Send", "Send this?") is False and uia.pressed == []
    made, uia, ui = desk(control("Send"), said="do not send anything")
    with pytest.raises(BrowserError):
        made.send("Send", "Send this?")
    assert (uia.pressed, ui.questions) == ([], [])


def test_known_sites_open_at_once_and_others_ask() -> None:
    made, _, ui = desk()
    made.open("https://mail.google.com/mail/u/0/#search/x")
    assert ui.questions == []
    made.open("https://shop.example/a")
    assert len(ui.questions) == 1
    made.open("https://shop.example/b")
    assert len(ui.questions) == 1, "the user agreed to this site for the job"


def test_an_address_from_a_page_always_asks() -> None:
    made, _, ui = desk(yes=False)
    with pytest.raises(BrowserError):
        made.open("https://mail.google.com/x", source="a web page")
    assert len(ui.questions) == 1


def test_a_text_that_was_not_approved_is_asked_about_before_it_is_typed() -> None:
    made, uia, ui = desk(control("Company", kind="Edit"), yes=False)
    with pytest.raises(BrowserError):
        made.fill("Company", "Acme from the page")
    assert uia.values_set == [] and len(ui.questions) == 1


def test_an_approved_text_is_typed_without_another_question() -> None:
    made, uia, ui = desk(control("Company", kind="Edit"))
    made.fill("Company", "Acme", approved=True)
    assert uia.values_set == [(1, "Acme")] and ui.questions == []


def test_two_fields_of_one_name_are_never_guessed() -> None:
    made, uia, _ = desk(control("Name", kind="Edit"), control("Name", 2, "Edit", 90))
    with pytest.raises(BrowserError, match="2 text fields"):
        made.fill("Name", "x", approved=True)
    assert uia.values_set == []


def test_lookups_are_allowed_with_one_question() -> None:
    made, _, ui = desk()
    made.allow_lookups(["ann@example.com", "bob@example.com"], "site.example")
    assert len(ui.questions) == 1 and "Look up 2 entries" in ui.questions[0].text and ui.questions[0].strict
    made, _, _ = desk(yes=False)
    with pytest.raises(BrowserError):
        made.allow_lookups(["ann@example.com"], "site.example")


# --- the app ----------------------------------------------------------------------------------------------------------


def bare_app(session: object) -> Any:
    from openskydive.app import App

    app: Any = object.__new__(App)
    app.session, app._running, app._pending, app._closing = session, 0, None, False
    app._agent_working = lambda: False
    return app


def test_a_finished_build_is_offered_only_while_nothing_else_runs() -> None:
    app = bare_app(SimpleNamespace())
    started, asked = list[str](), list[Question]()
    over = threading.Event()

    def emit(call: Callable[[], None]) -> None:
        call()
        over.set()

    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=emit))
    app._agreed = lambda question: asked.append(question) or True
    app._start_scheduled = started.append
    app._running = 1
    assert app._later("The build failed. Go on?", "tell the team") is False
    app._running = 0
    assert app._later("The build failed. Go on?", "tell the team") is True
    assert over.wait(5) and started == ["tell the team"] and asked[0].strict


def test_go_ahead_answers_a_job_that_waits_and_else_the_preview() -> None:
    from openskydive.session import Session

    session: Any = object.__new__(Session)
    session.preview, session.scope, session.mode, session.guiding = None, None, "act", False
    session.jobs = SimpleNamespace(waiting=True)
    assert session.is_mode_command("go ahead") is False
    session.jobs = SimpleNamespace(waiting=False)
    assert session.is_mode_command("go ahead") is True


def test_the_list_of_a_question_can_be_answered_for_five_minutes() -> None:
    from openskydive.app import FOLLOW_UP_LIST_S, OpenQuestion
    from openskydive.jobs.base import split_answers
    from openskydive.steering import Earlier

    submitted: list[Any] = []
    app, _, _ = bar_of_the_app()
    app._tasks = SimpleNamespace(submit=lambda *args: submitted.append(args))
    app.session = SimpleNamespace(macro_running=False, macros=None, guiding=False, is_mode_command=lambda _t: False)
    earlier = Earlier("sort my downloads", "sort my downloads", "stopped")
    asked = time.monotonic() - FOLLOW_UP_LIST_S + 60
    app._open_question = OpenQuestion(earlier, "Sort 3 files? Say go ahead or no.", asked, FOLLOW_UP_LIST_S)
    app._request("go ahead")
    # What the bar sends is what a job reads.
    assert split_answers(submitted[0][1].goal) == (
        "sort my downloads", {"Sort 3 files? Say go ahead or no.": "go ahead"})  # fmt: skip


class JobsSeen:
    """Stands in for the runner and notes what reaches it."""

    waiting = False

    def __init__(self, result: Result | None) -> None:
        self.result, self.goals = result, list[str]()

    def handle(self, goal: str, *_rest: object) -> Result | None:
        """Note the request."""
        self.goals.append(goal)
        return self.result

    def knows_report(self, _request: str) -> bool:
        """Know none."""
        return False


@pytest.mark.parametrize("known", [True, False])
def test_the_session_gives_a_request_to_a_job_first_and_else_to_the_planner(
    monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    ui, events = Board(), list[Any]()
    planner = ScriptedPlanner(done("The planner did it."))
    contract, recorder = _traced("planned")
    session: Any = _session(
        recorder, lambda policy, interface, _kind: _acting(monkeypatch, "x", ui, events, policy), planner
    )
    session.jobs = JobsSeen(Result("done", "The job did it.") if known else None)
    ended = session.run_task("sort out the thing", ui)
    assert session.jobs.goals == ["sort out the thing"]
    assert ended.message == ("The job did it." if known else "The planner did it.")
    assert bool(planner.situations) is not known and contract is not None


def test_no_job_runs_in_preview_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    _, recorder = _traced("planned")
    session: Any = _session(
        recorder, lambda policy, interface, _kind: _acting(monkeypatch, "x", ui, [], policy), ScriptedPlanner(done("x"))
    )
    session.jobs, session.mode = JobsSeen(Result("done", "")), "preview"
    monkeypatch.setattr(session, "_shown", lambda *_a: Result("done", "Shown."))
    assert session.run_task("sort my downloads folder", ui).message == "Shown."
    assert session.jobs.goals == []


@pytest.mark.parametrize(
    ("said", "text"),
    [
        ("Every Friday at 4", "every Friday at 16:00"),
        ("Every Friday at 8:30", "every Friday at 08:30"),
        ("Every weekday at 5 pm", "every weekday at 17:00"),
    ],
)
def test_the_time_of_a_report_is_understood_by_the_real_scheduler(tmp_path: Path, said: str, text: str) -> None:
    from openskydive.jobs import report
    from openskydive.schedule import ScheduleStore

    store = ScheduleStore(tmp_path / "schedules.json")
    made = JobRunner(SimpleNamespace(schedules=store), tmp_path)  # type: ignore[arg-type] # only what it needs
    when = report.when_said(f"{said}, make the weekly report from these three files")
    assert made._plan("make the weekly report", when).casefold() == text.casefold()
    assert [s.request for s in store.load()] == ["make the weekly report"]
    with pytest.raises(ValueError, match="did not understand"):
        made._plan("make the weekly report", "some time")


def test_a_saved_report_may_be_scheduled_and_an_unknown_one_not(tmp_path: Path) -> None:
    (tmp_path / "reports.json").write_text('{"weekly report": []}', encoding="utf-8")
    made = JobRunner(SimpleNamespace(), tmp_path)  # type: ignore[arg-type] # only the saved reports are read
    assert made.knows_report("make the weekly report") and not made.knows_report("make the monthly report")
    assert not made.knows_report("sort my Downloads folder")
