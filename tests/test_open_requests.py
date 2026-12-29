"""Whole "open ..." requests through the session: what a person says, and what opens or is asked."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import files, places, shell
from openskydive.agent import Result
from openskydive.desktop import EffectStatus, Outcome
from openskydive.files import FileIndex
from openskydive.finder import Finder, LearnedNames
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.opening import Opener
from openskydive.places import Place
from openskydive.session import Session
from test_open_place import hands_for
from test_route_contract import _session
from test_safety_parity import Asker

HERON = Place("Blue Heron", "shortcut", r"C:\D\Blue Heron.lnk", on_desktop=True)
MUSIC = Place("Music", "folder", r"C:\U\Music", also=("musique",), windows=True)
NOTEPAD = Place("Notepad", "app", "Notepad", also=("bloc-notes",))


class Desk:
    """Records what would be opened."""

    def __init__(self) -> None:
        self.opened: list[str] = []
        self.policies: list[Any] = []

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        self.opened.append(place.name)
        return Outcome("ok", f"{place.name} opened", effect=EffectStatus.VERIFIED)

    def observe(self, *_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(active=None, elements=())


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    folder = tmp_path / "Documents"
    folder.mkdir()
    return folder


@pytest.fixture
def desk() -> Desk:
    return Desk()


@pytest.fixture
def session(docs: Path, desk: Desk, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return the real session over a desk that opens nothing, and with no planner to fall back on."""
    made: Any = _session(None, None, None)

    def hands(_kind: Any, policy: Any, _interface: Any) -> Desk:
        desk.policies.append(policy)
        return desk

    made.hands = hands
    made._folders = lambda: [docs]
    made.file_index = FileIndex(lambda: [docs])
    finder = Finder(lambda: [HERON, MUSIC, NOTEPAD], lambda: [f.path for f in made.file_index.files()],
                    refresh=made._look_again, learned=LearnedNames(tmp_path / "names.json"))  # fmt: skip
    made._apps_read = time.monotonic()
    made._opener = Opener(finder)
    made.jobs = SimpleNamespace(handle=lambda *_a: None, knows_report=lambda _r: False)
    made._carry_out = lambda goal, *_a, **_k: Result("planned", goal)
    made.schedules = SimpleNamespace(load=list, items=list)
    made._schedule = lambda _goal: None
    monkeypatch.setattr(os, "startfile", lambda path: desk.opened.append(Path(path).name), raising=False)
    return made


def ask(session: Any, goal: str, said: str | None = None, **kwargs: Any) -> Result:
    result = session.run_task(goal, None, said=said, **kwargs)
    assert isinstance(result, Result)
    return result


@pytest.mark.parametrize(
    "said",
    ["open the Blue Heron shortcut on my desktop", "open blew herron", "ouvre Blue Heron", "Launch blue heron, please"],
)
def test_a_desktop_shortcut_opens_however_it_is_said(session: Any, desk: Desk, said: str) -> None:
    result = ask(session, said)
    assert (result.end, desk.opened) == ("done", ["Blue Heron"])
    assert result.steps[0].call.tool == "open_app", "so that it can become a routine and shows in the history"


def test_an_unclear_name_is_asked_about_once_and_then_known(session: Any, desk: Desk) -> None:
    first = ask(session, "open the blow urine shortcut")
    assert first.end == "ask" and "Blue Heron" in first.message
    merged = f'open the blow urine shortcut. (You asked: "{first.message}" The user answered: "yes")'
    assert ask(session, merged, said="open the blow urine shortcut yes").end == "done"
    assert ask(session, "open the blow urine shortcut").end == "done"
    assert desk.opened == ["Blue Heron", "Blue Heron"]


def test_a_french_request_that_was_translated_is_answered_in_french(session: Any) -> None:
    assert ask(session, "open notepad", lang="fr", shown="ouvre le bloc-notes").message == "Notepad est ouvert."


def test_folders_win_over_files_of_the_same_kind(session: Any, desk: Desk) -> None:
    assert ask(session, "open the music folder").end == "done"
    assert desk.opened == ["Music"]


def test_file_requests_keep_their_own_way(session: Any, desk: Desk, docs: Path) -> None:
    for age, name in enumerate(["invoice june.pdf", "invoice may.pdf"]):
        (docs / name).write_bytes(b"x")
        os.utime(docs / name, (time.time() - age * 100, time.time() - age * 100))
    assert ask(session, "open the latest invoice").end == "done"
    assert desk.opened == ["invoice june.pdf"]
    listed = ask(session, "open the invoice pdf")
    assert listed.message == "Which one? Say open 1 to 2."
    assert ask(session, "open 2").end == "done"
    assert len(desk.opened) == 2


