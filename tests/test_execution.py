"""Round 3, R06: one driver of the desktop at a time, and nothing acts while the owner has a step to check.

Fakes only; threads are synchronised with events, and waiting uses a pretend clock where time matters.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from conftest import element, window
from openskydive import mcp_host
from openskydive.agent import Result
from openskydive.app import App, _AgentStation
from openskydive.config import Config
from openskydive.desktop import EffectStatus, Outcome
from openskydive.execution import DesktopBusy, ExecutionLease, ReviewRequired, says_checked
from openskydive.guard import Stopped
from openskydive.lookout import ActionWish, Lookout
from openskydive.session import QueuedRequest, Session
from openskydive.waiver import Waiver
from test_work_request import _idle_app, _requests

WHAT = 'I clicked "Save" but could not see whether it worked'


def _reviewed(source: str = "owner") -> ExecutionLease:
    """Return a lease whose last driver left a step to check."""
    lease = ExecutionLease()
    with lease.enter(source) as driver:
        lease.ask_for_review(driver, WHAT)
    return lease


# --- the lease -------------------------------------------------------------------------------------------------------


def test_the_desktop_has_one_driver_and_is_free_again_after_an_error() -> None:
    lease = ExecutionLease()
    with pytest.raises(ValueError, match="broken"), lease.enter("owner") as driver:
        assert lease.active is driver and driver.source == "owner"
        with pytest.raises(DesktopBusy), lease.enter("watch"):
            pytest.fail("two drivers at once")
        assert lease.active is driver, "the one that was refused must not free the desktop"
        raise ValueError("broken")
    assert lease.active is None


def test_only_one_of_many_threads_drives_at_a_time() -> None:
    lease, inside, most, lock = ExecutionLease(), [0], [0], threading.Lock()

    def drive() -> None:
        for _ in range(20):
            with lease.enter("owner", wait_s=30):
                with lock:
                    inside[0] += 1
                    most[0] = max(most[0], inside[0])
                with lock:
                    inside[0] -= 1

    threads = [threading.Thread(target=drive) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert most[0] == 1 and lease.active is None


def test_a_task_waits_for_the_driver_before_it_but_not_for_ever() -> None:
    now = [0.0]
    lease = ExecutionLease(clock=lambda: now[0])

    def later() -> None:
        now[0] += 4.0

    with lease.enter("watch"), pytest.raises(DesktopBusy), lease.enter("owner", wait_s=10, check=later):
        pytest.fail("the watch still works")
    assert now[0] >= 10.0

    free, entered = threading.Event(), threading.Event()

    def watch() -> None:
        with lease.enter("watch"):
            entered.set()
            free.wait(10)

    thread = threading.Thread(target=watch)
    thread.start()
    assert entered.wait(10)
    with lease.enter("owner", wait_s=1000, check=free.set) as driver:
        assert lease.active is driver
    thread.join(10)


def test_a_stop_ends_the_wait() -> None:
    lease = ExecutionLease()

    def stopped() -> None:
        raise Stopped("stopped")

    with lease.enter("watch") as driver:
        with pytest.raises(Stopped), lease.enter("owner", wait_s=1000, check=stopped):
            pytest.fail("it was stopped")
        assert lease.active is driver


# --- the review ------------------------------------------------------------------------------------------------------


def test_nothing_starts_before_the_owner_checked_the_step() -> None:
    lease = _reviewed()
    review = lease.review
    assert review is not None and review.source == "owner" and lease.active is None
    for source in ("owner", "watch", "mcp:Codex"):
        with pytest.raises(ReviewRequired, match="I checked it"), lease.enter(source, wait_s=1000):
            pytest.fail("a step waits to be checked")
    assert lease.acknowledge(review) and lease.review is None
    with lease.enter("owner"):
        pass


def test_only_the_review_that_was_seen_can_be_ended() -> None:
    lease = _reviewed()
    old = lease.review
    assert old is not None and lease.acknowledge(old)
    with lease.enter("owner") as driver:
        new = lease.ask_for_review(driver, WHAT)
        assert lease.ask_for_review(driver, "another step") is new, "the first unchecked step stays"
    assert not lease.acknowledge(old) and lease.review is new


def test_only_the_driver_can_ask_for_a_review() -> None:
    lease = ExecutionLease()
    with lease.enter("owner") as before:
        pass
    with lease.enter("owner"), pytest.raises(DesktopBusy):
        lease.ask_for_review(before, WHAT)
    assert lease.review is None


@pytest.mark.parametrize(
    "text",
    [
        "I checked it",
        "I checked it.",
        "i've checked",
        "Okay, I have just checked that",
        "J\u2019ai vérifié",
        "oui, j'ai vérifié ça",
        "je l'ai contrôlé",
        "I verified the last step",
    ],
)
def test_the_owner_says_that_they_checked(text: str) -> None:
    assert says_checked(text)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "check it",
        "I checked it and now send it",
        "I have not checked it",
        "did I check it",
        "je n'ai pas vérifié",
        "yes",
    ],
)
def test_other_words_do_not_end_a_review(text: str) -> None:
    assert not says_checked(text)


# --- the session -----------------------------------------------------------------------------------------------------


def _session(check=lambda: None) -> Session:
    session = object.__new__(Session)
    session.config, session.waiver, session.scope, session.mode = Config(), Waiver(), None, "act"
    session.guard = SimpleNamespace(clear_stop=lambda *_a: None, check_running=check)  # type: ignore[assignment]
    return session


def test_a_task_holds_the_desktop_and_gives_it_back(monkeypatch: pytest.MonkeyPatch) -> None:
    session, seen = _session(), []

    def body(*_args: object) -> Result:
        driver = session.execution.active
        seen.append(driver.source if driver else None)
        return Result("done", "Done.")

    monkeypatch.setattr(session, "_run_task_body", body)
    session.run_task("x", None)  # type: ignore[arg-type]
    session.run_task("x", None, origin="remote:phone")  # type: ignore[arg-type]
    assert seen == ["owner", "remote:phone"] and session.execution.active is None


def test_a_task_does_not_start_while_a_step_waits_to_be_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session()
    session.execution = _reviewed()
    monkeypatch.setattr(session, "_run_task_body", lambda *_a: pytest.fail("it must not start"))
    for origin in ("", "remote:phone"):
        # A phone that says "I checked it" is an ordinary request of the phone: it ends no review.
        result = session.run_task("I checked it", None, origin=origin)  # type: ignore[arg-type]
        assert result.end == "fail" and result.message == f"{WHAT}. Please check it, then say: I checked it."
    assert session.execution.review is not None


def test_a_stop_while_a_task_waits_for_the_desktop_ends_it(monkeypatch: pytest.MonkeyPatch) -> None:
    def stopped() -> None:
        raise Stopped("stopped")

    session = _session(stopped)
    monkeypatch.setattr(session, "_run_task_body", lambda *_a: pytest.fail("it must not start"))
    with session.execution.enter("watch"):
        assert session.run_task("x", None).end == "stopped"  # type: ignore[arg-type]


def test_an_agent_holds_the_desktop_only_while_it_acts(monkeypatch: pytest.MonkeyPatch) -> None:
    session, seen = _session(), []

    def call(*_args: object) -> str:
        driver = session.execution.active
        seen.append(driver.source if driver else None)
        return "ok"

    monkeypatch.setattr(session, "_agent_act", call)
    monkeypatch.setattr(session, "_agent_task", call)
    nothing = lambda _text: None  # noqa: E731 - a stand-in for two callbacks
    session.agent_act("Codex", "click", {}, None, nothing, nothing)  # type: ignore[arg-type]
    session.agent_task("Codex", "goal", None, nothing, nothing)  # type: ignore[arg-type]
    assert seen == ["mcp:Codex", "mcp:Codex"] and session.execution.active is None
    session.execution = _reviewed()
    for start in (
        lambda: session.agent_act("Codex", "click", {}, None, nothing, nothing),  # type: ignore[arg-type]
        lambda: session.agent_task("Codex", "goal", None, nothing, nothing),  # type: ignore[arg-type]
    ):
        with pytest.raises(mcp_host.AgentError, match="only they can confirm it"):
            start()
    assert len(seen) == 2


def test_a_watch_skips_its_turn_while_a_task_works_and_goes_on_afterwards(monkeypatch: pytest.MonkeyPatch) -> None:
    session, clicked = _session(), []
    button = element("Button", "Skip ad", id=1, hwnd=7)
    page = window("Video - Chrome", "chrome.exe", hwnd=7)

    def click(*_args: object) -> Outcome:
        driver = session.execution.active
        clicked.append(driver.source if driver else None)
        return Outcome("ok", "clicked", effect=EffectStatus.OBSERVED)

    monkeypatch.setattr(session, "_click_watched", click)
    told: list[str] = []
    watcher = Lookout(
        read=lambda _h: "",
        exists=lambda _h: True,
        tell=told.append,
        find_control=lambda _h, _n: button,
        act_on_control=session._act_watch_control,
        check_ordinary=lambda _e, _w, _s, _c: (True, ""),
        describe_window=lambda _h: page,
        action_cooldown_s=0.0,
    )
    monkeypatch.setattr(watcher, "_ensure_thread", lambda: None)
    assert watcher.add_action(ActionWish("Skip ad", 60.0, 2), 7, "skip ad", window=page)[0]
    (watch,) = watcher._action_watches
    with session.execution.enter("owner"):
        assert watcher._look_action(watch) is None
    session.execution = _reviewed()
    assert watcher._look_action(watch) is None
    assert clicked == [] and watch.acted == 0, "a skipped turn is no click, and the watch goes on"
    session.execution = ExecutionLease()
    assert watcher._look_action(watch) is None
    assert clicked == ["watch"] and watch.acted == 1


# --- the app ---------------------------------------------------------------------------------------------------------


def _reviewing_app():
    """Return an idle app with a step to check, what it submitted, and the notices it showed."""
    app, _stops, submitted, _shown = _idle_app()
    notices: list[str] = []
    app.session.execution = _reviewed()
    app._mode_notice = notices.append  # type: ignore[method-assign]
    return app, submitted, notices


def test_the_owners_words_end_the_review_and_start_nothing() -> None:
    app, submitted, notices = _reviewing_app()
    app._request("I checked it")
    assert app._review() is None and submitted == []
    assert notices == ["Okay. Tell me what to do next."]
    app._request("open the budget")
    assert [r.goal for r in _requests(submitted)] == ["open the budget"]


def test_the_owner_can_say_it_in_french() -> None:
    app, submitted, notices = _reviewing_app()
    app._request("j'ai vérifié")
    assert app._review() is None and submitted == [] and len(notices) == 1


def test_without_a_review_the_words_are_an_ordinary_request() -> None:
    app, submitted, notices = _reviewing_app()
    assert app._checked()
    assert not app._checked()
    app._request("I checked it")
    assert [r.goal for r in _requests(submitted)] == ["I checked it"] and len(notices) == 1


def test_what_waits_in_the_queue_does_not_start_after_a_step_that_must_be_checked() -> None:
    app, submitted, _notices = _reviewing_app()
    lease, app.session.execution = app.session.execution, ExecutionLease()
    app._request("open the budget")
    (request,) = _requests(submitted)
    app.session.queue.add(QueuedRequest("send it", "send it", ""))
    app.session.execution = lease
    app._finished(request, Result("fail", "I could not see whether it worked."))
    assert len(submitted) == 1 and [item.text for item in app.session.queue.items] == ["send it"]


def test_agents_wait_for_the_review() -> None:
    app = object.__new__(App)
    app._ready, app._closing, app._running, app._pending = True, False, 0, None
    app.session = SimpleNamespace(macro_running=False, macros=None, execution=_reviewed())  # type: ignore[assignment]
    assert _AgentStation(app).busy() == mcp_host.REVIEW_OPEN
    app.session.execution = ExecutionLease()
    assert _AgentStation(app).busy() == ""


def test_the_menu_offers_the_check_only_while_one_is_open() -> None:
    from PySide6.QtWidgets import QApplication, QMenu

    QApplication.instance() or QApplication([])
    app = object.__new__(App)
    app.config, app._language = Config(), ""
    notices: list[str] = []
    app.session = SimpleNamespace(mode="act", scope=None, waiver=Waiver(), execution=_reviewed())  # type: ignore[assignment]
    app._mode_notice = notices.append  # type: ignore[method-assign]
    menu = QMenu()
    app._add_menu_entries(menu)
    entry = next(a for a in menu.actions() if a.objectName() == "checked")
    assert entry.isVisible() and entry.text() == "I checked the last step"
    entry.trigger()
    app._word_menu_entries(menu)
    assert not entry.isVisible() and notices == ["Okay. Tell me what to do next."]
