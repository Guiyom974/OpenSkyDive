"""Recognises short everyday commands that need no model, such as "scroll down", "click Save" or "open Paint".

Only a request that consists of nothing but the command counts; "scroll down and click Save" is planned as usual. The
result is an ordinary :class:`~openskydive.tools.Call`, so the same policy, guard and checks apply as for a planned one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple
from urllib.parse import urlencode, urlunsplit

from openskydive import questions
from openskydive.config import Config
from openskydive.guard import TALK_KEYS
from openskydive.keys import UnknownKeyError, parse
from openskydive.language import fold
from openskydive.ocr import words_match
from openskydive.pages import BROWSERS as _BROWSERS
from openskydive.policy import holds_secret, program_names
from openskydive.recent import Recent
from openskydive.redact import holds_key
from openskydive.state import ACTIONABLE, Element, Snapshot, Window, word_list, words
from openskydive.tools import FILL_COLOURS, Call

# Fixed addresses of Windows' own Settings app. Nothing the user says becomes part of an address.
SETTINGS_PAGES = {
    "accessibility": "ms-settings:easeofaccess",
    "apps": "ms-settings:appsfeatures",
    "battery": "ms-settings:powersleep",
    "bluetooth": "ms-settings:bluetooth",
    "camera": "ms-settings:privacy-webcam",
    "date and time": "ms-settings:dateandtime",
    "default apps": "ms-settings:defaultapps",
    "display": "ms-settings:display",
    "language": "ms-settings:regionlanguage",
    "microphone": "ms-settings:privacy-microphone",
    "mouse": "ms-settings:mousetouchpad",
    "network": "ms-settings:network-status",
    "night light": "ms-settings:nightlight",
    "notification": "ms-settings:notifications",
    "notifications": "ms-settings:notifications",
    "personalization": "ms-settings:personalization",
    "power": "ms-settings:powersleep",
    "printer": "ms-settings:printers",
    "printers": "ms-settings:printers",
    "sound": "ms-settings:sound",
    "startup apps": "ms-settings:startupapps",
    "storage": "ms-settings:storagesense",
    "update": "ms-settings:windowsupdate",
    "vpn": "ms-settings:network-vpn",
    "wi-fi": "ms-settings:network-wifi",
    "wifi": "ms-settings:network-wifi",
    "windows update": "ms-settings:windowsupdate",
}

_SETTINGS = re.compile(r"(?:open|show|go to)(?: me)?(?: the)?(?: windows(?= (?!update)))? (.+?) settings(?: page)?")
_COLOUR_NAMES = "|".join(sorted(FILL_COLOURS, key=len, reverse=True))
# "paint a red car" asks for a new drawing, so after "paint" and "make" the thing must be a known one ("the ...").
_COLOUR_IT = re.compile(
    r"(?:i want you to |i(?:'d| would) like you to )?"
    r"(?:(?:colou?r|fill)(?: in)? |(?:paint|make|turn|i want|i(?:'d| would) like) (?=the |my |this |that )"
    r"|(?=the .+ should be ))(?P<what>.+?)"
    rf"(?: in| with| as| to be| should be)?(?: the colou?r)? (?P<colour>{_COLOUR_NAMES})(?: colou?r| paint)?"
)
# Closing the outline is part of filling, so "and close the gaps" or "draw extra lines if needed" adds nothing.
_MENDED = re.compile(
    r"(?:,? and|,? but|,)? (?:close|draw|add)(?: (?:the|any|all|some|extra|missing|more|its|open)){0,2}"
    r" (?:gaps?|lines?|outlines?)(?: first| (?:if|where|when) [^,;]+)?$"
)
# "make the brush yellow" chooses a colour for a tool; nothing on the sheet is meant.
_PAINT_TOOL = re.compile(r"\b(?:brush|pen|pencil|line|text|letters?|tool)\b")
_MORE_THAN_ONE = re.compile(rf",|;|\b(?:and|then|but|except|not|without|or|{_COLOUR_NAMES})\b")
_POLITE = re.compile(
    r"^(?:(?:please|now|ok|okay|hey|can you|could you|would you)[,\s]+)+|\s+(?:please|now|for me|a bit|a little)$",
    re.IGNORECASE,
)
_SHORTCUTS = {
    "undo": "ctrl+z", "undo that": "ctrl+z", "undo it": "ctrl+z", "redo": "ctrl+y", "redo that": "ctrl+y",
    "copy": "ctrl+c", "copy that": "ctrl+c", "copy this": "ctrl+c",
    "cut": "ctrl+x", "cut that": "ctrl+x", "cut this": "ctrl+x",
    "select all": "ctrl+a", "select everything": "ctrl+a",
    "print": "ctrl+p", "print this": "ctrl+p", "print the page": "ctrl+p", "print page": "ctrl+p",
    "print this page": "ctrl+p", "save this": "ctrl+s",
    "new window": "ctrl+n", "open a new window": "ctrl+n", "open new window": "ctrl+n",
    "zoom in": "ctrl+plus", "zoom out": "ctrl+minus",
    "reset zoom": "ctrl+0", "actual size": "ctrl+0", "default zoom": "ctrl+0",
    "find on page": "ctrl+f", "find in page": "ctrl+f", "search on page": "ctrl+f",
    "go back": "alt+left", "go forward": "alt+right",
    "page down": "pagedown", "page up": "pageup", "show the desktop": "win+d", "show desktop": "win+d",
}  # fmt: skip
_IN_BROWSER = {
    "new tab": "ctrl+t", "open a new tab": "ctrl+t", "next tab": "ctrl+tab",
    "refresh": "f5", "refresh the page": "f5", "reload": "f5", "reload the page": "f5",
    "hard refresh": "ctrl+shift+r", "hard reload": "ctrl+shift+r", "force refresh": "ctrl+shift+r",
    "previous tab": "ctrl+shift+tab", "last tab": "ctrl+9",
    "close tab": "ctrl+w", "close the tab": "ctrl+w", "close this tab": "ctrl+w",
    "reopen tab": "ctrl+shift+t", "reopen the tab": "ctrl+shift+t", "reopen closed tab": "ctrl+shift+t",
    "reopen the last tab": "ctrl+shift+t", "reopen the closed tab": "ctrl+shift+t",
    "open history": "ctrl+h", "show history": "ctrl+h", "browser history": "ctrl+h",
    "open downloads": "ctrl+j", "show downloads": "ctrl+j", "downloads": "ctrl+j",
    "bookmark this page": "ctrl+d", "bookmark page": "ctrl+d", "bookmark this": "ctrl+d", "add bookmark": "ctrl+d",
    "focus address bar": "ctrl+l", "address bar": "ctrl+l", "copy address": "ctrl+l", "select address bar": "ctrl+l",
}  # fmt: skip
# In a browser these keys open bookmarks, page information or the source text instead.
_IN_EDITOR = {
    "bold": "ctrl+b", "make it bold": "ctrl+b", "make that bold": "ctrl+b", "make this bold": "ctrl+b",
    "italic": "ctrl+i", "make it italic": "ctrl+i", "make that italic": "ctrl+i", "make this italic": "ctrl+i",
    "underline": "ctrl+u", "underline it": "ctrl+u", "underline that": "ctrl+u", "underline this": "ctrl+u",
}  # fmt: skip

_AGAIN = frozenset({"again", "once more", "one more time", "do it again", "do that again", "repeat that", "repeat"})
_MORE = frozenset({"more", "a little more", "a bit more", "some more", "further", "keep going", "keep scrolling"})

_SHOW_NUMBERS = re.compile(r"(?:show(?: me)?(?: the| some)? numbers|number (?:the )?(?:buttons|controls|everything))")
_HIDE_NUMBERS = re.compile(r"(?:hide|remove|clear|take away)(?: the| those| these)? numbers")
_CLICK = re.compile(r"(?:(?P<kind>double|right) ?)?(?:click|tap|press|push|hit|choose|select)(?: on)? (?P<what>.+)")
_POINT = re.compile(r"(?:circle|highlight|point (?:to|at)|show me(?: where)?|where is) (?:the )?(?P<what>.+?)(?: is)?")
# What people call a control after its name, as in "click the Save button".
_CALLED = {
    "button": {"Button", "SplitButton"}, "link": {"Hyperlink"}, "tab": {"TabItem"}, "menu": {"MenuItem"},
    "checkbox": {"CheckBox"}, "box": {"CheckBox", "ComboBox", "Edit"}, "field": {"Edit", "ComboBox"},
}  # fmt: skip
_UNITS = dict(
    zip(
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
        "eighteen nineteen".split(),
        range(1, 20),
        strict=True,
    )
)
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10), strict=True))

# The plain commands of openskydive.wishes.IN_FRONT that change the window in front.
_WINDOW_COMMANDS = {
    "close this": "close", "close this window": "close", "close the window": "close",
    "minimize this window": "minimize", "maximize this window": "maximize", "restore this window": "restore",
    "put this window on the left": "left half", "put this window on the right": "right half",
}  # fmt: skip
_WINDOW_POLITE = re.compile(
    r"^(?:(?:please|now|ok|okay|hey|can you|could you|would you|s il te plait|stp|tu peux|peux tu|maintenant) )+"
    r"|(?: (?:please|now|for me|again|for now|completely|entirely|for good|s il te plait|s il vous plait|stp|"
    r"maintenant|"
    r"completement|pour de bon|pour l instant))+$"
)
_FRENCH_VERB = re.compile(
    r"(?:mets|colle|deplace|cale|agrandis|reduis|cache|ferme|quitte|passe|retourne|reviens|remets|affiche)"
)
# Words around a name that belong to no window.
_NO_NAME = re.compile(
    r"\b(?:the|my|our|window|windows|app|application|program|le|la|les|l|mon|ma|mes|moi|fenetre|fenetres|appli|"
    r"programme|logiciel)\b"
)
_CALLED_SO = r"(?P<name>[a-z0-9][a-z0-9 ]{0,60}?)"
_NAMED_WINDOW: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (how, re.compile(pattern))
    for how, pattern in (
        ("left half", rf"(?:put|snap|move|stick) {_CALLED_SO} (?:on|to) the left(?: half| side)?"),
        ("right half", rf"(?:put|snap|move|stick) {_CALLED_SO} (?:on|to) the right(?: half| side)?"),
        ("left half", rf"(?:mets|colle|deplace|cale) {_CALLED_SO} (?:a|sur la) gauche"),
        ("right half", rf"(?:mets|colle|deplace|cale) {_CALLED_SO} (?:a|sur la) droite"),
        ("maximize", rf"(?:put|make) {_CALLED_SO} (?:in full screen|full screen|full size)"),
        ("maximize", rf"mets {_CALLED_SO} (?:en plein ecran|en grand)"),
        ("maximize", rf"(?:maximi[sz]e|agrandis) {_CALLED_SO}"),
        ("minimize", rf"(?:minimi[sz]e|hide|reduis|cache) {_CALLED_SO}"),
        ("close", rf"(?:close|quit|exit|ferme|quitte|fermer|quitter) {_CALLED_SO}"),
        ("switch", rf"(?:switch (?:over |back )?to|go back to|back to|return to|bring up|bring back|passe (?:sur|a)|"
                   rf"retourne (?:sur|a|dans)|reviens (?:sur|a|dans)|remets|affiche) {_CALLED_SO}"),
    )
)  # fmt: skip
_SIDE_BY_SIDE = re.compile(
    r"(?:put|show|place|arrange|mets|place|affiche)(?: moi)? (?P<a>[a-z0-9 ]{1,40}?) (?:and|"
    r"et) (?P<b>[a-z0-9 ]{1,40}?) "
    r"(?:side by side|next to each other|cote a cote)"
)

# "open LinkedIn in a new tab", "go to the BBC website", "visit bbc.co.uk": a web site, opened by open_url in a new tab
# of the default browser. Clicking through a browser's New Tab page failed: its search box there is a button that only
# hands over to the address bar, and the tiles around it look like fields to a small model.
_WEB = re.compile(
    r"(?:open|go to|visit|show me) (?:the )?(?P<site>.+?)"
    r"(?P<named> (?:web ?site|site|web ?page|home ?page))?"
    r"(?P<tab> in (?:a |an )?(?:new|separate|other|another|different|second) tab| in another tab)?"
)
_ADDRESS = re.compile(r"(?:https?://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?:/[^\s]*)?")
# File names look like addresses ("report.docx"); these endings are never meant as web sites.
_FILE_ENDINGS = frozenset(
    "txt doc docx xls xlsx xlsm csv pdf ppt pptx png jpg jpeg gif bmp zip exe msi py json md log ini bat".split()
)
# A spoken site name becomes <name>.com, which the policy accepts only because the user said that name.
_SITE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")

# Unambiguous web properties opened directly without a model call (CR56). Desktop apps still win if installed
# locally unless explicitly qualified ("website" / "in a new tab").
WEB_PROPERTIES: dict[str, tuple[str, str]] = {
    "gmail": ("https://mail.google.com", "Gmail"),
    "youtube": ("https://youtube.com", "YouTube"),
    "github": ("https://github.com", "GitHub"),
    "google docs": ("https://docs.google.com", "Google Docs"),
    "google drive": ("https://drive.google.com", "Google Drive"),
    "google calendar": ("https://calendar.google.com", "Google Calendar"),
    "google maps": ("https://maps.google.com", "Google Maps"),
    "wikipedia": ("https://en.wikipedia.org", "Wikipedia"),
    "chatgpt": ("https://chatgpt.com", "ChatGPT"),
    "claude": ("https://claude.ai", "Claude"),
    "notion": ("https://www.notion.so", "Notion"),
    "reddit": ("https://reddit.com", "Reddit"),
}
_WEB_SEARCH = re.compile(
    r"^(?:google|search (?:google|the web|web) for|cherche(?:r)? sur google|recherche(?:r)? sur google)\s+(?P<q>.+)$",
    re.IGNORECASE,
)


class Quick(NamedTuple):
    """A command recognised without a model."""

    call: Call
    # What to say afterwards.
    message: str
    # Whether the planner may look for another way if this does not work.
    plan_if_failed: bool = True
    # The windows that the words stand for, by their handles; "the previous window" names none of them.
    meant: tuple[int, ...] = ()
    # What else belongs to the command, such as the second of two windows side by side.
    more: tuple[Call, ...] = ()


def window_quick_call(
    request: str, seen: Snapshot, is_app: Callable[[str], bool], recent: Recent | None = None
) -> Quick | None:
    """Recognise quick commands that need only window metadata and zero UIA controls (CR54).

    Skips label/number clicks that depend on UIA elements so callers can bypass UIA completely for shortcuts,
    scrolling, web addresses, Windows Settings pages, and launching unopened apps.
    """
    text = _plain(re.sub(r"[.!?,]+", " ", request.casefold()))
    recent = recent or Recent()
    if seen.active is not None:
        for recognise in (_keys, _movement, _this_window):
            if found := recognise(text, seen, recent):
                return found
    if named := _named_window(request, seen, is_app):
        return named
    # Let "show me <control>" fall through to UIA _label/_POINT before opening websites or Settings (Critic A M3).
    if text.startswith("show me "):
        return None
    if site := _web_site(request, is_app):
        return site
    if page := settings_command(text):
        return Quick(Call("open_app", {"name": f"{page} settings"}), f"The {page} settings are open.")
    if opening := re.fullmatch(r"(?:open|start|launch) (?:the )?(.+?)(?: app)?", text):
        name = opening[1]
        running = any(name in w.title.casefold() for w in seen.windows)
        if is_app(name) and not running:
            return Quick(Call("open_app", {"name": name}), f"{name[0].upper()}{name[1:]} is open.")
    return None


def quick_call(
    request: str, seen: Snapshot, is_app: Callable[[str], bool], recent: Recent | None = None
) -> Quick | None:
    """Return the one action that ``request`` asks for and what to say afterwards, or ``None`` to plan normally.

    Args:
        request: The user's words.
        seen: The current desktop.
        is_app: Tells whether a name is exactly that of an installed app.
        recent: What the last few seconds left behind, for "again" and for numbers on the screen.
    """
    text = _plain(re.sub(r"[.!?,]+", " ", request.casefold()))
    recent = recent or Recent()
    if seen.active is not None:
        for recognise in (_keys, _movement, _this_window, _numbers):
            if found := recognise(text, seen, recent):
                return found
        if found := _label(text, seen, recent):
            return found
        if found := _fill(request, seen):
            return found
        # Only now, because a calculator really has a button "7".
        if recent.numbers_gone and (wanted := _CLICK.fullmatch(text)) and _number(wanted["what"]):
            return _explain("The numbers are gone.")
    if named := _named_window(request, seen, is_app):
        return named
    if site := _web_site(request, is_app):
        return site
    if page := settings_command(text):
        return Quick(Call("open_app", {"name": f"{page} settings"}), f"The {page} settings are open.")
    if opening := re.fullmatch(r"(?:open|start|launch) (?:the )?(.+?)(?: app)?", text):
        name = opening[1]
        # An app that is already open should come to the front instead of starting twice; the planner knows the windows.
        running = any(name in w.title.casefold() for w in seen.windows)
        if is_app(name) and not running:
            return Quick(Call("open_app", {"name": name}), f"{name[0].upper()}{name[1:]} is open.")
    return None


def _fill(request: str, seen: Snapshot) -> Quick | None:
    """Recognise "color the fish yellow" in Paint. Two things, or anything else besides, is left to the planner."""
    if seen.active is None or seen.active.exe.casefold() != "mspaint.exe":
        return None
    # A comma may separate two wishes, so it must not vanish with the other punctuation.
    text = _plain(request.casefold().strip().rstrip(".!?")).replace("grey", "gray")
    found = _COLOUR_IT.fullmatch(_MENDED.sub("", text))
    if found is None:
        return None
    what = found["what"]
    if _MORE_THAN_ONE.search(what) or _PAINT_TOOL.search(what) or word_list(what)[-1:] in (["it"], ["that"], ["this"]):
        return None
    return Quick(Call("fill", {"what": what, "colour": found["colour"]}), f"I coloured {what} {found['colour']}.")


def settings_command(text: str) -> str | None:
    """Return the Settings page that the plain, lower-case command ``text`` asks for, or ``None``."""
    found = _SETTINGS.fullmatch(text)
    return found[1] if found and found[1] in SETTINGS_PAGES else None


def _plain(text: str) -> str:
    """Return ``text`` with single spaces and without polite words around the command."""
    text = " ".join(text.split())
    while (shorter := _POLITE.sub("", text)) != text:
        text = shorter
    return text


def _https_url(site: str) -> str:
    """Build an https URL from a host already matched by ``_ADDRESS`` or ``_SITE_NAME`` (letters, digits, hyphens)."""
    host, slash, path = site.partition("/")
    return urlunsplit(("https", host, f"{slash}{path}" if slash else "", "", ""))


def first_site(request: str) -> str | None:
    """Return the web site named as the first step of a longer request (``"open kimi.ai then ..."``), if any.

    A request with more than one step is planned as a whole, so a named site would otherwise be improvised into a
    search page instead of being opened (live report); the loop opens it directly and plans the rest around it.
    """
    head = re.split(r"\s+(?:then|and then|after that|afterwards|afterward|, then)\s+", request.casefold(), maxsplit=1)[
        0
    ]
    text = _plain(re.sub(r"[!?,]+|\.(?=\s|$)", " ", head))
    found = _WEB.fullmatch(text)
    if found is None:
        return None
    site = found["site"]
    if (address := _ADDRESS.fullmatch(site)) and site.rpartition(".")[2].split("/")[0] not in _FILE_ENDINGS:
        # Same construction as _web_site: the host is what _ADDRESS matched (letters, digits, hyphens), and the URL
        # is built from its parts, never by pasting into a string (the semgrep fix of 5918c33).
        return address[0] if "://" in address[0] else _https_url(address[0])
    return None


def opens_a_site(request: str, is_app: Callable[[str], bool]) -> bool:
    """Return whether ``request`` asks for one web site or web search, which has its own way of being opened."""
    return _web_site(request, is_app) is not None


def _web_site(request: str, is_app: Callable[[str], bool]) -> Quick | None:
    """Recognise a request to open one web site, known web property, or direct web search (CR56).

    The dots of an address must survive, so this reads the request with only the punctuation around words removed.
    Installed desktop apps still take priority for ambiguous names unless explicitly web-qualified.
    """
    raw = request.strip().rstrip(".!?")
    plain_raw = _plain(raw)
    if search_match := _WEB_SEARCH.fullmatch(plain_raw):
        query = " ".join(search_match["q"].split())
        if questions.stands_for_something_here(query):
            return None  # The planner can read "the name on the invoice"; the site would get these words.
        if query:
            if holds_secret(query) or holds_key(query):
                return Quick(
                    Call("fail", {"message": "I will not search the web for something that looks like a secret."}),
                    "",
                    plan_if_failed=False,
                )
            url = urlunsplit(("https", "www.google.com", "/search", urlencode({"q": query}), ""))
            return Quick(Call("open_url", {"url": url}), f"I searched Google for {query[:60]}.")
    text = _plain(re.sub(r"[!?,]+|\.(?=\s|$)", " ", request.casefold()).replace(" dot ", "."))
    found = _WEB.fullmatch(text)
    if found is None:
        return None
    site = found["site"]
    if (address := _ADDRESS.fullmatch(site)) and site.rpartition(".")[2].split("/")[0] not in _FILE_ENDINGS:
        url = site if "://" in site else _https_url(site)
        return Quick(Call("open_url", {"url": url}), f"I opened {address[0].split('://')[-1].split('/')[0]}.")
    if site in WEB_PROPERTIES and (found["named"] or found["tab"] or not is_app(site)):
        url, label = WEB_PROPERTIES[site]
        return Quick(Call("open_url", {"url": url}), f"I opened {label}.")
    if (found["named"] or found["tab"]) and _SITE_NAME.fullmatch(site) and not is_app(site):
        return Quick(Call("open_url", {"url": _https_url(f"{site}.com")}), f"I opened {site}.com in a new tab.")
    return None


def _keys(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise shortcuts by what they do, keys by their names, and "again"."""
    assert seen.active is not None  # noqa: S101 - checked by the caller
    here = _IN_BROWSER if seen.active.exe.casefold() in _BROWSERS else _IN_EDITOR
    if keys := _SHORTCUTS.get(text) or here.get(text):
        # The shortcut only opens the window with the printers; the paper comes after a click there.
        done = "The print window is open." if keys == "ctrl+p" else "Done."
        return Quick(Call("press", {"keys": keys}), done)
    last = recent.last()
    if last and (text in _AGAIN or (text in _MORE and _is_gradual(last))):
        # The planner does not know what came before, so it could only guess.
        return Quick(last, "Done.", plan_if_failed=False)
    pressed = re.fullmatch(r"(?:press|hit) (.+)", text)
    # While numbers are shown, "press 7" means the control with that number.
    if pressed and _is_key(pressed[1]) and not (recent.numbers_shown and _number(pressed[1])):
        return Quick(Call("press", {"keys": pressed[1]}), "Done.")
    return None