def test_a_file_that_was_just_saved_is_found(session: Any, desk: Desk, docs: Path) -> None:
    (docs / "old plan.pdf").write_bytes(b"x")
    session.file_index.files()
    (docs / "garden drawing.pdf").write_bytes(b"x")
    session.file_index._built -= files.RENEW_AFTER_S + 1
    assert ask(session, "open the garden drawing").end == "done"
    assert desk.opened == ["garden drawing.pdf"]


@pytest.mark.parametrize("said", ["show me the weather today", "show me the latest news", "open youtube",
                                  "open my email and reply to Marek", "start the presentation"])  # fmt: skip
def test_other_requests_reach_the_planner(session: Any, desk: Desk, said: str) -> None:
    assert ask(session, said).end == "planned"
    assert desk.opened == []


def test_the_name_of_a_macro_wins(session: Any, desk: Desk) -> None:
    session._runs_saved = lambda goal: goal == "open blue heron"
    assert ask(session, "open blue heron").end == "planned"
    assert desk.opened == []


def test_a_phone_gets_the_strict_rules_of_a_planned_step(session: Any, desk: Desk) -> None:
    assert ask(session, "open blue heron", origin="remote:phone").end == "planned"
    assert desk.opened == []


def test_a_new_session_knows_the_things_of_this_computer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from openskydive import apps
    from openskydive.config import Config

    desktop = tmp_path / "Bureau"
    desktop.mkdir()
    shell.write_link(desktop / "Blue Heron.lnk", tmp_path / "launcher.bat")
    monkeypatch.setattr(shell, "desktops", lambda: [desktop])
    monkeypatch.setattr(shell, "folder_of", lambda _name: None)
    monkeypatch.setattr(shell, "drives", list)
    session = Session(Config(), SimpleNamespace(stops=0))  # type: ignore[arg-type]
    session.file_index = FileIndex(lambda: [tmp_path])
    session._installed = [apps.App("Notepad", "Notepad")]
    finder = session._opener.finder
    wish = places.understand("ouvre le raccourci Blue Heron sur le bureau")
    assert wish is not None
    found = finder.find(wish).sure
    assert found is not None and found.target == str(desktop / "Blue Heron.lnk")
    app = finder.called("bloc-notes").sure
    assert app is not None and (app.name, app.kind) == ("Notepad", "app")


# --- a no, a stop or a refusal is the end of it -----------------------------------------------------------------------


