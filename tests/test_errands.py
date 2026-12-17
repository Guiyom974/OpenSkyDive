"""Tests for errands.py: which requests are split, how a plan is checked, and how mails and texts are put together.

The model is replaced by a fake ``chat`` or by overriding ``Writer._json``; nothing here needs a model server.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from openskydive import chat as chat_module
from openskydive import errands
from openskydive.chat import ChatError
from openskydive.errands import (
    MAX_ERRANDS,
    MAX_HEADLINES,
    MAX_SUBJECT,
    Errand,
    ErrandError,
    Note,
    Writer,
    in_user_words,
    may_have_parts,
)
from openskydive.pages import Headline


def planned(reply: Any, helpers: tuple[str, ...] = ()) -> Writer:
    """Return a writer whose model always gives ``reply`` as its JSON answer."""

    class Fake(Writer):
        def _json(self, system: str, user: str, max_tokens: int, properties: dict[str, Any]) -> dict[str, Any]:
            return reply

    return Fake(httpx.Client(), helpers=helpers)


@pytest.mark.parametrize(
    "request_text",
    [
        "check the news about the elections and draft an e-mail to Marek",
        "look it up on wikipedia",
        "write a poem about the sea",
        "summarize this page",
        "open paint, then draw a house",
    ],
)
def test_requests_with_several_parts_are_split(request_text: str) -> None:
    assert may_have_parts(request_text)


@pytest.mark.parametrize("request_text", ["scroll down", "open the calculator", "click save", ""])
def test_everyday_commands_skip_the_extra_question(request_text: str) -> None:
    assert not may_have_parts(request_text)


def test_a_valid_plan_becomes_errands() -> None:
    reply = {
        "steps": [
            {"do": "read", "site": "google news", "about": "elections"},
            {"do": "mail", "to": "Marek", "about": "the elections"},
        ]
    }
    assert planned(reply).split("news about the elections, then a mail to Marek") == [
        Errand("read", {"site": "google news", "about": "elections"}),
        Errand("mail", {"to": "Marek", "about": "the elections"}),
    ]


@pytest.mark.parametrize(
    "reply",
    [
        {"steps": [{"do": "format_disk", "goal": "c"}]},
        {"steps": [{"do": "note", "about": "x", "extra": "y"}]},
        {"steps": [{"do": "note"}]},
        {"steps": [{"do": "note", "about": 5}]},
        {"steps": []},
        {"steps": "read the news"},
        {"steps": [{"do": "note", "about": "x"}] * (MAX_ERRANDS + 1)},
        {},
    ],
)
def test_an_unusable_plan_is_refused(reply: dict[str, Any]) -> None:
    with pytest.raises(ErrandError):
        planned(reply).split("write a note")


def test_asking_another_model_needs_it_to_be_switched_on() -> None:
    reply = {"steps": [{"do": "ask", "helper": "mimo", "question": "what is 2+2"}]}
    with pytest.raises(ErrandError):
        planned(reply).split("ask mimo what is 2+2")
    assert planned(reply, helpers=("mimo",)).split("ask mimo what is 2+2") == [
        Errand("ask", {"helper": "mimo", "question": "what is 2+2"})
    ]


def test_running_code_after_a_coding_step_is_dropped() -> None:
    reply = {"steps": [{"do": "code", "task": "a snake game"}, {"do": "computer", "goal": "then run the game"}]}
    assert planned(reply).split("write a snake game and run it") == [Errand("code", {"task": "a snake game"})]


def test_a_text_for_a_field_on_screen_is_typed_not_noted() -> None:
    request = "write a short thank-you text in the comment box"
    reply = {"steps": [{"do": "note", "about": "thank-you text"}]}
    assert planned(reply).split(request) == [Errand("computer", {"goal": request})]


def test_the_mail_copies_headlines_by_code_and_ignores_bad_numbers() -> None:
    news = Note("google news", "", (Headline("Vote count ends", "Daily", "2 h"), Headline("Turnout high", "Post")))
    reply = {
        "subject": "  News   about\nthe vote ",
        "greeting": "Hi Marek,",
        "text": "Here is the news.",
        "items": [2, 2, 1, 9, 0],
        "closing": "Best",
    }
    writer = planned(reply)
    writer._name = "Sam"  # the signature the user set
    mail = writer.mail("mail Marek the news", "Marek", "the vote", [news])
    assert mail.subject == "News about the vote"
    assert mail.body == (
        "Hi Marek,\n\nHere is the news.\n\n- Turnout high (Post)\n- Vote count ends (Daily, 2 h)\n\nBest\nSam"
    )


def test_a_long_subject_is_cut() -> None:
    reply = {"subject": "x" * 300, "greeting": "Hi,", "text": "t", "items": [], "closing": ""}
    assert len(planned(reply).mail("r", "", "a", []).subject) == MAX_SUBJECT


@pytest.mark.parametrize(
    "reply",
    [{"subject": "s"}, {"subject": "s", "greeting": "g", "text": "t", "closing": "c", "items": ["one"]}],
)
def test_an_incomplete_mail_is_refused(reply: dict[str, Any]) -> None:
    with pytest.raises(ErrandError):
        planned(reply).mail("r", "", "a", [])


def test_the_request_to_the_model_has_no_thinking_and_a_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def fake_chat(client: httpx.Client, body: dict[str, Any], check: Any) -> str:
        sent.append(body)
        return '{"steps": [{"do": "note", "about": "a poem"}]}'

    monkeypatch.setattr(chat_module, "chat", fake_chat)
    Writer(httpx.Client(), slot=2).split("write a poem")
    body = sent[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["id_slot"] == 2 and body["temperature"] == 0
    assert body["response_format"]["json_schema"]["schema"]["additionalProperties"] is False


@pytest.mark.parametrize("answer", ["not json", "[1, 2]"])
def test_a_reply_that_is_no_json_object_is_refused(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(chat_module, "chat", lambda *_args: answer)
    with pytest.raises(ErrandError):
        Writer(httpx.Client()).split("write a poem")


def test_a_failing_model_and_an_empty_text_are_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any) -> str:
        raise ChatError("server down")

    monkeypatch.setattr(chat_module, "chat", broken)
    with pytest.raises(ErrandError):
        Writer(httpx.Client()).answer("how old is it", [])
    monkeypatch.setattr(chat_module, "chat", lambda *_args: "   ")
    with pytest.raises(ErrandError):
        Writer(httpx.Client()).text("write a poem", "a poem", [])


def test_the_text_and_the_answer_are_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_module, "chat", lambda *_args: "  The tower is 137 years old.\n")
    assert Writer(httpx.Client()).answer("how old", [Note("wikipedia", "Built in 1889.")]) == (
        "The tower is 137 years old."
    )


def test_a_note_numbers_its_headlines_and_limits_them() -> None:
    many = tuple(Headline(f"Title {i}", "Src") for i in range(MAX_HEADLINES + 5))
    text = Note("google news", "ignored", many).prompt()
    assert text.startswith("From google news:\n1. Title 0 (Src)")
    assert f"{MAX_HEADLINES}. Title {MAX_HEADLINES - 1}" in text
    assert f"Title {MAX_HEADLINES}" not in text


def test_a_note_without_headlines_keeps_its_lines_within_the_limit() -> None:
    text = Note("this page", "first line\n\n" + "y" * 50_000).prompt()
    assert text.startswith("From this page:\nfirst line\n")
    assert len(text) < errands.MAX_NOTE + 100


def test_search_words_keep_only_what_the_user_said() -> None:
    assert in_user_words("latest news about the elections", "show me the elections") == "the elections"
    assert in_user_words("Eiffel tower", "how tall is it") == "Eiffel tower"