def _is_gradual(call: Call) -> bool:
    """Return whether "more" can mean this command; "more" after an undo would be anybody's guess."""
    return call.tool == "scroll" or call.args.get("keys") in {"ctrl+plus", "ctrl+minus", "pagedown", "pageup"}


def _movement(text: str, seen: Snapshot, _recent: Recent) -> Quick | None:
    """Recognise scrolling and changing the size of the window."""
    assert seen.active is not None  # noqa: S101 - checked by the caller
    if found := re.fullmatch(r"scroll (?:back )?(?:all the way )?(?:to (?:the )?)?(up|down|top|bottom)", text):
        direction = found[1]
        if "all the way" in text:
            direction = {"up": "top", "down": "bottom"}.get(direction, direction)
        return Quick(Call("scroll", {"direction": direction}), "Done.")
    if found := re.fullmatch(r"(maximi[sz]e|minimi[sz]e)(?: it| this| the window| this window)?", text):
        number = next((i for i, w in enumerate(seen.windows, 1) if w.hwnd == seen.active.hwnd), None)
        if number:
            how = found[1].replace("ise", "ize")
            return Quick(Call("arrange_window", {"window": number, "how": how}), "Done.")
    return None


def _this_window(text: str, seen: Snapshot, _recent: Recent) -> Quick | None:
    """Recognise the plain commands of :data:`openskydive.wishes.IN_FRONT` for the window in front."""
    active = seen.active
    assert active is not None  # noqa: S101 - checked by the caller
    number = next((i for i, w in enumerate(seen.windows, 1) if w.hwnd == active.hwnd), None)
    if number is None:
        return None
    if text == "close this" and active.exe.casefold() in _BROWSERS:
        return None  # it may be the tab; the owner is asked
    if how := _WINDOW_COMMANDS.get(text):
        return Quick(Call("arrange_window", {"window": number, "how": how}), "Done.", meant=(active.hwnd,))
    if text == "go to the previous window":
        before = next((i for i, w in enumerate(seen.windows, 1) if i != number and not w.minimized), None)
        if before is None:
            return Quick(Call("fail", {"message": "No other window is open."}), "", plan_if_failed=False)
        return Quick(Call("switch_window", {"window": before}), "Done.", meant=(seen.windows[before - 1].hwnd,))
    if text == "move this window to the other screen":
        here = seen.layout.monitor_of(active.rect) or seen.layout.main
        others = [m for m in seen.layout.monitors if m != here]
        if not others:
            return Quick(Call("fail", {"message": "There is only one screen."}), "", plan_if_failed=False)
        if len(others) == 1:
            call = Call("move_window", {"window": number, "screen": seen.layout.name_of(others[0])})
            return Quick(call, "Done.", meant=(active.hwnd,))
    return None


