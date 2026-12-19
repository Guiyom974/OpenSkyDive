"""Live checks of guard, input and accessibility against a real window on every monitor.

Run with ``uv run pytest -m live``. They move the real mouse; using the mouse meanwhile makes them fail, as it should.
"""

from __future__ import annotations

import ctypes
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openskydive import approval, screens, windows
from openskydive.desktop import Desktop
from openskydive.geometry import Point, Rect
from openskydive.guard import TALK_KEYS, Guard, GuardDead, Interrupted, Stopped
from openskydive.inputs import Inputs, _key, _mouse, cursor
from openskydive.policy import Policy
from openskydive.tools import Call
from openskydive.uia import Uia
from openskydive.win32 import INPUT, user32

pytestmark = pytest.mark.live
PHYSICAL = 0x7E57  # tag that counts as the user's own input in these tests
LAYOUT = screens.read_layout()
SCREENS = [LAYOUT.name_of(m) for m in LAYOUT.monitors]


class Target:
    """Starts the test window and collects what it reports."""

    def __init__(self, rect: Rect, *flags: str) -> None:
        script = Path(__file__).with_name("target_window.py")
        place = [str(v) for v in (rect.left, rect.top, rect.width, rect.height)]
        self.process = subprocess.Popen(
            [sys.executable, str(script), *place, *flags], stdout=subprocess.PIPE, text=True
        )
        self.events: queue.Queue[dict[str, str]] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.hwnd = int(self.wait("ready"))
        windows.focus(self.hwnd)
        time.sleep(0.4)

    def _read(self) -> None:
        assert self.process.stdout
        for line in self.process.stdout:
            self.events.put(json.loads(line))

    def wait(self, event: str, timeout: float = 15.0) -> str:
        """Return the name in the next event of this kind."""
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            try:
                got = self.events.get(timeout=0.1)
            except queue.Empty:
                continue
            if got["event"] == event:
                return got["name"]
        raise AssertionError(f"no {event!r} event within {timeout} s")

    def drain(self) -> list[dict[str, str]]:
        """Return everything reported so far."""
        time.sleep(0.15)
        found = []
        while not self.events.empty():
            found.append(self.events.get())
        return found

    def close(self) -> None:
        self.process.terminate()
        self.process.wait(5)


class FakeInterface:
    """Answers confirmations with a fixed reply and remembers them."""

    def __init__(self, reply: bool = True) -> None:
        self.reply, self.questions, self.annotations = reply, [], []
        self.on_confirm = lambda: None

    def confirm(self, question) -> bool:
        self.questions.append(question)
        self.on_confirm()
        return self.reply

    def highlight(self, rect, *also) -> None:
        pass

    def waiting(self, why: str = "") -> None:
        pass

    def resumed(self) -> None:
        pass

    def annotate(self, rect, style: str, label: str) -> None:
        self.annotations.append((rect, style, label))

    def clear_annotations(self) -> None:
        self.annotations.clear()

    def show_numbers(self, rects) -> None:
        self.annotations = list(rects)

    def point(self, at, hold: float) -> float:
        return 0.0


@pytest.fixture(scope="module")
def guard():
    with Guard(test_tag=PHYSICAL) as running:
        yield running


@pytest.fixture(scope="module")
def uia():
    connected = Uia()
    yield connected
    connected.close()


@pytest.fixture(params=SCREENS)
def target(request):
    work = LAYOUT.find(request.param).work
    running = Target(Rect(work.left + 60, work.top + 60, work.left + 60 + 900, work.top + 60 + 800))
    running.screen = request.param
    yield running
    running.close()


@pytest.fixture
def desk(guard, uia):
    guard.clear_stop()

    def build(said: str = "test", reply: bool = True):
        interface = FakeInterface(reply)
        desktop = Desktop(guard, uia, Policy(said), interface, [])
        # The test window is our child process; only in tests may it be operated.
        desktop._own_pids = frozenset()
        return desktop, interface

    return build


def physical(event: INPUT) -> None:
    """Send an event the guard takes for the user's."""
    if event.type == 1:
        event.ki.dwExtraInfo = PHYSICAL
    else:
        event.mi.dwExtraInfo = PHYSICAL
    user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))


