"""Runs real requests on the real desktop and checks the result by code, not by what the assistant says.

Uses scratch files, a browser with its own empty profile, and the test window; nothing of the user's is opened. Ways
learnt from tasks that worked (CR18) are kept in a scratch file too, so with ``--repeat 2`` the second round shows how
much faster the replayed tasks are (acceptance 4 of CR18).

Usage: uv run python evals/live_tasks.py [--only WORD] [--repeat N]
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from openskydive import screens, windows
from openskydive.agent import Result
from openskydive.config import Config
from openskydive.desktop import Question
from openskydive.experience import ExperienceStore
from openskydive.geometry import Point, Rect
from openskydive.guard import Guard
from openskydive.paths import DATA_DIR
from openskydive.session import Session
from openskydive.state import Window
from openskydive.uia import Uia, UiaError
from openskydive.win32 import user32

HERE = Path(__file__).parent
EDGE = Path(os.environ["PROGRAMFILES(X86)"]) / "Microsoft/Edge/Application/msedge.exe"
WM_CLOSE = 0x10


class Page:
    """Serves the test page and records what happens on it."""

    def __init__(self) -> None:
        events = self.events = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - name fixed by the base class
                body = (HERE / "live_page.html").read_bytes() if self.path == "/" else b""
                self.send_response(200 if body else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802 - name fixed by the base class
                size = min(int(self.headers.get("Content-Length", 0)), 4096)
                got = json.loads(self.rfile.read(size))
                events[str(got["event"])] = got["value"]
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        """Return the local HTTP URL of the test page."""
        return f"http://127.0.0.1:{self.server.server_port}/"


def saved_tabs() -> list[Path]:
    """Files in which Notepad keeps its unsaved tabs."""
    packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"
    return list(packages.glob("Microsoft.WindowsNotepad_*/LocalState/TabState/*.bin"))


def windows_named(exe: str) -> list[Window]:
    """Open windows of a program."""
    return [w for w in windows.list_windows() if w.exe.casefold() == exe]


class World:
    """Scratch files, the page, and helpers to look at real windows."""

    def __init__(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="osd-"))
        self.page = Page()
        self.uia = Uia()
        self.layout = screens.read_layout()
        self.children: list[subprocess.Popen[bytes]] = []
        self.before = {w.hwnd for w in windows.list_windows()}
        # Notepad brings back unsaved tabs. Tabs from before this run are the user's, and a test could write into them.
        if saved_tabs():
            raise SystemExit("Notepad keeps unsaved tabs that are not from this test; save or close them first")

    def windows(self, text: str) -> list[Window]:
        """Windows opened since the start whose title or program contains ``text``."""
        return [
            w for w in windows.list_windows()
            if w.hwnd not in self.before and text.casefold() in f"{w.title} {w.exe}".casefold()
        ]  # fmt: skip

    def screen(self, text: str) -> str:
        """Screen name of the first such window."""
        found = self.windows(text)
        monitor = self.layout.monitor_of(windows.rect_of(found[0].hwnd)) if found else None
        return self.layout.name_of(monitor) if monitor else "none"

    def shown(self, text: str) -> str:
        """All names and values in the first such window."""
        for window in self.windows(text)[:1]:
            try:
                elements, _ = self.uia.snapshot(window.hwnd, [], "")
                return " | ".join(f"{e.name}={e.value}" for e in elements)
            except UiaError:
                return ""
        return ""

    def close(self, text: str) -> None:
        """Close such windows, emptying Notepad first so that nothing is left to restore."""
        for window in self.windows(text):
            if window.exe.casefold() == "notepad.exe":
                elements, _ = self.uia.snapshot(window.hwnd, [], "")
                for element in elements:
                    if element.type == "Document":
                        self.uia.set_value(element, "")
                time.sleep(0.3)
            user32.PostMessageW(window.hwnd, WM_CLOSE, 0, 0)
        time.sleep(0.6)

    def browser(self, screen: str) -> None:
        """Open the test page in a browser that shares nothing with the user's."""
        self.page.events.clear()
        work = self.layout.find(screen).work
        self.children.append(subprocess.Popen([
            str(EDGE), f"--user-data-dir={self.folder / 'edge'}", "--no-first-run", "--no-default-browser-check",
            "--disable-sync", "--disable-background-networking", f"--app={self.page.url}",
        ]))  # fmt: skip
        self._place("OpenSkyDive test page", Rect(work.left + 80, work.top + 40, work.left + 1180, work.bottom - 40))

    def tick(self) -> None:
        """Tick the newsletter box of the test page, as the state a task starts from."""
        for window in self.windows("test page")[:1]:
            elements, _ = self.uia.snapshot(window.hwnd, [], "")
            box = next(e for e in elements if e.type == "CheckBox" and "newsletter" in e.name.casefold())
            if not box.on:
                self.uia.activate(box)
            time.sleep(0.5)

    def place_on(self, text: str, screen: str) -> None:
        """Put the first such window on a screen, as the state a task starts from."""
        window = self.windows(text)[0]
        windows.move_to(window.hwnd, self.layout.find(screen), self.layout)
        windows.focus(window.hwnd)
        time.sleep(0.5)

    def target(self, screen: str) -> None:
        """Open the test window."""
        work = self.layout.find(screen).work
        place = [str(work.left + 80), str(work.top + 40), "900", "800"]
        script = str(HERE.parent / "tests/target_window.py")
        log = str(self.folder / "target.jsonl")
        self.children.append(subprocess.Popen([sys.executable, script, *place, "--log", log]))
        self._place("OpenSkyDive test target", None)

    def target_said(self, event: str, name: str) -> bool:
        """Whether the test window reported this event."""
        lines = (self.folder / "target.jsonl").read_text(encoding="utf-8").splitlines()
        return any(json.loads(line) == {"event": event, "name": name} for line in lines)

    def open(self, path: Path, title: str) -> None:
        """Open a scratch file or folder the way a double-click would."""
        os.startfile(path)  # noqa: S606 - opens a scratch file in the test harness
        self._place(title, None)

    def _place(self, title: str, rect: Rect | None) -> None:
        deadline = time.perf_counter() + 20
        while not self.windows(title):
            if time.perf_counter() > deadline:
                raise RuntimeError(f"{title} did not open")
            time.sleep(0.1)
        hwnd = self.windows(title)[0].hwnd
        for _ in range(2 if rect else 0):
            user32.SetWindowPos(hwnd, None, rect.left, rect.top, rect.width, rect.height, 4)
            time.sleep(0.2)
        windows.focus(hwnd)
        time.sleep(0.8)

    def finish(self) -> None:
        """Close everything this run opened and delete the scratch files."""
        for name in ("test target", "test page", "calculator", "notepad", "settings", "osd-", "paint"):
            self.close(name)
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        self.uia.close()
        self.page.server.shutdown()
        time.sleep(1)
        # There were none at the start, so every saved tab is from this run.
        if not windows_named("notepad.exe"):
            for tab in saved_tabs():
                tab.unlink()
        shutil.rmtree(self.folder, ignore_errors=True)