def _named_window(request: str, seen: Snapshot, is_app: Callable[[str], bool]) -> Quick | None:
    """Recognise "close Word", "go back to my browser" and "put Word and Chrome side by side", also in French.

    Every word of the name has to belong to the window, so "close the letter and send it" is planned as usual.
    """
    text = " ".join(re.sub(r"[^a-z0-9]+", " ", fold(request).casefold()).split())
    text = _WINDOW_POLITE.sub("", text).strip()
    french = _FRENCH_VERB.match(text) is not None
    done = "C'est fait." if french else "Done."
    if pair := _SIDE_BY_SIDE.fullmatch(text):
        sides = [_windows_called(pair[name], seen)[:1] for name in ("a", "b")]
        if not all(sides) or sides[0] == sides[1]:
            return None
        left, right = (
            Call("arrange_window", {"window": side[0], "how": how})
            for side, how in zip(sides, ("left half", "right half"), strict=True)
        )
        return Quick(left, done, meant=tuple(seen.windows[s[0] - 1].hwnd for s in sides), more=(right,))
    for how, pattern in _NAMED_WINDOW:
        found = pattern.fullmatch(text)
        if found is None:
            continue
        name = found["name"].strip()
        numbers = _windows_called(name, seen)
        if not numbers:
            # Only a program can be missing; anything else that has no window is no window.
            return _not_open(name, how, is_app, french=french)
        if how != "close":
            numbers = numbers[:1]
        meant = tuple(seen.windows[n - 1].hwnd for n in numbers)
        if how == "switch":
            return Quick(Call("switch_window", {"window": numbers[0]}), done, meant=meant)
        first, *others = (Call("arrange_window", {"window": n, "how": how}) for n in numbers)
        return Quick(first, done, meant=meant, more=tuple(others))
    return None


