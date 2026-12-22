"""Live checks of the whole app: talk key, speech, planning, bar and confirmations, on the real desktop.

Run with ``uv run pytest -m live tests/test_live_app.py``. Only two things are replaced: the microphone, which delivers
synthetic speech, and the loudspeaker, which stays silent and notes what it would have played.
"""

from __future__ import annotations

import sys
import threading
import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from openskydive import app as app_module
from openskydive import screens, windows
from openskydive.audio import RATE, Loudspeaker
from openskydive.config import Config
from openskydive.desktop import Question
from openskydive.geometry import Point, Rect
from openskydive.guard import TALK_KEYS, Guard
from openskydive.inputs import _key
from openskydive.win32 import KEYEVENTF_KEYUP
from test_live_control import PHYSICAL, Target, physical

pytestmark = [pytest.mark.live, pytest.mark.models, pytest.mark.timeout(180)]
TALK_VK, ENTER, ESC = TALK_KEYS[Config().talk_key], 0x0D, 0x1B


class SyntheticMicrophone:
    """Hears whatever a test lets the voice model say."""

    said = ""
    mouth = None
    level = 0.4

    def __init__(self, _name: str = "") -> None:
        self.running = False

    def prepare(self) -> None:
        pass

    def start(self) -> None:
        self.running = True

    def stop(self) -> np.ndarray:
        assert self.running
        self.running = False
        if not self.said:
            return np.zeros(RATE, np.float32)
        samples, rate = self.mouth.make(self.said)
        times = np.arange(0, len(samples) / rate, 1 / RATE)
        return np.interp(times, np.arange(len(samples)) / rate, samples).astype(np.float32)

    def close(self) -> None:
        pass


class Driver:
    """Presses keys and lets the interface run in between."""

    def __init__(self, app: app_module.App, qt: QApplication) -> None:
        self.app, self.qt = app, qt
        self.spoken: list[float] = []

    def spin(self, seconds: float) -> None:
        self.until(lambda: False, seconds, must=False)

    def until(self, condition, timeout: float = 20.0, must: bool = True) -> float:
        started = time.perf_counter()
        while time.perf_counter() - started < timeout:
            self.qt.processEvents()
            if condition():
                return time.perf_counter() - started
            time.sleep(0.004)
        assert not must, f"nothing happened within {timeout} s; the bar shows {self.app._display}"
        return timeout

    def talk(self, text: str, hold: float = 0.45) -> None:
        SyntheticMicrophone.said = text
        press(TALK_VK, down=True)
        self.spin(hold)
        press(TALK_VK, down=False)

    def ask(self, text: str, timeout: float = 60.0) -> tuple[str, str, float]:
        """Speak a request and return how it ended, the answer, and the seconds since the key was released."""
        self.talk(text)
        self.until(lambda: self.app._running > 0)
        took = self.until(lambda: self.app._running == 0, timeout)
        return self.app._display.mode, self.app._display.title, took

    def confirm(self, strict: bool = False, target: Rect | None = None) -> list[bool]:
        """Ask for a confirmation the way the agent does, from another thread; the answer is appended to the list."""
        answers: list[bool] = []
        question = Question('Delete "test.txt"?', "deleting cannot be undone", strict, target)
        threading.Thread(target=lambda: answers.append(self.app._agreed(question)), daemon=True).start()
        self.until(lambda: self.app._pending is not None)
        return answers


def press(vk: int, *, down: bool) -> None:
    """Move a key the way the user would; the guard takes the tag for a real keyboard."""
    physical(_key(vk, flags=0 if down else KEYEVENTF_KEYUP))


def tap(vk: int) -> None:
    press(vk, down=True)
    press(vk, down=False)


@pytest.fixture(scope="module")
def driver():
    patch = pytest.MonkeyPatch()
    patch.setattr(app_module, "Microphone", SyntheticMicrophone)
    patch.setattr(app_module, "CONFIRM_S", 6.0)
    qt = QApplication.instance() or QApplication(sys.argv[:1])
    qt.setQuitOnLastWindowClosed(False)
    with Guard(test_tag=PHYSICAL) as guard:
        app = app_module.App(Config(), guard, qt)
        running = Driver(app, qt)
        patch.setattr(Loudspeaker, "play", lambda _self, samples, rate, _w: running.spoken.append(len(samples) / rate))
        running.until(lambda: app._ready or app._display.mode == "failed", 90)
        assert app._ready, app._display
        SyntheticMicrophone.mouth = app._mouth
        yield running
        app.close()
    patch.undo()


@pytest.fixture
def target():
    work = screens.read_layout().main.work
    running = Target(Rect(work.left + 300, work.top + 100, work.left + 1200, work.top + 900))
    yield running
    running.close()