def find(seen, type_: str, name: str):
    match = [e for e in seen.elements if e.type == type_ and e.name == name]
    assert match, f"{type_} {name!r} not in {[e.label() for e in seen.elements]}"
    return match[0]


# --- accuracy on every monitor ----------------------------------------------------------------------------------------


def test_pointer_reaches_exact_pixels_everywhere(guard):
    inputs, since = Inputs(guard), guard.wait_idle(0)
    for monitor in LAYOUT.monitors:
        r = monitor.rect
        inner = [Point(r.left + r.width * a // 7, r.top + r.height * b // 5) for a in range(1, 7) for b in range(1, 5)]
        corners = [Point(r.left, r.top), Point(r.right - 1, r.bottom - 1), Point(r.left, r.bottom - 1)]
        for point in inner + corners:
            inputs.move(point, LAYOUT, since)
            assert cursor() == point


def test_real_clicks_land_on_every_button(target, desk, guard, uia):
    """R4: coordinates, not accessibility actions, so this would catch any scaling or monitor error."""
    desktop, _ = desk()
    seen = desktop.observe("")
    assert seen.active.hwnd == target.hwnd
    assert seen.screen_name(seen.active) == target.screen
    for number in range(1, 13):
        button = find(seen, "Button", f"Button {number}")
        desktop._click_at(button, seen.active, "left", guard.wait_idle(0))
        assert target.wait("click", 3) == f"Button {number}"


def test_click_write_press_through_the_executor(target, desk):
    desktop, interface = desk("click button 3 and night light, row 2, title hello world")
    seen = desktop.observe("")

    def do(tool, **args):
        nonlocal seen
        outcome = desktop.perform(Call(tool, args), seen, "")
        seen = desktop.observe("")
        return outcome

    assert do("click", element=find(seen, "CheckBox", "Night light").id, kind="left").text == "it is now on"
    assert target.wait("check") == "True"
    assert do("click", element=find(seen, "ListItem", "Row 2").id, kind="left").status == "ok"
    assert target.wait("row") == "Row 2"
    do("click", element=find(seen, "ListItem", "Row 3").id, kind="double")
    assert target.wait("row-double") == "Row 3"
    title = do("write", element=find(seen, "Edit", "Title").id, text="hello\nworld", mode="replace")
    assert title.text == 'the field now contains "hello world"'
    more = do("write", element=find(seen, "Edit", "Title").id, text="héllo ✓ 🙂", mode="add")
    assert more.text == 'the field now contains "hello world héllo ✓ 🙂"'
    desktop._uia.focus(find(seen, "Edit", "Title"))
    desktop.perform(Call("press", {"keys": "enter"}), seen, "")
    assert target.wait("enter") == "hello world héllo ✓ 🙂"
    assert interface.questions == []


def test_menu_items_are_seen_and_dangerous_ones_ask(target, desk):
    desktop, interface = desk("open the menu", reply=False)
    seen = desktop.observe("")
    outcome = desktop.perform(Call("click", {"element": find(seen, "Button", "Menu").id, "kind": "left"}), seen, "")
    assert outcome.status in {"ok", "unverified"}
    seen = desktop.observe("")
    delete = find(seen, "MenuItem", "Delete")
    outcome = desktop.perform(Call("click", {"element": delete.id, "kind": "left"}), seen, "")
    assert outcome.status == "declined"
    assert '"Delete"' in interface.questions[-1].text
    assert not [e for e in target.drain() if e["event"] == "menu"]


def test_replacing_a_filled_document_asks_and_password_is_refused(target, desk):
    desktop, interface = desk("write one two", reply=False)
    seen = desktop.observe("")
    notes = next(e for e in seen.elements if e.name == "Notes")
    assert desktop.perform(Call("write", {"element": notes.id, "text": "one", "mode": "add"}), seen, "").status == "ok"
    seen = desktop.observe("")
    notes = next(e for e in seen.elements if e.name == "Notes")
    assert notes.value == "one"
    outcome = desktop.perform(Call("write", {"element": notes.id, "text": "two", "mode": "replace"}), seen, "")
    assert outcome.status == "declined"
    assert len(interface.questions) == 1
    secret = next(e for e in seen.elements if e.name == "Password")
    refused = desktop.perform(Call("write", {"element": secret.id, "text": "x", "mode": "add"}), seen, "")
    assert "password" in refused.text


@pytest.mark.parametrize(("said", "status"), [("click button 5", "unverified"), ("make it bold", "failed")])
def test_nothing_changed_is_never_reported_as_success(target, desk, said, status):
    """A control the user named was used as asked; one the planner picked was probably the wrong one."""
    desktop, _ = desk(said)
    seen = desktop.observe("")
    outcome = desktop.perform(Call("click", {"element": find(seen, "Button", "Button 5").id, "kind": "left"}), seen, "")
    assert target.wait("click", 3) == "Button 5"
    assert outcome.status == status


def test_window_moves_between_screens_and_back(target, desk):
    if len(SCREENS) < 2:
        pytest.skip("needs two monitors")
    other = next(n for n in SCREENS if n != target.screen)
    for destination in (other, target.screen):
        desktop, _ = desk()  # a new task each time: within one task a window moves only once
        seen = desktop.observe("")
        number = [w.hwnd for w in seen.windows].index(target.hwnd) + 1
        outcome = desktop.perform(Call("move_window", {"window": number, "screen": destination}), seen, "")
        assert outcome.text == f"the window is now on {destination}"
        again = desktop.perform(Call("move_window", {"window": number, "screen": destination}), seen, "")
        assert "moved already" in again.text
    desktop, _ = desk()
    user32.ShowWindow(target.hwnd, 3)  # maximise
    time.sleep(0.4)
    seen = desktop.observe("")
    number = [w.hwnd for w in seen.windows].index(target.hwnd) + 1
    assert desktop.perform(Call("move_window", {"window": number, "screen": other}), seen, "").status == "ok"
    assert windows.describe(target.hwnd).maximized


def test_target_replaced_after_approval_is_not_clicked(target, desk):
    """What was approved must be what happens."""
    desktop, interface = desk("test")
    seen = desktop.observe("")
    # The window closes while the question is open.
    interface.on_confirm = target.close
    outcome = desktop.perform(Call("click", {"element": find(seen, "Button", "Button 4").id, "kind": "left"}), seen, "")
    assert interface.questions
    assert outcome.status == "failed"


# --- the user stays in charge -----------------------------------------------------------------------------------------


def test_user_input_stops_typing_quickly(target, desk, guard, uia):
    """R7: at most 200 ms between the user's key press and the last injected character."""
    desktop, _ = desk()
    seen = desktop.observe("")
    uia.focus(next(e for e in seen.elements if e.name == "Notes"))
    inputs, stopped_at = Inputs(guard), 0.0

    def user() -> None:
        time.sleep(0.4)
        nonlocal stopped_at
        stopped_at = time.perf_counter()
        physical(_key(0x27))  # right arrow

    threading.Thread(target=user).start()
    with pytest.raises(Interrupted):
        inputs.type_text("x" * 4000, target.hwnd, guard.wait_idle(0))
    delay = time.perf_counter() - stopped_at
    assert 0 < delay < 0.2
    print(f"stopped typing after {delay * 1000:.0f} ms")


def test_typed_text_arrives_unchanged(target, desk, guard, uia):
    desktop, _ = desk()
    notes = next(e for e in desktop.observe("").elements if e.name == "Notes")
    uia.focus(notes)
    text = "Grüße, 日本語 🙂 and 🚀 done.\nSecond line: <a@b.c> {x} 100% ~`^"
    Inputs(guard).type_text(text, target.hwnd, guard.wait_idle(0))
    time.sleep(0.3)
    assert uia.live(notes).value == text


def test_small_jitter_is_ignored_and_a_real_move_is_not(guard):
    time.sleep(0.4)
    since = time.perf_counter()
    start = cursor()
    for step in (3, -3, 4):
        physical(_mouse(0x1, step, 0))
    time.sleep(0.1)
    guard.check(since)
    for _ in range(4):
        physical(_mouse(0x1, 20, 0))
    time.sleep(0.1)
    with pytest.raises(Interrupted):
        guard.check(since)
    assert cursor() != start


def test_double_escape_stops_and_single_does_not(guard):
    guard.clear_stop()
    physical(_key(0x1B))
    physical(_key(0x1B, flags=2))
    time.sleep(0.8)
    assert not guard.stopped
    for _ in range(2):
        physical(_key(0x1B))
        physical(_key(0x1B, flags=2))
    time.sleep(0.1)
    with pytest.raises(Stopped):
        guard.check_running()
    guard.clear_stop()
    guard.check_running()


def test_injected_keys_count_as_neither_user_nor_approval(guard, target):
    """S3: our own Enter must never be able to approve anything."""
    while guard.next_event():
        pass
    guard.set_prompt_open(True)
    since = guard.wait_idle(0)
    windows.focus(target.hwnd)
    from openskydive.keys import parse

    Inputs(guard).press(parse("enter"), target.hwnd, since)
    guard.check(since)
    time.sleep(0.1)
    assert guard.next_event() is None
    guard.set_prompt_open(False)


def test_talk_key_is_reported_and_hidden_and_pauses_input(guard):
    talk_vk = TALK_KEYS[guard.talk_key]
    while guard.next_event():
        pass
    time.sleep(0.1)
    since = time.perf_counter()
    physical(_key(talk_vk))
    first = guard.next_event(1)
    with pytest.raises(Interrupted):
        guard.check(since)
    released = []
    threading.Timer(0.6, lambda: (physical(_key(talk_vk, flags=2)), released.append(time.perf_counter()))).start()
    resumed = guard.wait_idle(0.1)
    assert released and resumed > released[0]
    second = guard.next_event(1)
    assert (first[0], second[0]) == ("talk_down", "talk_up")
    assert not user32.GetAsyncKeyState(talk_vk) & 0x8000


def test_killed_guard_blocks_all_input():
    second = Guard(test_tag=PHYSICAL).start()
    inputs = Inputs(second)
    second._process.kill()
    second._process.join(3)
    with pytest.raises(GuardDead):
        inputs.move(Point(10, 10), LAYOUT, time.perf_counter())
    second.close()


def test_drag_reaches_target_and_releases_button_on_takeover(target, desk, guard):
    desktop, _ = desk()
    seen = desktop.observe("")
    win_rect = windows.rect_of(target.hwnd)
    start = Point(win_rect.left + 200, win_rect.top + 150)
    end = Point(win_rect.left + 420, win_rect.top + 260)
    since = guard.wait_idle(0)
    Inputs(guard).drag(start, end, seen.layout, since)
    assert abs(cursor().x - end.x) <= 2 and abs(cursor().y - end.y) <= 2
    assert not (user32.GetAsyncKeyState(0x01) & 0x8000)

    # User input mid-drag stops quickly and leaves the left mouse button released.
    stopped_at = 0.0

    def user() -> None:
        time.sleep(0.12)
        nonlocal stopped_at
        stopped_at = time.perf_counter()
        physical(_key(0x27))

    threading.Thread(target=user).start()
    with pytest.raises(Interrupted):
        Inputs(guard).draw_path(
            [start, Point(win_rect.left + 700, win_rect.top + 500)], seen.layout, guard.wait_idle(0)
        )
    delay = time.perf_counter() - stopped_at
    assert 0 < delay < 0.2
    assert not (user32.GetAsyncKeyState(0x01) & 0x8000)


def test_an_injected_click_never_counts_as_a_click_on_yes(guard, target):
    """CR22 item 8: a synthetic click, such as a page or another program could send onto the bar's Yes, never counts.

    The guard must not take it for a real mouse button, so the rule for Yes rejects it even once the question is armed.
    """
    shown = time.perf_counter()
    before = guard.last_real_click
    time.sleep(approval.ARM_S + 0.1)
    since = guard.wait_idle(0)
    spot = windows.rect_of(target.hwnd).center
    Inputs(guard).click(spot, "left", LAYOUT, since)
    time.sleep(0.1)
    assert guard.last_real_click == before
    # Even if Yes were exactly where the injected click went, it would not count.
    yes = Rect(spot.x - 5, spot.y - 5, spot.x + 5, spot.y + 5)
    assert not approval.click_counts(shown, time.perf_counter(), guard.last_real_click, yes)
