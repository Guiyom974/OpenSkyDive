"""Finds and hides key-like strings, Authorization headers and scheme credentials before text is sent or written (CR22).

One detector serves three places: :mod:`openskydive.helpers` refuses to send text that holds a key, :mod:`audit` masks
the step log, and :class:`MaskingFormatter` masks the app log (``data/openskydive.log``).

Entry points: :func:`holds_key`, :func:`mask`, :class:`MaskingFormatter`.
"""

from __future__ import annotations

import logging
import re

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


def holds_key(text: str) -> bool:
    """Return whether ``text`` contains something that looks like a key, token, auth header, or payment card."""
    return (
        bool(_PEM_BLOCK.search(text))
        or any(pattern.search(text) for pattern in KEY_PATTERNS)
        or bool(_HEADER.search(text))
        or bool(_BEARER.search(text))
        or bool(_SCHEME_CREDENTIAL.search(text))
        or _looks_like_card(text)
    )


def mask(text: str) -> str:
    """Return ``text`` with keys, PEM blocks, payment cards, tokens and credentials replaced by ``[hidden]``."""
    text = _PEM_BLOCK.sub(HIDDEN, text)
    for pattern in KEY_PATTERNS:
        text = pattern.sub(HIDDEN, text)
    text = _HEADER.sub(_hide_header_value, text)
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
