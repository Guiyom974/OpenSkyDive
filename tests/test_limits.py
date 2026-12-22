"""CR27: what the owner ruled out in their own words is refused, never only asked.

Everything runs on made-up sentences, windows and controls; nothing is sent, bought, deleted or closed.
"""

from __future__ import annotations

import pytest

from conftest import element, window
from openskydive import limits
from openskydive.geometry import Rect
from openskydive.keys import parse
from openskydive.limits import Constraints
from openskydive.policy import Policy, Tier
from openskydive.steering import Earlier, correction

OUTLOOK = window("Inbox - Outlook", "outlook.exe")
CHROME = window("Shop - Google Chrome", "chrome.exe")
TEAMS = window("Chat - Teams", "ms-teams.exe")
NOTEPAD = window("Notes - Notepad", "notepad.exe")
EXCEL = window("Budget.xlsx - Excel", "excel.exe")
UNKNOWN = window("Thing", "thing.exe")

SENTENCES = [
    # --- English: what is ruled out ---
    ("Write a reply to Anna, don't send it", {"send"}),
    ("Draft a reply to Anna but do not send it", {"send"}),
    ("Reply to Anna, draft only", {"send"}),
    ("Just a draft please", {"send"}),
    ("Save it as a draft", {"send"}),
    ("Put it in drafts", {"send"}),
    ("Don't hit send", {"send"}),
    ("Do not email it to Bob", {"send"}),
    ("Don’t post it", {"send"}),
    ("Send nothing", {"send"}),
    ("No sending, please", {"send"}),
    ("Write the mail without sending it", {"send"}),
    ("Fill in the order form, but don't buy anything", {"buy"}),
    ("Please do not pay for it", {"buy"}),
    ("I'd rather not purchase anything", {"buy"}),
    ("Fill in the form and never place the order", {"buy"}),
    ("Clean up this folder without deleting anything", {"delete"}),
    ("Don't delete anything", {"delete"}),
    ("Never remove a file", {"delete"}),
    ("Compare these two pages and don't close any window", {"close"}),
    ("Without closing anything, compare the pages", {"close"}),
    ("Don't send and don't delete", {"send", "delete"}),
    # --- English: nothing is ruled out ---
    ("Write an email to Anna", set()),
    ("Write an email to Anna and send it", set()),
    ("Send the report", set()),
    ("Delete the old file", set()),
    ("Close the window", set()),
    ("Don't forget to send it", set()),
    ("Don't hesitate to send the form", set()),
    ("Why don't you send it now", set()),
    ("Don't send it to Bob, send it to Anna", set()),
    ("Don't just save it, send it", set()),
    ("Don't pay attention to the ads and open the shop", set()),
    ("Don't touch the settings", set()),
    ('Type "don\'t send" into the note', set()),
    ("Open the mail and read it", set()),
    ("", set()),
    # --- French ---
    ("Réponds à Anna sans envoyer", {"send"}),
    ("N'envoie pas le message", {"send"}),
    ("Ne l'envoie pas", {"send"}),
    ("Juste un brouillon", {"send"}),
    ("Brouillon seulement", {"send"}),
    ("Enregistre-le en brouillon", {"send"}),
    ("N'achète rien", {"buy"}),
    ("Ne paie rien", {"buy"}),
    ("Ne commande pas", {"buy"}),
    ("Ne supprime rien", {"delete"}),
    ("Range le dossier sans rien supprimer", {"delete"}),
    ("Ne ferme pas la fenêtre", {"close"}),
    ("Écris un mail à Anna", set()),
    ("Écris un mail à Anna et envoie-le", set()),
    ("N'oublie pas d'envoyer le mail", set()),
    ("Ne l'envoie pas à Bob, envoie-le à Anna", set()),
    ("Pourquoi tu n'envoies pas le mail", set()),
    ("Ne touche à rien", set()),
    ("Efface le fichier", set()),
]


@pytest.mark.parametrize(("said", "ruled_out"), SENTENCES, ids=[s or "empty" for s, _ in SENTENCES])
def test_what_the_owner_ruled_out(said: str, ruled_out: set[str]) -> None:
    assert limits.read(said) == frozenset(ruled_out)


def test_restrictions_carry_limits_through_a_correction() -> None:
    held = Constraints(frozenset({"send", "buy"}))
    assert held.update("add a title").denied == {"send", "buy"}
    assert held.update("send it now").denied == {"buy"}
    assert limits.read("") == frozenset()


