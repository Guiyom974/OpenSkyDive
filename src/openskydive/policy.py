"""Decides which actions may run, which need a yes, and which are refused. No model takes part.

The rule of thumb is "recognised as harmless runs, everything else asks". Inputs are the real target as Windows reports
it and the user's own words; the planner's description of what it is doing is never used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import IntEnum
from urllib.parse import urlsplit

from openskydive import language
from openskydive.keys import Chord
from openskydive.state import Element, Window, clean, words


class Tier(IntEnum):
    """How an action is handled."""

    RUN = 1
    ASK = 2
    # Something could leave the computer or cost money: a spoken yes is not enough.
    ASK_STRICT = 3
    REFUSE = 4


@dataclass(frozen=True)
class Verdict:
    """The decision for one action. ``question`` is shown to the user when the tier asks."""

    tier: Tier
    why: str = ""
    question: str = ""
    # When set, a yes also covers later actions of the same kind in the same window during this task.
    grant: tuple[object, ...] | None = None


RUN = Verdict(Tier.RUN)

SHELLS = frozenset(
    "cmd.exe powershell.exe pwsh.exe powershell_ise.exe windowsterminal.exe wt.exe conhost.exe openconsole.exe "
    "bash.exe mintty.exe git-bash.exe wsl.exe alacritty.exe wezterm-gui.exe hyper.exe regedit.exe mmc.exe taskmgr.exe "
    "wscript.exe cscript.exe mshta.exe".split()
)
OUTWARD = frozenset(
    "chrome.exe msedge.exe firefox.exe brave.exe opera.exe vivaldi.exe arc.exe outlook.exe olk.exe thunderbird.exe "
    "hxoutlook.exe teams.exe ms-teams.exe slack.exe discord.exe whatsapp.exe whatsapp.root.exe telegram.exe signal.exe "
    "zoom.exe skype.exe messenger.exe phoneexperiencehost.exe".split()
)
SECRET_APPS = frozenset(
    "1password.exe bitwarden.exe keepass.exe keepassxc.exe lastpass.exe dashlane.exe nordpass.exe enpass.exe "
    "roboform.exe protonpass.exe consent.exe credentialuibroker.exe logonui.exe lockapp.exe".split()
)
# Local apps whose ordinary buttons cannot send, pay or run anything. Deleting still asks.
SIMPLE_APPS = frozenset(
    "calculatorapp.exe calc.exe mspaint.exe notepad.exe wordpad.exe photos.exe snippingtool.exe time.exe spotify.exe "
    "vlc.exe microsoft.media.player.exe charmap.exe magnify.exe".split()
)
CALCULATORS = frozenset({"calculatorapp.exe", "calc.exe"})

DEFAULT_BLOCKED_TITLES = ("bank", "banking", "paypal", "coinbase", "binance", "kraken", "revolut")

# English and languages without a pack yet; French comes from its pack (CR10). Pack words are only ever added.
_SENDING = (
    "send submit post publish share tweet pay buy purchase order checkout subscribe donate transfer book reserve "
    "login signin signup register authorize authorise allow grant accept agree confirm invite upload call dial "
    "senden absenden kaufen bezahlen bestellen teilen anmelden hochladen "
    "enviar comprar pagar publicar compartir inviare acquista paga condividi pubblica verzenden "
    "kopen betalen"
)
_DESTROYING = (
    "delete remove discard erase clear reset format uninstall install overwrite replace restart reboot shutdown empty "
    "disable kill terminate run execute revoke unsubscribe wipe purge destroy deactivate "
    "löschen entfernen verwerfen deinstallieren installieren eliminar borrar "
    "desinstalar instalar eliminare elimina disinstalla verwijderen excluir apagar usuń удалить"
)
_SENDING_WORDS = frozenset(_SENDING.split()) | language.risk_words("send")
_DESTROYING_WORDS = frozenset(_DESTROYING.split()) | language.risk_words("destroy")
# Several words, or scripts written without spaces, where matching whole words does not work.
_SENDING_PARTS = (
    "sign in",
    "log in",
    "sign up",
    "check out",
    "送信",
    "发送",
    "提交",
    "购买",
    "購入",
    "支付",
    "支払",
    "전송",
) + language.risk_parts("send")
_DESTROYING_PARTS = (
    "don't save", "do not save", "dont save", "nicht speichern", "no guardar", "shut down",
    "sign out", "log off", "log out", "end task", "turn off pc", "削除", "删除", "삭제",
) + language.risk_parts("destroy")  # fmt: skip

_SAFE_NAME_LIST = (
    "open, close, cancel, back, forward, next, previous, new, file, edit, view, insert, home, help, search, find, "
    "menu, more, more options, options, preferences, properties, details, settings, show more, show less, see more, "
    "refresh, reload, stop, zoom in, zoom out, zoom, play, pause, mute, unmute, bold, italic, underline, copy, cut, "
    "undo, redo, select all, save, save as, minimize, maximize, restore, minimise, maximise, new tab, new window, "
    "new folder, add new tab, close tab, expand, collapse, no, not now, skip, dismiss, print, sort, filter, layout, "
    "font, tools, window, navigation, open navigation, close navigation, downloads, favorites, favourites, history, "
    "up, down, left, right, page up, page down, clear search, start, search tabs, find next, find previous"
)
SAFE_NAMES = frozenset(_SAFE_NAME_LIST.split(", "))
_SELECTING = frozenset(
    "TabItem ListItem TreeItem DataItem RadioButton Text Header HeaderItem Slider Spinner ComboBox Hyperlink List Tree "
    "Table Calendar ScrollBar".split()
)
_DOCUMENTS = re.compile(
    r"\.(txt|md|pdf|docx?|xlsx?|pptx?|csv|png|jpe?g|gif|bmp|webp|mp3|wav|mp4|mkv|mov|rtf|odt)$", re.I
)
_PROGRAMS = re.compile(r"\.(exe|msi|bat|cmd|ps1|vbs|js|jse|wsf|hta|scr|reg|lnk|url|jar|com|pif|appx|msix|iso)$", re.I)

_SAFE_CHORDS = frozenset(
    "esc tab shift+tab left right up down home end pageup pagedown shift+left shift+right shift+up shift+down "
    "shift+home shift+end ctrl+home ctrl+end ctrl+left ctrl+right ctrl+shift+left ctrl+shift+right ctrl+a ctrl+c "
    "ctrl+x ctrl+z ctrl+y ctrl+f ctrl+h ctrl+b ctrl+i ctrl+u ctrl+l ctrl+n ctrl+o ctrl+s ctrl+shift+s ctrl+p ctrl+t "
    "ctrl+w ctrl+r ctrl+shift+t ctrl+shift+n ctrl+tab ctrl+shift+tab ctrl+plus ctrl+shift+plus ctrl+minus ctrl+0 "
    "ctrl+1 ctrl+2 ctrl+3 ctrl+4 ctrl+5 ctrl+6 ctrl+7 ctrl+8 ctrl+9 alt+left alt+right alt+up alt+f4 alt+tab f1 f2 "
    "f3 f5 f6 f11 f12 shift+f3 win win+d win+e win+i win+left win+right win+up win+down win+shift+left "
    "win+shift+right win+tab win+plus win+s".split()
)
# Areas that contain things rather than being one thing.
_SURFACES = frozenset({"Document", "Image", "Pane", "Window", "Group", "Custom"})
# Words a planner adds to say where something is.
_SURROUNDINGS = frozenset(
    "window page screen picture image photo drawing canvas button icon app click section area row shape top bottom "
    "left right center centre middle corner side upper lower first second third last next from between".split()
)
_TYPING_FIELDS = frozenset({"Edit", "Document", "ComboBox", "Spinner"})
_FILLER = frozenset("a an the to of and or is in on at for it i me my please".split())
# Words that appear in requests and titles without naming a window.
_VAGUE = frozenset(
    "new open close move put bring screen left right main other window app page untitled document file".split()
)
_ALSO_CALLED = {
    **dict.fromkeys(
        ("chrome", "msedge", "firefox", "brave", "opera", "vivaldi"), frozenset({"browser", "internet", "web"})
    ),
    **dict.fromkeys(("outlook", "olk", "thunderbird"), frozenset({"mail", "email", "inbox", "calendar"})),
    "explorer": frozenset({"folder", "files", "explorer"}),
    "windowsterminal": frozenset({"terminal", "console", "shell"}),
    "code": frozenset({"vscode", "code", "editor"}),
    "excel": frozenset({"spreadsheet", "sheet"}),
    "powerpnt": frozenset({"powerpoint", "slides", "presentation"}),
    "winword": frozenset({"word"}),
}
# People say "wikipedia"; the address needs the rest. These parts carry no information out.
_ADDRESS_PARTS = frozenset({"http", "https", "www", "com", "org", "net"})
_COMMON_TLDS = frozenset({"com", "org", "net", "edu", "gov", "io", "co", "ai", "app", "dev", "info", "me", "tv"})
_SECOND_LEVEL_TLDS = frozenset({"co", "com", "org", "gov", "edu", "ac", "net", "ne", "or"})
_REMEMBER_WORDS = frozenset(
    {"remember", "prefer", "preference", "always", "note", "save", "memorize", "memorise", "keep"}
)
# Beginnings of "save", "store", "keep" and "export" in the languages that the speech model knows best.
_SAVING = (
    "save", "saving", "store", "keep", "export", "ctrl", "control", "strg",
    "enregistr", "sauv", "garde", "speicher", "sicher", "guard",
    "salv", "opsla", "bewaar", "zapis", "spara",
)  # fmt: skip
# Words that show that the user wants a mail; "mail" is understood in most of the languages that the app hears.
_MAIL_WORDS = frozenset("mail mails email emails gmail draft courriel correo posta".split())
_SECRET_MEMORY_RE = re.compile(r"\b(?:password|passcode|pin|api[_\s-]?key|secret|token|ssn|cvv)\b", re.I)


def _kind_of_word(name: str) -> Tier | None:
    folded = name.casefold().replace("’", "'")
    found = words(folded)
    if found & _SENDING_WORDS or any(p in folded for p in _SENDING_PARTS):
        return Tier.ASK_STRICT
    if found & _DESTROYING_WORDS or any(p in folded for p in _DESTROYING_PARTS):
        return Tier.ASK
    return None


def without_risky_words(text: str) -> str:
    """Return ``text`` without the words that would permit sending, deleting and the like.

    Used when the user takes something back: "no, don't send it" must not count as having asked to send.
    """
    return " ".join(part for part in text.split() if _kind_of_word(part) is None)


def holds_secret(text: str) -> bool:
    """Return whether ``text`` seems to contain a password, a key or a card number, which is never stored."""
    return _looks_like_card(text) or bool(_SECRET_MEMORY_RE.search(text))


def _looks_like_card(text: str) -> bool:
    for run in re.findall(r"(?:\d[ -]?){13,19}", text):
        digits = [int(c) for c in run if c.isdigit()]
        doubled = [d if i % 2 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits, len(digits) % 2)]
        if sum(doubled) % 10 == 0:
            return True
    return False


class Policy:
    """The rules for one task, given what the user said."""

    def __init__(self, user_words: str, blocked_titles: tuple[str, ...] = DEFAULT_BLOCKED_TITLES) -> None:
        """Create the rules.

        Args:
            user_words: Everything the user said or typed for this task. Never include model or screen text.
            blocked_titles: Words that mark windows which must not be operated.
        """
        self._said = words(user_words)
        self._said_text = user_words.casefold()
        self._blocked = frozenset(w.casefold() for w in blocked_titles)
        self._grants: set[tuple[object, ...]] = set()
        # Exact addresses that the user agreed to for this task, such as those in the rows of a sheet.
        self._addresses: frozenset[str] = frozenset()
        # Exact texts that the user agreed to type for this task, such as the mapped cells of a sheet (CR4).
        self._texts: set[str] = set()

    def grant(self, verdict: Verdict) -> None:
        """Remember that the user approved this kind of action for the rest of the task."""
        if verdict.grant:
            self._grants.add(verdict.grant)

    def open_many(self, addresses: frozenset[str], source: str) -> Verdict:
        """Judge opening all ``addresses``, which were read from ``source`` and not said by the user."""
        unknown = [a for a in sorted(addresses) if self.open_url(a).tier is not Tier.RUN]
        if not unknown:
            return RUN
        hosts = sorted({(urlsplit(a).hostname or "").removeprefix("www.") for a in unknown})
        shown = ", ".join(hosts[:4]) + (f" and {len(hosts) - 4} more sites" if len(hosts) > 4 else "")
        pages = f"{len(unknown)} web pages" if len(unknown) > 1 else "1 web page"
        return Verdict(
            Tier.ASK_STRICT,
            "these addresses are not your own words",
            f'Open {pages} from "{clean(source, 60)}"? {clean(shown, 160)}',
        )

    def allow_addresses(self, addresses: frozenset[str]) -> None:
        """Remember that the user agreed to exactly these addresses."""
        self._addresses |= addresses

    def fill_many(self, mapping: str, rows: int, source: str) -> Verdict:
        """Judge typing values from ``rows`` rows of ``source`` into form fields, as ``mapping`` shows (CR4)."""
        return Verdict(
            Tier.ASK_STRICT,
            "these texts come from a sheet, not from you",
            f'Type values from {rows} rows of "{clean(source, 60)}" into the form? {clean(mapping, 300)}',
        )

    def allow_texts(self, texts: frozenset[str]) -> None:
        """Remember that the user agreed to typing exactly these texts, such as the mapped cells of a sheet."""
        self._texts |= {" ".join(t.split()) for t in texts}

    def user_named(self, name: str) -> bool:
        """Return whether every meaningful word of ``name`` was said by the user."""
        meaningful = words(name) - _FILLER
        return bool(meaningful) and meaningful <= self._said

    def user_means(self, window: Window) -> bool:
        """Return whether the user mentioned this window, by a word of its title, its program, or what it is for."""
        program = window.exe.casefold().removesuffix(".exe")
        known_as = words(window.title) | {program} | _ALSO_CALLED.get(program, frozenset())
        return bool((known_as - _FILLER - _VAGUE) & (self._said - _FILLER - _VAGUE))

    def user_dictated(self, text: str) -> bool:
        """Return whether ``text`` only contains words the user said, apart from the fixed parts of web addresses."""
        return words(text) - _ADDRESS_PARTS <= self._said

    def wants_saving(self) -> bool:
        """Return whether the user asked for something to be saved."""
        return any(word.startswith(_SAVING) for word in self._said)

    def _refusal(self, window: Window) -> Verdict | None:
        if window.elevated:
            return Verdict(Tier.REFUSE, "that window runs as administrator, and Windows does not let me control it")
        if window.exe.casefold() in SECRET_APPS:
            return Verdict(Tier.REFUSE, "I do not operate password managers or Windows sign-in prompts")
        if words(window.title) & self._blocked:
            return Verdict(Tier.REFUSE, "I do not operate banking and payment windows")
        return None

    def is_sensitive(self, window: Window) -> bool:
        """Return whether ``window`` must never be operated or visually exposed to vision models."""
        return self._refusal(window) is not None

    def _ask(
        self, tier: Tier, why: str, action: str, window: Window, grant: tuple[object, ...] | None = None
    ) -> Verdict:
        if grant and grant in self._grants:
            return RUN
        return Verdict(tier, why, f'{action} in "{clean(window.title)}"?', grant)

    def click(self, element: Element | None, window: Window, kind: str = "left", *, picked: bool = False) -> Verdict:
        """Judge a click on ``element``, the control really found at the target; ``None`` if Windows reports none.

        ``picked`` means that the user chose this very control by its number or full name. That answers the question
        what an unknown button is, but buttons that send or delete still ask.
        """
        if refusal := self._refusal(window):
            return refusal
        exe = window.exe.casefold()
        if kind == "right" or exe in CALCULATORS:
            return RUN
        if element is None or (not element.name.strip() and element.type not in {"Edit", "Document"}):
            if exe in SIMPLE_APPS:
                return RUN
            where = f"Click this unnamed {element.type.lower() if element else 'spot'}"
            return self._ask(
                Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK, "nothing says what this does", where, window
            )
        if element.type in {"Edit", "Document"}:
            return RUN
        name = clean(element.name)
        action = f'{"Double-click" if kind == "double" else "Click"} "{name}"'
        # Long names of rows and links are content (a mail subject that says "delete"), not what the click does.
        is_content = element.type in _SELECTING and len(words(name)) > 3
        if not is_content and (tier := _kind_of_word(name)):
            why = "this can send something out" if tier is Tier.ASK_STRICT else "this may not be undone"
            return self._ask(tier, why, action, window)
        if kind == "double" and (_PROGRAMS.search(name) or (exe == "explorer.exe" and not _DOCUMENTS.search(name))):
            if _PROGRAMS.search(name) or not self.user_named(name):
                return self._ask(Tier.ASK, "this may start a program", action, window)
            return RUN
        plain = re.sub(r"\s*\(.*?\)|\.\.\.$|…$", "", name.casefold()).strip()
        known = element.type in _SELECTING or plain in SAFE_NAMES or exe in SIMPLE_APPS
        if known or picked or self.user_named(name):
            return RUN
        if exe in OUTWARD:
            return self._ask(Tier.ASK_STRICT, "I do not know this button", action, window)
        return self._ask(Tier.ASK, "I do not know this button", action, window, ("click", window.hwnd, element.type))

    def click_by_sight(self, what: str, element: Element | None, window: Window) -> Verdict:
        """Judge a click on a spot that the vision model found for ``what``.

        ``element`` is what Windows reports at that spot. When it is a real control, the rules for clicks apply. A bare
        picture or page says nothing about what a click does; then only the user's own description counts.
        """
        if refusal := self._refusal(window):
            return refusal
        strict = Tier.ASK_STRICT if window.exe.casefold() in OUTWARD else Tier.ASK
        action = f'Click "{clean(what)}"'
        if tier := _kind_of_word(what):
            return self._ask(max(tier, strict), "this can have lasting effects", action, window)
        if element is not None and element.type not in _SURFACES and element.name.strip():
            return self.click(element, window)
        described = words(what) - _FILLER - _SURROUNDINGS - words(window.title)
        if window.exe.casefold() in SIMPLE_APPS or (described and described <= self._said):
            return RUN
        return self._ask(strict, "nothing says what this spot does", action, window)

    def write(self, element: Element, window: Window, text: str, mode: str) -> Verdict:
        """Judge putting ``text`` into ``element``."""
        if refusal := self._refusal(window):
            return refusal
        if element.password:
            return Verdict(Tier.REFUSE, "I do not type into password fields")
        exe = window.exe.casefold()
        shown = f'Type "{clean(text, 400)}"'
        approved = " ".join(text.split()) in self._texts
        if exe in OUTWARD and (_looks_like_card(text) or not (approved or self.user_dictated(text))):
            return self._ask(
                Tier.ASK_STRICT, "these are not your exact words, and this app can send them", shown, window
            )
        if exe in SHELLS or self._is_run_dialog(window):
            return self._ask(Tier.ASK, "this window runs commands", shown, window)
        if mode == "replace" and element.multiline and element.value.strip():
            return self._ask(Tier.ASK, f"this replaces {len(element.value)} characters", shown, window)
        return RUN

    @staticmethod
    def _is_run_dialog(window: Window) -> bool:
        return window.exe.casefold() == "explorer.exe" and window.class_name == "#32770"

    def press(self, chord: Chord, focused: Element | None, window: Window) -> Verdict:
        """Judge a key press, given the element that will receive it."""
        if refusal := self._refusal(window):
            return refusal
        exe, name = window.exe.casefold(), str(chord)
        action = f"Press {name}"
        if focused is not None and focused.password:
            return Verdict(Tier.REFUSE, "I do not press keys in password fields")
        if exe in SHELLS or self._is_run_dialog(window):
            return RUN if name in {"esc", "tab"} else self._ask(Tier.ASK, "this window runs commands", action, window)
        in_text = focused is not None and focused.type in _TYPING_FIELDS
        if chord.key in {"enter", "space"} and not chord.modifiers:
            if focused is not None and not in_text:
                # Enter or Space on a button is a click on that button; on a row, Enter opens it.
                verdict = self.click(focused, window, "double" if focused.type == "ListItem" else "left")
                return verdict if verdict.tier is not Tier.RUN or exe not in OUTWARD else RUN
            if exe in OUTWARD and not (focused and self._is_own_search(focused)):
                return self._ask(Tier.ASK_STRICT, "in this app it can send", action, window)
            return RUN
        if chord.key in {"delete", "backspace"} and "shift" not in chord.modifiers:
            return RUN if in_text else self._ask(Tier.ASK, "this deletes what is selected", action, window)
        if name == "ctrl+v":
            # The clipboard may hold anything, such as a password copied a minute ago.
            return self._ask(Tier.ASK_STRICT, "this pastes your clipboard", action, window) if exe in OUTWARD else RUN
        if name in _SAFE_CHORDS or (len(chord.key) == 1 and chord.modifiers <= {"shift"} and exe in SIMPLE_APPS):
            return RUN
        # Ctrl+Enter sends in most mail and chat apps, so unknown shortcuts there count as sending.
        tier = Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK
        return self._ask(tier, "I do not know this shortcut", action, window)

    def _is_own_search(self, field: Element) -> bool:
        """Return whether this is a search or address field holding only words the user said."""
        is_search = bool(words(field.name) & {"search", "address", "find", "suche", "adresse", "rechercher", "buscar"})
        return is_search and bool(field.value.strip()) and self.user_dictated(field.value)

    def arrange(self, window: Window) -> Verdict:
        """Judge resizing or closing a window. Closing asks nothing here: the app itself asks about unsaved work."""
        return self._refusal(window) or RUN

    def open_app(self, name: str, target: str) -> Verdict:
        """Judge starting an installed app. ``target`` is the identifier Windows keeps for it."""
        lowered = f"{name} {target}".casefold()
        if any(s.removesuffix(".exe") in lowered for s in SECRET_APPS if len(s) > 10):
            return Verdict(Tier.REFUSE, "I do not operate password managers")
        shells = "powershell|command prompt|terminal|cmd.exe|registry|regedit|bash|wsl|computer management|uninstall"
        if re.search(shells, lowered):
            return Verdict(Tier.ASK, "this app can change the system", f'Open "{clean(name)}"?')
        return RUN

    def open_url(self, url: str) -> Verdict:
        """Judge opening a web address. Only plain web addresses are possible at all."""
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            return Verdict(Tier.REFUSE, "that is not a normal web address")
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            return Verdict(Tier.REFUSE, "that is not a normal web address")
        if url in self._addresses:
            return RUN
        host = parts.hostname.casefold().rstrip(".").removeprefix("www.")
        spoken = self._said_text.replace(" dot ", ".")
        labels = host.split(".")
        exact_host = bool(re.search(rf"(?<![a-z0-9.-]){re.escape(host)}(?![a-z0-9.-])", spoken))
        named_site = (
            len(labels) == 2 and labels[0] in self._said and (labels[1] in _COMMON_TLDS or len(labels[1]) == 2)
        ) or (len(labels) == 3 and labels[0] in self._said and labels[1] in _SECOND_LEVEL_TLDS and len(labels[2]) == 2)
        said_port = port is None or str(port) in self._said
        # An address can carry information out in its path or query, so everything in it must come from the user.
        rest = " ".join((parts.path, parts.query, parts.fragment))
        if (exact_host or named_site) and said_port and self.user_dictated(re.sub(r"[/?=&+%#._-]|%20", " ", rest)):
            return RUN
        return Verdict(Tier.ASK_STRICT, "you did not say this exact address", f'Open the web page "{clean(url, 300)}"?')

    def search(self, site: str, about: str) -> Verdict:
        """Judge opening the search page of a known site. Code makes the address; only the words tell anything."""
        if self.user_dictated(about):
            return RUN
        return Verdict(
            Tier.ASK_STRICT,
            "these are not your exact words, and the site sees them",
            f'Search {site} for "{clean(about)}"?',
        )

    def fill_cell(self, text: str, column: str, counted: bool) -> Verdict:
        """Judge writing ``text`` into a cell of a sheet. ``counted`` means that code made it, such as a row number."""
        if counted or not text or self.user_dictated(text):
            return RUN
        return Verdict(
            Tier.ASK_STRICT,
            "these are not your exact words, and others may see the sheet",
            f'Write "{clean(text, 200)}" into the column {clean(column, 40)}?',
        )

    def read(self, window: Window) -> Verdict:
        """Judge reading the whole text of the page or document in ``window``."""
        return self._refusal(window) or RUN

    def draft(self, subject: str) -> Verdict:
        """Judge putting a mail into the user's mail account without sending it."""
        if self._said & _MAIL_WORDS:
            return RUN
        return Verdict(Tier.ASK_STRICT, "you did not ask for a mail", f'Put the draft "{clean(subject)}" into Gmail?')

    def send_to_helper(self, helper: str, place: str, text: str, attached: str) -> Verdict:
        """Judge giving text to another model, which for all but the local one means that it leaves this computer."""
        named = words(helper) <= self._said
        if place == "this computer" or (named and not attached and self.user_dictated(text)):
            return RUN
        also = f" With it go {len(attached)} characters found by earlier steps." if attached else ""
        return Verdict(
            Tier.ASK_STRICT, f"this leaves your computer and goes to {place}",
            f'Send this to {helper}? "{clean(text, 400)}"{also}',
        )  # fmt: skip

    def draw(self, window: Window) -> Verdict:
        """Judge drawing canvas strokes in ``window``."""
        if refusal := self._refusal(window):
            return refusal
        if window.exe.casefold() in SIMPLE_APPS:
            return RUN
        return self._ask(Tier.ASK, "this draws with the mouse", "Draw on the canvas", window, ("draw", window.hwnd))

    def drag(self, start: str, end: str, window: Window) -> Verdict:
        """Judge dragging the mouse from ``start`` to ``end`` in ``window``."""
        if refusal := self._refusal(window):
            return refusal
        exe = window.exe.casefold()
        if exe in SIMPLE_APPS:
            return RUN
        action = f'Drag from "{clean(start, 60)}" to "{clean(end, 60)}"'
        if exe == "explorer.exe":
            return self._ask(Tier.ASK, "dragging can move or copy files", action, window)
        if exe in OUTWARD:
            return self._ask(Tier.ASK_STRICT, "dragging in this app can change or send data", action, window)
        return self._ask(Tier.ASK, "this drags with the mouse", action, window, ("drag", window.hwnd))

    def annotate(self, window: Window | None) -> Verdict:
        """Judge drawing a click-through visual annotation over ``window`` (or the desktop)."""
        if window is not None and (refusal := self._refusal(window)):
            return refusal
        return RUN

    def remember(self, note: str) -> Verdict:
        """Judge saving a preference or note to local persistent memory."""
        if holds_secret(note):
            return Verdict(Tier.REFUSE, "I do not save passwords, payment details or secrets in memory")
        asked_to_save = bool(self._said & _REMEMBER_WORDS)
        if asked_to_save and self.user_dictated(note):
            return RUN
        return Verdict(Tier.ASK, "this saves a note for future sessions", f'Remember "{clean(note, 150)}"?')
