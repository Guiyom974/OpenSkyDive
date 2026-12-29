"""What people say about the window or the page in front of them, and what is done with it."""

from __future__ import annotations

from typing import Any

import pytest

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import desktop, wishes
from openskydive.agent import Agent
from openskydive.geometry import Rect
from openskydive.policy import Policy
from openskydive.quick import Quick, quick_call
from openskydive.state import Snapshot
from openskydive.tools import Call
from openskydive.wishes import IN_FRONT
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner
from test_safety_parity import Asker, fake_desktop

WORD = window("Letter.docx - Word", "WINWORD.EXE", hwnd=1)
CHROME = window("Recipes - Google Chrome", "chrome.exe", hwnd=2)
MAIL = window("Inbox - Outlook", "OUTLOOK.EXE", hwnd=3)
SECOND = window("Budget.docx - Word", "WINWORD.EXE", hwnd=4)
ALL = snapshot(element(), active=WORD, others=(CHROME, MAIL))
APPS = {"word", "chrome", "outlook", "spotify", "paint"}

SAID = """
close_window: close this window | shut this window please | get rid of this window | Ferme la fenêtre |
  Enlève-moi cette fenêtre | can you close the window for me | ferme cette fenêtre s'il te plaît
minimize_window: minimise this window | Put that window away for now | hide this window | Réduis la fenêtre |
  Mets ça de côté | cache cette fenêtre
maximize_window: Maximise this window | make this window bigger | make the window full size | Agrandis la fenêtre |
  Mets-la en grand | mets la fenêtre en plein écran
restore_window: Put the window back to its normal size | Remets la fenêtre à sa taille normale | Restaure la fenêtre
left_half: Put this on the left | snap this window to the left half | Mets ça à gauche | colle la fenêtre à gauche
right_half: Snap this to the right half | put the window on the right side | Colle la fenêtre à droite |
  mets cette fenêtre sur la droite
other_screen: move this to the other screen | put the window on my other monitor | Mets ça sur l'autre écran |
  déplace la fenêtre sur l'autre écran
previous_window: Go back to what I was on before | Previous window | Reviens à la fenêtre d'avant | Reviens où j'étais
page_back: Previous page | go back a page | Page précédente | Reviens à la page d'avant
page_forward: Go forward again | go forward a page | Avance d'une page
refresh: Refresh the page | Reload this | It's stuck, load it again | Actualise la page | Recharge ça |
  C'est bloqué, recharge
new_tab: New tab please | open a new tab | Nouvel onglet | ouvre-moi un nouvel onglet
close_tab: Close this tab | Ferme cet onglet | get rid of this tab
reopen_tab: Reopen the tab I just closed | Oops, bring that tab back | Rouvre l'onglet que je viens de fermer |
  Oups, remets l'onglet
bookmark: Bookmark this page | Save this site to my favourites | Ajoute cette page aux favoris | Garde ce site en favori
zoom_in: Zoom in | zoom in a bit | make this page bigger | Zoome | agrandis la page
zoom_out: Zoom out | zoom out a little | dézoome | rétrécis la page
scroll_down: Scroll down | Go down a bit on the page | Descends | Descends un peu | fais défiler vers le bas
scroll_up: Scroll up | scroll up a little | remonte la page | fais défiler vers le haut
page_top: go to the top of the page | back to the top | Remonte tout en haut | va en haut de la page
page_bottom: go to the bottom of the page | all the way to the bottom | Va tout en bas | descends tout en bas
copy: Copy this | copy that please | Copie ça
select_all: Select all | select everything | Sélectionne tout
save: Save this | save my work | Enregistre | sauvegarde mon travail
print: print this page | Imprime ça | imprime la page
"""


def _rows() -> list[tuple[str, str]]:
    text = SAID.strip().replace("|\n ", "|")
    return [
        (phrase.strip(), do)
        for do, _, said in (line.partition(": ") for line in text.splitlines())
        for phrase in said.split("|")
        if phrase.strip()
    ]


@pytest.mark.parametrize(("said", "do"), _rows())
def test_what_is_meant(said: str, do: str) -> None:
    found = wishes.meant(said)
    assert found is not None, "not understood"
    assert [wish.do for wish in found] == [do]
    assert do in IN_FRONT


