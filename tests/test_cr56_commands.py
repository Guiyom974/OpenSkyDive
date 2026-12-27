"""Tests for CR56: expanded commands, French direct/verbs, multilingual stops, polite thanks, multi-recipient limits."""

from __future__ import annotations

import pytest

from conftest import snapshot, window
from openskydive import approval, direct, language, limits, quick, turns, voice
from openskydive.limits import Constraints

BROWSER_SNAP = snapshot(active=window("Example - Google Chrome", "chrome.exe"))
EDITOR_SNAP = snapshot(active=window("Notes - Notepad", "notepad.exe"))


@pytest.mark.parametrize(
    ("phrase", "expected_host"),
    [
        ("open Gmail", "mail.google.com"),
        ("open YouTube", "youtube.com"),
        ("open GitHub", "github.com"),
        ("open Google Docs", "docs.google.com"),
        ("open Google Drive", "drive.google.com"),
        ("open Google Calendar", "calendar.google.com"),
        ("open Google Maps", "maps.google.com"),
        ("open Wikipedia", "en.wikipedia.org"),
        ("open ChatGPT", "chatgpt.com"),
        ("open Claude", "claude.ai"),
        ("open Notion", "notion.so"),
        ("open Reddit", "reddit.com"),
        ("open LinkedIn website", "linkedin.com"),
    ],
)
def test_zero_llm_web_properties_english_and_french(phrase: str, expected_host: str) -> None:
    """CR56: Common web properties open directly via open_url with zero LLM calls, in English and French."""
    found = quick.quick_call(phrase, BROWSER_SNAP, lambda _name: False)
    assert found is not None
    assert found.call.tool == "open_url"
    assert expected_host in found.call.args["url"]

    # French equivalent through language.to_english.
    fr = phrase.replace("open ", "ouvre ")
    tr = language.to_english(fr)
    assert tr is not None
    found_fr = quick.quick_call(tr.text, BROWSER_SNAP, lambda _name: False)
    assert found_fr is not None
    assert found_fr.call.tool == "open_url"
    assert expected_host in found_fr.call.args["url"]


def test_installed_desktop_app_keeps_priority_unless_web_qualified() -> None:
    """CR56: If Notion is installed as a desktop app, 'open Notion' opens the app; 'open Notion website' opens web."""
    app_open = quick.quick_call("open Notion", EDITOR_SNAP, lambda name: name == "notion")
    assert app_open is not None and app_open.call.tool == "open_app"

    web_open = quick.quick_call("open Notion website", EDITOR_SNAP, lambda name: name == "notion")
    assert web_open is not None and web_open.call.tool == "open_url"
    assert "notion.so" in web_open.call.args["url"]


def test_direct_google_web_search_fast_path_and_secret_refusal() -> None:
    """CR56: Direct web search fast-path uses safe URL encoding and refuses secret-looking queries."""
    for phrase in (
        "google python asyncio tutorial",
        "search google for python asyncio tutorial",
        "search web for python asyncio tutorial",
        "cherche sur google python asyncio tutorial",
    ):
        found = quick.quick_call(phrase, BROWSER_SNAP, lambda _name: False)
        assert found is not None, phrase
        assert found.call.tool == "open_url"
        assert found.call.args["url"] == "https://www.google.com/search?q=python+asyncio+tutorial"

    # French translation path too.
    tr = language.to_english("cherche sur google météo Paris")
    assert tr is not None
    found_fr = quick.quick_call(tr.text, BROWSER_SNAP, lambda _name: False)
    assert found_fr is not None and found_fr.call.tool == "open_url"
    assert found_fr.call.args["url"].startswith("https://www.google.com/search?q=")

    # Secret query must be refused without building a search URL.
    secret = quick.quick_call("google my password is hunter2", BROWSER_SNAP, lambda _name: False)
    assert secret is not None and secret.call.tool == "fail"


@pytest.mark.parametrize(
    ("phrase", "expected_tool", "expected_arg"),
    [
        ("next tab", "press", ("keys", "ctrl+tab")),
        ("previous tab", "press", ("keys", "ctrl+shift+tab")),
        ("reopen closed tab", "press", ("keys", "ctrl+shift+t")),
        ("refresh", "press", ("keys", "f5")),
        ("hard refresh", "press", ("keys", "ctrl+shift+r")),
        ("zoom in", "press", ("keys", "ctrl+plus")),
        ("zoom out", "press", ("keys", "ctrl+minus")),
        ("reset zoom", "press", ("keys", "ctrl+0")),
        ("find on page", "press", ("keys", "ctrl+f")),
        ("open history", "press", ("keys", "ctrl+h")),
        ("open downloads", "press", ("keys", "ctrl+j")),
        ("bookmark this page", "press", ("keys", "ctrl+d")),
        ("focus address bar", "press", ("keys", "ctrl+l")),
        ("go back", "press", ("keys", "alt+left")),
        ("go forward", "press", ("keys", "alt+right")),
        ("scroll to top", "scroll", ("direction", "top")),
        ("scroll to bottom", "scroll", ("direction", "bottom")),
        ("new window", "press", ("keys", "ctrl+n")),
        ("print", "press", ("keys", "ctrl+p")),
        ("select all", "press", ("keys", "ctrl+a")),
        ("copy", "press", ("keys", "ctrl+c")),
        ("cut", "press", ("keys", "ctrl+x")),
        ("redo", "press", ("keys", "ctrl+y")),
    ],
)
def test_expanded_browser_and_general_shortcuts(phrase: str, expected_tool: str, expected_arg: tuple[str, str]) -> None:
    """CR56: Expanded zero-model shortcuts resolve cleanly without a model."""
    found = quick.window_quick_call(phrase, BROWSER_SNAP, lambda _name: False)
    assert found is not None, phrase
    assert found.call.tool == expected_tool
    assert found.call.args[expected_arg[0]] == expected_arg[1]


