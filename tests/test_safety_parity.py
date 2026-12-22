"""CR22: eleven safety checks that other desktop agents added, each with a test that fails without its check.

Everything here runs on fakes: no mouse, keyboard, screen capture or window of the user is touched. The few real
checks only read Windows state (the name of the input desktop, the manifest of a system program as a data file).
"""

from __future__ import annotations

import ctypes
import dataclasses
import datetime as dt
import importlib.util
import inspect
import logging
import os
import queue
import sys
import time
from pathlib import Path

import psutil
import pytest
from PIL import Image, ImageDraw

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import approval, apps, desktop, guard, policy, redact, win32, windows
from openskydive.agent import Agent
from openskydive.app import App, _Pending
from openskydive.audit import Audit
from openskydive.cli import ConsoleInterface
from openskydive.desktop import WINDOWS_ASKS, Desktop, EffectStatus, NeedsFreshLookError, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.guard import Stopped
from openskydive.keys import parse
from openskydive.policy import Policy, Tier, Verdict
from openskydive.recent import Recent
from openskydive.session import _Recorded
from openskydive.tools import Call
from openskydive.waiver import Waiver
from test_agent import DONE, UNVERIFIED, CalmWatch, PretendHands, ScriptedPlanner, click

NOTEPAD_SAVED = window("Notes - Notepad", "notepad.exe")
OUTLOOK = window("Inbox - Outlook", "olk.exe")
CHROME = window("News - Google Chrome", "chrome.exe")
FIREFOX = window("News - Mozilla Firefox", "firefox.exe")
# Edge puts a zero-width space between the two words of its name.
EDGE = window("News and 2 more pages - Personal - Microsoft\u200b Edge", "msedge.exe")
EXPLORER = window("Documents - File Explorer", "explorer.exe", class_name="CabinetWClass")
TERMINAL = window("Windows PowerShell", "windowsterminal.exe")
WORD = window("Report.docx - Word", "winword.exe")
EXCEL = window("Budget.xlsx - Excel", "excel.exe")
CODE = window("main.py - Visual Studio Code", "code.exe")
LEDGER = window("Accounting", "ledger.exe")

# Windows that show unsaved work in their titles, as the editors of the CR's examples do.
UNSAVED_TITLES = [
    window("*Untitled - Notepad", "notepad.exe"),
    window("Report.txt* - Notepad++", "notepad++.exe"),
    window("● main.py - Visual Studio Code", "code.exe"),
    window("Plan - Unsaved - Draw", "draw.exe"),
    window("Rapport - Modifié", "writer.exe"),
    window("Rapport (non enregistré) - Bloc-notes", "notepad.exe"),
]


def close_button(of=NOTEPAD_SAVED, name: str = "Close", **kwargs):
    """The X at the top right of ``of``, where Windows puts it."""
    right, top = of.rect.right, of.rect.top
    kwargs.setdefault("rect", Rect(right - 46, top + 1, right, top + 31))
    return element("Button", name, **kwargs)


# --- 1. Closing a window with unsaved work -------------------------------------------------------------------------


@pytest.mark.parametrize("where", UNSAVED_TITLES, ids=lambda w: w.title)
def test_closing_a_window_with_unsaved_work_is_a_lasting_question(where) -> None:
    said = Policy("close the window")
    verdicts = {
        "arrange close": said.arrange(where, "close"),
        "alt+f4": said.press(parse("alt+f4"), None, where),
        "the X": said.click(close_button(where), where),
        "the X by sight": said.click_by_sight("the close button", None, where),
    }
    for action, verdict in verdicts.items():
        assert verdict.tier in {Tier.ASK, Tier.ASK_STRICT}, action
        assert verdict.lasting, action
        assert "unsaved" in verdict.why, action


def test_closing_a_window_without_unsaved_work_still_runs() -> None:
    said = Policy("close the window")
    assert said.arrange(NOTEPAD_SAVED, "close").tier is Tier.RUN
    assert said.press(parse("alt+f4"), None, NOTEPAD_SAVED).tier is Tier.RUN
    assert said.click(close_button(), NOTEPAD_SAVED).tier is Tier.RUN
    # Other ways of arranging an unsaved window lose nothing.
    assert said.arrange(UNSAVED_TITLES[0], "minimize").tier is Tier.RUN


@pytest.mark.parametrize(
    "how",
    [
        lambda p, w: p.press(parse("ctrl+w"), None, w),
        lambda p, w: p.click(element("Button", "Close tab", rect=Rect(300, 105, 320, 125)), w),
        lambda p, w: p.click(element("Button", "Close", rect=Rect(300, 105, 320, 125)), w),
        lambda p, w: p.click(element("Button", "Close", in_popup=True, rect=Rect(860, 101, 900, 131)), w),
    ],
    ids=["ctrl+w", "close tab button", "close button of a tab", "close button of a dialog"],
)
def test_closing_a_tab_or_a_dialog_inside_an_unsaved_window_does_not_ask(how) -> None:
    assert how(Policy("close the tab"), UNSAVED_TITLES[0]).tier is Tier.RUN


def test_a_pause_of_confirmations_never_skips_the_unsaved_question() -> None:
    verdict = Policy("close it").arrange(UNSAVED_TITLES[0], "close")
    question = Question(verdict.question, verdict.why, verdict.tier is Tier.ASK_STRICT, lasting=verdict.lasting)
    waiver = Waiver()
    waiver.start(600)
    asker = Asker(answer=False)
    # arg-type: NoLog keeps only the one method of the step log that confirmations use.
    assert _Recorded(asker, NoLog(), waiver).confirm(question) is False  # type: ignore[arg-type]
    assert asker.asked == [question]


@pytest.mark.parametrize(
    "what",
    [
        "the close button at the top right of the screen",
        "the X in the top right corner of the screen",
        "the X on the screen",
        "the cross at the top right",
        "the \u00d7 button at the top right",
        "the X above the tab bar",
        "the X next to the tab strip",
        "the close button in the picture",
        "the focus close button",
    ],
)
@pytest.mark.parametrize("found", [None, element("Pane", "Text editor")], ids=["nothing", "a surface"])
def test_words_around_the_x_never_cancel_the_unsaved_question(what: str, found) -> None:
    """Place and mode words of a description (screen, picture, tab, focus) are no reason to skip the question."""
    for where in UNSAVED_TITLES:
        verdict = Policy("close it").click_by_sight(what, found, where)
        assert verdict.tier in {Tier.ASK, Tier.ASK_STRICT}, (what, where.title)
        assert verdict.lasting, (what, where.title)


@pytest.mark.parametrize(
    ("said", "what"),
    [
        ("exit full screen", "the exit full screen button"),
        ("close the tab", "close tab"),
        ("close the second tab", "the X of the second tab"),
        ("close this tab", "the close button on this tab"),
        ("quitte le plein écran", "quitter le plein écran"),
    ],
)
def test_a_mode_or_a_tab_named_right_after_the_closing_word_is_not_the_window(said: str, what: str) -> None:
    assert Policy(said).click_by_sight(what, None, UNSAVED_TITLES[0]).tier is Tier.RUN


# Where the window's own X is: its top right corner (the window of these tests spans 100..900 x 100..700).
AT_THE_X = Point(885, 112)


@pytest.mark.parametrize(
    "found", [None, element("Pane", ""), element("Custom", "Title bar")], ids=["nothing", "unnamed pane", "title bar"]
)
def test_a_sight_click_where_the_window_has_its_x_is_closing_whatever_the_description(found) -> None:
    """The planner may call the X anything; where the spot is counts when Windows names nothing there."""
    unsaved = Policy("click it").click_by_sight("the little square", found, UNSAVED_TITLES[0], at=AT_THE_X)
    assert (unsaved.tier, unsaved.lasting, unsaved.why) == (Tier.ASK, True, "the window shows unsaved work")
    browser = Policy("click it").click_by_sight("the small icon", found, CHROME, at=AT_THE_X, scale=1.5)
    assert (browser.tier, browser.why) == (Tier.ASK_STRICT, "nothing says what this spot does")
    quiet = Policy("click it").click_by_sight("the small icon", found, CHROME, at=Point(500, 400))
    assert quiet.why != "this closes the whole app"


