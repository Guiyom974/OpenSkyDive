"""Finds and hides key-like strings, Authorization headers and scheme credentials before text is sent or written (CR22).

One detector serves three places: :mod:`openskydive.helpers` refuses to send text that holds a key, :mod:`audit` masks
the step log, and :class:`MaskingFormatter` masks the app log (``data/openskydive.log``).

Since CR60 the configured secrets themselves are hidden as well, whatever their shape: the values of secret-named
environment variables (``POE_API_KEY``, ``GITHUB_TOKEN``, ...) and the Poe key of ``~/.poe.env`` are registered with
:func:`register_secret` and masked by :func:`mask` before any shaped pattern runs. Bare signed tokens (JWT), the
password of a ``user:password@`` URL and ``name_key = value`` lines are hidden too.

Entry points: :func:`holds_key`, :func:`mask`, :class:`MaskingFormatter`, :func:`register_secret`,
:func:`register_secrets_from_env`, :func:`clear_known_secrets`.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Mapping

# Shorter values are words, shortcuts and settings, so they are never taken for a secret (CR60).
MIN_SECRET_LENGTH = 8
# A setting is a secret when one whole segment of its name says so: "POE_API_KEY", "GITHUB_VALUE_SHAPE", "DB_PASSWORD".
# "KEYBOARD_LAYOUT" and "TOKENIZERS_PARALLELISM" do not count.
_SECRET_NAME = re.compile(r"(?i)(?:^|_)(?:api[_-]?key|key|token|secret|password|passwd|credentials?)(?:_|$)")
_lock = threading.Lock()
_known: tuple[str, ...] = ()

# Shapes of real keys and tokens. Each needs enough characters that words such as "sk-learn" or "hf_hub" do not match.
KEY_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
# A header or setting that carries a credential, in the forms "Authorization: Bearer x", "authorization=x" and
# '"Authorization": "Basic x"'. The name, the separator and the scheme stay; the whole value goes, because schemes such
# as Digest carry several parts (username="bob", response="..."): a quoted value up to its closing quote (escaped
# quotes inside it included), any other value up to the end of the line. The value may begin on the next line, after
# the separator or after the scheme, as pretty-printed JSON and wrapped log lines put it; a blank line ends the header.
_NEXT_LINE = r"(?:\r?\n[ \t]*)?"
# Between a scheme and its credential: spaces, or one line break with or without indentation.
_SCHEMES = r"(?:bearer|basic|digest|token|negotiate|ntlm)(?:[ \t]*\r?\n|[ \t])[ \t]*"
_HEADER = re.compile(
    rf"""(?ix)\b(?P<name>(?:proxy-)?authorization|x-api-key)(?P<sep>\\?['"]?[ \t]*[:=][ \t]*{_NEXT_LINE})
    (?:
        (?P<quote>\\?['"])(?P<quoted_scheme>{_SCHEMES})?(?:\\.|(?!(?P=quote))[^\\\r\n])*(?P<end>(?P=quote))?
      | (?P<scheme>{_SCHEMES})?[^\s'"][^\r\n]*
    )"""
)
# A bearer token on its own, as in "header bearer abc...". Short words after "bearer" are ordinary English.
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{12,}")
# A credential after another scheme with no header name before it, as in "write Basic dXNlcjpwYXNzd29yZA in the field"
# (CR18 review). These schemes are ordinary words as well ("basic settings", "negotiate the price"), so the credential
# (RFC 7235 token68) must be as long as a bearer token and look encoded: a digit, a capital right after a small letter,
# or "=" padding. "Basic Internationalization" and "token count" stay.
_SCHEME_CREDENTIAL = re.compile(
    r"\b((?i:basic|digest|negotiate|ntlm|token)\s+)"
    r"(?=[A-Za-z0-9._~+/-]*(?:[0-9]|[a-z][A-Z]|=))[A-Za-z0-9._~+/-]{12,}=*"
)
HIDDEN = "[hidden]"
# A value that is long and has a digit: the shape of a key rather than of a word (CR60).
_VALUE_SHAPE = r"(?=[A-Za-z0-9._~+/=-]{0,256}[0-9])[A-Za-z0-9._~+/=-]{16,}"
# A signed token (JWT) on its own, with no header before it.
_SIGNED_VALUE_SHAPE = re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{16,}")
# The password of "https://user:password@host": the user name stays.
_URL_PASSWORD = re.compile(r"(://[^/\s:@]+:)[^/\s@]+(?=@)")
# A setting that carries a secret, "api_key=...", "client-secret: ...", '"token": "..."': the name stays.
# The name must begin a word, so "monkey=" and "turkey_token" only match where a word really ends in key/token/secret.
_KEY_VALUE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9]{{1,32}}[_-]){{0,4}}(?:api|access|auth|client|private|secret)?"
    rf"[_-]?(?:key|token|secret)['\"]?[ \t]*[=:][ \t]*['\"]?){_VALUE_SHAPE}"
)


# Full PEM private-key blocks (header + base64 body + footer) must be masked completely, not just the header line.
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)")
_CARD_RUN = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


def _is_luhn_card(run: str) -> bool:
    digits = [int(c) for c in run if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    doubled = [d if i % 2 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits, len(digits) % 2)]
    return sum(doubled) % 10 == 0


def _looks_like_card(text: str) -> bool:
    """Return whether ``text`` contains a 13-19 digit Luhn-valid payment card number."""
    return any(_is_luhn_card(run) for run in _CARD_RUN.findall(text))


def known_secrets() -> tuple[str, ...]:
    """Return the registered secrets, longest first."""
    with _lock:
        return _known


def register_secret(value: str) -> bool:
    """Keep ``value`` so that :func:`mask` hides it and :func:`holds_key` finds it from now on (CR60).

    Returns whether it was kept: a value shorter than :data:`MIN_SECRET_LENGTH` is a word, not a secret.
    """
    global _known
    value = value.strip()
    if len(value) < MIN_SECRET_LENGTH:
        return False
    with _lock:
        if value not in _known:
            _known = tuple(sorted((*_known, value), key=len, reverse=True))
    return True


def register_secrets_from_env(env: Mapping[str, str] | None = None) -> int:
    """Register the values of the secret-named variables of ``env`` (the process environment by default).

    A value counts when its name has a segment such as ``KEY``, ``TOKEN``, ``SECRET`` or ``PASSWORD`` and it looks
    like a key: at least :data:`MIN_SECRET_LENGTH` characters with a digit in it. Returns how many were registered.
    """
    env = os.environ if env is None else env
    found = [
        value.strip()
        for name, value in env.items()
        if _SECRET_NAME.search(name)
        and len(value.strip()) >= MIN_SECRET_LENGTH
        and any(character.isdigit() for character in value)
    ]
    for value in found:
        register_secret(value)
    return len(found)


def clear_known_secrets() -> None:
    """Forget every registered secret (tests, and the end of a process that loaded another owner's)."""
    global _known
    with _lock:
        _known = ()


def holds_key(text: str) -> bool:
    """Return whether ``text`` holds a key, token, auth header, payment card or a registered secret."""
    return (
        any(secret in text for secret in _known)
        or bool(_PEM_BLOCK.search(text))
        or any(pattern.search(text) for pattern in KEY_PATTERNS)
        or bool(_HEADER.search(text))
        or bool(_BEARER.search(text))
        or bool(_SCHEME_CREDENTIAL.search(text))
        or bool(_SIGNED_VALUE_SHAPE.search(text))
        or bool(_URL_PASSWORD.search(text))
        or bool(_KEY_VALUE.search(text))
        or _looks_like_card(text)
    )


def mask(text: str) -> str:
    """Return ``text`` with secrets, keys, PEM blocks, cards, tokens and credentials replaced by ``[hidden]``."""
    for secret in _known:
        text = text.replace(secret, HIDDEN)
    text = _PEM_BLOCK.sub(HIDDEN, text)
    for pattern in KEY_PATTERNS:
        text = pattern.sub(HIDDEN, text)
    text = _HEADER.sub(_hide_header_value, text)
    text = _SIGNED_VALUE_SHAPE.sub(HIDDEN, text)
    text = _URL_PASSWORD.sub(rf"\g<1>{HIDDEN}", text)
    text = _KEY_VALUE.sub(rf"\g<1>{HIDDEN}", text)
    text = _SCHEME_CREDENTIAL.sub(lambda found: f"{found[1]}{HIDDEN}", text)
    text = _BEARER.sub(lambda found: f"{found[1]}{HIDDEN}", text)
    return _CARD_RUN.sub(lambda found: HIDDEN if _is_luhn_card(found[0]) else found[0], text)


def _hide_header_value(found: re.Match[str]) -> str:
    """Keep the header's name, separator, scheme and quotes from ``found``; replace its value by ``[hidden]``."""
    head = f"{found['name']}{found['sep']}"
    if found["quote"] is not None:
        return f"{head}{found['quote']}{found['quoted_scheme'] or ''}{HIDDEN}{found['end'] or ''}"
    return f"{head}{found['scheme'] or ''}{HIDDEN}"


class MaskingFormatter(logging.Formatter):
    """A log formatter that masks keys in the whole line: message, arguments and traceback alike."""

    def format(self, record: logging.LogRecord) -> str:
        """Format ``record`` as usual, then mask what came out."""
        return mask(super().format(record))


# The keys the process was started with are hidden from its first log line on (CR60).
register_secrets_from_env()