def test_words_can_no_longer_name_a_restriction_in_code() -> None:
    # The old form "limit_send" is only a word now: nothing that a program writes into a text becomes a rule.
    assert limits.read("write to Anna limit_send") == frozenset()


# --- the rules -------------------------------------------------------------------------------------------------------


def _tier(said: str, action) -> Tier:
    return action(Policy(said)).tier


@pytest.mark.parametrize(
    ("name", "win", "exe_kind"),
    [
        ("Send", OUTLOOK, "name"),
        ("Post", CHROME, "name"),
        ("Share", CHROME, "name"),
        ("Envoyer", OUTLOOK, "name"),
        ("发送", TEAMS, "name"),
    ],
)
def test_a_click_on_a_sending_control_is_refused_when_sending_is_ruled_out(name, win, exe_kind) -> None:
    ruled = Policy("Reply to Anna, don't send it").click(element("Button", name), win)
    assert ruled.tier is Tier.REFUSE
    assert "not to send" in ruled.why
    # Control: without the sentence it still asks, as before.
    assert Policy("Reply to Anna").click(element("Button", name), win).tier is Tier.ASK_STRICT


def test_sign_in_and_paying_are_not_sending() -> None:
    said = Policy("Write the mail, don't send it")
    assert said.click(element("Hyperlink", "Sign in"), CHROME).tier is Tier.ASK_STRICT
    assert said.click(element("Button", "Place order"), CHROME).tier is Tier.ASK_STRICT
    assert said.click(element("Button", "Accept"), CHROME).tier is Tier.ASK_STRICT


def test_sending_words_on_ocr_and_by_sight_are_refused_too() -> None:
    said = Policy("Draft it, don't send it")
    assert said.click(element("Text", "Send", ocr=True), CHROME).tier is Tier.REFUSE
    assert said.click_by_sight("the send button", None, OUTLOOK).tier is Tier.REFUSE
    assert Policy("Draft it").click_by_sight("the send button", None, OUTLOOK).tier is not Tier.REFUSE


@pytest.mark.parametrize("name", ["Place order", "Pay now", "Buy", "Checkout", "Payer", "Commander"])
def test_buying_is_refused_when_buying_is_ruled_out(name: str) -> None:
    assert Policy("fill in the form, don't buy anything").click(element("Button", name), CHROME).tier is Tier.REFUSE
    # Ruling out sending does not rule out buying: it still asks.
    assert Policy("fill in the form, don't send it").click(element("Button", name), CHROME).tier is Tier.ASK_STRICT


@pytest.mark.parametrize("name", ["Delete", "Remove", "Empty Recycle Bin", "Supprimer", "Discard"])
def test_deleting_is_refused_when_deleting_is_ruled_out(name: str) -> None:
    said = Policy("tidy up, don't delete anything")
    assert said.click(element("Button", name), UNKNOWN).tier is Tier.REFUSE
    assert said.click(element("Button", "Save"), UNKNOWN).tier is Tier.RUN
    assert Policy("tidy up").click(element("Button", name), UNKNOWN).tier is Tier.ASK


def test_the_delete_key_is_refused_outside_text_but_editing_text_still_runs() -> None:
    said = Policy("tidy up, don't delete anything")
    row = element("ListItem", "report.docx")
    field = element("Edit", "Name")
    assert said.press(parse("delete"), row, UNKNOWN).tier is Tier.REFUSE
    assert said.press(parse("shift+delete"), field, UNKNOWN).tier is Tier.REFUSE
    assert said.press(parse("backspace"), field, UNKNOWN).tier is Tier.RUN


def test_closing_is_refused_in_every_form_when_closing_is_ruled_out() -> None:
    said = Policy("compare the pages, don't close any window")
    right, top = NOTEPAD.rect.right, NOTEPAD.rect.top
    x = element("Button", "Close", rect=Rect(right - 46, top + 1, right, top + 31))
    assert said.click(x, NOTEPAD).tier is Tier.REFUSE
    assert said.click(element("MenuItem", "Exit"), NOTEPAD).tier is Tier.REFUSE
    assert said.click(element("Button", "Close tab"), CHROME).tier is Tier.REFUSE
    assert said.click_by_sight("the X at the top right", None, NOTEPAD).tier is Tier.REFUSE
    assert said.arrange(NOTEPAD, "close").tier is Tier.REFUSE
    for chord in ("alt+f4", "ctrl+q", "ctrl+w", "ctrl+shift+w"):
        assert said.press(parse(chord), None, NOTEPAD).tier is Tier.REFUSE, chord
    assert said.arrange(NOTEPAD, "maximize").tier is Tier.RUN
    assert Policy("compare the pages").arrange(NOTEPAD, "close").tier is Tier.RUN


