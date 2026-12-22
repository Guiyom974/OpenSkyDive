"""The chat window's conversation with the brain, and the window itself, against a pretend Strata server."""

from __future__ import annotations

import json
import sys
import threading
import time

import httpx
import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication

from openskydive import theme
from openskydive.chat import ChatError, chat
from openskydive.hud import Bar
from openskydive.panels import ChatWindow, PauseDialog
from openskydive.talk import CONTINUE_PROMPT, MAX_CONTINUATIONS, MAX_MESSAGE_CHARS, SYSTEM, Conversation, Stopped


def stream(*pieces: str, finish_reason: str | None = None) -> bytes:
    """Return the server-sent events of a reply made of ``pieces``, optionally ending with a ``finish_reason``."""
    events = [{"choices": [{"delta": {"content": piece}}]} for piece in pieces]
    if finish_reason is not None:
        events.append({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
    lines = [f"data: {json.dumps(event)}\n\n" for event in events]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


class Strata:
    """A pretend brain server that answers each request with the next reply and keeps the requests.

    A reply is a tuple of pieces, an HTTP status to fail with, or a dict with ``pieces`` and a ``finish`` reason.
    """

    def __init__(self, *replies: tuple[str, ...] | int | dict) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        if isinstance(reply, int):
            return httpx.Response(reply)
        if isinstance(reply, dict):
            content = stream(*reply["pieces"], finish_reason=reply.get("finish"))
        else:
            content = stream(*reply)
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})

    def client(self) -> httpx.Client:
        return httpx.Client(base_url="http://127.0.0.1:8080", transport=httpx.MockTransport(self))


def test_a_reply_arrives_piece_by_piece_and_the_conversation_goes_on() -> None:
    server = Strata(("Bonjour", " !"), ("Paris.",))
    talk = Conversation(server.client())
    pieces: list[str] = []
    assert talk.send("  Salut  ", pieces.append, threading.Event()) == "Bonjour !"
    assert pieces == ["Bonjour", " !"]
    assert talk.send("Capital of France?", pieces.append, threading.Event()) == "Paris."
    first, second = server.requests
    assert first["messages"][0] == {"role": "system", "content": SYSTEM}
    assert first["messages"][1:] == [{"role": "user", "content": "Salut"}]
    assert first["reasoning_effort"] == "none"
    assert first["stream"] is True
    assert [m["content"] for m in second["messages"][1:]] == ["Salut", "Bonjour !", "Capital of France?"]
    assert [t["role"] for t in talk.turns] == ["user", "assistant", "user", "assistant"]


def test_a_failed_reply_takes_the_message_back_so_it_can_be_sent_again() -> None:
    talk = Conversation(Strata(503).client())
    with pytest.raises(ChatError):
        talk.send("hello", lambda _p: None, threading.Event())
    assert talk.turns == ()


def test_a_stop_before_any_text_takes_the_message_back() -> None:
    server = Strata(("never shown",))
    talk = Conversation(server.client())
    stop = threading.Event()
    stop.set()
    with pytest.raises(Stopped):
        talk.send("hello", lambda _p: None, stop)
    assert talk.turns == ()
    assert server.requests == []


def test_a_stopped_reply_is_kept_as_far_as_it_got() -> None:
    talk = Conversation(Strata(("One", " two", " three")).client())
    stop = threading.Event()

    def piece(part: str) -> None:
        if part == " two":
            stop.set()

    assert talk.send("count", piece, stop) == "One two"
    assert talk.turns[-1] == {"role": "assistant", "content": "One two"}


@pytest.mark.parametrize("text", ["", "   \n ", "x" * (MAX_MESSAGE_CHARS + 1)])
def test_an_empty_or_huge_message_is_refused_before_anything_is_sent(text: str) -> None:
    server = Strata(("unused",))
    talk = Conversation(server.client())
    with pytest.raises(ValueError):
        talk.send(text, lambda _p: None, threading.Event())
    assert server.requests == [] and talk.turns == ()


def test_old_turns_are_left_out_when_the_history_grows_too_long() -> None:
    server = Strata(("a" * 40,), ("b" * 40,), ("ok",))
    talk = Conversation(server.client(), budget_chars=100)
    for text in ("first " * 5, "second " * 5, "third"):
        talk.send(text, lambda _p: None, threading.Event())
    sent = server.requests[-1]["messages"]
    assert sent[0]["role"] == "system"
    assert sent[1]["role"] == "user"
    assert sent[-1]["content"] == "third"
    assert all("first" not in m["content"] for m in sent)
    assert len(talk.turns) == 6


def test_clearing_forgets_the_conversation() -> None:
    talk = Conversation(Strata(("hi",)).client())
    talk.send("hello", lambda _p: None, threading.Event())
    talk.clear()
    assert talk.turns == ()


def test_chat_passes_each_piece_on_as_it_arrives() -> None:
    seen: list[str] = []
    assert (
        chat(
            Strata(
                ("a", "", "b"),
            ).client(),
            {"messages": []},
            on_piece=seen.append,
        )
        == "ab"
    )
    assert seen == ["a", "b"]


# --- long answers (CR35) ---------------------------------------------------------------------------------------------


def test_chat_hands_the_finish_reason_to_the_caller() -> None:
    seen: list[str] = []
    assert chat(Strata({"pieces": ("a",), "finish": "length"}).client(), {"messages": []}, on_finish=seen.append) == "a"
    assert seen == ["length"]