def _windows_called(name: str, seen: Snapshot) -> list[int]:
    """Return the numbers of the windows called ``name``, front to back; none if the name fits two programs."""
    said = words(_NO_NAME.sub(" ", name))
    if not said:
        return []

    def fits(window: Window, names: Collection[str]) -> bool:
        return said <= {fold(n) for n in names}

    numbered = list(enumerate(seen.windows, 1))
    # "Close Word" means all of Word; "close the budget window" means the one with that title.
    by_program = [i for i, w in numbered if fits(w, program_names(w))]
    if by_program:
        found = by_program
    else:
        found = [i for i, w in numbered if fits(w, words(w.title) | program_names(w))]
        if len(found) > 1:
            return []
    return found if len({seen.windows[i - 1].exe.casefold() for i in found}) == 1 else []


def _not_open(name: str, how: str, is_app: Callable[[str], bool], *, french: bool) -> Quick | None:
    """Return what to do about a program without a window: start it, or say that there is nothing to close."""
    if not is_app(name):
        return None
    shown = f"{name[0].upper()}{name[1:]}"
    if how == "switch":
        return Quick(Call("open_app", {"name": name}), f"{shown} est ouvert." if french else f"{shown} is open.")
    if how == "close":
        message = f"{shown} n'est pas ouvert." if french else f"{shown} is not open."
        return Quick(Call("done", {"message": message}), "", plan_if_failed=False)
    return None


