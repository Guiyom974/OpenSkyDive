"""The decision model may say what kind of request it is; fixed rules and a second question guard what leaves the PC."""

from __future__ import annotations

from typing import Any, get_args

import pytest

from openskydive import gist
from openskydive.decider import Choice, DeciderError
from openskydive.lookup import Lookup


class Judge:
    """Answers what the test wants and remembers the questions."""

    def __init__(
        self,
        kind: str,
        sure: float = 0.95,
        private: float = 0.02,
        named: float = 0.9,
        also: dict[str, float] | None = None,
    ) -> None:
        self.kind, self.sure, self.private, self.named, self.also = kind, sure, private, named, also or {}
        self.asked: list[str] = []

    def choose(self, _state: Any, instructions: str, options: dict[str, str]) -> Choice:
        self.asked.append(instructions)
        assert self.kind in options
        return Choice(self.kind, self.sure, self.sure, {self.kind: self.sure, **self.also})

    def probability(self, _state: Any, instructions: str, _yes: str, _no: str) -> float:
        self.asked.append(instructions)
        return self.named if "Which music" in instructions else self.private


class Silent:
    """A model that does not answer."""

    def choose(self, _state: Any, _instructions: str, _options: dict[str, str]) -> Choice:
        raise DeciderError("no answer")

    def probability(self, _state: Any, _instructions: str, _yes: str, _no: str) -> float:
        raise DeciderError("no answer")


def look(said: str, kind: str, **kwargs: Any) -> tuple[str, str, str] | None:
    judge = Judge(kind, **kwargs)
    found = gist.of(said, judge)
    assert found is not None
    page = gist.on_the_web(said, found, judge)
    return (page.kind, page.site, page.about) if page else None


def test_every_kind_has_a_meaning() -> None:
    assert set(gist.MEANINGS) == set(get_args(gist.Kind))


@pytest.mark.parametrize(
    ("said", "kind", "page"),
    [
        ("Is it coat weather in Oslo?", "weather", ("weather", "Google", "is it coat weather in Oslo")),
        ("do I have to water the plants tomorrow or will it rain", "weather",
         ("weather", "Google", "do I have to water the plants tomorrow or will it rain")),
        ("what's happening in Paris", "news", ("facts", "Google", "what's happening in Paris")),
        ("I'd love to know who painted the Night Watch", "fact",
         ("facts", "Google", "I'd love to know who painted the Night Watch")),
        ("a quiet place to eat around Lyon", "place", ("facts", "Google", "a quiet place to eat around Lyon")),
        ("is there a jam on the A6", "way", ("facts", "Google", "is there a jam on the A6")),
        ("t'as une idée de l'âge de la tour Eiffel", "fact",
         ("facts", "Google", "t'as une idée de l'âge de la tour Eiffel")),
    ],
)  # fmt: skip
def test_what_anybody_could_look_up_goes_to_the_web(said: str, kind: str, page: tuple[str, str, str]) -> None:
    found = look(said, kind)
    assert found is not None
    assert (found[0], found[1], found[2].casefold()) == (page[0], page[1], page[2].casefold())


@pytest.mark.parametrize("kind", ["own", "act", "home", "computer", "talk", "play"])
def test_other_kinds_stay_here(kind: str) -> None:
    assert look("who painted the Night Watch", kind) is None


def test_a_doubtful_kind_stays_here() -> None:
    assert look("who painted the Night Watch", "fact", sure=0.55) is None


def test_doubt_between_two_kinds_for_the_web_is_none_about_the_web() -> None:
    # A concert is a fact and a place to go to; both are looked up on the same page.
    found = look("any jazz concerts in Lyon", "fact", sure=0.48, also={"place": 0.4, "own": 0.1})
    assert found is not None and found[0] == "facts"
    assert look("any jazz concerts in Lyon", "fact", sure=0.48, also={"own": 0.4, "place": 0.1}) is None
    assert look("any jazz concerts in Lyon", "own", sure=0.5, also={"place": 0.3, "fact": 0.2}) is None


def test_only_the_weather_itself_is_never_private() -> None:
    assert look("is it wet in Oslo", "weather", sure=0.9, private=0.9) is not None
    assert look("is it wet in Oslo", "weather", sure=0.5, private=0.9, also={"fact": 0.4}) is None
    # The model may be wrong about the kind; without a word for the weather it is asked whether that may leave.
    assert look("when does Tara arrive", "weather", sure=1.0, private=0.9) is None


