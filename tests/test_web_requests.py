"""Requests for the web through the session: what is opened, what is read aloud, and what is never typed anywhere."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import apps
from openskydive.agent import Result
from openskydive.decider import Choice, Decider
from openskydive.desktop import EffectStatus, Outcome
from openskydive.errands import ErrandError, Note
from openskydive.finder import Finder
from openskydive.opening import Opener
from openskydive.playing import Track
from openskydive.policy import Policy
from openskydive.scope import Scope
from openskydive.webrequests import WebRequests
from openskydive.workflow import Workflow
from pretend_pc import PretendPC
from test_agent import CalmWatch
from test_everyday_requests import NOTEPAD, Desk, ask
from test_everyday_requests import session as everyday_session  # noqa: F401 - a fixture
from test_safety_parity import Asker, fake_desktop

JAZZ = Track("So What", "Miles Davis", True, "chrome.exe", 3.0)


class WebDesk(Desk):
    """Also records which pages would open; ``page`` is what stands on them."""

    def __init__(self) -> None:
        super().__init__()
        self.searched: list[tuple[str, str]] = []
        self.addresses: list[str] = []
        # Whether somebody the owner knows was named, so that the policy asks first.
        self.known: list[bool] = []
        self.page = "Rain is expected in the afternoon, with a high of 14 degrees and a light wind from the west."

    def open_search(self, site: str, url: str, about: str, *, known: bool = False) -> Outcome:
        self.known.append(known)
        self.searched.append((site, about))
        self.addresses.append(url)
        if not self.worked:
            return Outcome("failed", "Windows could not start the browser", effect=EffectStatus.NOT_DISPATCHED)
        return Outcome("ok", "the browser opened", effect=EffectStatus.VERIFIED)

    def open_player(self, about: str, *, known: bool = False) -> Outcome:
        self.known.append(known)
        self.searched.append(("the Spotify app", about))
        return Outcome("ok", "Spotify opened", effect=EffectStatus.VERIFIED)

    def read_site(self, site: Any, about: str) -> tuple[Outcome, Any]:
        self.searched.append((site.name, about))
        if not self.worked:
            return Outcome("failed", f"{site.name} did not load", effect=EffectStatus.OBSERVED), None
        page = SimpleNamespace(title=site.name, pieces=(), gist=lambda _about: self.page)
        return Outcome("ok", f"read {site.name}", effect=EffectStatus.VERIFIED), page


class Teller:
    """Stands in for the model that puts what was read into words."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, list[Note]]] = []
        self.broken = False

    def answer(self, request: str, notes: list[Note]) -> str:
        self.asked.append((request, list(notes)))
        if self.broken:
            raise ErrandError("the model wrote nothing")
        return "Yes, take one: rain in the afternoon."


@pytest.fixture
def desk() -> WebDesk:
    return WebDesk()


@pytest.fixture
def pc() -> PretendPC:
    return PretendPC()


@pytest.fixture
def session(everyday_session: Any, pc: PretendPC) -> Any:  # noqa: F811 - it builds on the fixture that was imported
    """Return the session of the everyday tests, which can also go to the web."""
    everyday_session.web = WebRequests(
        everyday_session._opener.app_called, pc.track, private=lambda: ("Marek Kowalski",), wait_s=0.0
    )
    return everyday_session


@pytest.fixture
def teller(session: Any) -> Teller:
    writer = Teller()
    session._workflow = Workflow(writer, CalmWatch(), {}, {})  # type: ignore[arg-type]
    return writer


@pytest.mark.parametrize(
    ("said", "site", "about", "answer"),
    [
        ("search YouTube for lofi beats", "YouTube", "lofi beats", 'I searched YouTube for "lofi beats".'),
        ("cherche des cours de guitare sur YouTube", "YouTube", "cours de guitare",
         "J'ai cherché « cours de guitare » sur YouTube."),
        ("where is the nearest pharmacy", "Google Maps", "nearest pharmacy",
         'I searched Google Maps for "nearest pharmacy".'),
        ("directions to Central Park from Times Square", "Google Maps", "Central Park Times Square",
         "Here is the way to Central Park."),
        ("itinéraire pour la gare", "Google Maps", "la gare", "Voici l'itinéraire : la gare."),
        ("open YouTube and search for lofi beats", "YouTube", "lofi beats", 'I searched YouTube for "lofi beats".'),
    ],
)  # fmt: skip
def test_a_search_opens_at_once(session: Any, desk: WebDesk, said: str, site: str, about: str, answer: str) -> None:
    result = ask(session, said)
    assert (result.end, result.message) == ("done", answer)
    assert desk.searched == [(site, about)]
    assert session.planned == []
    assert len(result.steps) == 1 and result.steps[0].call.tool == "open_url"