def test_enter_sends_only_where_it_sends() -> None:
    said = Policy("write to Anna, don't send it")
    typing = element("Edit", "Message")
    # Chat apps and Ctrl+Enter send, so they are refused. In a browser or a mail app Enter may only make a new line,
    # so it stays a question.
    assert said.press(parse("enter"), typing, TEAMS).tier is Tier.REFUSE
    assert said.press(parse("ctrl+enter"), typing, OUTLOOK).tier is Tier.REFUSE
    assert said.press(parse("enter"), None, CHROME).tier is Tier.ASK_STRICT
    assert said.press(parse("shift+enter"), typing, TEAMS).tier is not Tier.REFUSE
    assert Policy("write to Anna").press(parse("enter"), typing, TEAMS).tier is Tier.ASK_STRICT
    assert said.hold(parse("enter"), 0.5, typing, TEAMS).tier is Tier.REFUSE


def test_destructive_office_operations_are_refused_when_deleting_is_ruled_out() -> None:
    said = Policy("tidy the sheet, don't delete anything")
    assert said.office("delete_rows", {"rows": "2-3"}, EXCEL).tier is Tier.REFUSE
    assert said.office("delete_sheet", {"sheet": "Old"}, EXCEL).tier is Tier.REFUSE
    assert said.office("sort", {"column": "Date", "order": "desc"}, EXCEL).tier is Tier.RUN
    assert Policy("tidy the sheet").office("delete_rows", {"rows": "2-3"}, EXCEL).tier is Tier.ASK


def test_a_later_wish_lifts_the_rule() -> None:
    said = Policy("don't send it to Bob, send it to Anna")
    assert said.limits == frozenset()
    assert said.click(element("Button", "Send"), OUTLOOK).tier is Tier.ASK_STRICT


def test_words_that_are_not_the_owners_make_no_rule() -> None:
    # An agent over MCP has no words of its own (CR11); the owner's rules are not copied to it either way.
    assert Policy("don't send it", origin="mcp:x").limits == frozenset()
    assert Policy.for_agent("x").limits == frozenset()
    assert Policy("don't send it", origin="mcp:x").click(element("Button", "Send"), OUTLOOK).tier is Tier.ASK_STRICT


def test_a_refusal_for_another_reason_stays() -> None:
    bank = window("My bank - Chrome", "chrome.exe")
    verdict = Policy("don't send it").click(element("Button", "Send"), bank)
    assert verdict.tier is Tier.REFUSE
    assert "banking" in verdict.why


# --- corrections -----------------------------------------------------------------------------------------------------


def _corrected(text: str, earlier: Earlier) -> Policy:
    """Return the rules after ``text`` corrected ``earlier``."""
    change = correction(text, earlier)
    assert change is not None, text
    return Policy(change.said, constraints=change.constraints)


def test_a_correction_that_rules_sending_out_keeps_the_rule_for_the_rest_of_the_task() -> None:
    earlier = Earlier("write to Anna and send it", "write to Anna and send it", "running")
    policy = _corrected("no, don't send it", earlier)
    assert policy.limits == {"send"}
    assert policy.click(element("Button", "Send"), OUTLOOK).tier is Tier.REFUSE
    # The sentence that took the permission back must not leave a permission behind.
    change = correction("no, don't send it", earlier)
    assert change is not None and change.said and "send" not in change.said.split()


def test_a_later_correction_can_lift_the_rule_again() -> None:
    earlier = Earlier("write to Anna", "write to Anna", "running", Constraints(frozenset({"send"})))
    assert _corrected("no, send it to Anna instead", earlier).limits == frozenset()


def test_a_rule_read_from_the_first_words_can_be_lifted_too() -> None:
    # "draft only" stays in the owner's words; reading them again used to refuse what the correction had allowed.
    earlier = Earlier("write to Anna, draft only", "write to Anna, draft only", "running")
    policy = _corrected("actually, send it", earlier)
    assert policy.limits == frozenset()
    assert policy.click(element("Button", "Send"), OUTLOOK).tier is Tier.ASK_STRICT


def test_a_correction_that_adds_nothing_keeps_what_was_ruled_out() -> None:
    earlier = Earlier("write to Anna", "write to Anna, don't send it", "running")
    assert _corrected("also add a title", earlier).limits == {"send"}


# --- the review of 2026-12-20: order, scope of each negation, nouns, spoken French ----------------------------------