def test_a_private_question_stays_here() -> None:
    assert look("what does the theatre play cost", "fact", private=0.4) is None
    # It sounds private, so the model has to be much surer that it is not.
    assert look("when is the jazz event", "fact", private=0.2) is None
    assert look("when is the jazz event", "fact", private=0.03) is not None


@pytest.mark.parametrize(
    "said",
    [
        "what does this page say about refunds",
        "what is in this photo",
        "what is my blood type",
        "how old is she",
        "scroll until you see the price",
        "click on the price of the red one",
        "How tall is Mount Fuji? Look it up on Wikipedia and mail it to Ken",
        "look up a city on Wikipedia and open the first article",
        "Read the news about Singapore, then tell me if I need an umbrella",
        "ask Marek how tall Mount Fuji is",
        "ce que je viens de copier traduis le en espagnol",
        "quel est le total de cette facture",
        "quel âge a ma voisine",
        "what is report.py about",
    ],
)
def test_the_rules_have_the_last_word(said: str) -> None:
    for kind in gist.ON_THE_WEB:
        assert look(said, kind, sure=1.0, private=0.0) is None, kind


def test_no_answer_is_no_permission() -> None:
    silent = Silent()
    assert gist.of("who painted the Night Watch", silent) is None
    assert not gist.may_leave("who painted the Night Watch", silent)
    assert gist.on_the_web("who painted the Night Watch", gist.Gist("fact", 1.0), silent) is None


@pytest.mark.parametrize(
    ("said", "about", "site"),
    [
        ("I'm in the mood for some Nina Simone", "Nina Simone", ""),
        ("I fancy a bit of Frank Sinatra", "Frank Sinatra", ""),
        ("I would like to hear Adele's new song", "Adele's new song", ""),
        ("could you get BBC Radio 2 playing", "BBC Radio 2", ""),
        ("tune in to Radio Nova", "Radio Nova", ""),
        ("open the podcast Serial on Spotify", "podcast Serial", "Spotify"),
        ("j'ai envie d'entendre du Brassens", "Brassens", ""),
        ("allume France Inter", "France Inter", ""),
        ("would you run an Indian folk song", "Indian folk song", ""),
        ("death metal now", "death metal", ""),
        ("some soft jazz please", "some soft jazz", ""),
        ("écoutez Oscar et la dame rose sur Deezer", "Oscar et la dame rose", "Deezer"),
        ("fais du rap", "rap", ""),
    ],
)
def test_the_music_is_what_is_left_of_the_words(said: str, about: str, site: str) -> None:
    found = gist.to_play(said, gist.Gist("play", 0.9), Judge("play"))
    assert found is not None and (found.kind, found.about, found.site) == ("play", about, site)


@pytest.mark.parametrize(
    "said",
    [
        "put on my rainy sunday playlist",
        "keep this one song on loop",
        "I pressed play and there's nothing coming out",
        "no don't skip this one, I love this song",
        "add Sleep by Max Richter to my favourites",
        "coupe juste le son de Teams, la musique tu la laisses",
        "I'd like a picture of a snowman",
        "I love music",
        "play it again",
        "that was a nice song",
        "the album cover",
    ],
)
def test_what_names_no_music_is_not_searched_for(said: str) -> None:
    assert gist.to_play(said, gist.Gist("play", 0.99), Judge("play", named=1.0)) is None


def test_the_model_must_agree_that_music_is_named() -> None:
    assert gist.to_play("I want to hear Nina Simone", gist.Gist("play", 0.99), Judge("play", named=0.2)) is None
    assert gist.to_play("I want to hear Nina Simone", gist.Gist("play", 0.99), Silent()) is None
    assert gist.to_play("I want to hear Nina Simone", gist.Gist("play", 0.6), Judge("play")) is None


