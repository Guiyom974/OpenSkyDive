"""Known web sites: how to reach them, how to read headlines from a page, and how Gmail's compose page is laid out.

No Windows calls here, so all of it can be tested with plain data. Addresses are put together by code from search words;
a model never writes one. Also finds the first result link of any page, and tells an error page from a real one.
"""

from __future__ import annotations

import ipaddress
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urldefrag, urlsplit

from openskydive.geometry import Rect
from openskydive.language import fold
from openskydive.state import Element, Snapshot, clean, words

THIS_PAGE = "this page"
BROWSERS = frozenset("chrome.exe msedge.exe firefox.exe brave.exe opera.exe vivaldi.exe arc.exe".split())

# Addresses of 7000 characters arrive complete through Windows and Firefox (measured); web servers refuse them from
# about 8000 on.
MAX_URL = 7000
# What the local model gets of a page, and the size of the passages that are chosen from it.
MAX_PAGE_TEXT, MAX_PASSAGE = 5800, 360
MIN_SENTENCE = 60


@dataclass(frozen=True)
class Site:
    """A web site that can be searched. ``mark`` is part of the page title once the right page is there."""

    name: str
    address: str
    mark: str

    def url(self, about: str) -> str:
        """Return the address of the search results for ``about``."""
        return self.address + quote(about, safe="")


SITES = {
    "google news": Site("Google News", "https://news.google.com/search?q=", "google news"),
    "google": Site("Google", "https://www.google.com/search?q=", "google"),
    "wikipedia": Site("Wikipedia", "https://en.wikipedia.org/w/index.php?search=", "wikipedia"),
}


@dataclass(frozen=True)
class Piece:
    """One bit of text on a page, in reading order: ``kind`` is ``Text`` or ``Hyperlink``."""

    kind: str
    text: str


@dataclass(frozen=True)
class Page:
    """The page in front of a browser window, or the document of another app."""

    title: str
    pieces: tuple[Piece, ...]
    # The running text as the program reports it, with pictures and frames as U+FFFC.
    raw: str = ""

    def gist(self, about: str = "") -> str:
        """Return the sentences of the page, without menus, buttons and other short bits.

        Short lines stay only where they carry a word of ``about``, such as a price next to a product name. Of a long
        page, the beginning stays and the passages that share the rarest words with ``about``, in their order.
        """
        wanted = {w for w in words(about) if len(w) > 2}
        lines = dict.fromkeys(" ".join(line.split()) for line in re.split(r"[\r\n\ufffc]+", self.raw))
        kept = [line for line in lines if len(line) >= MIN_SENTENCE or (len(line) > 12 and wanted & words(line))]
        if not kept:
            kept = list(dict.fromkeys(" ".join(p.text.split()) for p in self.pieces))
        return "\n".join(_best([part for line in kept for part in _passages(line)], wanted))


def _passages(line: str) -> list[str]:
    """Cut a paragraph into passages that end with a sentence where possible."""
    parts: list[str] = []
    for sentence in re.split(r"(?<=[.!?。！？])\s+", line):
        if parts and len(parts[-1]) + len(sentence) < MAX_PASSAGE:
            parts[-1] += f" {sentence}"
        else:
            parts += [sentence[i : i + MAX_PASSAGE] for i in range(0, len(sentence), MAX_PASSAGE)]
    return parts