def test_a_french_request_is_searched_for_in_french(session: Any, desk: WebDesk) -> None:
    ask(session, "search for volcanoes on YouTube", shown="cherche les volcans sur YouTube", lang="fr")
    assert desk.searched == [("YouTube", "les volcans")], "the owner's words, not a translation"


def test_the_weather_is_read_aloud(session: Any, desk: WebDesk, teller: Teller) -> None:
    result = ask(session, "do I need an umbrella today?")
    assert (result.end, result.message) == ("done", "Yes, take one: rain in the afternoon.")
    assert desk.searched == [("Google", "do I need an umbrella today")]
    request, notes = teller.asked[0]
    assert request == "do I need an umbrella today?"
    assert "14 degrees" in notes[0].prompt()
    assert session.planned == []


def test_a_question_and_the_news(session: Any, desk: WebDesk, teller: Teller) -> None:
    judging_by(session, "fact")
    assert ask(session, "who invented the bicycle?").message == "Yes, take one: rain in the afternoon."
    assert desk.searched == [("Google", "who invented the bicycle")]


def test_a_page_that_does_not_load_is_admitted(session: Any, desk: WebDesk, teller: Teller) -> None:
    desk.worked = False
    result = ask(session, "what's the weather like?")
    assert result.end == "fail"
    assert "did not load" in result.message
    assert teller.asked == []


def test_an_answer_that_fails_leaves_the_page(session: Any, desk: WebDesk, teller: Teller) -> None:
    teller.broken = True
    result = ask(session, "what's the weather like?")
    assert result.end == "fail"
    assert result.message == "The page is open, but I could not put it into words."


def test_music_starts_in_the_named_place_and_is_checked(session: Any, desk: WebDesk, pc: PretendPC) -> None:
    pc.song = None
    planned = session._carry_out

    def start(*args: Any, **kwargs: Any) -> Result:
        pc.song = JAZZ
        return planned(*args, **kwargs)

    session._carry_out = start
    result = ask(session, "play some jazz on YouTube")
    assert desk.searched == [("YouTube", "jazz")]
    goal, already = session.planned[0]
    assert goal == "play some jazz on YouTube"
    assert "YouTube" in already[0] and "jazz" in already[0]
    assert (result.end, result.message) == ("done", 'Playing "So What" by Miles Davis.')


def test_music_without_a_place_uses_the_player_that_is_installed(session: Any, desk: WebDesk) -> None:
    ask(session, "play some Miles Davis")
    assert desk.searched == [("the Spotify app", "Miles Davis")]


def test_music_without_a_player_uses_youtube(session: Any, desk: WebDesk) -> None:
    session._opener = Opener(Finder(lambda: [NOTEPAD], list))
    session.web = WebRequests(session._opener.app_called, lambda: None, wait_s=0.0)
    ask(session, "play some Miles Davis")
    assert desk.searched == [("YouTube", "Miles Davis")]


def test_silence_is_not_called_music(session: Any, pc: PretendPC) -> None:
    pc.song = None
    result = ask(session, "play some jazz on YouTube")
    assert result.end == "fail"
    assert result.message == 'YouTube shows the results for "jazz", but nothing is playing yet.'


def test_the_song_from_before_does_not_count(session: Any, pc: PretendPC) -> None:
    pc.song = JAZZ
    assert ask(session, "mets du Brassens sur YouTube").message == (
        "YouTube montre les résultats pour « Brassens », mais rien ne joue encore."
    )


def test_what_is_on_this_computer_is_played_from_here(session: Any, desk: WebDesk) -> None:
    ask(session, "play Blue Heron")
    ask(session, "play the Blue Heron")
    ask(session, "play Notepad")
    assert (desk.opened, desk.searched) == (["Blue Heron", "Blue Heron", "Notepad"], [])


def test_a_question_about_a_contact_stays_here(session: Any, desk: WebDesk) -> None:
    ask(session, "who is Marek")
    assert desk.searched == []
    assert session.planned[0][0] == "who is Marek"