def test_the_everyday_question_is_left_out_only_if_the_kind_is_sure() -> None:
    assert not gist.Gist("act", 0.95).may_be_everyday
    assert gist.Gist("act", 0.8).may_be_everyday
    assert gist.Gist("computer", 0.99).may_be_everyday


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("which films are out this week", "place"),
        ("any good jazz concerts in my area", "place"),
        ("what happened in the world this month", "news"),
        ("how warm is it", "weather"),
        ("will my umbrella be of any use tomorrow", "weather"),
        ("do I need my sunscreen this afternoon", "weather"),
        ("how old was Mozart when he died", "fact"),
        ("how many goals has Pelé scored in his career", "fact"),
        ("any updates on the elections", "news"),
        ("when is Shakira's birthday", "fact"),
        ("is there a traffic report for Lyon", "way"),
        ("how do you use the word set", "fact"),
        ("recommend a good video game", "fact"),
        ("quels films passent cette semaine", "place"),
        ("quel restaurant est bien dans ma région", "place"),
        ("la température sera-t-elle plus basse cette nuit à Nice", "weather"),
        ("dois-je mettre de l'écran solaire", "weather"),
        ("où est le bureau de tabac le plus proche", "place"),
        ("les dernières mises à jour sur l'élection", "news"),
        ("combien de pays font partie de l'Union européenne", "fact"),
    ],
)
def test_words_that_only_sound_personal_do_no_harm(said: str, kind: str) -> None:
    assert look(said, kind, private=0.02) is not None


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("how warm is my processor", "weather"),
        ("what's the temperature of the graphics card in this laptop", "weather"),
        ("which photos did I take this week", "fact"),
        ("what does the word document say", "fact"),
        ("any updates on my download", "news"),
        ("what is the status of this file", "fact"),
        ("what did he say about it", "fact"),
        ("when is my wife's birthday", "fact"),
        ("quels fichiers j'ai ouverts cette semaine", "fact"),
        ("qu'est-ce que ma mère a écrit", "fact"),
    ],
)
def test_words_that_are_personal_still_do(said: str, kind: str) -> None:
    assert look(said, kind, sure=1.0, private=0.0) is None


def test_other_kinds_need_more_certainty_for_an_everyday_action() -> None:
    assert gist.Gist("own", 0.85).is_hardly_everyday
    assert gist.Gist("act", 0.85).is_hardly_everyday
    # "Get rid of everything in the bin" looks a little like a task for a program and is none.
    assert not gist.Gist("act", 0.6).is_hardly_everyday
    assert not gist.Gist("computer", 0.6).is_hardly_everyday
    assert not gist.Gist("talk", 0.99).is_hardly_everyday


class Both(Judge):
    """A model that is asked for the kind and for the action."""

    def __init__(self, kind: str, sure: float, does: str, how: float, all_: float = 0.9) -> None:
        super().__init__(kind, sure, private=0.01, also={"fact": sure} if kind == "fact" else None)
        self.does, self.how, self.all_ = does, how, all_

    def choose(self, state: Any, instructions: str, options: dict[str, str]) -> Choice:
        if "volume_up" not in options:
            return super().choose(state, instructions, options)
        self.asked.append("which action")
        return Choice(self.does, self.how, self.how, {self.does: self.how})

    def probability(self, state: Any, instructions: str, yes: str, no: str) -> float:
        if "content" in instructions:
            self.asked.append("is it all")
            return self.all_
        return super().probability(state, instructions, yes, no)


def does(said: str, judge: Any) -> str:
    found = gist.judged(said, judge)
    return "" if found is None else f"web: {found.about}" if isinstance(found, Lookup) else found.do


@pytest.mark.parametrize(
    ("said", "judge", "wanted"),
    [
        # Two kinds of answer fit; the action is the surer one.
        ("so what sort of stuff can I ask you", Both("fact", 0.7, "help", 0.97), "help"),
        ("get rid of everything in the recycle bin for good", Both("act", 0.35, "bin_empty", 0.94), "bin_empty"),
        ("popping out for a coffee, lock it up so nobody snoops", Both("home", 0.58, "lock", 0.7), "lock"),
        ("no more notifications till I've finished my essay", Both("own", 0.78, "quiet", 0.96), "quiet"),
        # A kind that is all but sure is not overruled by a likely action, only by a certain one.
        ("I could do with a bit more light", Both("home", 0.88, "brighter", 0.7), ""),
        ("I could do with a bit more light", Both("home", 0.88, "brighter", 0.7, all_=0.99), "brighter"),
        # No action fits, and more likely than not it is for the web.
        ("why does blue light keep people awake", Both("fact", 0.65, "other", 0.9),
         "web: why does blue light keep people awake"),
        ("why does blue light keep people awake", Both("fact", 0.55, "other", 0.9), ""),
    ],
)  # fmt: skip
def test_kind_and_action_are_weighed_against_each_other(said: str, judge: Any, wanted: str) -> None:
    assert does(said, judge) == wanted


