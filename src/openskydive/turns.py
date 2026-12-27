"""Deterministic end-of-turn advice for English and French speech (round 3, R13).

The words that live recognition has already shown decide how much silence ends the turn: a complete short command
("stop", "go on", "scroll down") ends it after 300 ms; an open end (a preposition, article, conjunction, filler word
or a verb that needs an object) waits 1.2 s; anything else, and every turn when live words are off, keeps today's
500 ms.
No model takes part, and a wrong guess costs at most 0.7 s, never a word.

The module also decides whether a completed utterance stops the running task: when it begins with a stop word ("stop,
wrong window"), the task stops and nothing else starts; a request that names what to stop ("stop the music") is not
such a stop.
"""

from __future__ import annotations

import re

from openskydive.language import fold

SHORT_S = 0.3
NORMAL_S = 0.5
OPEN_S = 1.2

_SHORT = frozenset(
    {
        "stop",
        "go on",
        "continue",
        "resume",
        "scroll down",
        "scroll up",
        "pause",
        "wait",
        "arrete",
        "arretez",
        "halte",
        "continuez",
        "reprends",
        "vas y",
        "attends",
        "defile vers le bas",
        "defile vers le haut",
    }
)

_OPEN_ENDS = frozenset(
    """
    to and the with my your a an for of at in from or but then
    um uh erm please
    send buy open write type put move select choose add delete
    et le la les un une des du de au aux avec pour mon ma mes
    ton ta tes dans sur par ou mais puis euh alors
    envoie ouvre ecris tape mets ajoute choisis supprime
    """.split()
)

_STOP = frozenset({"stop", "arrete", "arretez", "halte", "stoppe", "abandonne"})

# Multilingual emergency stop / cancel utterances recognized by is_stop() (CR56).
_STOP_LATIN = frozenset(
    "stop cancel abort arrete arretez arreter stoppe halte annule annulez annuler abandonne "
    "para parar detente cancela cancelar halt stopp abbrechen ferma fermati pare zatrzymaj anuluj".split()
)
_STOP_NON_LATIN = frozenset({"停止", "取消", "止めて", "やめて", "멈춰", "취소", "стоп", "отмена", "توقف", "إلغاء"})
_STOP_POLITE = frozenset({"please", "now", "stp", "svp", "bitte", "por", "favor", "per", "favore", "merci"})

_NAMED_STOP = re.compile(
    r"(?:stop|arrete|arretez|stoppe)\s+"
    r"(?:(?:the|my|this|le|la|les|mon|ma|ce|cette)\s+)?"
    r"(?:music|playback|timer|timers|watching|recording|"
    r"musique|minuteur|minuteurs|surveillance|enregistrement)"
    r"(?:\s+.*)?"
)


def normalize(text: str) -> str:
    """Return accent-insensitive words for endpoint advice."""
    return " ".join(re.findall(r"[a-z0-9]+", fold(text.casefold())))


def wait_for(text: str, *, live: bool = True) -> float:
    """Return the minimum silence appropriate to the current hypothesis."""
    if not live:
        return NORMAL_S

    normalized = normalize(text)
    if not normalized:
        return NORMAL_S

    if normalized in _SHORT:
        return SHORT_S

    tokens = normalized.split()
    if tokens[-1] in _OPEN_ENDS:
        return OPEN_S

    if len(tokens) >= 2 and tokens[-1].isdigit() and tokens[-2].isdigit():
        return OPEN_S

    return NORMAL_S


def is_stop(text: str) -> bool:
    """Return whether ``text`` is an emergency stop/cancel command in any supported language (CR56)."""
    stripped = re.sub(r"[.!?,;:¡¿。！？،]+", " ", text.casefold()).strip()
    if not stripped:
        return False
    raw_tokens = stripped.split()
    if any(tok in _STOP_NON_LATIN for tok in raw_tokens):
        return len(raw_tokens) <= 2
    folded_tokens = normalize(text).split()
    if not folded_tokens:
        return False
    if _NAMED_STOP.fullmatch(" ".join(folded_tokens)):
        return False
    return any(tok in _STOP_LATIN for tok in folded_tokens) and all(
        tok in _STOP_LATIN or tok in _STOP_POLITE for tok in folded_tokens
    )


_STOP_PREFIX = _STOP | frozenset("abort stopp para parar detente halt ferma fermati pare zatrzymaj".split())


def stop_prefix(text: str) -> bool:
    """Return whether the utterance begins with a possible stop command."""
    stripped = re.sub(r"[.!?,;:¡¿。！？،]+", " ", text.casefold()).strip()
    raw_tokens = stripped.split()
    if raw_tokens and raw_tokens[0] in _STOP_NON_LATIN:
        return True
    tokens = normalize(text).split()
    return bool(tokens and tokens[0] in _STOP_PREFIX)


def stops_task(text: str, *, running: bool) -> bool:
    """Classify a complete stop utterance without executing any trailing words."""
    if not running:
        return False
    norm = normalize(text)
    tokens = norm.split()
    if len(tokens) == 1 and tokens[0] in _STOP_LATIN:
        return True
    if not stop_prefix(text):
        return False
    return _NAMED_STOP.fullmatch(norm) is None


# Action verbs that need something to act on: a request made of only one of them cannot be carried out (R6, CR56).
_DANGLING = frozenset(
    "open click press type write send move scroll select choose delete close search find drag copy paste "
    "fill save print download upload play pause "
    "ouvre clique tape ecris envoie ferme supprime cherche lis mets va montre appelle".split()
)


def is_dangling_verb(text: str) -> bool:
    """Return whether a request is only an action verb with nothing to act on (R6, CR56)."""
    parts = fold(text.casefold()).strip(" .!?,;:").split()
    return len(parts) == 1 and parts[0] in _DANGLING