@pytest.mark.parametrize("said", ["what does the error say", "what is the total", "who sent the last email"])
def test_a_question_about_the_screen_goes_to_the_planner(session: Any, desk: WebDesk, said: str) -> None:
    ask(session, said)
    assert desk.searched == []
    assert session.planned[0][0] == said


def test_requests_from_elsewhere_open_no_page_by_themselves(session: Any, desk: WebDesk) -> None:
    ask(session, "search YouTube for lofi beats", origin="phone")
    assert desk.searched == []


def test_two_parts_in_turn(session: Any, desk: WebDesk, pc: PretendPC) -> None:
    result = ask(session, "set the volume to 20 and search YouTube for lofi beats")
    assert pc.speakers.percent == 20
    assert desk.searched == [("YouTube", "lofi beats")]
    assert result.message == 'Volume 20 percent. I searched YouTube for "lofi beats".'


# --- the desktop: only the owner's words, never a secret, and not outside a limit -----------------------


@pytest.fixture
def visited(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the addresses instead of opening them."""
    seen: list[str] = []
    monkeypatch.setattr(apps, "open_url", seen.append)
    monkeypatch.setattr(apps, "open_spotify", lambda about: seen.append(f"spotify:{about}"))
    return seen


def hands_for(said: str, asker: Asker) -> Any:
    hands = fake_desktop(Policy(said), asker, [])
    hands._start = lambda launch, name: launch() or Outcome("ok", f"{name} opened", effect=EffectStatus.VERIFIED)
    return hands


def test_the_owners_words_open_without_a_question(visited: list[str]) -> None:
    asker = Asker(answer=False)
    hands = hands_for("search YouTube for lofi beats", asker)
    assert hands.open_search("YouTube", "https://www.youtube.com/results?search_query=x", "lofi beats").status == "ok"
    assert len(visited) == 1 and asker.asked == []


def test_other_words_are_asked_about_and_secrets_refused(visited: list[str]) -> None:
    asker = Asker(answer=False)
    hands = hands_for("search YouTube for lofi beats", asker)
    assert hands.open_search("YouTube", "https://www.youtube.com/", "Anna's address").status == "declined"
    assert "Anna's address" in asker.asked[0].text
    key = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
    refused = hands_for(f"search YouTube for {key}", Asker(answer=True)).open_search("YouTube", "https://x.org", key)
    assert refused.refused and visited == []


def test_no_page_opens_when_the_work_is_limited_to_a_program(visited: list[str]) -> None:
    hands = hands_for("search YouTube for cats and play some jazz", Asker(answer=True))
    hands._scope = Scope("program", "winword.exe", "Word")
    assert hands.open_search("YouTube", "https://www.youtube.com/", "cats").status == "failed"
    assert hands.open_player("jazz").status == "failed"
    assert visited == []


def test_the_spotify_address_holds_only_quoted_words(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(apps.os, "startfile", started.append)
    apps.open_spotify("miles davis:play/../x")
    assert started == ["spotify:search:miles%20davis%3Aplay%2F..%2Fx"]


# --- by judgement ---------------------------------------------------------------------------------------------------


def judging_by(session: Any, kind: str, *, private: float = 0.02, named: float = 0.9) -> list[str]:
    """Give ``session`` a decision model that answers this, and return the list of what it is asked."""
    asked: list[str] = []
    decider = Decider.__new__(Decider)

    def choose(_state: Any, instructions: str, options: dict[str, str], **_kwargs: Any) -> Choice:
        asked.append("kind" if kind in options else "everyday")
        return Choice(kind if kind in options else "other", 0.95, 0.9)

    def probability(_state: Any, instructions: str, _yes: str, _no: str, **_kwargs: Any) -> float:
        asked.append("music" if "Which music" in instructions else "private")
        return named if "Which music" in instructions else private

    decider.choose, decider.probability = choose, probability  # type: ignore[method-assign]
    session._decider = decider
    return asked


def test_the_weather_in_unusual_words_is_read_from_the_web(session: Any, desk: WebDesk, teller: Teller) -> None:
    judging_by(session, "weather")
    result = ask(session, "is it coat weather in Oslo")
    assert result.message == "Yes, take one: rain in the afternoon."
    assert desk.searched == [("Google", "is it coat weather in Oslo")]


def test_a_question_whose_answer_may_be_private_goes_to_no_site(session: Any, desk: WebDesk, teller: Teller) -> None:
    asked = judging_by(session, "fact", private=0.6)
    # The rules know this one and would have searched for it at once.
    ask(session, "what is the capital of Peru")
    # The rules do not know this one.
    ask(session, "I'd love to know what the doctor wrote down")
    assert "private" in asked
    assert desk.searched == [] and teller.asked == []


def test_a_contact_is_named_on_no_site_whatever_the_model_says(session: Any, desk: WebDesk, teller: Teller) -> None:
    judging_by(session, "fact", private=0.0)
    ask(session, "I'd love to know the height of Marek Kowalski")
    assert desk.searched == []


def test_music_in_unusual_words_is_played(session: Any, desk: WebDesk, pc: PretendPC) -> None:
    judging_by(session, "play")
    ask(session, "I'm in the mood for some Nina Simone")
    assert desk.searched == [("the Spotify app", "Nina Simone")]


def test_a_task_for_a_program_is_not_asked_about_twice(session: Any, desk: WebDesk) -> None:
    asked = judging_by(session, "act")
    ask(session, "put a border around the second table")
    assert asked == ["kind"]
    assert desk.searched == []


# --- what leaves the computer only with a yes, or not at all ---------------------------------------------------------


@pytest.mark.parametrize("model", ["none", "the planner's own"])
def test_without_the_small_model_no_question_leaves(session: Any, desk: WebDesk, teller: Teller, model: str) -> None:
    """Two locks, not one: the fixed rules let this one through, and nobody else has looked at it."""

    class Other:
        def probability(self, *_args: Any, **_kwargs: Any) -> float:
            return 0.0

    session._decider = None if model == "none" else Other()
    ask(session, "who invented the bicycle?")
    assert desk.searched == [] and teller.asked == []
    assert session.planned[0][0] == "who invented the bicycle?"


@pytest.mark.parametrize(
    ("said", "site", "about"),
    [
        ("google Marek Kowalski divorce", "Google", "Marek Kowalski divorce"),
        ("directions to Marek Kowalski's house", "Google Maps", "Marek Kowalski's house"),
        ("google what Marek wrote", "Google", "what Marek wrote"),
        ("show me photos of Marek", "Google Images", "Marek"),
        ("search YouTube for marek kowalski", "YouTube", "marek kowalski"),
        ("directions to Marek from Lyon", "Google Maps", "Marek Lyon"),
        ("directions to Lyon from Marek's house", "Google Maps", "Lyon Marek's house"),
        ("itinéraire pour aller chez Marek depuis Lyon", "Google Maps", "Marek Lyon"),
        ("google Mr Kowalski", "Google", "Mr Kowalski"),
        ("cherche Monsieur Kowalski sur Google", "Google", "Monsieur Kowalski"),
    ],
)
def test_the_name_of_a_contact_reaches_a_site_only_with_a_yes(
    session: Any, desk: WebDesk, said: str, site: str, about: str
) -> None:
    ask(session, said)
    assert desk.searched == [(site, about)] and desk.known == [True]


@pytest.mark.parametrize("said", ["google Marek Hamsik goals", "search YouTube for lofi beats"])
def test_somebody_else_with_that_first_name_needs_no_question(session: Any, desk: WebDesk, said: str) -> None:
    ask(session, said)
    assert desk.known == [False]


def test_the_weather_at_a_contacts_home_goes_nowhere(session: Any, desk: WebDesk, teller: Teller) -> None:
    ask(session, "is it going to be cold at Marek Kowalski")
    assert desk.searched == [] and teller.asked == []


def test_a_name_is_known_with_and_without_its_accents() -> None:
    web = WebRequests(lambda _name: "", lambda: None, private=lambda: ("Zoé Lefèvre", "Ana de la Cruz"))
    assert web.wants("who is Zoe Lefevre") is None
    assert web.wants("who is Zoé Lefèvre") is None
    assert web.wants("who was Jean de la Fontaine") is not None, "the small words of a name are nobody's"


def test_a_search_for_somebody_they_know_is_asked_about(visited: list[str]) -> None:
    said = "google Marek Kowalski"
    no = Asker(answer=False)
    hands = hands_for(said, no)
    assert hands.open_search("Google", "https://x.org", "Marek Kowalski", known=True).status == "declined"
    assert "Marek Kowalski" in no.asked[0].text and "Google" in no.asked[0].text
    assert visited == []
    hands = hands_for(said, Asker(answer=True))
    assert hands.open_search("Google", "https://x.org", "Marek Kowalski", known=True).status == "ok"
    assert visited == ["https://x.org"]
