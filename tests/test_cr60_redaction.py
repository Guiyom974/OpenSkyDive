"""Redaction hardening (CR60): configured secrets, bare signed tokens, URL passwords and key=value lines are hidden."""

from __future__ import annotations

import logging

import pytest

from openskydive import redact
from openskydive.redact import HIDDEN, MaskingFormatter, holds_key, mask

POE_KEY = "poe-7f3b9c2d1e4a6b8f0c5d"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"


@pytest.fixture(autouse=True)
def _clean_registry() -> None:
    """No test sees a secret another one registered."""
    redact.clear_known_secrets()


# --- configured secrets -----------------------------------------------------------------------------------------------


def test_a_registered_secret_is_hidden_whatever_its_shape() -> None:
    assert redact.register_secret(POE_KEY)
    text = f"helper failed for key {POE_KEY} on host example.com"
    masked = mask(text)
    assert POE_KEY not in masked and HIDDEN in masked and "example.com" in masked
    assert holds_key(text)


def test_a_short_value_is_no_secret_and_a_secret_is_registered_once() -> None:
    assert not redact.register_secret("hunter2")
    redact.register_secret(POE_KEY)
    redact.register_secret(POE_KEY)
    assert redact.known_secrets() == (POE_KEY,)


def test_the_longest_secret_goes_first() -> None:
    redact.register_secret("sk-abcdefghijklmnop1234")
    redact.register_secret("sk-abcdefghijklmnop1234567890")
    assert mask("key sk-abcdefghijklmnop1234567890 end") == f"key {HIDDEN} end"


def test_secrets_of_the_environment_are_registered_by_their_names() -> None:
    env = {
        "POE_API_KEY": POE_KEY,
        "GITHUB_TOKEN": "ghp_" + "A1b2C3d4E5" * 3,
        "DB_PASSWORD": "correct-horse9battery",
        "KEYBOARD_LAYOUT": "00000409",
        "TOKENIZERS_PARALLELISM": "true",
        "UNRELATED_VALUE": "abcdefghijklmnop1234",
    }
    assert redact.register_secrets_from_env(env) == 3
    assert holds_key(f"token {POE_KEY}")
    assert mask("layout 00000409 parallel true") == "layout 00000409 parallel true"
    assert mask("abcdefghijklmnop1234") == "abcdefghijklmnop1234"


def test_the_process_environment_is_read_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENTYPED_TEST_API_KEY", "typ-1234567890abcdef")
    redact.register_secrets_from_env()
    assert "typ-1234567890abcdef" in redact.known_secrets()
    assert mask("sent typ-1234567890abcdef") == f"sent {HIDDEN}"


def test_the_poe_key_of_the_env_file_is_registered(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from pathlib import Path

    from openskydive import helpers

    monkeypatch.delenv("POE_API_KEY_PRIMARY", raising=False)
    monkeypatch.delenv("POE_API_KEY", raising=False)
    (tmp_path / ".poe.env").write_text(f'export POE_API_KEY="{POE_KEY}"\n', encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert helpers.poe_key() == POE_KEY
    assert holds_key(POE_KEY) and mask(POE_KEY) == HIDDEN


def test_a_registered_secret_never_reaches_a_helper_prompt() -> None:
    from openskydive.helpers import HelperError, _guarded

    redact.register_secret(POE_KEY)
    with pytest.raises(HelperError):
        _guarded(f"please summarise {POE_KEY}")


# --- new shapes -------------------------------------------------------------------------------------------------------


def test_a_bare_signed_token_is_hidden() -> None:
    assert mask(f"cookie session={JWT}; other=1") == f"cookie session={HIDDEN}; other=1"
    assert holds_key(JWT)


def test_the_password_of_a_url_is_hidden_and_the_user_stays() -> None:
    assert mask("connect to https://bob:S3cret-pass@db.internal:5432/x now") == (
        f"connect to https://bob:{HIDDEN}@db.internal:5432/x now"
    )
    assert mask("see https://example.com/path") == "see https://example.com/path"
    assert holds_key("postgres://app:pw12345678@localhost/db")


@pytest.mark.parametrize(
    "text",
    [
        f"api_key={POE_KEY}",
        f"API_KEY = '{POE_KEY}'",
        f'"client_secret": "{POE_KEY}"',
        f"token: {POE_KEY}",
        f"my_access-token={POE_KEY}",
        f"x_secret={POE_KEY}",
        "key = abcdef1234567890",
    ],
)
def test_a_setting_whose_name_says_secret_hides_only_its_value(text: str) -> None:
    masked = mask(text)
    assert POE_KEY not in masked or POE_KEY not in text
    assert HIDDEN in masked and holds_key(text)
    assert masked.lower().startswith(("api_key", '"client_secret"', "token", "my_access", "x_secret", "key"))


@pytest.mark.parametrize(
    "text",
    [
        "monkey = business and turkey = dinner",
        "the token count of 12 keys",
        "turn on Basic Internationalization",
        "a token count of 12",
        "the key word is elephant12345678 nine",
        "open https://example.com/a:b path",
    ],
)
def test_ordinary_text_stays_whole(text: str) -> None:
    assert mask(text) == text
    assert not holds_key(text)


def test_the_whole_authorization_header_rules_still_hold() -> None:
    assert mask("Authorization: Digest username=bob response=6629fae49393a05397450978507c4ef1") == (
        "Authorization: Digest [hidden]"
    )
    assert mask("Authorization:\n\nAccept: json") == "Authorization:\n\nAccept: json"


# --- where it applies -------------------------------------------------------------------------------------------------


def test_the_log_formatter_hides_a_registered_secret_and_the_new_shapes() -> None:
    redact.register_secret(POE_KEY)
    formatter = MaskingFormatter("%(message)s")
    for shown in (f"key {POE_KEY}", f"token {JWT}", "https://bob:pw12345678@host", f"api_key={POE_KEY}"):
        record = logging.LogRecord("t", logging.INFO, "", 1, "%s", (shown,), None)
        line = formatter.format(record)
        assert HIDDEN in line and POE_KEY not in line and JWT not in line and "pw12345678" not in line