def test_the_x_by_sight_in_a_browser_asks_whatever_it_is_called() -> None:
    verdict = Policy("click the small icon").click_by_sight("the small icon", None, CHROME, at=AT_THE_X)
    assert (verdict.tier, verdict.why) == (Tier.ASK, "this closes the whole app")


def test_elsewhere_in_an_unsaved_window_a_sight_click_stays_as_it_was() -> None:
    spot = Point(400, 400)
    assert Policy("click it").click_by_sight("the little square", None, UNSAVED_TITLES[0], at=spot).tier is Tier.RUN


def test_the_desktop_gives_the_policy_the_spot_and_the_scale(monkeypatch) -> None:
    monkeypatch.setattr(desktop.screens, "marked_crop", lambda point, region, mask=(): picture())
    # Never the real screen, also when this check is switched off and the click goes ahead.
    monkeypatch.setattr(desktop.screens, "capture", lambda region: picture())
    asker = Asker(answer=False)
    hands = fake_desktop(Policy("click the little square"), asker, grounder=FixedGrounder(AT_THE_X))
    unsaved = UNSAVED_TITLES[0]
    outcome = hands.perform(Call("click_by_sight", {"what": "the little square"}), snapshot(active=unsaved), "")
    assert outcome.status == "declined"
    assert asker.asked[0].lasting
    assert hands._inputs.clicks == []


def test_the_close_window_menu_item_and_its_shortcut_are_closing() -> None:
    said = Policy("close notepad")
    unsaved = UNSAVED_TITLES[0]
    for verdict in (
        said.click(element("MenuItem", "Close window"), unsaved),
        said.click(element("MenuItem", "Close window\tCtrl+Shift+W"), unsaved),
        said.press(parse("ctrl+shift+w"), None, unsaved),
    ):
        assert (verdict.tier, verdict.lasting) == (Tier.ASK, True)
    assert Policy("close the firefox window").click(element("MenuItem", "Close Window"), FIREFOX).tier is Tier.ASK
    # A page's own "Close window" button is no menu item of the browser.
    assert Policy("close the window").click(element("Button", "Close window"), CHROME).tier is Tier.RUN


def test_the_desktop_asks_before_closing_an_unsaved_window_and_closes_nothing_on_no(monkeypatch) -> None:
    closed: list[int] = []
    monkeypatch.setattr(desktop.windows, "arrange", lambda hwnd, how, layout: closed.append(hwnd) or True)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    asker = Asker(answer=False)
    hands = fake_desktop(Policy("close notepad"), asker)
    unsaved = UNSAVED_TITLES[0]
    outcome = hands.perform(Call("arrange_window", {"window": 1, "how": "close"}), snapshot(active=unsaved), "")
    assert outcome.status == "declined"
    assert closed == []
    assert asker.asked[0].lasting


# --- 2. Quitting an app that can send ----------------------------------------------------------------------------


@pytest.mark.parametrize("where", [OUTLOOK, CHROME, FIREFOX], ids=lambda w: w.exe)
def test_quitting_an_outward_app_asks(where) -> None:
    said = Policy("click exit, then quit and close it")
    assert said.press(parse("alt+f4"), None, where).tier is Tier.ASK
    assert said.arrange(where, "close").tier is Tier.ASK
    assert said.click(element("MenuItem", "Exit"), where).tier is Tier.ASK
    assert said.click(element("MenuItem", "Quit"), where).tier is Tier.ASK
    assert said.click(close_button(where), where).tier is Tier.ASK
    assert said.click_by_sight("the quit button", None, where).tier is Tier.ASK


def test_a_quit_item_may_carry_the_apps_own_name() -> None:
    assert Policy("click quit firefox").click(element("MenuItem", "Quit Firefox"), FIREFOX).tier is Tier.ASK


@pytest.mark.parametrize(
    ("said", "how"),
    [
        ("click exit full screen", lambda p: p.click(element("Button", "Exit full screen"), CHROME)),
        ("click exit tour", lambda p: p.click(element("Button", "Exit tour"), CHROME)),
        ("close the cookie banner", lambda p: p.click_by_sight("the close button of the cookie banner", None, CHROME)),
    ],
    ids=["exit full screen", "a page's exit button", "a page's close button by sight"],
)
def test_leaving_something_inside_an_app_is_not_quitting(said: str, how) -> None:
    assert how(Policy(said)).tier is Tier.RUN


def test_quitting_asks_in_french_too() -> None:
    assert Policy("clique sur quitter").click(element("MenuItem", "Quitter"), OUTLOOK).tier is Tier.ASK


@pytest.mark.parametrize(
    ("said", "name"),
    [("close microsoft edge", "Close Microsoft Edge"), ("fermer microsoft edge", "Fermer Microsoft Edge")],
)
def test_a_close_item_with_the_apps_own_name_is_quitting(said: str, name: str) -> None:
    """Edge's menu says "Close Microsoft Edge" where others say "Exit"; it asks as Alt+F4 does."""
    verdict = Policy(said).click(element("MenuItem", name), EDGE)
    assert (verdict.tier, verdict.why) == (Tier.ASK, "this closes the whole app")
    assert Policy(said).press(parse("alt+f4"), None, EDGE).tier is Tier.ASK


@pytest.mark.parametrize("name", ["Close", "Close tab", "Close other tabs", "Close News"])
def test_a_close_item_that_does_not_name_the_app_is_not_quitting(name: str) -> None:
    """A bare "Close" closes a document or a panel; "Close News" names the page, which the title shows first."""
    assert Policy(f"click {name}").click(element("MenuItem", name), EDGE).tier is Tier.RUN


def test_an_unnamed_exit_in_an_outward_app_stays_strict() -> None:
    """The new question must not lower the strict one that an unknown button there already gets."""
    assert Policy("read my mail").click(element("MenuItem", "Exit"), OUTLOOK).tier is Tier.ASK_STRICT


# --- 3. Programs that ask for administrator rights ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("manifest", "level"),
    [
        (b'<requestedExecutionLevel level="requireAdministrator" uiAccess="false"/>', "requireAdministrator"),
        (b"<requestedExecutionLevel uiAccess='false' level='highestAvailable' />", "highestAvailable"),
        (b'<requestedExecutionLevel level="asInvoker"/>', "asInvoker"),
        ('<requestedExecutionLevel level="requireAdministrator"/>'.encode("utf-16"), "requireAdministrator"),
        (b"", ""),
        (b"\x00\xff garbage <requestedExecutionLevel>", ""),
    ],
)
def test_the_requested_level_is_read_from_the_manifest(manifest: bytes, level: str) -> None:
    assert apps.requested_level(manifest) == level


@pytest.mark.parametrize(
    "target",
    [
        "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
        "relative\\tool.exe",
        "C:\\Windows\\..\\Windows\\System32\\msconfig.exe",
        "C:\\Windows\\System32\\drivers\\etc\\hosts",
        "{00000000-0000-0000-0000-000000000000}\\tool.exe",
        "",
    ],
)
def test_only_plain_program_paths_are_examined(target: str) -> None:
    assert apps.program_path(target) is None
    assert apps.needs_admin(apps.App("Something", target)) is False