def test_a_cut_off_answer_is_continued_where_it_stopped() -> None:
    server = Strata(
        {"pieces": ("The first half ", "of the answer."), "finish": "length"},
        {"pieces": (" The second half.",), "finish": "stop"},
    )
    talk = Conversation(server.client())
    pieces: list[str] = []
    reply = talk.send("explain", pieces.append, threading.Event())
    assert reply == "The first half of the answer. The second half."
    assert pieces == ["The first half ", "of the answer.", " The second half."]
    first, second = server.requests
    assert first["messages"] == [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "explain"},
    ]
    assert second["messages"] == [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "explain"},
        {"role": "assistant", "content": "The first half of the answer."},
        {"role": "user", "content": CONTINUE_PROMPT},
    ]
    assert talk.turns == (
        {"role": "user", "content": "explain"},
        {"role": "assistant", "content": "The first half of the answer. The second half."},
    )


def test_a_complete_answer_is_not_continued() -> None:
    server = Strata({"pieces": ("Short.",), "finish": "stop"}, ("unused",))
    talk = Conversation(server.client())
    assert talk.send("hi", lambda _p: None, threading.Event()) == "Short."
    assert len(server.requests) == 1


def test_a_model_that_never_stops_is_continued_a_bounded_number_of_times() -> None:
    server = Strata(*({"pieces": ("more ",), "finish": "length"} for _ in range(MAX_CONTINUATIONS + 5)))
    talk = Conversation(server.client())
    reply = talk.send("count", lambda _p: None, threading.Event())
    assert len(server.requests) == 1 + MAX_CONTINUATIONS
    assert reply == "more " * (1 + MAX_CONTINUATIONS)


def test_a_stop_during_a_continuation_keeps_what_was_shown() -> None:
    server = Strata(
        {"pieces": ("First.",), "finish": "length"},
        {"pieces": (" Second", " third."), "finish": "stop"},
    )
    talk = Conversation(server.client())
    stop = threading.Event()

    def piece(part: str) -> None:
        if part == " Second":
            stop.set()

    assert talk.send("count", piece, stop) == "First. Second"
    assert talk.turns[-1] == {"role": "assistant", "content": "First. Second"}


def test_a_failed_continuation_keeps_the_part_already_shown() -> None:
    server = Strata(
        {"pieces": ("First part.",), "finish": "length"},
        503,
    )
    talk = Conversation(server.client())
    assert talk.send("explain", lambda _p: None, threading.Event()) == "First part."
    assert talk.turns[-1] == {"role": "assistant", "content": "First part."}


# --- the windows ---------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def qt() -> QApplication:
    return QApplication.instance() or QApplication([])  # type: ignore[return-value]


def wait_until(qt: QApplication, done, seconds: float = 5.0) -> None:
    ends = time.monotonic() + seconds
    while not done() and time.monotonic() < ends:
        qt.processEvents()
        time.sleep(0.01)
    assert done()


def test_the_pause_box_takes_hours_minutes_and_seconds(qt: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    # Qt only prints what a slot raises, so a failing slot is caught here.
    raised: list[object] = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: raised.append(exc))
    dialog = PauseDialog(theme.DAY)
    assert raised == []
    assert dialog.duration() == 15 * 60
    dialog.hours.setValue(1)
    dialog.minutes.setValue(2)
    dialog.seconds.setValue(3)
    assert dialog.duration() == 3723
    assert dialog.start.isEnabled()
    dialog.hours.setValue(0)
    dialog.minutes.setValue(0)
    dialog.seconds.setValue(0)
    assert dialog.duration() == 0
    assert not dialog.start.isEnabled()
    # The boxes themselves keep values in range.
    dialog.hours.setValue(99)
    assert dialog.hours.value() == 23
    assert raised == []


def test_the_chat_window_shows_the_reply_as_plain_text(qt: QApplication) -> None:
    window = ChatWindow(theme.NIGHT, Conversation(Strata(("<b>not bold</b>", " done")).client()), "swift")
    try:
        window.field.setPlainText("hello <i>there</i>")
        window._send()
        assert not window.send_button.isEnabled() and window.stop_button.isEnabled()
        wait_until(qt, lambda: window.send_button.isEnabled())
        text = window.transcript.toPlainText()
        assert "hello <i>there</i>" in text
        assert "<b>not bold</b> done" in text
        assert window.transcript.toHtml().count("<b>") == 0
        assert window.status.text() == ""
        assert window.field.toPlainText() == ""
    finally:
        window.close_for_good()


def test_when_the_brain_is_down_the_message_comes_back_to_the_field(qt: QApplication) -> None:
    window = ChatWindow(theme.DAY, Conversation(Strata(500).client()), "swift")
    try:
        window.field.setPlainText("are you there?")
        window._send()
        wait_until(qt, lambda: window.send_button.isEnabled())
        assert "did not answer" in window.status.text()
        assert window.field.toPlainText() == "are you there?"
    finally:
        window.close_for_good()


def test_closing_the_chat_window_only_hides_it(qt: QApplication) -> None:
    window = ChatWindow(theme.DAY, Conversation(Strata(("after hide",)).client()), "swift")
    try:
        window.bring()
        assert window.isVisible()
        window.close()
        assert not window.isVisible()
        window.bring()
        assert window.isVisible()
        window.hide_button.click()
        assert not window.isVisible()
        window.bring()
        assert window.isVisible()
        window.field.setPlainText("still here")
        window.send_button.click()
        wait_until(qt, lambda: window.send_button.isEnabled())
        assert "after hide" in window.transcript.toPlainText()
    finally:
        window.close_for_good()


def test_a_right_click_on_the_bar_asks_for_the_menu(qt: QApplication) -> None:
    bar = Bar(theme.DAY)
    asked: list[QPoint] = []
    bar.menu_wanted.connect(asked.append)
    bar.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(5, 5), QPoint(105, 205)))
    assert asked == [QPoint(105, 205)]