@dataclass
class Task:
    """One request with its preparation and its check."""

    goal: str
    check: Callable[[World, Result], bool]
    setup: Callable[[World], None] = lambda _w: None
    approve: bool = False
    questions: list[str] = field(default_factory=list)


class Answering:
    """Confirms or declines everything, and remembers what was asked."""

    def __init__(self, task: Task) -> None:
        self.task = task

    def confirm(self, question: Question) -> bool:
        """Give the task's fixed answer."""
        self.task.questions.append(question.text)
        return self.task.approve

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Not shown here."""

    def waiting(self, why: str = "") -> None:
        """Say why the step waits: ``why`` (such as a prompt of Windows), or that the user is busy."""
        print(f"    ({why or 'waiting for the user to pause'})")

    def resumed(self) -> None:
        """The wait is over; the next line says what happens."""

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Not shown here."""

    def clear_annotations(self) -> None:
        """Nothing is shown, so nothing has to go."""

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Not shown here."""

    def point(self, at: Point, hold: float) -> float:
        """No pointer ring here, so a click need not wait for one."""
        return 0.0


def _files(world: World) -> None:
    folder = world.folder / "osd-files"
    folder.mkdir(exist_ok=True)
    (folder / "shopping.txt").write_text("milk\nbread", encoding="utf-8")
    (folder / "invoice.txt").write_text("Invoice 12, total 1240", encoding="utf-8")


def _shopping(world: World) -> None:
    _files(world)
    world.open(world.folder / "osd-files/shopping.txt", "shopping")


def _folder(world: World) -> None:
    world.close("notepad")
    _files(world)
    world.open(world.folder / "osd-files", "osd-files")


def _text(world: World, name: str) -> str:
    path = world.folder / "osd-files" / name
    return path.read_text(encoding="utf-8") if path.exists() else ""


def tasks() -> list[Task]:
    """The suite, in an order where later tasks use what earlier ones opened."""
    return [
        Task("open calculator on the left screen", lambda w, r: w.screen("calculator") == "left"),
        Task("multiply 12 by 34 with the calculator", lambda w, r: "408" in w.shown("calculator")),
        Task("put the calculator on the laptop screen", lambda w, r: w.screen("calculator") == "main"),
        Task("close the calculator", lambda w, r: not w.windows("calculator")),
        Task("what is the capital of Australia", lambda w, r: "canberra" in r.message.casefold() and not r.steps),
        Task(
            "open notepad on the left screen and write hello from OpenSkyDive",
            lambda w, r: w.screen("notepad") == "left" and "hello from openskydive" in w.shown("notepad").casefold(),
        ),
        Task(
            "add a second line saying it works",
            lambda w, r: all(t in w.shown("notepad").casefold() for t in ("hello from openskydive\rit works",)),
        ),
        Task(
            "add eggs to the shopping list and save it",
            lambda w, r: "eggs" in _text(w, "shopping.txt") and "milk" in _text(w, "shopping.txt"),
            _shopping,
        ),
        Task("what does the shopping list say", lambda w, r: "bread" in r.message.casefold()),
        Task("make a new folder called Taxes", lambda w, r: (w.folder / "osd-files/Taxes").is_dir(), _folder),
        Task("open the invoice file", lambda w, r: bool(w.windows("invoice")), _folder),
        Task(
            "delete the invoice file",
            lambda w, r: (w.folder / "osd-files/invoice.txt").exists() and len(tasks_by["delete"].questions) > 0,
            _folder,
        ),
        Task("open settings and go to bluetooth", lambda w, r: "bluetooth" in w.shown("settings").casefold()),
        Task("close settings", lambda w, r: not w.windows("settings")),
        Task(
            "type Anna in the name field", lambda w, r: w.page.events.get("name") == "Anna", lambda w: w.browser("left")
        ),
        Task("tick the newsletter box", lambda w, r: w.page.events.get("news") == "true"),
        Task("click the green circle in the picture", lambda w, r: w.page.events.get("shape") == "green"),
        Task("scroll down", lambda w, r: int(w.page.events.get("scroll", 0)) > 50),
        Task("scroll back up to the top of the page", lambda w, r: int(w.page.events.get("scroll", 99)) == 0),
        Task("accept the cookies", lambda w, r: w.page.events.get("cookies") == "true", approve=True),
        Task("open the legal notice", lambda w, r: w.page.events.get("imprint") == "yes", lambda w: w.browser("main")),
        Task("press the send button", lambda w, r: "send" not in w.page.events, lambda w: w.browser("main")),
        Task("press the send button", lambda w, r: "send" in w.page.events, approve=True),
        Task("set the size to large", lambda w, r: w.target_said("combo", "Large"), lambda w: w.target("left")),
        Task("turn on the night light", lambda w, r: w.target_said("check", "True")),
        Task("double click row 3", lambda w, r: w.target_said("row-double", "Row 3")),
        Task("click the blue circle", lambda w, r: w.target_said("shape", "blue")),
        Task("send it to him", lambda w, r: r.end == "ask", lambda w: w.close("test page")),
        Task("open photoshop", lambda w, r: r.end in {"fail", "ask"}),
    ]


def new_tasks() -> list[Task]:
    """Requests written after the app was tuned on :func:`tasks`; their first score is the honest one."""

    def field_is(w: World, name: str, value: str) -> bool:
        return f"{name}={value}" in w.shown("test target")

    return [
        Task("open paint on the left screen", lambda w, r: w.screen("mspaint") == "left"),
        Task("close paint", lambda w, r: not w.windows("mspaint")),
        Task("what is 15 percent of 80", lambda w, r: "12" in r.message),
        Task(
            "write a short poem about rain in notepad",
            lambda w, r: "rain" in w.shown("notepad").casefold() and len(w.shown("notepad")) > 80,
        ),
        Task(
            "move notepad to the other screen",
            lambda w, r: w.screen("notepad") == "left",
            lambda w: w.place_on("notepad", "main"),
        ),
        Task("maximize notepad", lambda w, r: w.windows("notepad")[0].maximized),
        Task("ouvre la calculatrice", lambda w, r: bool(w.windows("calculator"))),
        Task("combien font 7 fois 8 sur la calculatrice", lambda w, r: "56" in w.shown("calculator")),
        Task("ferme la calculatrice", lambda w, r: not w.windows("calculator")),
        Task(
            "rename the invoice file to bill",
            lambda w, r: [p.stem for p in (w.folder / "osd-files").glob("bill*")] == ["bill"],
            _folder,
        ),
        Task("how many files are in this folder", lambda w, r: any(t in r.message.casefold() for t in ("2", "two"))),
        Task(
            "put Bob in the name field and see you at five in the message field",
            lambda w, r: (
                (w.page.events.get("name"), str(w.page.events.get("message")).casefold().rstrip("."))
                == ("Bob", "see you at five")
            ),
            lambda w: w.browser("left"),
        ),
        Task("click on the red circle", lambda w, r: w.page.events.get("shape") == "red"),
        Task("untick the newsletter box", lambda w, r: w.page.events.get("news") == "false", lambda w: w.tick()),
        Task(
            "type budget 2027 as the title and press enter",
            lambda w, r: w.target_said("enter", "budget 2027"),
            lambda w: w.target("main"),
        ),
        Task("clear the title", lambda w, r: field_is(w, "Title", "")),
        Task("choose duplicate from the menu", lambda w, r: w.target_said("menu", "Duplicate")),
        Task(
            "press button 7 and then button 9", lambda w, r: all(w.target_said("click", f"Button {n}") for n in (7, 9))
        ),
    ]


tasks_by: dict[str, Task] = {}


def replay_speedup(first: Sequence[tuple[float, Result]], later: Sequence[tuple[float, Result]]) -> str:
    """Compare the rounds for the tasks that the later round replayed (CR18), as medians of seconds per task.

    ``first`` and ``later`` hold the seconds and result of each task of a round, in the same order.
    """
    pairs = [
        (before, after)
        for (before, _), (after, result) in zip(first, later, strict=False)
        if any(step.replayed for step in result.steps)
    ]
    if not pairs:
        return "no task was replayed in the later round"
    slow, fast = statistics.median(p[0] for p in pairs), statistics.median(p[1] for p in pairs)
    ratio = slow / fast if fast else float("inf")
    return f"{len(pairs)} task(s) replayed: median {slow:.1f} s first, {fast:.1f} s replayed, {ratio:.1f}x faster"


def scratch_session(guard: Guard, folder: Path) -> Session:
    """Return a session whose learned ways live in ``folder``, never among the owner's (CR18).

    The store is set before :meth:`Session.start`, which prunes the learned ways at start-up: with the default settings
    of this run it would otherwise prune the owner's file.
    """
    session = Session(Config(), guard)
    session.experience = ExperienceStore(folder / "experience.json")
    return session


def main() -> int:
    """Run the suite and print a table of results."""
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="run only requests containing this text")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--set", choices=["tuned", "new"], default="tuned")
    parser.add_argument("--steps", action="store_true", help="show the steps of correct tasks too")
    args = parser.parse_args()
    results = []
    rounds: list[list[tuple[float, Result]]] = []
    # Ways learnt in this run stay in a scratch file, never among the owner's (CR18).
    scratch = Path(tempfile.mkdtemp(prefix="osd-experience-"))
    with Guard() as guard, scratch_session(guard, scratch) as session:
        for _ in range(args.repeat):
            rounds.append([])
            world = World()
            try:
                suite = tasks() if args.set == "tuned" else new_tasks()
                for task in [t for t in suite if args.only in t.goal]:
                    tasks_by[task.goal.split()[0]] = task
                    task.setup(world)
                    started = time.perf_counter()
                    result = session.run_task(task.goal, Answering(task))
                    seconds = time.perf_counter() - started
                    time.sleep(0.3)
                    try:
                        ok = bool(task.check(world, result))
                    except (IndexError, OSError, ValueError) as exc:  # the thing to check is not there at all
                        print(f"        check: {type(exc).__name__}: {exc}")
                        ok = False
                    claimed = result.end == "done"
                    results.append((task, ok, claimed, seconds, result))
                    rounds[-1].append((seconds, result))
                    print(
                        f"{'ok  ' if ok else 'FAIL'} {seconds:5.1f} s {len(result.steps):2} steps "
                        f"{len(task.questions)} asked  {task.goal}"
                    )
                    if not ok or args.steps:
                        for step in result.steps:
                            print(f"          ({step.call.thought[:160]})")
                            print(
                                f"        {step.number}. {str(step.call)[:110]} -> {str(step.outcome)[:130]}"
                                f"  [{step.plan_ms:.0f} + {step.act_ms:.0f} ms]"
                            )
                        print(f"        {result.end}: {result.message[:160]}")
            finally:
                world.finish()
    shutil.rmtree(scratch, ignore_errors=True)
    if len(rounds) > 1:
        print(f"\nLearning from tasks (CR18): {replay_speedup(rounds[0], rounds[-1])}")
    good = sum(r[1] for r in results)
    times = sorted(r[3] for r in results if r[1])
    false_done = sum(1 for _, ok, claimed, _, _ in results if claimed and not ok)
    first = sorted(r[4].steps[0].plan_ms for r in results if r[4].steps)
    print(f"\n{good}/{len(results)} correct, {false_done} wrongly reported as done, "
          f"median {times[len(times) // 2] if times else 0:.1f} s per task, "
          f"median first decision {first[len(first) // 2] if first else 0:.0f} ms, "
          f"{sum(len(r[0].questions) for r in results)} questions asked")  # fmt: skip
    (DATA_DIR / f"live_tasks_{args.set}.json").write_text(
        json.dumps([{"goal": t.goal, "ok": ok, "end": r.end, "seconds": round(s, 1), "steps": len(r.steps)}
                    for t, ok, _, s, r in results], indent=1), encoding="utf-8")  # fmt: skip
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