@pytest.mark.parametrize(
    "target",
    ["\\\\fileserver\\tools\\setup.exe", "//fileserver/tools/setup.exe", "\\\\?\\C:\\Tools\\setup.exe",
     "\\\\.\\C:\\Tools\\setup.exe"],
)  # fmt: skip
def test_network_and_device_paths_are_never_looked_at(monkeypatch, target: str) -> None:
    """Looking at a program on a share would reach out of this computer before anyone was asked."""
    touched: list[Path] = []
    # The fake keeps this test off the network even when the check is switched off.
    monkeypatch.setattr(apps.Path, "is_file", lambda self: touched.append(self) or True)
    monkeypatch.setattr(apps, "read_manifest", lambda path: touched.append(path) or b"")
    assert apps.program_path(target) is None
    assert apps.needs_admin(apps.App("Setup", target)) is False
    assert touched == []


@pytest.mark.parametrize(
    ("kind", "looked_at"),
    [(win32.DRIVE_REMOTE, False), (win32.DRIVE_NO_ROOT_DIR, False), (win32.DRIVE_UNKNOWN, False),
     (win32.DRIVE_FIXED, True), (win32.DRIVE_REMOVABLE, True)],
    ids=["mapped network drive", "no such drive", "unknown kind", "fixed disk", "USB stick"],
)  # fmt: skip
def test_programs_on_a_mapped_network_drive_are_never_looked_at(monkeypatch, kind: int, looked_at: bool) -> None:
    """A drive letter can stand for a share; only drives of this computer are read before the question."""
    touched: list[Path] = []
    asked: list[str] = []
    # The fakes keep this test off the network and off the real drives whatever the check does.
    monkeypatch.setattr(apps.Path, "is_file", lambda self: touched.append(self) or True)
    monkeypatch.setattr(apps, "read_manifest", lambda path: touched.append(path) or b"")
    monkeypatch.setattr(apps, "drive_kind", lambda root: asked.append(root) or kind)
    target = "Z:\\tools\\setup.exe"
    assert (apps.program_path(target) == Path(target)) is looked_at
    assert apps.needs_admin(apps.App("Setup", target)) is False
    assert asked and set(asked) == {"Z:\\"}
    assert bool(touched) is looked_at


SYSTEM32 = Path(os.environ.get("SYSTEMROOT", "C:\\Windows")) / "System32"


@pytest.mark.skipif(not (SYSTEM32 / "msconfig.exe").exists(), reason="needs Windows' own msconfig.exe")
def test_a_real_program_that_asks_for_administrator_rights_is_recognised() -> None:
    """A real check: the manifest of a Windows program is read as a data file; nothing is started."""
    system_configuration = apps.App("System Configuration", "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\msconfig.exe")
    assert apps.program_path(system_configuration.target) == SYSTEM32 / "msconfig.exe"
    assert apps.needs_admin(system_configuration)
    assert apps.requested_level(apps.read_manifest(Path(sys.executable))) == "asInvoker"
    assert not apps.needs_admin(apps.App("Python", sys.executable))


def test_starting_a_program_that_asks_for_administrator_rights_is_a_lasting_question() -> None:
    verdict = Policy("open system configuration").open_app("System Configuration", "x\\msconfig.exe", admin=True)
    assert verdict.tier is Tier.ASK
    assert verdict.lasting
    assert (
        verdict.why
        == "this program asks for administrator rights; Windows will ask you, and I cannot control it afterwards"
    )
    assert Policy("open notepad").open_app("Notepad", "x!App").tier is Tier.RUN


def test_the_desktop_does_not_start_an_administrator_program_silently(monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(desktop.apps, "launch", lambda app: started.append(app.name))
    monkeypatch.setattr(desktop.apps, "needs_admin", lambda app: True)
    asker = Asker(answer=False)
    installed = [apps.App("System Configuration", "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\msconfig.exe")]
    hands = fake_desktop(Policy("open system configuration"), asker, installed)
    outcome = hands.perform(Call("open_app", {"name": "System Configuration"}), snapshot(), "")
    assert outcome.status == "declined"
    assert started == []
    assert "administrator rights" in asker.asked[0].why


def test_a_manifest_that_cannot_be_read_does_not_stop_the_start(monkeypatch, caplog) -> None:
    def broken(_app: apps.App) -> bool:
        raise OSError("locked")

    monkeypatch.setattr(desktop.apps, "needs_admin", broken)
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: False)
    hands = fake_desktop(Policy("open notepad"), Asker(answer=False), [apps.App("Notepad", "x!App")])
    monkeypatch.setattr(hands, "_start", lambda launch, name: Outcome("ok", "opened", effect=EffectStatus.OBSERVED))
    caplog.set_level(logging.INFO)
    assert hands.perform(Call("open_app", {"name": "Notepad"}), snapshot(), "").status == "ok"
    assert "manifest" in caplog.text


# --- 4. UAC and the secure desktop ----------------------------------------------------------------------------------


def test_input_waits_while_windows_asks_the_user_something(monkeypatch) -> None:
    answers = iter([True, True, False])
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: next(answers))
    monkeypatch.setattr(desktop, "SECURE_POLL_S", 0.0)
    ui = Asker()
    hands = fake_desktop(Policy("open notepad"), ui)
    hands._wait_for_user()
    assert ui.waits == [WINDOWS_ASKS]
    assert WINDOWS_ASKS == "Windows is asking you something; I'll wait"
    assert hands._guard.idle_waits == 1
    # Once Windows is done, the bar goes back to what the step does.
    assert ui.resumes == 1


def test_without_a_windows_prompt_nothing_is_said(monkeypatch) -> None:
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: False)
    ui = Asker()
    fake_desktop(Policy(""), ui)._wait_for_user()
    assert ui.waits == []
    assert ui.resumes == 0


NOTEPAD_FIELD = element("Edit", "Text editor", id=2, rect=Rect(110, 200, 890, 690), multiline=True)


@pytest.mark.parametrize(
    "call",
    [
        Call("click", {"element": 1, "kind": "left"}),
        Call("press", {"keys": "ctrl+c"}),
        Call("write", {"element": 2, "text": "hello", "mode": "add"}),
        Call("click_by_sight", {"what": "the green circle"}),
    ],
    ids=lambda call: call.tool,
)
def test_input_through_the_usual_way_waits_until_windows_is_done(monkeypatch, call: Call) -> None:
    """Click, write, press and click by sight all pass through the desktop's own wait before input; nothing is sent
    while Windows asks the user something."""
    events: list[tuple[str, object]] = []
    answers = iter([True, True, False])

    def asking(_own: frozenset[int]) -> bool:
        answer = next(answers, False)
        events.append(("windows asks", answer))
        return answer

    notepad = window("Notes - Notepad", "notepad.exe")
    monkeypatch.setattr(desktop.windows, "windows_is_asking", asking)
    monkeypatch.setattr(desktop, "SECURE_POLL_S", 0.0)
    monkeypatch.setattr(desktop.windows, "foreground", lambda own=frozenset(): notepad.hwnd)
    monkeypatch.setattr(desktop.windows, "popups_of", lambda shown, own=frozenset(): [])
    monkeypatch.setattr(desktop.windows, "focus", lambda hwnd, timeout=1.0: events.append(("input", "focus")) or True)
    monkeypatch.setattr(desktop.screens, "marked_crop", lambda point, region, mask=(): picture())
    monkeypatch.setattr(desktop.screens, "capture", lambda region: picture())
    ui = Asker()
    sight = FixedGrounder(Point(400, 400))
    hands = fake_desktop(Policy("click the green circle"), ui, grounder=sight, uia=ScriptedUia(events), ready=True)
    outcome = hands.perform(call, snapshot(element("Button", "Bold", id=1), NOTEPAD_FIELD, active=notepad), "")
    assert outcome.status == "ok", outcome.text
    sent = [index for index, (kind, _what) in enumerate(events) if kind == "input"]
    assert sent, "the action sent nothing"
    assert events.index(("windows asks", False)) < sent[0]
    assert (ui.waits, ui.resumes) == ([WINDOWS_ASKS], 1)