def _best(parts: Sequence[str], wanted: set[str]) -> list[str]:
    """Choose the passages that fit into :data:`MAX_PAGE_TEXT`."""
    fitting = [words(part) & wanted for part in parts]
    often = Counter(word for found in fitting for word in found)
    # Every page begins with what it is about; after that, a word in two passages says more than one in fifty.
    by_value = sorted(range(len(parts)), key=lambda i: -sum(1 / often[w] for w in fitting[i]))
    chosen: set[int] = set()
    room = MAX_PAGE_TEXT
    for limit, order in ((MAX_PAGE_TEXT * 2 // 3, range(len(parts))), (0, by_value)):
        for i in order:
            if room <= limit:
                break
            if i not in chosen and len(parts[i]) < room:
                chosen.add(i)
                room -= len(parts[i]) + 1
    return [parts[i] for i in sorted(chosen)]


@dataclass(frozen=True)
class Headline:
    """One news item, word for word as the page shows it."""

    title: str
    source: str
    age: str = ""

    def line(self) -> str:
        """Return the item as one line."""
        return f"{self.title} ({', '.join(p for p in (self.source, self.age) if p)})"


def headlines(pieces: Iterable[Piece]) -> tuple[Headline, ...]:
    """Find the news items on a Google News page.

    The page names the source first, then comes a link called "title - source - age - By author". Splitting at the
    source instead of at words such as "ago" works in every language.
    """
    found: dict[str, Headline] = {}
    source = ""
    for piece in pieces:
        text = " ".join(piece.text.split())
        if piece.kind != "Hyperlink":
            source = text or source
            continue
        title, mark, rest = text.rpartition(f" - {source} - ") if source else ("", "", "")
        if mark and title:
            found.setdefault(title, Headline(title, source, rest.split(" - ")[0]))
    return tuple(found.values())


# --- Gmail ------------------------------------------------------------------------------------------------------------

COMPOSE = "https://mail.google.com/mail/?view=cm&fs=1&tf=1"
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def compose_url(subject: str, body: str, address: str = "") -> str:
    """Return the address that opens Gmail with a new, filled-in mail. Opening it sends nothing.

    Raises:
        ValueError: if the mail is too long for an address.
    """
    url = f"{COMPOSE}&su={quote(subject, safe='')}&body={quote(body, safe='')}"
    if address:
        url += f"&to={quote(address, safe='@')}"
    if len(url) > MAX_URL:
        raise ValueError("the mail is too long")
    return url


def is_address(text: str) -> bool:
    """Return whether ``text`` is one plain mail address."""
    return bool(_ADDRESS.fullmatch(text.strip()))


@dataclass(frozen=True)
class ComposeForm:
    """The fields of Gmail's compose page."""

    subject: Element
    body: Element


def compose_form(elements: Sequence[Element], subject: str, body: str) -> ComposeForm | None:
    """Find the fields of the mail that was just opened, by what they contain.

    Their names depend on the language of Gmail, and an older mail may be open in another tab; the contents settle both.
    """

    def squeeze(text: str) -> str:
        return re.sub(r"\s+", "", text).casefold()

    edits = [e for e in elements if e.type == "Edit" and not e.offscreen]
    head = next((e for e in edits if squeeze(e.value) == squeeze(subject)), None)
    text = next((e for e in edits if e is not head and squeeze(body) in squeeze(e.value)), None)
    return ComposeForm(head, text) if head and text else None


def suggestions(elements: Iterable[Element], name: str) -> list[Element]:
    """Return the entries of Gmail's list that fit ``name``, one per mail address."""
    wanted = words(name)
    fitting: dict[str, Element] = {}
    for element in elements:
        address = _ADDRESS.search(element.name)
        if element.type == "ListItem" and address and wanted <= words(element.name):
            fitting.setdefault(address[0].casefold(), element)
    return list(fitting.values())


def wants_sign_in(title: str) -> bool:
    """Return whether the browser shows a sign-in or consent page of Google instead of what was asked for."""
    folded = clean(title, 200).casefold()
    return any(mark in folded for mark in ("sign in", "google accounts", "before you continue", "private and secure"))


# --- any page (used by macros) ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tab:
    """A browser tab. ``number`` identifies it as long as it is open."""

    number: tuple[int, ...]
    title: str
    selected: bool


@dataclass(frozen=True)
class Area:
    """A part of a page with a meaning, such as ``navigation``, ``heading`` or ``listitem``."""

    role: str
    rect: Rect


# Links in these areas lead around a site instead of to its results.
_ASIDE = frozenset({"navigation", "banner", "contentinfo", "search", "complementary"})
_ADVERT = re.compile(
    r"doubleclick\.net|googleadservices|/aclk\b|/pagead/|[?&]ad_(?:domain|provider|type)=|bing\.com/aclick|"
    r"amazon-adsystem|taboola|outbrain",
    re.IGNORECASE,
)
_ADVERT_NAME = re.compile(r"^(?:ad|ads|sponsored|advertisement|anzeige|annonce)\b", re.IGNORECASE)
_SKIPPING = re.compile(r"^(?:skip|jump) to\b", re.IGNORECASE)
MIN_LIST, MIN_ITEM_WIDTH_PX = 3, 250
# Browsers show these in every language: Chromium an error code, Firefox a link to its help pages.
_CHROMIUM_ERROR = re.compile(r"\b(?:ERR|DNS|NET)_[A-Z][A-Z_]+\b")
_FIREFOX_HELP = "support.mozilla.org/1/firefox/"
_ROBOT_CHECK = re.compile(
    r"unusual traffic|are you (?:a )?(?:robot|human)|verify (?:that )?you are (?:a )?human|captcha|"
    r"checking your browser|just a moment\.\.\.",
    re.IGNORECASE,
)
_CAPTCHA_UI = re.compile(
    r"\b(?:i(?:'|’)?m not a robot|i am not a robot|je ne suis pas un robot|"
    r"verify (?:that )?you are (?:a )?human|verifiez que vous etes humain|"
    r"recaptcha|hcaptcha|cloudflare turnstile|turnstile|complete the captcha|solve the captcha|"
    r"are you (?:a )?(?:robot|human)|unusual traffic|checking your browser)\b",
    re.IGNORECASE,
)
_TWO_FACTOR_UI = re.compile(
    r"\b(?:two[- ]factor authentication|2[- ]factor authentication|two[- ]step verification|2[- ]step verification|"
    r"validation en deux etapes|authentification a deux facteurs|"
    r"enter (?:the )?(?:6[- ]digit |security |verification |one[- ]time |2fa |otp )code|"
    r"one[- ]time (?:passcode|password|code)|authenticator app|"
    r"code de verification|code a usage unique|enter otp|security code sent to)\b",
    re.IGNORECASE,
)
_CAPTCHA_CONTROL = re.compile(
    r"\b(?:i(?:'|’)?m not a robot|i am not a robot|je ne suis pas un robot|"
    r"verify (?:that )?you are (?:a )?human|verifiez que vous etes humain|"
    r"recaptcha|hcaptcha|cloudflare turnstile|captcha)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HumanChallenge:
    """A CAPTCHA or 2FA prompt detected on screen that only the human owner may complete (CR55)."""

    kind: Literal["captcha", "2fa"]
    reason: str
    signature: str
    element: Element | None = None


def is_captcha_control(element: Element) -> bool:
    """Return whether ``element`` is a CAPTCHA / anti-bot verification widget that must never be clicked (CR55)."""
    folded = fold(element.name).casefold()
    return bool(folded) and len(folded) <= 140 and bool(_CAPTCHA_CONTROL.search(folded))


def needs_human_handoff(seen: Snapshot) -> HumanChallenge | None:
    """Detect CAPTCHA or 2FA prompts in ``seen`` so the task pauses for human completion (CR55).

    Inspects the active window title and short visible UI controls (never long ``Document`` bodies, so reading an
    article about CAPTCHAs never false-triggers). Never solves or interacts with challenges.
    """
    active = seen.active
    if active is None:
        return None
    title_folded = fold(active.title).casefold()
    if match := _CAPTCHA_UI.search(title_folded):
        return HumanChallenge(
            "captcha",
            f'window "{clean(active.title, 60)}" asks for human verification',
            f"{active.hwnd}:captcha:{match.group(0).casefold()}",
        )
    if match := _TWO_FACTOR_UI.search(title_folded):
        return HumanChallenge(
            "2fa",
            f'window "{clean(active.title, 60)}" asks for two-factor verification',
            f"{active.hwnd}:2fa:{match.group(0).casefold()}",
        )
    for el in seen.reachable():
        if el.offscreen or el.type == "Document" or not el.name or len(el.name) > 140:
            continue
        folded = fold(el.name).casefold()
        if match := _CAPTCHA_UI.search(folded):
            return HumanChallenge(
                "captcha",
                f'control "{clean(el.name, 60)}" asks for human verification',
                f"{active.hwnd}:captcha:{match.group(0).casefold()}",
                el,
            )
        if match := _TWO_FACTOR_UI.search(folded):
            return HumanChallenge(
                "2fa",
                f'control "{clean(el.name, 60)}" asks for two-factor verification',
                f"{active.hwnd}:2fa:{match.group(0).casefold()}",
                el,
            )
    return None


def first_result(links: Sequence[Element], areas: Sequence[Area], address: str) -> Element | None:
    """Return the first link that is a result of the page ``address``, in reading order.

    Results are links in a heading (as on search engines), else links in a list of wide entries, else the first link
    that is not part of the navigation. Advertisements, jump links and links to the page itself never count.
    """
    here = urldefrag(address)[0]
    aside = [a.rect for a in areas if a.role in _ASIDE]

    def counts(link: Element) -> bool:
        return (
            bool(link.name.strip())
            and link.rect.width > 2
            and link.rect.height > 2
            and link.value.startswith(("https://", "http://"))
            and urldefrag(link.value)[0] != here
            and not not_a_result(link.value, link.name)
            and not any(rect.contains(link.rect.center) for rect in aside)
        )

    useful = [link for link in links if counts(link)]
    headings = [a.rect for a in areas if a.role == "heading"]
    entries = [a.rect for a in areas if a.role == "listitem" and a.rect.width >= MIN_ITEM_WIDTH_PX]
    in_heading = [
        link
        for link in useful
        if any(rect.contains(link.rect.center) or link.rect.contains(rect.center) for rect in headings)
    ]
    in_list = [link for link in useful if any(rect.contains(link.rect.center) for rect in entries)]
    lists = in_list if len(entries) >= MIN_LIST else []
    return next(iter(in_heading or lists or useful), None)


def not_a_result(address: str, name: str) -> bool:
    """Return whether a link is an advertisement or a jump link ("Skip to content"), which never count as results."""
    name = name.strip()
    return bool(_ADVERT.search(address) or _ADVERT_NAME.search(name) or _SKIPPING.search(name))


def page_problem(text: str, links: Iterable[str]) -> str:
    """Say what is wrong if the browser shows an error instead of a page; empty if nothing is.

    A page that a server sends together with an error, such as "404", looks like any other page here.
    """
    if any(_FIREFOX_HELP in link for link in links) or (len(text) < 2000 and _CHROMIUM_ERROR.search(text)):
        return "the page did not load"
    return ""


def asks_for_human(title: str, text: str) -> bool:
    """Return whether the page wants proof that no program uses it. Macros stop there and do not get around it."""
    return bool(_ROBOT_CHECK.search(title)) or (len(text) < 3000 and bool(_ROBOT_CHECK.search(text)))


def public_address(text: str) -> str | None:
    """Return ``text`` as a web address on the open internet, or ``None``.

    Addresses from a sheet may come from anybody. Opening one on the own computer or in the home network could reach a
    router or a printer, so those are refused; so is a name without a dot.
    """
    text = text.strip()
    if not text or re.search(r"\s", text) or len(text) > MAX_URL:
        return None
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").rstrip(".").casefold()
        _ = parts.port
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or parts.username or parts.password or "." not in host:
        return None
    if host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".home.arpa")):
        return None
    try:
        return text if ipaddress.ip_address(host).is_global else None
    except ValueError:
        # An ordinary name never ends in a digit. "127.1" or "0x7f.1" do; browsers read them as numbers.
        return None if host[-1].isdigit() else text