def test_a_sure_question_for_the_web_needs_no_second_opinion() -> None:
    judge = Both("fact", 0.95, "help", 0.99)

    assert does("who painted the Night Watch", judge) == "web: who painted the Night Watch"
    assert "which action" not in judge.asked


def test_a_sure_task_for_a_program_goes_straight_to_the_planner() -> None:
    judge = Both("act", 0.95, "volume_up", 0.99)

    assert does("make the heading louder and bolder", judge) == ""
    assert "which action" not in judge.asked


def test_a_model_that_is_silent_decides_nothing() -> None:
    assert gist.judged("who painted the Night Watch", Silent()) is None


# "Am I free on Friday" has no word such as "my" in it, and still only the owner's calendar knows. The fixed rules have
# to say so, because the model does not always see it.
@pytest.mark.parametrize(
    "said",
    [
        "am I free at five on Monday",
        "are we still busy on Saturday",
        "am I late for anything",
        "I am off on Friday, right?",
        "will I be available after lunch",
        "when am I seeing Ines",
        "who am I meeting after lunch",
        "what are we doing on Sunday",
        "what do I have on Thursday",
        "what else do I have to do today",
        "what have I got tomorrow morning",
        "do I have anything on Wednesday",
        "do we have any plans tonight",
        "where do I have to be at nine",
        "when do I work next week",
        "suis-je pris lundi à dix heures",
        "est-ce que je suis libre jeudi",
        "je suis disponible ce soir ?",
        "sommes-nous occupés samedi",
        "est-ce qu'on est libres dimanche",
        "suis-je en retard",
        "quand vois-je Inès",
        "qui est-ce que je rencontre après le déjeuner",
        "qu'est-ce que je fais dimanche",
        "qu'est-ce que j'ai jeudi",
        "qu'est-ce qu'on a de prévu demain",
        "est-ce que j'ai quelque chose mercredi",
        "je travaille quand la semaine prochaine",
        "tweet that the bakery is closed",
        "new tweet about the rain",
        "nouveau tweet sur la pluie",
        "publie que la boulangerie est fermée",
        "post that the bakery is closed",
        "check Outlook",
        "check Gmail for anything from Ines",
        "regarde Outlook",
    ],
)
def test_the_owners_own_time_and_messages_never_leave(said: str) -> None:
    for kind in gist.ON_THE_WEB:
        assert look(said, kind, sure=1.0, private=0.0) is None, kind


@pytest.mark.parametrize(
    ("said", "kind"),
    [
        ("am I allowed to park in Paris on Sundays", "fact"),
        ("where can I eat pizza", "place"),
        ("how do I boil an egg", "fact"),
        ("what do I need to renew a passport", "fact"),
        ("what do I have to bring to renew a passport", "fact"),
        ("what do I do about a wasp sting", "fact"),
        ("when will we see the next eclipse", "fact"),
        ("when do we change the clocks", "fact"),
        ("is the museum free on Sunday", "place"),
        ("is the post office open today", "place"),
        ("post office opening hours", "place"),
        ("latest tweet by the BBC", "news"),
        ("tweets from the BBC", "news"),
        ("what is a tweet", "fact"),
        ("are we going to get rain on Friday", "weather"),
        ("check the weather in Oslo", "weather"),
        ("où puis-je manger une pizza", "place"),
        ("comment puis-je faire des crêpes", "fact"),
        ("dois-je payer pour le musée", "fact"),
        ("l'entrée du musée est-elle libre dimanche", "place"),
        ("quand est-ce qu'on a inventé le vélo", "fact"),
        ("quand est-ce qu'on change d'heure", "fact"),
        ("qu'est-ce qu'on a découvert sur Mars", "fact"),
        ("poste de police le plus proche", "place"),
    ],
)
def test_a_question_for_everybody_may_still_leave(said: str, kind: str) -> None:
    assert look(said, kind, private=0.02) is not None