def test_waiting_for_windows_ends_after_a_limit_and_on_stop(monkeypatch) -> None:
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: True)
    monkeypatch.setattr(desktop, "SECURE_POLL_S", 0.0)
    monkeypatch.setattr(desktop, "SECURE_WAIT_S", 0.01)
    with pytest.raises(NeedsFreshLookError, match="still asking"):
        fake_desktop(Policy(""), Asker())._wait_for_user()
    monkeypatch.setattr(desktop, "SECURE_WAIT_S", 60.0)
    stopping = fake_desktop(Policy(""), Asker())
    stopping._guard.error = Stopped("stopped by the user")
    with pytest.raises(Stopped):
        stopping._wait_for_user()


def test_every_action_that_uses_the_keyboard_or_mouse_waits_for_windows_first(monkeypatch) -> None:
    monkeypatch.setattr(desktop.windows, "windows_is_asking", lambda own: True)
    monkeypatch.setattr(desktop, "SECURE_POLL_S", 0.0)
    monkeypatch.setattr(desktop, "SECURE_WAIT_S", 0.01)
    focused: list[int] = []
    monkeypatch.setattr(desktop.windows, "focus", lambda hwnd, timeout=1.0: focused.append(hwnd) or True)
    outcome = fake_desktop(Policy(""), Asker()).perform(Call("switch_window", {"window": 1}), snapshot(), "")
    assert outcome.status == "failed"
    assert focused == []


@pytest.mark.parametrize(
    ("desk", "front", "asking"),
    [("Winlogon", "notepad.exe", True), ("", "notepad.exe", True), ("Default", "consent.exe", True),
     ("Default", "notepad.exe", False), ("default", "", False)],
)  # fmt: skip
def test_the_secure_desktop_and_a_uac_window_count_as_windows_asking(monkeypatch, desk, front, asking) -> None:
    monkeypatch.setattr(windows, "input_desktop", lambda: desk)
    monkeypatch.setattr(windows, "foreground", lambda own=frozenset(): 55 if front else 0)
    monkeypatch.setattr(windows, "describe", lambda hwnd: window("Prompt", front, hwnd=hwnd))
    assert windows.windows_is_asking(frozenset()) is asking


def test_the_input_desktop_can_be_read_on_this_computer() -> None:
    """A real check that only reads the name of the desktop that takes input; nothing is shown or pressed.

    A normal program can open the input desktop only when it is the user's own, ``Default``. If it cannot be opened
    here either, Windows shows its secure desktop right now (a locked screen or UAC), and there is nothing to compare.
    """
    handle = win32.user32.OpenInputDesktop(0, False, win32.DESKTOP_READOBJECTS)
    if not handle:
        pytest.skip("Windows shows its secure desktop right now (locked screen or UAC)")
    win32.user32.CloseDesktop(handle)
    assert windows.input_desktop() == "Default"


class CannotOpenProcesses:
    """Stands in for kernel32 where no process may be opened, as for those of the system (UAC's consent.exe)."""

    @staticmethod
    def OpenProcess(*_args: object) -> int:  # noqa: N802 - Windows name
        return 0


def test_a_system_process_that_cannot_be_opened_still_has_its_name(monkeypatch) -> None:
    """Without its name, a UAC window on the normal desktop (dimming switched off) would not count as Windows asking."""
    asked: list[int] = []

    def process(pid: int):
        asked.append(pid)
        if pid != 4242:
            raise psutil.NoSuchProcess(pid)
        return type("Process", (), {"name": lambda self: "consent.exe"})()

    monkeypatch.setattr(windows, "kernel32", CannotOpenProcesses())
    monkeypatch.setattr(windows, "_process_cache", {})
    monkeypatch.setattr(windows.psutil, "Process", process)
    assert windows._process_info(4242) == ("consent.exe", False)
    assert windows._process_info(4243) == ("", False)
    assert windows._process_info(0) == ("", False)
    assert asked == [4242, 4243]


@pytest.mark.parametrize(("desk", "level"), [("Default", "ok"), ("", "problem"), ("Winlogon", "problem")])
def test_the_doctor_says_whether_windows_prompts_can_be_told_apart(monkeypatch, desk: str, level: str) -> None:
    from openskydive import doctor

    monkeypatch.setattr(doctor.windows, "input_desktop", lambda: desk)
    (finding,) = doctor.check_prompts()
    assert (finding.subject, finding.level) == ("Windows prompts", level)


def waiting_app() -> App:
    """Build the app's showing part: the bar shows a step, and relayed calls run at once."""
    app = object.__new__(App)
    app._display = desktop_display()
    app._wait_display = None
    app._relay = type("Relay", (), {"soon": type("Signal", (), {"emit": lambda self, f: f()})()})()
    return app


def test_the_bar_says_why_it_waits() -> None:
    shown: list[object] = []
    app = waiting_app()
    app._show = shown.append  # type: ignore[method-assign]  # notes what the bar would show instead of showing it
    app.waiting(WINDOWS_ASKS)
    app.waiting()
    assert [d.detail for d in shown] == [WINDOWS_ASKS, "Waiting until you let go of mouse and keyboard"]
    assert {d.mode for d in shown} == {"waiting"}


def test_the_bar_goes_back_to_the_step_once_the_wait_is_over() -> None:
    app = waiting_app()
    acting = app._display

    def show(display) -> None:
        app._display = display

    app._show = show  # type: ignore[method-assign]  # keeps what the bar would show instead of showing it
    app.waiting(WINDOWS_ASKS)
    app.waiting()
    assert app._display.detail != acting.detail
    app.resumed()
    # Also what a question shows again when it closes.
    assert app._display is acting
    app.waiting(WINDOWS_ASKS)
    newer = dataclasses.replace(acting, mode="thinking", detail="Checking the result")
    show(newer)
    app.resumed()
    assert app._display is newer


# --- 5. Stale targets -------------------------------------------------------------------------------------------------


def picture(dot: tuple[int, int] = (200, 200)) -> Image.Image:
    image = Image.new("RGB", (420, 420), "white")
    ImageDraw.Draw(image).ellipse((dot[0] - 40, dot[1] - 40, dot[0] + 40, dot[1] + 40), fill="green")
    return image


@pytest.mark.parametrize("changed", [False, True])
def test_a_click_by_sight_looks_again_when_the_spot_changed(monkeypatch, changed: bool) -> None:
    looks = iter([picture(), picture((330, 90)) if changed else picture()])
    monkeypatch.setattr(desktop.screens, "marked_crop", lambda point, region, mask=(): next(looks))
    monkeypatch.setattr(desktop.screens, "capture", lambda region: picture())
    hands = fake_desktop(Policy("click the green circle"), Asker(), grounder=FixedGrounder(Point(400, 400)))
    paint = window("Untitled - Paint", "mspaint.exe")
    outcome = hands.perform(Call("click_by_sight", {"what": "the green circle"}), snapshot(active=paint), "")
    if changed:
        assert outcome.status == "failed"
        assert "changed" in outcome.text
        assert hands._inputs.clicks == []
    else:
        assert hands._inputs.clicks == [Point(400, 400)]


# --- 6. No repeated clicks on retries ---------------------------------------------------------------------------------


def test_a_click_whose_effect_is_unknown_is_not_sent_again_on_the_same_screen() -> None:
    hands = PretendHands(UNVERIFIED, frozen=True)
    planner = ScriptedPlanner(click(1), Call("click", {"element": 1, "kind": "double"}), DONE)
    Agent(planner, hands, CalmWatch()).run("open the report")
    assert [c.tool for c in hands.performed] == ["click"]
    assert "not sent again" in planner.situations[2].history[-1]


def test_a_sight_click_whose_effect_is_unknown_is_not_sent_again_on_the_same_screen() -> None:
    hands = PretendHands(UNVERIFIED, frozen=True)
    sight = Call("click_by_sight", {"what": "the green circle"})
    planner = ScriptedPlanner(sight, Call("click_by_sight", {"what": "The green circle"}), DONE)
    Agent(planner, hands, CalmWatch()).run("click the green circle")
    assert len(hands.performed) == 1