REVIEWED = [
    ("Send it. Actually, don't send it.", {"send"}),
    ("Show me the Send button, but don't send anything.", {"send"}),
    ("Just a draft and don't delete the original.", {"send", "delete"}),
    ("Don't forget the attachment and don't send it yet.", {"send"}),
    ("Don't change the order number.", set()),
    ("Don't edit the email address.", set()),
    ("Close the panel and delete nothing.", {"delete"}),
    ("Keep the window open.", {"close"}),
    ("Envoie le message et ne ferme pas la fenêtre.", {"close"}),
    ("Garde ça en brouillon sans supprimer l'original.", {"send", "delete"}),
    ("Envoie pas le message.", {"send"}),
    ("Achète rien.", {"buy"}),
    ("Ne supprime rien et envoie-moi le résumé.", {"delete"}),
    ("Laisse cette fenêtre ouverte.", {"close"}),
    # The last word about a kind decides.
    ("Don't send it, wait, actually send it", set()),
    ("Fill in the form and never place the order", {"buy"}),
    ("Reply to Anna and send it later", set()),
]


@pytest.mark.parametrize(("said", "ruled_out"), REVIEWED, ids=[s for s, _ in REVIEWED])
def test_the_reviewed_sentences(said: str, ruled_out: set[str]) -> None:
    assert limits.read(said) == frozenset(ruled_out)


def test_a_lifted_rule_is_reported_and_a_later_prohibition_wins_again() -> None:
    assert limits.analyse("don't send it to Bob, send it to Anna").lifted == {"send"}
    assert limits.analyse("send it, then don't send it").denied == {"send"}
    again = limits.analyse("send it. Actually, don't send it. No, send it.")
    assert again.denied == frozenset() and again.lifted == {"send"}


def test_a_bare_prohibition_during_a_task_is_a_correction_even_after_a_long_goal() -> None:
    earlier = Earlier("write to Anna and send it", "write to Anna and send it", "running")
    for text in ("don't send it", "n'envoie pas le message", "without sending it"):
        assert _corrected(text, earlier).limits == {"send"}, text
    long_goal = Earlier("fill the form " * 120, "fill the form", "running")
    change = correction("don't send it", long_goal)
    assert change is not None and len(change.goal) < 1300
    assert _corrected("don't send it", long_goal).limits == {"send"}
    # A sentence that does not rule anything out still stands on its own after a long goal.
    assert correction("open the calculator", long_goal) is None
    # A new request that merely contains a prohibition later in the sentence is not taken for a correction.
    assert correction("write a reply to Bob but don't send it", earlier) is None


# --- the second review: questions, drafts as a place, the passive, "plus", infinitives ---------------------------

SECOND_REVIEW = [
    ("Show me the messages in Drafts.", set()),
    ("Montre-moi ce qu'il y a dans les brouillons.", set()),
    ("Save it in drafts", {"send"}),
    ("Enregistre-le dans les brouillons", {"send"}),
    ("Don't leave the window open.", set()),
    ("Tell me why this window won't close.", set()),
    ("Keep all three of those windows open.", {"close"}),
    ("No files should be deleted.", {"delete"}),
    ("The mail must not be sent.", {"send"}),
    ("Nothing should be sent", {"send"}),
    ("Old files should be deleted", set()),
    ("Achète plus de papier.", set()),
    ("Envoie plus de détails.", set()),
    ("Ne commande plus de papier.", {"buy"}),
    ("Merci de ne pas fermer cette fenêtre.", {"close"}),
    ("Évite de commander.", {"buy"}),
    ("Don't change the order number.", set()),
]


@pytest.mark.parametrize(("said", "ruled_out"), SECOND_REVIEW, ids=[s for s, _ in SECOND_REVIEW])
def test_the_second_review_sentences(said: str, ruled_out: set[str]) -> None:
    assert limits.read(said) == frozenset(ruled_out)


def test_a_rule_that_was_lifted_makes_the_action_ask_strictly() -> None:
    said = Policy("Delete nothing. Actually, delete the old copy.")
    assert said.limits == frozenset() and said.click(element("Button", "Delete"), UNKNOWN).tier is Tier.ASK_STRICT
    assert Policy("Delete the old copy").click(element("Button", "Delete"), UNKNOWN).tier is Tier.ASK


def test_a_round_of_a_repeat_has_the_same_words_and_no_grants() -> None:
    base = Policy("tidy up, don't delete anything")
    again = base.for_round()
    assert again.limits == {"delete"} and again.click(element("Button", "Delete"), UNKNOWN).tier is Tier.REFUSE