@pytest.mark.parametrize(
    "said",
    [
        "close the deal with the baker",
        "close the window in the kitchen",
        "ferme la fenêtre de la cuisine",
        "how do I close this window",
        "don't close this window",
        "ne ferme pas la fenêtre",
        "close this window when the download is done",
        "copy this to the other folder",
        "copy the second paragraph",
        "save this as notes",
        "enregistre sous un autre nom",
        "enregistre ça sous facture corrigée",
        "copie ça dans le dossier photos",
        "print ten copies of page two",
        "scroll down and click Save",
        "scroll down to the prices",
        "close the tab with my email",
        "move this file to the other screen",
        "put this picture on the left of the page",
        "mets le titre à gauche",
        "select all the mails from Anna",
        "refresh my memory about the contract",
        "previous page of the contract please read it",
        "bookmark",
        "paste",
        "close it",
    ],
)
def test_more_than_that_is_left_to_the_planner(said: str) -> None:
    found = wishes.meant(said)
    assert not found or found[0].do not in IN_FRONT


def call(said: str, seen: Snapshot = ALL) -> Quick | None:
    return quick_call(said, seen, APPS.__contains__)


@pytest.mark.parametrize("do", sorted(IN_FRONT))
def test_every_command_is_carried_out_without_the_planner(do: Any) -> None:
    for seen in (ALL, snapshot(element(), active=CHROME, others=(WORD,))):
        if (do in wishes.IN_BROWSER and seen is ALL) or (do == "close_this" and seen is not ALL):
            continue
        found = call(IN_FRONT[do], seen)
        assert found is not None, IN_FRONT[do]
        assert found.call.tool in {"press", "scroll", "arrange_window", "move_window", "switch_window"}


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("close this window", Call("arrange_window", {"window": 1, "how": "close"})),
        ("put this window on the left", Call("arrange_window", {"window": 1, "how": "left half"})),
        ("go to the previous window", Call("switch_window", {"window": 2})),
        ("move this window to the other screen", Call("move_window", {"window": 1, "screen": "left"})),
        ("Close Word", Call("arrange_window", {"window": 1, "how": "close"})),
        ("quit Outlook please", Call("arrange_window", {"window": 3, "how": "close"})),
        ("Ferme Word", Call("arrange_window", {"window": 1, "how": "close"})),
        ("Quitte Outlook complètement", Call("arrange_window", {"window": 3, "how": "close"})),
        ("Switch to Outlook", Call("switch_window", {"window": 3})),
        ("Go back to my browser", Call("switch_window", {"window": 2})),
        ("Passe sur Outlook", Call("switch_window", {"window": 3})),
        ("Retourne sur mon navigateur", Call("switch_window", {"window": 2})),
        ("Remets-moi la fenêtre Outlook", Call("switch_window", {"window": 3})),
        ("bring up the Chrome window", Call("switch_window", {"window": 2})),
        ("minimise Outlook", Call("arrange_window", {"window": 3, "how": "minimize"})),
        ("put Chrome on the right", Call("arrange_window", {"window": 2, "how": "right half"})),
        ("mets Outlook en plein écran", Call("arrange_window", {"window": 3, "how": "maximize"})),
    ],
)
def test_a_window_is_found_by_what_people_call_it(said: str, expected: Call) -> None:
    found = call(said)
    assert found is not None
    assert found.call == expected
    assert found.meant == (ALL.windows[expected.args["window"] - 1].hwnd,)


@pytest.mark.parametrize("said", ["Put Word and Chrome side by side", "Mets Word et Chrome côte à côte"])
def test_two_windows_side_by_side(said: str) -> None:
    found = call(said)
    assert found is not None
    assert (found.call, *found.more) == (
        Call("arrange_window", {"window": 1, "how": "left half"}),
        Call("arrange_window", {"window": 2, "how": "right half"}),
    )
    assert found.meant == (WORD.hwnd, CHROME.hwnd)


def test_every_window_of_a_program_closes() -> None:
    seen = snapshot(element(), active=WORD, others=(CHROME, SECOND))
    found = call("close Word", seen)
    assert found is not None
    assert [c.args["window"] for c in (found.call, *found.more)] == [1, 3]
    # Only one of them is meant when a word of its title is said.
    one = call("close the budget window", seen)
    assert one is not None
    assert (one.call.args["window"], one.more) == (3, ())