@pytest.fixture
def judged(session: Any, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Put the real rules in front of the desk that opens nothing; ``session.asker`` answers no."""
    session.asker = Asker(answer=False)
    monkeypatch.setattr(shell, "open_path", lambda path: desk.opened.append(Path(path).name))
    monkeypatch.setattr("openskydive.desktop.windows.windows_is_asking", lambda own: False)

    def hands(_kind: Any, policy: Any, _interface: Any) -> Any:
        made = hands_for("", session.asker)
        made._policy = policy
        made.observe = desk.observe
        return made

    session.hands = hands
    return session


def _downloaded(path: Path) -> Path:
    path.write_bytes(b"x")
    Path(f"{path}:Zone.Identifier").write_text("[ZoneTransfer]\nZoneId=3\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("Registry Cleaner.py", "open the registry cleaner file"),
        ("Registry Cleaner.py", "open registry cleaner"),
        ("Terminal 2 boarding pass.pdf", "open the terminal 2 boarding pass pdf"),
        ("Bash notes.docx", "open the bash notes document"),
    ],
)
def test_a_no_leaves_the_file_closed_however_it_is_named(
    judged: Any, desk: Desk, docs: Path, name: str, said: str
) -> None:
    (docs / name).write_bytes(b"x")
    result = ask(judged, said)
    assert len(judged.asker.asked) == 1 and desk.opened == []
    assert (result.end, result.message) == ("fail", "Okay, I did nothing.")
    judged.asker._answer = True
    assert ask(judged, said).end == "done" and desk.opened == [name]


def test_a_no_in_a_part_of_a_routine_counts_too(judged: Any, desk: Desk, docs: Path) -> None:
    (docs / "Registry Cleaner.py").write_bytes(b"x")
    judged.everyday = SimpleNamespace(handle=lambda *_a, **_k: None, knows=lambda *_a, **_k: False)
    judged._everyday = lambda *_a, **_k: None
    judged._in_front = lambda *_a, **_k: None
    judged._in_turn = lambda *_a, **_k: None
    judged._on_the_web = lambda *_a, **_k: None
    judged._request_origin, judged._steps_before = "", 0
    done = judged.directly("open the registry cleaner file", None, lambda _s: None, lambda _t: None, None)
    assert done is not None and done.end == "fail"
    assert len(judged.asker.asked) == 1 and desk.opened == []


@pytest.mark.parametrize("ending", [Stopped(), GuardDead("the input guard stopped working"), Interrupted("moved")])
def test_a_stop_is_not_answered_by_another_way(session: Any, desk: Desk, docs: Path, ending: Exception) -> None:
    (docs / "garden plan.pdf").write_bytes(b"x")

    def stopped(_place: Place, *, named: bool) -> Outcome:
        raise ending

    desk.open_place = stopped  # type: ignore[method-assign]
    assert ask(session, "open the garden plan pdf").end in {"stopped", "fail"}
    assert desk.opened == []


def test_files_that_are_told_by_age_or_number_are_judged_too(judged: Any, desk: Desk, docs: Path) -> None:
    _downloaded(docs / "Lamp Post.qqq")
    asked = ask(judged, "open the latest file")
    assert asked.message == "Okay, I did nothing." and desk.opened == []
    question = judged.asker.asked[0]
    assert question.text == 'Open "Lamp Post.qqq"?'
    assert "do not know this kind of file" in question.why and "program that" not in question.why
    judged.asker._answer = True
    assert ask(judged, "open the latest file").message == "Opened Lamp Post.qqq."
    assert desk.opened == ["Lamp Post.qqq"]


@pytest.mark.parametrize("name", ["River photo.jfif", "River photo.avif", "River photo.dwg", "River photo.gpx",
                                  "River photo.stl", "River photo.dng"])  # fmt: skip
def test_plain_data_from_the_internet_opens_at_once(judged: Any, desk: Desk, docs: Path, name: str) -> None:
    _downloaded(docs / name)
    assert ask(judged, "open river photo").end == "done"
    assert ask(judged, "open the latest file").end == "done"
    assert judged.asker.asked == [] and desk.opened == [name, name]


def test_nothing_is_opened_without_a_judge(session: Any, docs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A session that has no desktop yet cannot ask, so only what is harmless opens."""
    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(Path(path).name), raising=False)
    (docs / "Registry Cleaner.py").write_bytes(b"x")
    del session.hands
    assert session._open_file("open the registry cleaner file").end == "fail"
    assert opened == []


# --- the index --------------------------------------------------------------------------------------------------------


def test_the_index_knows_folders_too(docs: Path) -> None:
    (docs / "Taxes" / "2026").mkdir(parents=True)
    (docs / "node_modules" / "left").mkdir(parents=True)
    index = FileIndex(lambda: [docs])
    assert {path.name for path in index.folders()} == {"Taxes", "2026"}


def test_folders_of_other_drives_are_known_by_name_only(docs: Path, tmp_path: Path) -> None:
    drive = tmp_path / "drive"
    (drive / "Projects" / "Blue Heron").mkdir(parents=True)
    (drive / "Projects" / "notes.txt").write_bytes(b"x")
    index = FileIndex(lambda: [docs], more_folders=lambda: [drive])
    assert {path.name for path in index.folders()} == {"Projects", "Blue Heron"}
    assert index.files() == []


def test_renewing_reads_again_only_what_is_old(docs: Path) -> None:
    now = [1000.0]
    index = FileIndex(lambda: [docs], clock=lambda: now[0])
    assert index.files() == []
    (docs / "new.txt").write_bytes(b"x")
    assert not index.renew()
    now[0] += files.RENEW_AFTER_S + 1
    assert index.renew()
    assert [f.path.name for f in index.files()] == ["new.txt"]


def test_an_old_list_is_used_while_a_new_one_is_made(docs: Path) -> None:
    index = FileIndex(lambda: [docs])
    index.prepare().join(5)
    (docs / "new.txt").write_bytes(b"x")
    index._built -= files.KEEP_INDEX_S + 1
    index.files()
    deadline = time.monotonic() + 5
    while not index.files() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [f.path.name for f in index.files()] == ["new.txt"]