@pytest.mark.parametrize(
    ("french", "expected_key"),
    [
        ("coupe", "ctrl+x"),
        ("imprime la page", "ctrl+p"),
        ("taille normale", "ctrl+0"),
        ("cherche dans la page", "ctrl+f"),
        ("ouvre l'historique", "ctrl+h"),
        ("ouvre les téléchargements", "ctrl+j"),
        ("ajoute aux favoris", "ctrl+d"),
        ("la barre d'adresse", "ctrl+l"),
        ("actualisation forcée", "ctrl+shift+r"),
        ("nouvelle fenêtre", "ctrl+n"),
    ],
)
def test_french_browser_shortcuts(french: str, expected_key: str) -> None:
    """CR56: French shortcut phrases translate and resolve via window_quick_call."""
    tr = language.to_english(french)
    assert tr is not None, french
    found = quick.window_quick_call(tr.text, BROWSER_SNAP, lambda _name: False)
    assert found is not None and found.call.tool == "press"
    assert found.call.args["keys"] == expected_key


def test_french_direct_reading_dictation_and_dangling_verbs() -> None:
    """CR56: direct.py handles French reading and dictation; turns.is_dangling_verb handles French verbs."""
    for phrase in (
        "lis cette page",
        "lis la fenêtre",
        "lis ce document",
        "lis cet écran",
        "lis-moi cette page",
        "s'il te plaît, lis cette page à voix haute",
    ):
        assert direct.wants_reading(phrase) is True, phrase
    assert direct.wants_reading("lis le livre demain") is False

    assert direct.dictation("dicte : Bonjour tout le monde.") == "Bonjour tout le monde."
    assert direct.dictation("s'il te plaît dicte Hello World") == "Hello World"

    fr_verbs = (
        "ouvre",
        "clique",
        "tape",
        "écris",
        "ecris",
        "envoie",
        "ferme",
        "supprime",
        "cherche",
        "lis",
        "mets",
        "va",
        "montre",
        "appelle",
    )
    for verb in fr_verbs:
        assert turns.is_dangling_verb(verb) is True, verb
    assert turns.is_dangling_verb("ouvre Notepad") is False


@pytest.mark.parametrize(
    "utterance",
    [
        "stop",
        "cancel",
        "abort",
        "arrête",
        "annule",
        "para",
        "detente",
        "cancela",
        "halt",
        "stopp",
        "abbrechen",
        "ferma",
        "pare",
        "cancelar",
        "停止",
        "取消",
        "止めて",
        "멈춰",
        "стоп",
        "توقف",
    ],
)
def test_multilingual_stop_words(utterance: str) -> None:
    """CR56: Multilingual emergency stop words trigger turns.is_stop(); cancel/stop classify cleanly in reply."""
    assert turns.is_stop(utterance) is True, utterance
    assert voice.understand_reply(utterance) in {"stop", "no"}, utterance


def test_named_stop_is_not_emergency_stop() -> None:
    """CR56: Named stops like 'stop the music' are not treated as emergency task stops."""
    assert turns.is_stop("stop the music") is False
    assert turns.is_stop("open Notepad") is False


@pytest.mark.parametrize("phrase", ["ok thanks", "okay thank you", "merci", "d'accord merci", "ok merci", "thanks"])
def test_polite_thanks_never_approve_confirmation(phrase: str) -> None:
    """CR56: Polite thanks never approve confirmations via approval.speech_counts or voice.understand_reply."""
    assert approval.is_polite_non_approval(phrase) is True
    assert approval.speech_counts(10.0, 11.0, 12.0, strict=False, text=phrase) is False
    assert voice.understand_reply(phrase) != "yes"


def test_explicit_yes_still_approves() -> None:
    """CR56: Explicit spoken yes after arming still approves non-strict confirmations."""
    assert approval.is_polite_non_approval("yes") is False
    assert approval.speech_counts(10.0, 11.0, 12.0, strict=False, text="yes") is True
    assert voice.understand_reply("yes") == "yes"
    assert voice.understand_reply("oui") == "yes"


def test_multi_recipient_exclusion_in_limits() -> None:
    """CR56: Multi-recipient exclusions ('not to Theo, Ada or Nora') capture every excluded recipient."""
    c_en = Constraints().update("send the update to Anna, not to Theo, Ada or Nora")
    assert c_en.excluded_targets == ("Theo", "Ada", "Nora")
    prompt = c_en.prompt()
    assert "Theo" in prompt and "Ada" in prompt and "Nora" in prompt

    c_en2 = Constraints().update("don't send to Theo, Ada, or Nora")
    assert c_en2.excluded_targets == ("Theo", "Ada", "Nora")

    c_fr = Constraints().update("envoie le rapport à Anna, pas à Theo, Ada ou Nora")
    assert c_fr.excluded_targets == ("Theo", "Ada", "Nora")

    # Combined constraints preserve excluded targets from both sides.
    merged = c_en.combined(Constraints().update("except Marek"))
    assert merged.excluded_targets == ("Theo", "Ada", "Nora", "Marek")
    # Non-recipient pronouns are ignored.
    assert limits.extract_excluded_targets("don't send it") == ()