def _numbers(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise everything about numbers on the screen. A number that is not there is never guessed at."""
    if _SHOW_NUMBERS.fullmatch(text):
        return Quick(Call("show_numbers", {}), 'Say "click" and a number.', plan_if_failed=False)
    if _HIDE_NUMBERS.fullmatch(text):
        return Quick(Call("clear_annotations", {}), "Done.")
    if not recent.numbers_shown:
        return None
    wanted = _CLICK.fullmatch(text)
    number = _number(wanted["what"] if wanted else text)
    if number is None:
        return None
    element = recent.numbered(number, seen)
    if element is None:
        return _explain(f"I cannot find number {number} any more, or it was never there.")
    recent.pick(element)
    return Quick(_click(element, wanted["kind"] if wanted else None), "Done.", plan_if_failed=False)


def _explain(what: str) -> Quick:
    return Quick(Call("fail", {"message": f'{what} Say "show numbers" for new ones.'}), "", plan_if_failed=False)


def _label(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise a control that is called by its exact name, if only one is called that."""
    if (found := _CLICK.fullmatch(text)) and (match := _only_one_match(found["what"], seen)):
        element, exact = match
        # Fuzzy OCR matches (e.g. "De1ete" for "Delete") must never count as an exact user pick (CR15).
        if exact:
            recent.pick(element)
        return Quick(_click(element, found["kind"]), "Done.")
    if (found := _POINT.fullmatch(text)) and (target := _only_one(found["what"], seen)):
        name = target.name.strip()
        return Quick(Call("annotate", {"target": target.key(), "style": "circle", "label": name}), "Here it is.")
    return None


def _only_one(what: str, seen: Snapshot) -> Element | None:
    """Return the control or OCR target that ``what`` names, or ``None`` if there is none or more than one."""
    match = _only_one_match(what, seen)
    return match[0] if match is not None else None


def _only_one_match(what: str, seen: Snapshot) -> tuple[Element, bool] | None:
    """Return ``(element, exact)`` where ``exact`` is ``False`` when matched via fuzzy OCR."""
    usable = [
        e
        for e in seen.reachable()
        if ((e.type in ACTIONABLE and e.type != "Document") or e.ocr) and not e.offscreen and e.name.strip()
    ]
    for wanted in (what, what.removeprefix("the ")):
        wanted_words = word_list(fold(wanted))
        if not wanted_words:
            continue
        fitting = [e for e in usable if _name_of(e) == wanted_words]
        if not fitting and len(wanted_words) > 1 and (kinds := _CALLED.get(wanted_words[-1])):
            fitting = [e for e in usable if (e.type in kinds or e.ocr) and _name_of(e) == wanted_words[:-1]]
        if fitting:
            return (fitting[0], True) if len(fitting) == 1 else None
        ocr_usable = [e for e in usable if e.ocr]
        fuzzy_fitting = [e for e in ocr_usable if words_match(wanted_words, _name_of(e), allow_fuzzy=True)]
        if not fuzzy_fitting and len(wanted_words) > 1 and wanted_words[-1] in _CALLED:
            fuzzy_fitting = [e for e in ocr_usable if words_match(wanted_words[:-1], _name_of(e), allow_fuzzy=True)]
        if fuzzy_fitting:
            return (fuzzy_fitting[0], False) if len(fuzzy_fitting) == 1 else None
    return None


def _name_of(element: Element) -> list[str]:
    """Return the folded words of a name without the shortcut that apps add, as in "Save (Ctrl+S)"."""
    return word_list(fold(re.sub(r"\s*\([^()]*\)\s*$|\t.*$", "", element.name) or element.name))


def _click(element: Element, kind: str | None) -> Call:
    return Call("click", {"element": element.id, "kind": kind or "left"})


def _number(text: str) -> int | None:
    """Read a number from 1 to 99 in digits or words, as in "number twenty-three"; ``None`` if it is anything else."""
    text = re.sub(r"^(?:the )?number ", "", text.strip())
    if re.fullmatch(r"\d{1,2}", text):
        return int(text) or None
    first, _, second = text.replace("-", " ").partition(" ")
    if first in _TENS:
        unit = _UNITS.get(second, 0)
        return _TENS[first] + unit if not second or 0 < unit < 10 else None
    return _UNITS.get(text)


def _is_key(text: str) -> bool:
    try:
        parse(text)
    except UnknownKeyError:
        return False
    return True


# --- Voice settings (CR19) -------------------------------------------------------------------------------------------

SPEECH_SPEED_STEP = 0.15
_BAR_SIZES = ("small", "normal", "large")
_KEY_ALIASES = {
    "right control": "right ctrl",
    "control right": "right ctrl",
    "ctrl droit": "right ctrl",
    "alt droit": "right alt",
    "maj droit": "right shift",
    "arret defilement": "scroll lock",
    "arrêt défilement": "scroll lock",
}
_SECTION_ALIASES = {
    "voice": "voice",
    "voix": "voice",
    "look": "look",
    "appearance": "look",
    "apparence": "look",
    "models": "models",
    "modeles": "models",
    "modèles": "models",
    "safety": "safety",
    "securite": "safety",
    "sécurité": "safety",
    "blocked windows": "safety",
    "fenetres bloquees": "safety",
    "fenêtres bloquées": "safety",
    "people": "people",
    "contacts": "people",
    "personnes": "people",
    "helpers": "helpers",
    "assistants": "helpers",
    "privacy": "privacy",
    "confidentialite": "privacy",
    "confidentialité": "privacy",
    "history": "privacy",
    "historique": "privacy",
}


@dataclass(frozen=True)
class SettingCommand:
    """A spoken request to change a safe setting or open the Settings window (CR19)."""

    action: Literal["save", "open"]
    changes: dict[str, Any]
    message: str
    section: str = "voice"
    needs_restart: bool = False


def _format_speed(speed: float) -> str:
    return f"{speed:g}x"


def understand_setting(text: str, config: Config) -> SettingCommand | None:
    """Recognise spoken setting commands; safety settings never change by voice and open Settings instead.

    Args:
        text: The English command (already translated from French by :func:`openskydive.language.to_english`).
        config: The current settings, used to step values like ``speech_speed`` and ``bar_size``.
    """
    cleaned = _plain(re.sub(r"[.!?,]+", " ", text.casefold()))
    if not cleaned:
        return None

    # Open settings (optionally at a named section).
    if cleaned in {"open settings", "show settings", "settings", "open the settings", "show the settings"}:
        return SettingCommand("open", {}, "Opening settings.", section="voice")
    if match := re.fullmatch(r"(?:open|show) (?:the )?(.+?) settings", cleaned):
        section = _SECTION_ALIASES.get(match[1].strip())
        if section:
            return SettingCommand("open", {}, f"Opening {section} settings.", section=section)

    # Safety-sensitive settings are NEVER modified by voice; open Settings at the relevant section unchanged.
    if (
        re.fullmatch(r"(?:add|remove|delete) .+ (?:to|from) (?:the )?blocked windows", cleaned)
        or re.fullmatch(r"(?:change|edit|clear|update|reset) (?:the )?blocked windows", cleaned)
        or re.fullmatch(r"(?:block|unblock) .+ window(?:s)?", cleaned)
        or re.fullmatch(r"(?:turn on|turn off|enable|disable|allow|disallow) mcp (?:pictures|screenshots)", cleaned)
        # Letting coding agents in (CR11) is a safety setting too.
        or re.fullmatch(
            r"(?:turn on|turn off|enable|disable|allow|disallow|block) (?:the )?(?:mcp |coding )?agents?(?: access)?",
            cleaned,
        )
        or re.fullmatch(r"(?:change|set) (?:the )?(?:pause defaults?|(?:default )?pause length)(?: to .+)?", cleaned)
    ):
        return SettingCommand(
            "open",
            {},
            "That safety setting can only be changed in the Settings window.",
            section="safety",
        )
    if re.fullmatch(r"(?:enable|disable|add|remove|turn on|turn off) (?:.+ )?helpers?", cleaned) or re.fullmatch(
        r"(?:change|set) (?:the )?(?:helpers|coder)(?: to .+)?", cleaned
    ):
        return SettingCommand(
            "open",
            {},
            "Helpers can only be changed in the Settings window.",
            section="helpers",
        )
    if re.fullmatch(r"(?:turn on|turn off|enable|disable|save) (?:history|step) pictures", cleaned) or re.fullmatch(
        r"(?:change|set) history retention(?: to .+)?", cleaned
    ):
        return SettingCommand(
            "open",
            {},
            "Privacy settings can only be changed in the Settings window.",
            section="privacy",
        )

    # Safe voice settings.
    if cleaned in {"speak slower", "talk slower", "slower voice", "slow down your voice", "read slower"}:
        new_speed = round(max(0.5, config.speech_speed - SPEECH_SPEED_STEP), 2)
        if new_speed == round(config.speech_speed, 2):
            return SettingCommand(
                "save", {"speech_speed": new_speed}, f"Already at the slowest speed ({_format_speed(new_speed)})."
            )
        return SettingCommand(
            "save",
            {"speech_speed": new_speed},
            f"Speaking slower now ({_format_speed(new_speed)}).",
        )
    if cleaned in {"speak faster", "talk faster", "faster voice", "speed up your voice", "speak quicker"}:
        new_speed = round(min(2.0, config.speech_speed + SPEECH_SPEED_STEP), 2)
        if new_speed == round(config.speech_speed, 2):
            return SettingCommand(
                "save", {"speech_speed": new_speed}, f"Already at the fastest speed ({_format_speed(new_speed)})."
            )
        return SettingCommand(
            "save",
            {"speech_speed": new_speed},
            f"Speaking faster now ({_format_speed(new_speed)}).",
        )
    if cleaned in {"normal speech speed", "speak at normal speed", "reset speech speed"}:
        return SettingCommand("save", {"speech_speed": 1.05}, "Speaking at normal speed (1.05x).")

    if cleaned in {
        "stop talking out loud",
        "stop speaking out loud",
        "mute your voice",
        "turn off voice",
        "turn off speech",
    }:
        return SettingCommand("save", {"speak": False}, "I stopped talking out loud.")
    if cleaned in {
        "speak out loud",
        "start talking out loud",
        "talk out loud",
        "turn on voice",
        "turn on speech",
        "unmute your voice",
    }:
        return SettingCommand("save", {"speak": True}, "I will talk out loud now.")

    if cleaned in {
        "use the dark theme",
        "use dark theme",
        "switch to dark theme",
        "dark theme",
    }:
        return SettingCommand("save", {"theme": "dark"}, "Switched to the dark theme.")
    if cleaned in {
        "use the light theme",
        "use light theme",
        "switch to light theme",
        "light theme",
    }:
        return SettingCommand("save", {"theme": "light"}, "Switched to the light theme.")
    if cleaned in {
        "use the system theme",
        "use system theme",
        "switch to system theme",
        "system theme",
        "follow system theme",
    }:
        return SettingCommand("save", {"theme": "system"}, "Following the system theme.")

    if cleaned in {"make the bar bigger", "bigger bar", "larger bar", "increase the bar size"}:
        index = _BAR_SIZES.index(config.bar_size) if config.bar_size in _BAR_SIZES else 1
        next_size = _BAR_SIZES[min(len(_BAR_SIZES) - 1, index + 1)]
        return SettingCommand("save", {"bar_size": next_size}, f"Bar size is {next_size}.")
    if cleaned in {"make the bar smaller", "smaller bar", "decrease the bar size"}:
        index = _BAR_SIZES.index(config.bar_size) if config.bar_size in _BAR_SIZES else 1
        next_size = _BAR_SIZES[max(0, index - 1)]
        return SettingCommand("save", {"bar_size": next_size}, f"Bar size is {next_size}.")
    if cleaned in {"normal bar size", "reset bar size", "default bar size"}:
        return SettingCommand("save", {"bar_size": "normal"}, "Bar size is normal.")

    if match := (
        re.fullmatch(r"(?:change|set) (?:the )?talk key to (.+)", cleaned)
        or re.fullmatch(r"use (.+?) as (?:the )?talk key", cleaned)
    ):
        raw_key = match[1].strip()
        key = _KEY_ALIASES.get(raw_key, raw_key)
        if key not in TALK_KEYS:
            allowed = ", ".join(TALK_KEYS)
            return SettingCommand("open", {}, f"Unknown talk key; choose one of: {allowed}.", section="voice")
        return SettingCommand(
            "save",
            {"talk_key": key},
            f"Talk key set to {key.title()}. Applies after a restart.",
            needs_restart=True,
        )

    return None