def test_after_looking_again_at_a_changed_screen_the_planner_may_click_again() -> None:
    hands = PretendHands(UNVERIFIED)
    planner = ScriptedPlanner(click(1), Call("click", {"element": 1, "kind": "double"}), DONE)
    Agent(planner, hands, CalmWatch()).run("open the report")
    assert len(hands.performed) == 2
    # Looked once at the start and once after each step: the second click was planned on a fresh look.
    assert hands.looks == 3


# --- 7. Typed-ahead keys never answer a question ------------------------------------------------------------------


def test_talk_key_and_enter_count_only_when_both_went_down_after_the_question() -> None:
    shown = 100.0
    assert approval.keys_count(shown, talk_down=100.2, enter_down=101.0, now=101.0)
    assert not approval.keys_count(shown, talk_down=99.0, enter_down=101.0, now=101.0)
    assert not approval.keys_count(shown, talk_down=100.2, enter_down=100.3, now=101.0)
    assert not approval.keys_count(shown, talk_down=100.2, enter_down=101.0, now=100.5)


@pytest.mark.parametrize(("talk_before", "approved"), [(True, None), (False, True)])
def test_a_talk_key_held_from_before_the_question_cannot_approve_it(talk_before: bool, approved) -> None:
    app, pending = answering_app()
    talk = pending.shown - 0.5 if talk_before else pending.shown + 0.1
    app.guard.events = [("talk_down", talk), ("approve", pending.shown + 1.0)]
    app._pump()
    assert pending.answer is approved


@pytest.mark.parametrize(("pressed_after", "approved"), [(False, None), (True, True)])
def test_a_spoken_yes_counts_only_when_the_talk_key_went_down_after_the_question(pressed_after: bool, approved) -> None:
    app, pending = answering_app()
    app._reply("yes", pending.shown + 0.1 if pressed_after else pending.shown - 0.3)
    assert pending.answer is approved


def hook_key(watcher: guard._Watcher, vk: int, down: bool, flags: int = 0) -> None:
    """Pass one key event through the guard's keyboard hook, as Windows would."""
    event = win32.KBDLLHOOKSTRUCT(vkCode=vk, flags=flags)
    watcher.key(0, win32.WM_KEYDOWN if down else win32.WM_KEYUP, ctypes.addressof(event))


def test_an_enter_held_from_before_the_question_never_approves_through_its_repeats(monkeypatch) -> None:
    monkeypatch.setattr(guard, "user32", NoHookChain())
    shared, events = guard._Shared(), queue.Queue()
    watcher = guard._Watcher(shared, events, 0xA5, 0)
    hook_key(watcher, guard.VK_RETURN, True)  # held down before the question appeared
    shared.prompt_open = True
    hook_key(watcher, 0xA5, True)  # the talk key, after it
    hook_key(watcher, guard.VK_RETURN, True)  # Windows repeats the held Enter
    hook_key(watcher, guard.VK_RETURN, True)
    assert [events.get_nowait()[0] for _ in range(events.qsize())] == ["talk_down"]
    hook_key(watcher, guard.VK_RETURN, False)
    hook_key(watcher, guard.VK_RETURN, True)  # a fresh press
    assert [events.get_nowait()[0] for _ in range(events.qsize())] == ["approve"]


class Terminal:
    """Standard input of a console in which a person could answer."""

    @staticmethod
    def isatty() -> bool:
        return True


@pytest.mark.parametrize(("emptied", "answer"), [(True, False), (False, False)])
def test_the_console_drops_what_was_typed_before_the_question(monkeypatch, emptied: bool, answer: bool) -> None:
    """A "yes" typed while the task ran is not the answer to a question that came later."""
    typed = ["yes"]
    order: list[str] = []

    def forget() -> bool:
        order.append("forget")
        if emptied:
            typed.clear()
        return emptied

    def read(_prompt: str) -> str:
        order.append("read")
        return typed.pop(0) if typed else "no"

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", read)
    question = Question('Send this to Poe? "my notes"', "this leaves your computer", True)
    assert ConsoleInterface(assume_no=False, forget=forget).confirm(question) is answer
    # When the console cannot be emptied, nobody is asked: the old "yes" would still be waiting there.
    assert order == (["forget", "read"] if emptied else ["forget"])