@pytest.mark.parametrize(
    "said",
    [
        "close the kitchen window",
        "close the letter and send it to Anna",
        "switch to the second paragraph",
        "close it",
        "ferme les yeux",
        "go back to sleep",
        "close Word without saving",
        "ferme Word et éteins l'ordinateur",
        "switch to Spotify or Chrome",
        "don't close Word",
    ],
)
def test_what_fits_no_window_is_planned(said: str) -> None:
    assert call(said) is None


def test_a_program_that_is_not_open() -> None:
    closed = call("close Spotify")
    assert closed is not None
    assert (closed.call.tool, closed.call.args["message"]) == ("done", "Spotify is not open.")
    ferme = call("Ferme Spotify")
    assert ferme is not None
    assert ferme.call.args["message"] == "Spotify n'est pas ouvert."
    started = call("switch to Spotify")
    assert started is not None
    assert started.call == Call("open_app", {"name": "spotify"})


def test_a_word_that_fits_two_programs_is_not_guessed() -> None:
    seen = snapshot(element(), active=WORD, others=(window("Letter - Paint", "mspaint.exe", hwnd=9),))
    assert call("close the letter window", seen) is None


def test_one_screen_has_no_other() -> None:
    from openskydive.geometry import Layout, Monitor

    one = Layout((Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True),))
    seen = Snapshot(one, (WORD,), WORD, (), 0)
    told = call("move this window to the other screen", seen)
    assert told is not None
    assert told.call == Call("fail", {"message": "There is only one screen."})


def test_closing_this_asks_in_a_browser_where_it_can_be_the_tab() -> None:
    assert call("close this", snapshot(element(), active=CHROME)) is None
    found = call("close this")
    assert found is not None
    assert found.call == Call("arrange_window", {"window": 1, "how": "close"})


def test_both_windows_are_placed_and_vouched_for() -> None:
    class Hands(PretendHands):
        def observe(self, _goal: str) -> Snapshot:
            return ALL

        def vouch_for(self, handles: Any) -> None:
            self.vouched = tuple(handles)

    hands = Hands()
    result = Agent(ScriptedPlanner(DONE), hands, CalmWatch()).run("Put Word and Chrome side by side")
    assert result.end == "done"
    assert [c.args for c in hands.performed] == [
        {"window": 1, "how": "left half"},
        {"window": 2, "how": "right half"},
    ]
    assert hands.vouched == (WORD.hwnd, CHROME.hwnd)


def _switch(monkeypatch: pytest.MonkeyPatch, policy: Policy, *, vouch: bool) -> tuple[str, list[int]]:
    """Return how switching to the window behind ends, and which windows came to the front."""
    front: list[int] = []
    monkeypatch.setattr(desktop.windows, "focus", lambda hwnd: front.append(hwnd) or True)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    hands = fake_desktop(policy, Asker(answer=True))
    if vouch:
        hands.vouch_for((CHROME.hwnd,))
    return hands.perform(Call("switch_window", {"window": 2}), ALL, "").status, front


def test_only_a_command_of_the_owner_vouches_for_a_window_without_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    said = "go to the previous window"
    assert _switch(monkeypatch, Policy(said), vouch=True) == ("ok", [CHROME.hwnd])
    assert _switch(monkeypatch, Policy(said), vouch=False) == ("failed", [])
    assert _switch(monkeypatch, Policy(said, origin="mcp:agent"), vouch=True) == ("failed", [])


def test_closing_a_program_that_can_send_still_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[int] = []
    monkeypatch.setattr(desktop.windows, "arrange", lambda hwnd, _how, _layout, **_: closed.append(hwnd) or True)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    asker = Asker(answer=False)
    hands = fake_desktop(Policy("close this window"), asker)
    hands.vouch_for((CHROME.hwnd,))
    seen = snapshot(element(), active=CHROME)
    outcome = hands.perform(Call("arrange_window", {"window": 1, "how": "close"}), seen, "")
    assert (outcome.status, closed, len(asker.asked)) == ("declined", [], 1)