def test_the_bar_does_not_take_the_keyboard_and_is_not_captured(driver, target) -> None:
    layout = screens.read_layout()
    driver.app.bar.hide()
    driver.spin(0.4)
    windows.focus(target.hwnd)
    driver.app._show(app_module.Display("acting", "Testing", "A line of text", step=3))
    driver.spin(0.4)
    assert windows.foreground() == target.hwnd
    bar = windows.rect_of(int(driver.app.bar.winId()))
    assert bar.width > 300
    assert layout.main.work.intersect(bar) == bar
    # The middle of the strap has one flat colour on screen, which a capture must not contain.
    strap = driver.app.bar.palette_.strap
    shot = np.asarray(screens.capture(bar))
    wanted = [int(strap[i : i + 2], 16) for i in (1, 3, 5)]
    assert (np.abs(shot.astype(int) - wanted).max(axis=2) <= 2).mean() < 0.3


def test_a_spoken_question_is_answered(driver) -> None:
    driver.spoken.clear()
    mode, answer, took = driver.ask("What is the capital of Australia?")
    print(f"\n{took:.2f} s: {answer}")
    assert (mode, "Canberra" in answer) == ("done", True)
    driver.until(lambda: driver.spoken)


def test_a_spoken_request_operates_an_app(driver, target) -> None:
    mode, answer, took = driver.ask("Click button number three.")
    print(f"\n{took:.2f} s: {answer}")
    assert target.wait("click", 2) == "Button 3"
    assert mode == "done"


def test_silence_is_not_a_request(driver) -> None:
    driver.talk("")
    driver.until(lambda: "did not hear" in driver.app._display.title)
    assert driver.app._running == 0


def test_tapping_opens_the_box_and_returns_the_keyboard(driver, target) -> None:
    driver.talk("ignored", hold=0.05)
    driver.until(lambda: driver.app.box.isVisible() and driver.app.box.isActiveWindow())
    assert driver.app.box.field.hasFocus()
    for vk in (0x48, 0x49):
        tap(vk)
    driver.until(lambda: driver.app.box.field.text() == "hi", 3)
    tap(ESC)
    driver.until(lambda: not driver.app.box.isVisible())
    driver.until(lambda: windows.foreground() == target.hwnd, 3)
    assert driver.app._running == 0


def test_a_second_request_queues_and_a_correction_replaces(driver, target) -> None:
    driver.talk("Write a very long poem about the sea into the notes field.")
    driver.until(lambda: driver.app._running == 1)
    driver.spin(0.8)
    driver.talk("Actually, what is two plus two?")
    driver.until(lambda: driver.app._running == 2, 8)
    driver.until(lambda: driver.app._running == 0, 40)
    assert any(answer in driver.app._display.title.casefold() for answer in ("4", "four"))


def test_esc_twice_stops(driver, target) -> None:
    driver.talk("Write a very long poem about the sea into the notes field.")
    driver.until(lambda: driver.app._running == 1)
    driver.spin(2.0)
    tap(ESC)
    driver.spin(0.1)
    tap(ESC)
    took = driver.until(lambda: driver.app._running == 0, 5)
    print(f"\nstopped after {took * 1000:.0f} ms")
    assert took < 1
    assert driver.app._display.mode == "stopped"


def test_a_spoken_yes_allows_a_normal_question(driver) -> None:
    answers = driver.confirm()
    driver.spin(0.8)
    driver.talk("Yes, please.")
    driver.until(lambda: answers)
    assert answers == [True]


def test_a_spoken_yes_is_not_enough_for_a_strict_question(driver) -> None:
    answers = driver.confirm(strict=True)
    driver.spin(0.8)
    driver.talk("Yes.")
    driver.spin(1.5)
    assert answers == []
    press(TALK_VK, down=True)
    driver.spin(0.1)
    tap(ENTER)
    driver.spin(0.1)
    press(TALK_VK, down=False)
    driver.until(lambda: answers)
    assert answers == [True]


def test_a_spoken_no_and_silence_both_mean_no(driver) -> None:
    answers = driver.confirm()
    driver.spin(0.8)
    driver.talk("No, don't do that.")
    driver.until(lambda: answers, 4)
    silent = driver.confirm()
    driver.until(lambda: silent, 8)
    assert (answers, silent) == ([False], [False])


def test_a_programmed_click_on_yes_does_not_count(driver) -> None:
    answers = driver.confirm()
    driver.spin(0.9)
    driver.app.bar.yes.click()
    driver.spin(0.2)
    assert answers == []
    driver.app.bar.no.click()
    driver.until(lambda: answers)
    assert answers == [False]


def test_the_bar_moves_away_from_the_target(driver) -> None:
    driver.app._show(app_module.Display("acting", "Testing"))
    driver.spin(0.2)
    below = windows.rect_of(int(driver.app.bar.winId()))
    spot = Rect(below.left + 40, below.top + 10, below.left + 140, below.top + 50)
    done = threading.Event()
    threading.Thread(target=lambda: (driver.app.highlight(spot), done.set()), daemon=True).start()
    driver.until(done.is_set)
    driver.spin(0.2)
    above = windows.rect_of(int(driver.app.bar.winId()))
    assert above.bottom < below.top
    # The frame around the target lets clicks through.
    outline = int(driver.app.outline.winId())
    assert driver.app.outline.isVisible()
    assert windows.root_at(Point(spot.left + 1, spot.top + 1)) != outline
    driver.app._target = None
