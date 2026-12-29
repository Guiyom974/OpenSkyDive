"""Tests for the language packs (CR10): French commands take the same fast paths as their English twins.

Every case compares what the English code makes of the French command (after :func:`language.to_english`) with what it
makes of the English twin, so the English tests keep guarding both. Safety cases check that stop/yes/no stay code-only,
that a missing risk word still leads to a question, and that "n'envoie pas" takes back a permission.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from conftest import element, snapshot, window
from openskydive import errands, language, lookout, macro_words, policy, routines, schedule
from openskydive.language import LanguageError, read_number, to_english
from openskydive.macros import macro_name
from openskydive.policy import Policy, Tier
from openskydive.quick import quick_call
from openskydive.recent import Recent
from openskydive.steering import Earlier, correction
from openskydive.voice import understand_reply

FR = next(pack for pack in language.packs() if pack.code == "fr")


def english(said: str) -> str:
    found = to_english(said)
    assert found is not None, f"no rule for {said!r}"
    assert found.code == "fr"
    return found.text


# --- packs ---------------------------------------------------------------------------------------------------------


def test_english_and_french_are_the_main_packs() -> None:
    assert [pack.code for pack in language.packs()] == ["en", "fr"]
    assert FR.reviewed is False  # the French risk words await a native speaker's review


def write_pack(folder: Path, **changes: object) -> None:
    data = json.loads((language.PACKS_DIR / "fr.json").read_text("utf-8"))
    data.update(changes)
    (folder / "fr.json").write_text(json.dumps(data, ensure_ascii=False), "utf-8")


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"stop": []}, "stop"),
        ({"yes": []}, "yes"),
        ({"no": []}, "no"),
        ({"cancel": []}, "cancel"),
        ({"yes": ["d'accord"]}, "single words"),
        ({"commands": [{"say": "(unclosed", "mean": "x"}]}, "cannot be used"),
        ({"code": "de"}, "says it is"),
        ({"surprise": 1}, "cannot be used"),
    ],
)
def test_a_broken_pack_is_not_loaded(tmp_path: Path, changes: dict[str, object], why: str) -> None:
    write_pack(tmp_path, **changes)
    with pytest.raises(LanguageError, match=why):
        language.load("fr", tmp_path)


def test_a_missing_pack_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(LanguageError):
        language.load("fr", tmp_path)


# --- numbers -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "value"),
    [
        ("quinze", 15), ("vingt et un", 21), ("dix-sept", 17), ("soixante-dix", 70), ("soixante et onze", 71),
        ("soixante-dix-sept", 77), ("quatre-vingts", 80), ("quatre-vingt-douze", 92), ("quatre-vingt-dix-neuf", 99),
        ("septante-deux", 72), ("nonante", 90), ("cent", 100), ("42", 42), ("une", 1),
        ("deux trois", None), ("vingt-dix", None), ("dix-deux", None), ("bonjour", None), ("0", None), ("", None),
    ],
)  # fmt: skip
def test_french_numbers(said: str, value: int | None) -> None:
    assert read_number(said, FR.numbers) == value


# --- everyday commands ---------------------------------------------------------------------------------------------

EDITOR = snapshot(
    element(name="Enregistrer", id=1), element(name="Ouvrir", id=2), active=window("Doc - Word", "winword.exe")
)
BROWSER = snapshot(element(name="Envoyer", id=1), active=window("Page - Mozilla Firefox", "firefox.exe"))


def no_app(name: str) -> bool:
    return name == "paint"


@pytest.mark.parametrize(
    ("french", "twin", "seen"),
    [
        ("Fais défiler vers le bas", "scroll down", EDITOR),
        ("fais défiler vers le haut s'il te plaît", "scroll up", EDITOR),
        ("Va tout en bas de la page", "scroll to the bottom", EDITOR),
        ("annule ça", "undo that", EDITOR),
        ("Sélectionne tout", "select all", EDITOR),
        ("copie ça", "copy", EDITOR),
        ("zoome", "zoom in", EDITOR),
        ("reviens en arrière", "go back", EDITOR),
        ("Ferme cet onglet", "close this tab", BROWSER),
        ("ferme l'onglet", "close this tab", BROWSER),
        ("rouvre le dernier onglet", "reopen the last tab", BROWSER),
        ("Actualise la page", "refresh the page", BROWSER),
        ("nouvel onglet", "new tab", BROWSER),
        ("mets en gras", "make it bold", EDITOR),
        ("souligne-le", "underline it", EDITOR),
        ("Agrandis la fenêtre", "maximize the window", EDITOR),
        ("minimise la fenêtre", "minimize the window", EDITOR),
        ("affiche les numéros", "show numbers", EDITOR),
        ("cache les numéros", "hide the numbers", EDITOR),
        ("clique sur Enregistrer", "click Enregistrer", EDITOR),
        ("Clique sur le bouton Ouvrir", "click Ouvrir", EDITOR),
        ("appuie sur entrée", "press enter", EDITOR),
        ("appuie sur la touche échap", "press esc", EDITOR),
        ("Ouvre Paint", "open paint", EDITOR),
        ("peux-tu ouvrir Paint", "open paint", EDITOR),
        ("où est Enregistrer", "where is Enregistrer", EDITOR),
        ("Ouvre LinkedIn dans un nouvel onglet", "open LinkedIn in a new tab", EDITOR),
        ("ouvre le site de la BBC dans un autre onglet", "open BBC in a new tab", EDITOR),
        ("va sur linkedin.com", "go to linkedin.com", EDITOR),
        ("ouvre le site LinkedIn", "open the LinkedIn website", EDITOR),
    ],
)
def test_a_french_command_starts_without_the_model_like_its_english_twin(french: str, twin: str, seen: object) -> None:
    found = english(french)
    assert found.casefold() == twin.casefold()
    expected = quick_call(twin, seen, no_app, Recent())  # type: ignore[arg-type]
    assert expected is not None, "the English twin must itself be a fast path"
    assert quick_call(found, seen, no_app, Recent()) == expected  # type: ignore[arg-type]


@pytest.mark.parametrize(("french", "number"), [("clique sur sept", 7), ("clique sur le numéro quinze", 15),
                                                 ("numéro vingt-deux", 22), ("clique sur 3", 3)])  # fmt: skip
def test_numbers_on_the_screen_in_french(french: str, number: int) -> None:
    many = tuple(element(name=f"Row {n}", id=n) for n in range(1, 30))
    seen = snapshot(*many)
    recent = Recent()
    recent.show(many)
    found = quick_call(english(french), seen, no_app, recent)
    assert found is not None
    assert found.call.args["element"] == number


@pytest.mark.parametrize(("french", "twin"), [("encore", "again"), ("recommence", "again"),
                                              ("encore un peu", "a little more"),
                                              ("un peu plus", "a little more")])  # fmt: skip
def test_again_and_more(french: str, twin: str) -> None:
    assert english(french) == twin


@pytest.mark.parametrize(
    "said",
    [
        "écris bonjour dans le bloc-notes",
        "quelle heure est-il",
        "ouvre Paint puis dessine un chat",
        "clique sur Enregistrer et ferme la fenêtre",
        "scroll down",
        "",
        "x" * (language.MAX_REQUEST + 1),
    ],
)
def test_what_no_rule_fits_is_left_to_the_models(said: str) -> None:
    assert to_english(said) is None


def test_names_and_addresses_keep_their_letters() -> None:
    assert english("ouvre https://Example.com/Chemin") == "open https://Example.com/Chemin"
    assert english("clique sur Enregistrer Sous") == "click Enregistrer Sous"


# --- routines, macros, schedules, watching, corrections ------------------------------------------------------------


@pytest.mark.parametrize(
    ("french", "twin"),
    [
        ("quand je dis bonne nuit, réduis tout", "when i say bonne nuit, réduis tout"),
        ("enregistre les deux dernières demandes comme routine appelée matin",
         "save the last 2 requests as a routine called matin"),
        ("lance la routine matin", "run the routine matin"),
        ("supprime la routine matin", "delete the routine matin"),
        ("liste mes routines", "list my routines"),
        # The routine's request is a command itself, so it is put into English too.
        ("crée une routine appelée réveil qui ouvre Outlook", "create a routine called réveil: open Outlook"),
    ],
)  # fmt: skip
def test_routines_in_french(french: str, twin: str) -> None:
    found = english(french)
    assert found == twin
    assert routines.understand(found, ["matin"]) == routines.understand(twin, ["matin"]) is not None


def test_a_routine_name_said_with_or_without_accents_is_the_same() -> None:
    assert routines.routine_name("Réveil") == routines.routine_name("reveil") == "reveil"


KNOWN = ["verificateur_de_liens", "prix"]


@pytest.mark.parametrize(
    ("french", "twin"),
    [
        ("lance la macro vérificateur de liens pour les 15 premières lignes",
         "run the macro verificateur de liens for the first 15 rows"),
        ("lance la macro vérificateur de liens pour les quinze premières lignes",
         "run the macro verificateur de liens for the first 15 rows"),
        ("exécute la macro prix pour les lignes 5 à 9", "run the macro prix for rows 5 to 9"),
        ("lance la macro prix à partir de la ligne 4", "run the macro prix from row 4"),
        ("teste la macro prix pour les 3 premières lignes", "test the macro prix for the first 3 rows"),
        ("lance la macro prix en mode test", "run the macro prix as a dry run"),
        ("liste mes macros", "list my macros"),
        ("que fait la macro prix", "what does the prix macro do"),
        ("supprime la macro prix", "delete the macro prix"),
        ("entre en mode macro", "enter macro mode"),
    ],
)  # fmt: skip
def test_macros_in_french(french: str, twin: str) -> None:
    found = english(french)
    assert macro_words.understand(found, KNOWN) == macro_words.understand(twin, KNOWN) is not None


def test_leaving_macro_mode_in_french() -> None:
    # Macro mode checks this while it listens, as it does for the English words.
    assert macro_words.discards(english("quitte le mode macro"))
    assert macro_words.discards(english("abandonne la macro"))


@pytest.mark.parametrize(
    ("description", "over", "count", "first", "stops"),
    [
        ("parcours les lignes de cette feuille et ouvre la page de chaque produit", "rows", None, None, False),
        ("pour les 12 premières lignes, ouvre le lien de la colonne Article", "rows", 12, None, False),
        ("pour les quinze premières lignes, ouvre la colonne Site", "rows", 15, None, False),
        ("pour chaque ligne à partir de la ligne 4, ouvre la page", "rows", None, 4, False),
        ("parcours la feuille, visite chaque site ; arrête tout si une page ne marche pas", "rows", None, None, True),
        ("fais défiler vers le bas et attends un peu, cinq fois", "times", 5, None, False),
        ("ouvre https://example.org puis clique sur Contact", "", None, None, False),
    ],
)
def test_french_descriptions_say_how_a_macro_repeats(
    description: str, over: str, count: int | None, first: int | None, stops: bool
) -> None:
    found = macro_words.repetition(description)
    assert (found.over, found.count, found.start, found.stops) == (over, count, first, stops)


def test_a_french_skip_sentence_becomes_a_condition() -> None:
    english_twin = macro_words.skip_condition("skip rows where the column En stock is not empty")
    found = macro_words.skip_condition("parcours la feuille. ignore les produits où En stock est rempli")
    assert found is not None
    assert found == english_twin


def test_a_french_macro_name_keeps_its_letters_without_accents() -> None:
    assert macro_name("vérificateur de liens") == "verificateur_de_liens"
    assert macro_words.find_name("vérificateur de liens pour", KNOWN) is not None


@pytest.mark.parametrize(("french", "twin"), [("pause", "pause"), ("attends un instant", "pause"),
                                              ("continue", "continue"), ("reprends", "continue")])  # fmt: skip
def test_holding_a_running_macro_in_french(french: str, twin: str) -> None:
    assert macro_words.steering(english(french)) == macro_words.steering(twin) is not None


@pytest.mark.parametrize(
    ("french", "twin"),
    [
        ("tous les lundis à 9 h, lance la macro prix", "every monday at 9, run the macro prix"),
        ("chaque jour à 8h30 lance la routine matin", "every day at 8:30, run the routine matin"),
        ("tous les jours ouvrés à 8 h 30, lance la routine matin", "every weekday at 8:30, run the routine matin"),
        ("le 1er de chaque mois à 9 h, lance la macro factures",
         "on the 1 of every month at 9, run the macro factures"),
        ("quand je déverrouille l'ordinateur, lance la routine matin",
         "when i unlock the computer, run the routine matin"),
        ("quand un PDF arrive dans Téléchargements, lance la macro factures",
         "when a pdf file lands in downloads, run the macro factures"),
        ("liste mes planifications", "list my schedules"),
        ("mets en pause toutes les planifications", "pause all schedules"),
    ],
)  # fmt: skip
def test_schedules_in_french(french: str, twin: str) -> None:
    found = english(french)
    assert found == twin
    assert schedule.understand(found) == schedule.understand(twin) is not None


@pytest.mark.parametrize(
    ("french", "twin"),
    [
        ("Préviens-moi quand la page dit expédié", "tell me when the page says expédié"),
        ("dis-moi quand Chargement disparaît", "tell me when Chargement disappears"),
        ("préviens-moi quand la page change", "tell me when the page changes"),
    ],
)
def test_watching_in_french(french: str, twin: str) -> None:
    found = english(french)
    assert found == twin
    assert lookout.understand(found) == lookout.understand(twin) is not None


def test_stop_watching_in_french() -> None:
    assert lookout.wants_stop(english("arrête de surveiller"))


EARLIER = Earlier("envoie le mail à Marc", "envoie le mail à Marc send", "running")


@pytest.mark.parametrize("french", ["non, n'envoie pas le mail", "en fait, n'envoie pas le mail"])
def test_a_french_correction_takes_back_the_permission_to_send(french: str) -> None:
    corrected = correction(english(french), EARLIER)
    assert corrected is not None
    assert "n'envoie pas" in corrected.goal
    assert not {"envoie", "send"} & set(corrected.said.casefold().split())


def test_a_correction_carries_the_command_it_contains() -> None:
    assert english("non, ouvre Paint") == "no, open Paint"
    assert english("écris bonjour à la place") == "écris bonjour instead"


# --- safety --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("word", FR.stop)
def test_every_french_stop_word_stops_at_once(word: str) -> None:
    started = time.perf_counter()
    assert understand_reply(f"{word.capitalize()} !") == "stop"
    assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize(("said", "reply"), [("oui", "yes"), ("Oui merci", "yes"), ("non", "no"), ("annule", "no"),
                                             ("pas maintenant", "no"),
                                             ("oui mais pas le deuxième", "other")])  # fmt: skip
def test_french_replies(said: str, reply: str) -> None:
    assert understand_reply(said) == reply


PAGE = window("Commande - Mozilla Firefox", "firefox.exe")
NOTES = window("Notes - Bloc-notes", "notepad.exe")


@pytest.mark.parametrize(("name", "tier"), [("Envoyer", Tier.ASK_STRICT), ("Passer la commande", Tier.ASK_STRICT),
                                            ("Se connecter", Tier.ASK_STRICT), ("Supprimer", Tier.ASK),
                                            ("Ne pas enregistrer", Tier.ASK)])  # fmt: skip
def test_french_risk_words_ask(name: str, tier: Tier) -> None:
    assert Policy("").click(element(name=name), NOTES).tier >= tier


def test_a_missing_risk_word_still_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy, "_SENDING_WORDS", policy._SENDING_WORDS - {"envoyer"})
    # In Notepad every click runs; an ordinary app shows what a gap in the word list does.
    verdict = Policy("").click(element(name="Envoyer"), window("Formulaire", "formulaire.exe"))
    assert verdict.tier >= Tier.ASK  # unknown, so it asks: an extra question, never a silent click


def test_french_requests_reach_the_splitter() -> None:
    assert errands.may_have_parts("Résume ce PDF en cinq points")
    assert errands.may_have_parts("cherche les actualités sur l'IA puis écris un brouillon")
    assert not errands.may_have_parts("fais défiler vers le bas")


def test_the_bar_shows_the_french_words_and_the_task_gets_the_english(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from openskydive.app import App

    app = object.__new__(App)
    shown: list[str] = []
    submitted: list[tuple[object, ...]] = []
    # assignment: a stand-in with only the parts of the session that _request reads.
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False, macros=None, guiding=False, is_mode_command=lambda _text: False
    )
    app.guard = SimpleNamespace(request_stop=lambda: None, stops=0)  # type: ignore[assignment]
    app._running, app._open_question, app._earlier, app._earlier_ended = 0, None, None, 0.0
    app._show = lambda display, **_kw: shown.append(display.title)  # type: ignore[method-assign]
    # method-assign: the frame around the screen in use (CR12) would read the real screens.
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._tasks = SimpleNamespace(submit=lambda *args: submitted.append(args))  # type: ignore[assignment]
    app._request("Fais défiler vers le bas")
    assert shown == ["Fais défiler vers le bas"]
    _work, request = submitted[0]
    assert (request.goal, request.said, request.shown) == ("scroll down", "scroll down", "Fais défiler vers le bas")
    assert request.language == "fr"
    assert app._language == "fr"
    app._request("scroll up")
    assert app._language == ""


def test_short_answers_in_french() -> None:
    assert language.reply("Done.", "fr") == "C'est fait."
    assert language.reply("Something else.", "fr") == "Something else."
    assert language.reply("Done.", "de") == "Done."


def test_two_questions_at_once_are_both_translated() -> None:
    """A fixed sentence may stand beside one with names in it, before or after it."""
    assert (
        language.reply("Which one do you mean: Plan A or Plan B? What should the new name be?", "fr")
        == "Que voulez-vous dire : Plan A ou Plan B ? Quel doit être le nouveau nom ?"
    )
    assert (
        language.reply("What should I send? Who do you mean by 'him'?", "fr")
        == "Que dois-je envoyer ? De qui parlez-vous exactement ?"
    )


def test_a_name_with_a_question_mark_does_not_end_the_question() -> None:
    assert (
        language.reply("Which one do you mean: Contract or Lunch on Friday?, 09:12?", "fr")
        == "Que voulez-vous dire : Contract ou Lunch on Friday?, 09:12 ?"
    )


def test_a_question_of_the_planner_keeps_its_own_words() -> None:
    """Only the exact questions of the rules are translated; a similar one must not turn into another question."""
    for asked in ("What should I name the file?", "What should I delete from the list?", "Which one do you mean?"):
        assert language.reply(asked, "fr") == asked
