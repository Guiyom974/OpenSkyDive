"""Manual check for a newer OpenSkyDive release on GitHub (CR19).

Only runs when the user explicitly asks (Tray > Check for updates, Settings, or ``openskydive update --check``).
Sends no identifiers beyond ``User-Agent: OpenSkyDive/<version>``, honours system proxies, uses a 10 s timeout,
and never downloads or installs files.
"""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from openskydive import __version__

RELEASES_URL = "https://api.github.com/repos/Guiyom974/OpenSkyDive/releases/latest"
TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 256 * 1024
_VERSION_PART = re.compile(r"\d+")


class UpdateError(RuntimeError):
    """The update check failed or returned an unusable answer."""


@dataclass(frozen=True)
class UpdateInfo:
    """Result of checking for a newer OpenSkyDive release."""

    current: str
    latest: str
    newer: bool
    notes_url: str
    summary: str


def _parse_version(tag: str) -> tuple[tuple[int, ...], int]:
    """Return a comparable ``(numeric_parts, stability)`` tuple from ``tag`` (e.g. ``v0.2.0``)."""
    cleaned = tag.strip().lstrip("vV")
    base, sep, _pre = cleaned.partition("-")
    numbers = tuple(int(part) for part in _VERSION_PART.findall(base))
    if not numbers:
        raise UpdateError(f"unrecognised version tag {tag!r}")
    return numbers, (0 if sep else 1)


def is_newer(latest: str, current: str) -> bool:
    """Return whether ``latest`` is strictly newer than ``current``."""
    try:
        latest_nums, latest_stable = _parse_version(latest)
        current_nums, current_stable = _parse_version(current)
    except UpdateError:
        return False
    width = max(len(latest_nums), len(current_nums))
    padded_latest = latest_nums + (0,) * (width - len(latest_nums))
    padded_current = current_nums + (0,) * (width - len(current_nums))
    if padded_latest != padded_current:
        return padded_latest > padded_current
    return latest_stable > current_stable


def _safe_notes_url(raw: object) -> str:
    """Accept only an ``https://`` release notes URL hosted on ``github.com``."""
    if not isinstance(raw, str):
        return ""
    candidate = raw.strip()
    if not candidate or len(candidate) > 300 or any(ord(c) < 32 for c in candidate):
        return ""
    parts = urlsplit(candidate)
    host = (parts.hostname or "").casefold()
    if parts.scheme != "https" or not (host == "github.com" or host.endswith(".github.com")):
        return ""
    return candidate


def _read_bounded_json(response: httpx.Response) -> object:
    """Read at most ``MAX_RESPONSE_BYTES`` from a 200 OK streaming response and decode JSON."""
    if response.status_code != 200:
        raise UpdateError(f"GitHub releases answered HTTP {response.status_code}")
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_RESPONSE_BYTES:
                raise UpdateError("release response was unexpectedly large")
        except ValueError:
            pass
    chunks = bytearray()
    for chunk in response.iter_bytes():
        chunks.extend(chunk)
        if len(chunks) > MAX_RESPONSE_BYTES:
            raise UpdateError("release response was unexpectedly large")
    try:
        return json.loads(chunks.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError("release response was not valid JSON") from exc


def check_for_updates(
    url: str = RELEASES_URL,
    current: str = __version__,
    timeout: float = TIMEOUT_S,
    *,
    client: httpx.Client | None = None,
    transport: httpx.BaseTransport | None = None,
) -> UpdateInfo:
    """Ask the GitHub releases API once for the latest version; never downloads or installs.

    Raises:
        UpdateError: if the URL is not HTTPS, the request fails, the response exceeds 256 KiB, or JSON is invalid.
    """
    if client is None and transport is None and urlsplit(url).scheme != "https":
        raise UpdateError("update checks require HTTPS")

    headers = {"User-Agent": f"OpenSkyDive/{current}", "Accept": "application/vnd.github+json"}
    try:
        if client is not None:
            with client.stream("GET", url, headers=headers) as response:
                payload = _read_bounded_json(response)
        else:
            with (
                httpx.Client(
                    # Windows' own certificate store: an antivirus that looks into HTTPS is known only there.
                    # Certificates are always checked.
                    verify=ssl.create_default_context(),
                    timeout=timeout,
                    trust_env=True,
                    follow_redirects=False,
                    transport=transport,
                ) as owned,
                owned.stream("GET", url, headers=headers) as response,
            ):
                payload = _read_bounded_json(response)
    except httpx.HTTPError as exc:
        raise UpdateError(f"could not reach GitHub releases ({type(exc).__name__})") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("tag_name"), str):
        raise UpdateError("release response missed tag_name")
    raw_tag = payload["tag_name"].strip()
    if not raw_tag or len(raw_tag) > 64 or any(ord(c) < 32 for c in raw_tag):
        raise UpdateError("release tag_name was invalid")
    _parse_version(raw_tag)

    latest = raw_tag.lstrip("vV") or raw_tag
    newer = is_newer(raw_tag, current)
    notes_url = _safe_notes_url(payload.get("html_url"))
    summary = (
        f"Newer version {latest} is available (current: {current})."
        if newer
        else f"OpenSkyDive {current} is up to date (latest: {latest})."
    )
    return UpdateInfo(current=current, latest=latest, newer=newer, notes_url=notes_url, summary=summary)