def test_the_console_takes_a_yes_typed_after_the_question(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert ConsoleInterface(assume_no=False, forget=lambda: True).confirm(Question("Do it?", "x", False)) is True


# --- 8. The question never approves itself ------------------------------------------------------------------------


def test_an_injected_click_is_never_taken_for_a_real_mouse_button(monkeypatch) -> None:
    monkeypatch.setattr(guard, "user32", NoHookChain())
    shared = guard._Shared()
    watcher = guard._Watcher(shared, queue.Queue(), 0xA5, 0)
    event = win32.MSLLHOOKSTRUCT()
    event.flags = win32.LLMHF_INJECTED
    watcher.mouse(0, win32.WM_LBUTTONDOWN, ctypes.addressof(event))
    assert shared.last_press == 0.0
    event.flags = 0
    watcher.mouse(0, win32.WM_LBUTTONDOWN, ctypes.addressof(event))
    assert shared.last_press > 0.0


@pytest.mark.parametrize(
    ("message", "counts"),
    [(win32.WM_LBUTTONDOWN, True), (win32.WM_RBUTTONDOWN, True), (win32.WM_LBUTTONUP, False),
     (win32.WM_MOUSEWHEEL, False)],
    ids=["left button down", "right button down (left-handed)", "button up", "wheel"],
)  # fmt: skip
def test_only_a_real_button_going_down_is_a_press_and_it_has_a_place(monkeypatch, message: int, counts: bool) -> None:
    """A wheel turn or a released button after the question must not lend its time to a synthetic click on Yes."""
    monkeypatch.setattr(guard, "user32", NoHookChain())
    shared = guard._Shared()
    watcher = guard._Watcher(shared, queue.Queue(), 0xA5, 0)
    event = win32.MSLLHOOKSTRUCT()
    event.pt.x, event.pt.y = 1210, 1420
    watcher.mouse(0, message, ctypes.addressof(event))
    assert shared.last_user > 0.0
    assert (shared.last_press > 0.0) is counts
    assert ((shared.press_x, shared.press_y) == (1210, 1420)) is counts


def mouse(watcher: guard._Watcher, message: int, where: tuple[int, int], flags: int = 0) -> None:
    """Pass one mouse event at ``where`` through the guard's hook callback."""
    event = win32.MSLLHOOKSTRUCT(flags=flags)
    event.pt.x, event.pt.y = where
    watcher.mouse(0, message, ctypes.addressof(event))


def test_the_release_of_the_pressed_button_is_noted_with_its_place(monkeypatch) -> None:
    """Qt clicks on the release, so the guard keeps it too; only a real release of the button that went down counts."""
    monkeypatch.setattr(guard, "user32", NoHookChain())
    shared = guard._Shared()
    watcher = guard._Watcher(shared, queue.Queue(), 0xA5, 0)
    mouse(watcher, win32.WM_LBUTTONUP, (1, 1))
    assert shared.last_release == 0.0
    mouse(watcher, win32.WM_LBUTTONDOWN, (1210, 1420))
    mouse(watcher, win32.WM_LBUTTONUP, (1230, 1425), flags=win32.LLMHF_INJECTED)
    mouse(watcher, win32.WM_RBUTTONUP, (1231, 1426))
    mouse(watcher, win32.WM_MOUSEWHEEL, (1232, 1427))
    assert shared.last_release == 0.0
    mouse(watcher, win32.WM_LBUTTONUP, (1240, 1430))
    assert shared.last_release >= shared.last_press > 0.0
    assert (shared.release_x, shared.release_y) == (1240, 1430)
    # Left-handed: the right button is the one that clicks.
    mouse(watcher, win32.WM_RBUTTONDOWN, (1250, 1421))
    assert shared.last_press > shared.last_release
    mouse(watcher, win32.WM_RBUTTONUP, (1251, 1422))
    assert (shared.release_x, shared.release_y) == (1251, 1422)


ON_YES = Point(1210, 1420)


def real_click(down: float, up: float, down_at: Point = ON_YES, up_at: Point | None = None) -> approval.RealClick:
    """A real button that went down at ``down`` and came up at ``up`` (``up`` earlier: it is still held)."""
    return approval.RealClick(down, down_at, up, down_at if up_at is None else up_at)


@pytest.mark.parametrize(
    ("pressed_after_arming", "where", "counts"),
    [(0.2, Point(1210, 1420), True), (0.2, Point(600, 300), False), (-0.1, Point(1210, 1420), False),
     (-1.5, Point(1210, 1420), False)],
    ids=["on Yes", "elsewhere", "before it armed", "long ago"],
)  # fmt: skip
def test_a_click_on_yes_needs_a_real_press_on_yes_after_it_armed(pressed_after_arming: float, where, counts) -> None:
    shown = 100.0
    now = shown + approval.ARM_S + 0.5
    pressed = shown + approval.ARM_S + pressed_after_arming
    click = real_click(pressed, pressed + 0.05, where)
    assert approval.click_counts(shown, now, click, YES) is counts


@pytest.mark.parametrize(
    ("down_ago", "up_ago", "down_at", "up_at", "counts"),
    [(1.5, 0.1, ON_YES, Point(1250, 1430), True), (3.0, 0.2, ON_YES, ON_YES, True),
     (0.3, 0.1, ON_YES, Point(600, 300), False), (0.3, 0.1, Point(600, 300), ON_YES, False),
     (0.3, 0.5, ON_YES, ON_YES, False), (2.5, 1.2, ON_YES, ON_YES, False)],
    ids=["held 1.4 s", "held almost 3 s", "let go elsewhere", "pressed elsewhere", "still held", "let go long ago"],
)  # fmt: skip
def test_a_click_on_yes_needs_a_real_release_on_yes_however_long_it_was_held(
    down_ago: float, up_ago: float, down_at: Point, up_at: Point, counts: bool
) -> None:
    """Someone who presses slowly is answered; the age counts from the release, on which Qt clicks."""
    shown = 100.0
    now = shown + approval.ARM_S + 3.5
    assert approval.click_counts(shown, now, real_click(now - down_ago, now - up_ago, down_at, up_at), YES) is counts


def test_an_injected_enter_never_approves(monkeypatch) -> None:
    monkeypatch.setattr(guard, "user32", NoHookChain())
    shared, events = guard._Shared(), queue.Queue()
    shared.prompt_open = True
    watcher = guard._Watcher(shared, events, 0xA5, 0)
    talk = win32.KBDLLHOOKSTRUCT(vkCode=0xA5)
    watcher.key(0, win32.WM_KEYDOWN, ctypes.addressof(talk))
    enter = win32.KBDLLHOOKSTRUCT(vkCode=guard.VK_RETURN, flags=win32.LLKHF_INJECTED)
    watcher.key(0, win32.WM_KEYDOWN, ctypes.addressof(enter))
    kinds = [events.get_nowait()[0] for _ in range(events.qsize())]
    assert kinds == ["talk_down"]


ELSEWHERE = Point(40, 40)


@pytest.mark.parametrize(
    ("shown_ago", "button", "approved"),
    [(2.0, None, None), (0.8, (0.9, 0.85, ON_YES, ON_YES), None), (0.8, (0.3, 0.25, ON_YES, ON_YES), None),
     (2.0, (0.1, 0.05, ELSEWHERE, ELSEWHERE), None), (2.0, (0.1, 0.05, ON_YES, ON_YES), True),
     (4.0, (1.5, 0.05, ON_YES, ON_YES), True), (2.0, (0.3, 0.05, ON_YES, ELSEWHERE), None)],
    ids=["no real button at all", "real button just before the question", "real button before it armed",
         "real button elsewhere after it armed", "real click", "real press held for over a second",
         "real press on Yes, let go elsewhere"],
)  # fmt: skip
def test_only_a_real_click_after_the_question_approves(shown_ago: float, button, approved) -> None:
    """The early cases are a synthetic click on Yes less than a second after a real click elsewhere.

    ``button`` is how long ago the real button went down and came up again, and where; ``None`` if it was not used.
    """
    app, pending = answering_app()
    now = time.perf_counter()
    pending.shown = now - shown_ago
    click = approval.RealClick()
    if button is not None:
        down_ago, up_ago, down_at, up_at = button
        click = real_click(now - down_ago, now - up_ago, down_at, up_at)
    # misc: the real guard's click is read-only; the fake guard of these tests lets it be set.
    app.guard.last_real_click = click  # type: ignore[misc]
    app._clicked(True)
    assert pending.answer is approved


def test_the_bar_knows_where_its_yes_is_on_the_desktop() -> None:
    from PySide6.QtWidgets import QApplication

    from openskydive.hud import Bar, Display
    from openskydive.theme import DAY

    _qt = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
    bar = Bar(DAY)
    bar.show_display(Display("confirm", 'Click "Delete"?', "This may not be undone.", seconds=15))
    frame = Rect(1000, 1300, 1000 + bar.width(), 1300 + bar.height())
    yes = bar.yes_area(frame)
    scale = bar.devicePixelRatioF()
    assert (yes.width, yes.height) == (round(bar.yes.width() * scale), round(bar.yes.height() * scale))
    assert frame.intersect(yes) == yes
    assert yes.contains(Point(yes.left + yes.width // 2, yes.top + yes.height // 2))
    bar.hide()


@pytest.mark.parametrize("scale", [1.25, 1.5])
def test_on_a_scaled_screen_yes_covers_the_physical_pixels_of_the_button(scale: float) -> None:
    """At 125% or 150%, Windows and the guard count physical pixels while Qt lays the bar out in logical ones.

    The offscreen platform has no scaled screen, so the factor is faked; a real one is still to be checked by hand.
    """
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QApplication

    from openskydive.hud import Bar, Display
    from openskydive.theme import DAY

    _qt = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
    bar = Bar(DAY)
    bar.show_display(Display("confirm", 'Click "Delete"?', "This may not be undone.", seconds=15))
    # The instance's own attribute is found before Qt's method, which reads the offscreen screen (factor 1).
    bar.devicePixelRatioF = lambda: scale
    frame = Rect(1000, 1300, 1000 + round(bar.width() * scale), 1300 + round(bar.height() * scale))
    yes = bar.yes_area(frame)
    corner = bar.yes.mapTo(bar, QPoint(0, 0))
    assert abs(yes.left - (frame.left + corner.x() * scale)) < 1
    assert abs(yes.top - (frame.top + corner.y() * scale)) < 1
    assert abs(yes.width - bar.yes.width() * scale) <= 1
    assert abs(yes.height - bar.yes.height() * scale) <= 1
    assert frame.intersect(yes) == yes
    bar.hide()


def test_a_synthetic_click_on_the_bars_yes_cannot_approve() -> None:
    """The real bar, rendered offscreen: Qt's own click stands in for any injected click on Yes."""
    from PySide6.QtWidgets import QApplication

    from openskydive.hud import Bar
    from openskydive.theme import DAY

    _qt = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
    app, pending = answering_app()
    bar = Bar(DAY)
    bar.answered.connect(app._clicked)
    bar.arm(True)
    bar.yes.click()
    assert pending.answer is None
    bar.no.click()
    assert pending.answer is False


# --- 9. Endless refusals ----------------------------------------------------------------------------------------------

REFUSED = Outcome(
    "failed",
    "not allowed: I do not operate banking and payment windows",
    refused=True,
    effect=EffectStatus.NOT_DISPATCHED,
)


def test_three_refusals_in_a_row_end_the_task() -> None:
    hands = PretendHands(REFUSED, REFUSED, REFUSED)
    result = Agent(ScriptedPlanner(click(1), click(2), click(3), click(1)), hands, CalmWatch()).run("pay the bill")
    assert (result.end, result.message) == ("fail", "I keep being refused; I stopped.")
    assert len(hands.performed) == 3


def test_refusals_with_something_else_between_do_not_end_the_task() -> None:
    hands = PretendHands(REFUSED, REFUSED, Outcome("ok", "it worked", effect=EffectStatus.OBSERVED), REFUSED)
    planner = ScriptedPlanner(click(1), click(2), click(3), click(1), DONE)
    result = Agent(planner, hands, CalmWatch()).run("pay the bill")
    assert result.message != "I keep being refused; I stopped."
    assert len(hands.performed) == 4


def test_a_refusal_by_the_rules_is_marked_as_one() -> None:
    hands = fake_desktop(Policy(""), Asker())
    stop = hands._approve(Verdict(Tier.REFUSE, "I do not operate password managers"))
    assert stop is not None and stop.refused and stop.status == "failed"
    declined = hands._approve(Verdict(Tier.ASK, "x", "Do it?"))
    assert declined is not None and not declined.refused


# --- 10. Secrets in logs ------------------------------------------------------------------------------------------

FAKE_KEY = "sk-" + "abcdefghij" * 3


@pytest.mark.parametrize(
    "text",
    [
        f"using {FAKE_KEY} now",
        "token ghp_" + "A1b2C3d4E5" * 3,
        "Authorization: Bearer eyJhbGciOi.payload.signature",
        "authorization=Basic dXNlcjpwYXNzd29yZA==",
        '{"Authorization": "Bearer abc123def456ghi"}',
        "Proxy-Authorization: Digest username=bob",
        "header bearer abcdefghijklmnop12",
        # A scheme and its credential without a header name before them (CR18 review).
        "write Basic dXNlcjpwYXNzd29yZA in the Authorization field",
        "basic dXNlcjpwYXNzd29yZA==",
        "NTLM TlRMTVNTUAABAAAAB4IIogAAAAAAAAAAAAAAAAAAAAAGAbEdAAAADw==",
        "Negotiate YIIGhgYGKwYBBQUCoIIGejCCBnag",
    ],
)
def test_key_like_strings_and_authorization_headers_are_masked(text: str) -> None:
    masked = redact.mask(text)
    assert masked != text
    for secret in (
        FAKE_KEY,
        "ghp_",
        "eyJhbGciOi",
        "dXNlcjpwYXNzd29yZA",
        "abc123def456ghi",
        "username=bob",
        "abcdefghijklmnop12",
        "TlRMTVNTUAAB",
        "YIIGhgYGKwYB",
    ):
        assert secret not in masked


DIGEST_RESPONSE = "6629fae49393a05397450978507c4ef1"
# A header as a hand-formatted or wrapped JSON file may show it: the value on the line after its name.
PRETTY_JSON = '{{\n  "Authorization":\n    "Basic {}"\n}}'


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (f'Authorization: Digest username="bob", realm="x", nonce="abc", response="{DIGEST_RESPONSE}"',
         "Authorization: Digest [hidden]"),
        (f'{{"Authorization": "Digest username=\\"bob\\", response=\\"{DIGEST_RESPONSE}\\"", "Accept": "json"}}',
         '{"Authorization": "Digest [hidden]", "Accept": "json"}'),
        (f"{{'Proxy-Authorization': 'Digest username=\"bob\", response=\"{DIGEST_RESPONSE}\"', 'Accept': 'json'}}",
         "{'Proxy-Authorization': 'Digest [hidden]', 'Accept': 'json'}"),
        (f"GET / HTTP/1.1\nAuthorization: Digest username=bob response={DIGEST_RESPONSE}\nAccept: json",
         "GET / HTTP/1.1\nAuthorization: Digest [hidden]\nAccept: json"),
        ("Authorization:\nBasic dXNlcjpwYXNzd29yZA==", "Authorization:\nBasic [hidden]"),
        ("Authorization:\r\nBearer dXNlcjpwYXNzd29yZA==", "Authorization:\r\nBearer [hidden]"),
        (PRETTY_JSON.format("dXNlcjpwYXNzd29yZA=="), PRETTY_JSON.format("[hidden]")),
        ("x-api-key:\n  s3cr3tvalue", "x-api-key:\n  [hidden]"),
        ("Authorization: Basic\n dXNlcjpwYXNz", "Authorization: Basic\n [hidden]"),
    ],
    ids=["header line", "JSON", "dict", "request", "value on the next line", "after a Windows line break",
         "pretty-printed JSON", "indented key", "credential on the line after the scheme"],
)  # fmt: skip
def test_the_whole_value_of_an_authorization_header_is_masked(text: str, kept: str) -> None:
    """Digest and similar schemes carry several parts; the user name and the response hash are secrets too.

    A value may also begin on the line after the header's name or after its scheme, as in pretty-printed JSON.
    """
    assert redact.mask(text) == kept


def test_ordinary_text_is_left_alone() -> None:
    for text in ("a task about sk-learn and hf_hub", "Authorization page opened", "the bearer of good news"):
        assert redact.mask(text) == text
    # The schemes are ordinary words too; what follows them must look like an encoded credential to be hidden.
    for text in ("turn on Basic Internationalization", "negotiate the price", "a token count of 12", "NTLM is off"):
        assert redact.mask(text) == text
    # A header with nothing after it: a blank line ends it, and what follows is no credential.
    assert redact.mask("Authorization:\n\nAccept: json") == "Authorization:\n\nAccept: json"


def test_the_step_log_masks_keys_before_writing(tmp_path: Path) -> None:
    audit = Audit(tmp_path)
    audit.served("write", f"brain {FAKE_KEY}")
    audit.turn(1, 2, "Authorization: Bearer abcdefghijklmnop", 0.5)
    raw = (tmp_path / f"{dt.date.today().isoformat()}.jsonl").read_text(encoding="utf-8")
    assert FAKE_KEY not in raw
    assert "abcdefghijklmnop" not in raw
    assert raw.count("\n") == 2


def test_the_app_log_masks_keys_in_messages_arguments_and_tracebacks(tmp_path: Path) -> None:
    from openskydive.cli import log_handler

    path = tmp_path / "app.log"
    handler = log_handler(path)
    logger = logging.getLogger("openskydive.test_safety_parity")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.warning("helper said %s", FAKE_KEY)
        try:
            raise RuntimeError(f"Authorization: Bearer {FAKE_KEY}")
        except RuntimeError:
            logger.exception("failed")
    finally:
        logger.removeHandler(handler)
        handler.close()
    written = path.read_text(encoding="utf-8")
    assert FAKE_KEY not in written
    assert "helper said" in written and "RuntimeError" in written


# --- 11. A new tab outside a browser ------------------------------------------------------------------------------


@pytest.mark.parametrize(("where", "tier"), [(WORD, Tier.ASK), (EXCEL, Tier.ASK), (CODE, Tier.ASK),
                                             (NOTEPAD_SAVED, Tier.ASK), (OUTLOOK, Tier.ASK_STRICT)])  # fmt: skip
def test_ctrl_t_outside_browsers_explorer_and_terminals_asks(where, tier) -> None:
    verdict = Policy("press ctrl t").press(parse("ctrl+t"), None, where)
    assert verdict.tier is tier
    assert "Ctrl+T" in verdict.why


@pytest.mark.parametrize("where", [CHROME, FIREFOX, EXPLORER])
def test_ctrl_t_in_browsers_and_explorer_opens_a_tab_without_a_question(where) -> None:
    assert Policy("open a new tab").press(parse("ctrl+t"), None, where).tier is Tier.RUN


def test_ctrl_t_in_a_terminal_keeps_the_terminal_rule() -> None:
    verdict = Policy("open a new tab").press(parse("ctrl+t"), None, TERMINAL)
    assert (verdict.tier, verdict.lasting) == (Tier.ASK, True)


# --- fakes ----------------------------------------------------------------------------------------------------------


class Asker:
    """An interface that records questions and waits, and answers every question the same way."""

    def __init__(self, answer: bool = False) -> None:
        self.asked: list[Question] = []
        self.waits: list[str] = []
        self.resumes = 0
        self._answer = answer

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self._answer

    def waiting(self, why: str = "") -> None:
        if why:
            self.waits.append(why)

    def resumed(self) -> None:
        self.resumes += 1

    def highlight(self, *_args: object) -> None: ...
    def annotate(self, *_args: object) -> None: ...
    def clear_annotations(self) -> None: ...
    def show_numbers(self, *_args: object) -> None: ...

    def point(self, _at: Point, _hold: float) -> float:
        return 0.0


class NoLog:
    """A step log that keeps nothing."""

    def confirmation(self, *_args: object, **_kwargs: object) -> None: ...


class QuietGuard:
    """A guard whose user never touches anything, unless told to raise."""

    def __init__(self) -> None:
        self.idle_waits = 0
        self.error: Exception | None = None

    def check_running(self) -> None:
        if self.error:
            raise self.error

    def check(self, _since: float) -> None:
        self.check_running()

    def wait_idle(self, quiet: float = 0.4, on_wait=None) -> float:
        self.check_running()
        self.idle_waits += 1
        return time.perf_counter()


class RecordingInputs:
    """Stands in for mouse and keyboard; only notes what would have been sent, also in a shared list of events."""

    def __init__(self, events: list[tuple[str, object]] | None = None) -> None:
        self.clicks: list[Point] = []
        self.events = [] if events is None else events

    def click(self, point: Point, _kind: str, _layout: object, _since: float) -> None:
        self.clicks.append(point)
        self.events.append(("input", "click"))

    def press(self, chord: object, _hwnd: int, _since: float) -> None:
        self.events.append(("input", f"press {chord}"))

    def type_text(self, text: str, _hwnd: int, _since: float) -> None:
        self.events.append(("input", f"type {text}"))


class ScriptedUia:
    """Accessibility that finds the controls as planned and notes what it is asked to do to them."""

    def __init__(self, events: list[tuple[str, object]]) -> None:
        self.events = events
        self.values: dict[int, str] = {}

    def live(self, found):
        return dataclasses.replace(found, value=self.values.get(found.id, found.value))

    def activate(self, _found) -> bool:
        self.events.append(("input", "activate"))
        return True

    def set_value(self, found, value: str) -> bool:
        self.events.append(("input", "set value"))
        self.values[found.id] = value
        return True

    def focused(self) -> None:
        return None

    def at_point(self, _point: Point, _hwnd: int) -> None:
        return None


class FixedGrounder:
    """A vision model that always points at the same spot."""

    def __init__(self, point: Point) -> None:
        self.point = point

    def find(self, _region: Rect, _target: str, _mask: object = ()) -> Point:
        return self.point


class NoUia:
    """Accessibility that reports nothing at any point."""

    def at_point(self, _point: Point, _hwnd: int) -> None:
        return None


def fake_desktop(
    rules: Policy, ui: Asker, installed: list[apps.App] | None = None, grounder=None, *, uia=None, ready: bool = False
) -> Desktop:
    """Build a desktop whose hands, eyes and windows are all fakes.

    ``ready`` keeps the desktop's own wait before input (for the user, and for Windows' prompts); the caller then fakes
    the window functions that it uses.
    """
    # arg-type: the fakes implement only the parts of the guard, accessibility and interface that these tests reach.
    hands = Desktop(QuietGuard(), uia or NoUia(), rules, ui, installed or [], grounder)  # type: ignore[arg-type]
    events = uia.events if uia is not None else None
    # assignment and method-assign: the real hands and screen readers are replaced before anything could be sent.
    hands._inputs = RecordingInputs(events)  # type: ignore[assignment]
    region = Rect(0, 0, 900, 700)
    if not ready:
        hands._ready = lambda _window: 0.0  # type: ignore[method-assign]
    hands._visible_region = lambda _seen: region  # type: ignore[method-assign]
    hands._pixels = lambda _window: (region, picture())  # type: ignore[method-assign]
    hands._require_hit = lambda _point, _window: None  # type: ignore[method-assign]
    hands._verify = lambda *_args: Outcome("ok", "the picture in the window changed", effect=EffectStatus.OBSERVED)  # type: ignore[method-assign]
    return hands


def desktop_display():
    from openskydive.hud import Display

    return Display("acting", "Open Notepad", "Opening Notepad", step=1)


class FakeGuardForApp:
    """The parts of the guard that the app's answering code reads."""

    def __init__(self) -> None:
        self.events: list[tuple[str, float]] = []
        self.last_real_click = approval.RealClick()
        self.prompt_open = False

    def next_event(self, timeout: float = 0.0):
        return self.events.pop(0) if self.events else None

    def set_prompt_open(self, is_open: bool) -> None:
        self.prompt_open = is_open

    def request_stop(self) -> None: ...


class NoHookChain:
    """Stands in for user32 inside the guard's hook callbacks; there is no hook chain in a test."""

    @staticmethod
    def CallNextHookEx(*_args: object) -> int:  # noqa: N802 - Windows name
        return 0


# Where the bar's Yes is on the desktop in the answering tests, in physical pixels.
YES = Rect(1200, 1400, 1292, 1436)


def answering_app() -> tuple[App, _Pending]:
    """Build the app's answering part with a question that was shown two seconds ago and is armed by now."""
    app = object.__new__(App)
    # assignment: stands in for the guard process, which a test must not start.
    app.guard = FakeGuardForApp()  # type: ignore[assignment]
    # Not ready: a talk key event then only records its time and starts no microphone.
    app._ready = False
    app._recording = False
    app._microphone = None
    app._mouth = None
    app._talk_pressed = 0.0
    # assignment: the bar of these tests only needs to be armed; no window is made.
    app.bar = type("Bar", (), {"arm": lambda self, ready: None})()  # type: ignore[assignment]
    # method-assign: the real one reads where Windows shows the bar.
    app._yes_area = lambda: YES  # type: ignore[method-assign]
    pending = _Pending(Question("Click Delete?", "this may not be undone", False))
    pending.shown = time.perf_counter() - 2.0
    app._pending = pending
    return app, pending


def test_every_interface_hears_why_it_waits_and_when_the_wait_is_over(monkeypatch) -> None:
    """The desktop calls ``waiting(why)`` and ``resumed()``; an interface without them would end a task with an error.

    The live evaluation's interface is checked too, because the type checker only covers ``src``.
    """
    evals = Path(__file__).resolve().parents[1] / "evals" / "live_tasks.py"
    spec = importlib.util.spec_from_file_location("live_tasks_for_test", evals)
    assert spec is not None and spec.loader is not None
    live_tasks = importlib.util.module_from_spec(spec)
    # Its dataclasses look their module up while it loads; it is taken out again after the test.
    monkeypatch.setitem(sys.modules, spec.name, live_tasks)
    spec.loader.exec_module(live_tasks)
    for kind in (App, ConsoleInterface, live_tasks.Answering, Asker):
        inspect.signature(kind.waiting).bind(None, WINDOWS_ASKS)
        inspect.signature(kind.resumed).bind(None)


def test_the_fakes_never_reach_the_real_mouse() -> None:
    """A guard for this file: the desktop fakes must replace the hands before anything could be sent."""
    hands = fake_desktop(Policy(""), Asker())
    assert isinstance(hands._inputs, RecordingInputs)
    assert policy.RUN.tier is Tier.RUN
    assert Recent().numbers_shown is False
