"""Decides which actions may run, which need a yes, and which are refused. No model takes part.

The rule of thumb is "recognised as harmless runs, everything else asks". Inputs are the real target as Windows reports
it and the user's own words; the planner's description of what it is doing is never used.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import IntEnum
from urllib.parse import parse_qs, unquote, urlsplit

from openskydive import language, limits, people, sounds
from openskydive import office as office_mod
from openskydive.geometry import Point, Rect
from openskydive.keys import Chord
from openskydive.limits import Constraints
from openskydive.ocr import FUZZY_MIN_WORD_LEN, text_contains, word_matches
from openskydive.pages import BROWSERS, is_captcha_control
from openskydive.redact import holds_key
from openskydive.state import Element, Window, clean, secret_name, words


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
    # The action may destroy data or cannot be undone (deleting, replacing, running commands). Such questions still
    # ask while the user has paused confirmations (openskydive.waiver); strict ones always do.
    lasting: bool = False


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
# High-risk OS chords: never auto-waivable locally (lasting=True) and refused under MCP/remote origin (CR51).
_SYSTEM_CHORDS = frozenset({"win+r", "win+l", "win+x", "ctrl+shift+esc", "ctrl+alt+del"})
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
        ("chrome", "msedge", "firefox", "brave", "opera", "vivaldi"),
        frozenset({"browser", "internet", "web", "navigateur"}),
    ),
    **dict.fromkeys(
        ("outlook", "olk", "thunderbird"),
        frozenset({"mail", "email", "mails", "inbox", "calendar", "messagerie", "courrier"}),
    ),
    "explorer": frozenset({"folder", "files", "explorer", "dossier", "fichiers", "explorateur"}),
    "windowsterminal": frozenset({"terminal", "console", "shell"}),
    "code": frozenset({"vscode", "code", "editor"}),
    "excel": frozenset({"spreadsheet", "sheet", "tableur", "tableau"}),
    "powerpnt": frozenset({"powerpoint", "slides", "presentation", "diapos"}),
    "winword": frozenset({"word"}),
}


def program_names(window: Window) -> frozenset[str]:
    """Return what people call the program of ``window``: "chrome", "browser" and "internet" for Chrome."""
    program = window.exe.casefold().removesuffix(".exe")
    return _ALSO_CALLED.get(program, frozenset()) | {program}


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
_SECRET_MEMORY_RE = re.compile(
    r"\b(?:password|passcode|passphrase|pin|api[_\s-]?key|security\s+key|secret|token|ssn|cvv)\b", re.I
)
# More that must not stand in a list or a reminder; a search for "saved passwords in Chrome" is no secret.
_KEPT_SECRET_RE = re.compile(
    r"\b(?:pass ?words?|pass ?codes?|pass ?phrases?|pins|pin codes?|(?:api|security|secret|private) keys|tokens|cvc|"
    r"digicodes?|codes? de (?:la |ma |sa |notre )?(?:carte|cb)|code bancaire)\b|"
    r"\b(?:door|gate|garage|alarm|safe|entry|access|card|recovery|backup|unlock) codes?\b.*\d|"
    r"\bcodes? (?:du|de la|de l|d) ?(?:portail|porte|immeuble|alarme|coffre|entree|garage)\b.*\d",
    re.I,
)
_NO_SECRET_RE = re.compile(
    r"\b(?:rolling|safety|drawing|bobby|push|hair|clothes|bowling|lapel|enamel|tent) pins?\b|\bsecret santa\b", re.I
)
# The same in the other languages ("mot de passe", "mdp"), as words without accents, so that "Clé API" and "cle api"
# both match (CR18 review: a French request with a password was kept in plain text).
_SECRET_PARTS = tuple(" ".join(re.findall(r"\w+", language.fold(part))) for part in language.secret_parts())

# --- closing and quitting (CR22) ---
# How editors mark unsaved work in a title: "*Untitled - Notepad", "Report.txt* - Notepad++", "● main.py - Visual
# Studio Code", "Plan - Unsaved". French and other marks come from the language packs.
_UNSAVED_MARKS = re.compile(r"^\s*\*|\*\s|\*$|●|\bunsaved\b|\bnot saved\b|[(\[]modified[)\]]|[-–—]\s*modified\b", re.I)
_UNSAVED_PARTS = language.unsaved_marks()
# What Windows calls the X of a window, casefolded as words() does it ("Schließen" becomes "schliessen").
_CLOSE_NAMES = frozenset(
    {"close", "close window", "fermer", "fermer la fenêtre", "schliessen", "cerrar", "chiudi", "sluiten", "fechar",
     "zamknij"}
)  # fmt: skip
_QUIT_WORDS = frozenset({"exit", "quit"}) | language.quit_words()
# Menu items that close the window they belong to, such as Notepad's and Firefox's "Close window" (Ctrl+Shift+W).
_CLOSE_WINDOW_ITEMS = frozenset({"close window", "close the window", "fermer la fenêtre"})
# "Exit full screen", "Exit reader mode": these leave a mode and do not end the app.
_LEAVES_A_MODE = frozenset(
    "full fullscreen screen reader mode focus presentation immersive kiosk picture plein écran".split()
)
# Signs drawn for an X: multiplication sign, multiplication X, heavy multiplication X, cross product.
_X_SIGNS = "\u00d7\u2715\u2716\u2a2f"
# Words for the X of a window in a description of a spot: its localized names, the letter and the signs drawn for it.
_CLOSE_SIGNS = (
    frozenset(w for name in _CLOSE_NAMES for w in name.split()) - {"window", "la", "fenêtre"}
    | {"x", "cross"}
    | frozenset(_X_SIGNS)
)
# What may stand between a closing word and a mode it leaves: "exit the full screen", "quitter le plein écran".
_ARTICLES = frozenset("the a an this that le la les l".split())
# What may stand between a closing word and a tab it closes: "the X of the second tab", "close button on this tab".
_ON_A_TAB = _ARTICLES | frozenset("button icon sign symbol of on in for de du first second third last current".split())
_TABS = frozenset({"tab", "tabs", "onglet", "onglets"})
_CLOSING_CHORDS = frozenset({"alt+f4", "ctrl+q", "ctrl+shift+w"})
# How far a window's own X reaches from its top right corner at 100% scale: one caption button (46 px) with a margin,
# and a title bar that also holds tabs. Scaled by the monitor's factor.
_CORNER_W_PX, _CORNER_H_PX = 64, 56
# Where Ctrl+T opens a new tab. Elsewhere it means something else: a table in Excel, a hanging indent in Word.
_OPENS_TABS = BROWSERS | {"explorer.exe", "windowsterminal.exe", "wt.exe"}

# --- what the owner ruled out (CR27) ---
# What the planner is told when a step is refused because of the owner's own words.
_LIMIT_WHY = {
    "send": "you said not to send anything",
    "buy": "you said not to buy or pay for anything",
    "delete": "you said not to delete anything",
    "close": "you said not to close anything",
}
# Words on a control that pay or order. They count as sending for the question, but not for "don't send".
_BUYING_WORDS = frozenset(
    "pay buy purchase order checkout subscribe donate transfer book reserve kaufen bezahlen bestellen comprar pagar "
    "acquista paga kopen betalen payer paiement acheter achat commander commande reserver abonner virement".split()
)
# A price shown on a control's own name: "¥49", "$9.99", "49 €", "CNY 99", "49元". A button that names a price is a
# way to pay even when its label has no buying word (CR36).
_CURRENCY = r"[$€£¥￥₽₹]"
_CURRENCY_CODES = r"\b(?:usd|cny|rmb|eur|gbp|jpy|rub|inr|aud|cad|chf)\b"
_PRICE = re.compile(
    rf"(?:{_CURRENCY}|{_CURRENCY_CODES})\s*\d[\d\s.,]*|\d[\d\s.,]*\s*(?:{_CURRENCY}|元|块|{_CURRENCY_CODES})",
    re.IGNORECASE,
)


def _price_label(name: str) -> bool:
    """Return whether ``name`` itself shows a price (CR36)."""
    return _PRICE.search(name.casefold()) is not None


# Words that sign in, agree or allow: they ask like sending, but "don't send" does not rule them out.
_CONSENT_WORDS = frozenset(
    "login signin signup register authorize authorise allow grant accept agree confirm invite upload call dial "
    "anmelden connecter autoriser accepter confirmer inviter".split()
)
_CONSENT_PARTS = frozenset({"sign in", "log in", "sign up", "check out"})
_DELETING_WORDS = frozenset(
    "delete remove discard erase clear empty wipe purge destroy uninstall overwrite replace trash loschen entfernen "
    "verwerfen deinstallieren eliminar borrar eliminare elimina disinstalla verwijderen supprimer supprime effacer "
    "efface vider retirer jeter ecraser remplacer".split()
)
# Scripts written without spaces, where matching whole words does not work.
_DELETING_PARTS = ("削除", "删除", "삭제")
_CLOSE_WORDS = _CLOSE_SIGNS - {"x", "cross"} - frozenset(_X_SIGNS)
_CLOSE_KEYS = _CLOSING_CHORDS | {"ctrl+w"}
# Apps in which Enter sends the message that is being written.
_CHAT_APPS = frozenset(
    "teams.exe ms-teams.exe slack.exe discord.exe whatsapp.exe whatsapp.root.exe telegram.exe signal.exe zoom.exe "
    "skype.exe messenger.exe".split()
)
_OFFICE_DELETES = frozenset({"delete_sheet", "delete_rows", "delete_slide"})


def _kinds_of_name(name: str) -> frozenset[str]:
    """Return which of the owner's possible limits a control with this ``name`` would break (CR27)."""
    folded = name.casefold().replace("’", "'")
    spaced = re.sub(r"[-_]+", " ", folded)
    plain = language.fold(spaced)
    found = words(folded) | words(plain)
    kinds: set[str] = set()
    if found & _BUYING_WORDS or any(part in plain for part in ("check out", "place order")) or _price_label(name):
        kinds.add("buy")
    sending = (found & _SENDING_WORDS) - _BUYING_WORDS - _CONSENT_WORDS
    sending_parts = [p for p in _SENDING_PARTS if (p in folded or p in spaced) and p not in _CONSENT_PARTS]
    if sending or sending_parts:
        kinds.add("send")
    if found & _DELETING_WORDS or any(part in folded for part in _DELETING_PARTS):
        kinds.add("delete")
    if found & (_CLOSE_WORDS | _QUIT_WORDS):
        kinds.add("close")
    return frozenset(kinds)


def _kind_of_word(name: str) -> Tier | None:
    folded = name.casefold().replace("’", "'")
    spaced = re.sub(r"[-_]+", " ", folded)
    found = words(folded)
    if found & _SENDING_WORDS or any(p in folded or p in spaced for p in _SENDING_PARTS):
        return Tier.ASK_STRICT
    if found & _DESTROYING_WORDS or any(p in folded or p in spaced for p in _DESTROYING_PARTS):
        return Tier.ASK
    return None


def _kind_of_ocr(name: str, ocr_line: str = "") -> Tier | None:
    """Evaluate exact and fuzzy risk words/phrases on an OCR target and its containing line phrase."""
    exact_tiers = (_kind_of_word(name), _kind_of_word(ocr_line) if ocr_line else None)
    if Tier.ASK_STRICT in exact_tiers:
        return Tier.ASK_STRICT
    if Tier.ASK in exact_tiers:
        return Tier.ASK
    texts = [t for t in (name, ocr_line) if t]
    long_tokens = [
        tok for text in texts for tok in words(language.fold(text).replace("’", "'")) if len(tok) >= FUZZY_MIN_WORD_LEN
    ]
    if any(
        abs(len(tok) - len(risk)) <= 1 and word_matches(risk, tok, allow_fuzzy=True)
        for tok in long_tokens
        for risk in _SENDING_WORDS
    ) or any(text_contains(text, part, allow_fuzzy=True) for text in texts for part in _SENDING_PARTS if " " in part):
        return Tier.ASK_STRICT
    if any(
        abs(len(tok) - len(risk)) <= 1 and word_matches(risk, tok, allow_fuzzy=True)
        for tok in long_tokens
        for risk in _DESTROYING_WORDS
    ) or any(
        text_contains(text, part, allow_fuzzy=True) for text in texts for part in _DESTROYING_PARTS if " " in part
    ):
        return Tier.ASK
    return None


def without_risky_words(text: str) -> str:
    """Return ``text`` without the words that would permit sending, deleting and the like.

    Used when the user takes something back: "no, don't send it" must not count as having asked to send.
    """
    return " ".join(part for part in text.split() if _kind_of_word(part) is None)


# Targets allowed for unattended watch-and-act clicks in outward apps (browsers, mail, chat) (CR23).
WATCH_SAFE_OUTWARD = frozenset(
    {
        "skip",
        "skip ad",
        "skip ads",
        "skip intro",
        "skip recap",
        "dismiss",
        "not now",
        "no thanks",
        "got it",
        "next",
        "load more",
        "show more",
        "see more",
        "continue",
        "passer",
        "passer l'annonce",
        "ignorer",
        "plus tard",
        "non merci",
        "suivant",
        "charger plus",
        "afficher plus",
        "voir plus",
        "continuer",
    }
)
# Additional approval/consent words disallowed in watch-and-act even when named by the user (CR23).
_WATCH_RISKY_WORDS = frozenset(
    {
        "approve",
        "reject",
        "deny",
        "yes",
        "ok",
        "approuver",
        "approuve",
        "refuser",
        "refuse",
        "rejeter",
        "rejete",
        "oui",
    }
)
# Multi-word/apostrophe consent phrases where words() splits tokens (e.g. "d'accord" -> {"d", "accord"}).
_WATCH_RISKY_PARTS = ("d'accord", "d accord")
# Chords too disruptive to hold unnamed even inside SIMPLE_APPS (CR23).
_SIMPLE_HOLD_DISRUPTIVE = frozenset({"ctrl+w", "ctrl+x", "win"})


def _is_close_app_name(named: set[str], window: Window) -> bool:
    """Return whether ``named`` pairs a close word with the app's own name from ``window``."""
    program = window.exe.casefold().removesuffix(".exe")
    app_name = words(re.split(r"\s[-–—]\s", window.title)[-1]) | {program}
    rest = named - _CLOSE_SIGNS
    return bool(named & _CLOSE_SIGNS) and bool(rest) and rest <= app_name


def is_safe_watch_target(target: str, *, outward: bool = False, window: Window | None = None) -> tuple[bool, str]:
    """Return whether ``target`` is permitted as an unattended watch-and-act click target (CR23).

    Blocks sending, consent/approval, deleting, closing/quitting, and hyphenated risk phrases even when the user
    named the control. Inside outward apps (browsers, mail, chat), only explicit allow-listed safe buttons qualify.
    When ``window`` is supplied, ``Close <app>`` targets matching that window are rejected up front.
    """
    cleaned = " ".join(target.strip().strip("\"'“”‘’").casefold().replace("’", "'").split())
    if not cleaned:
        return False, "watch-and-act needs a control name"
    if _kind_of_word(cleaned) is not None or _price_label(cleaned):
        return False, f'I only click ordinary controls automatically, not "{clean(target, 60)}"'
    folded = language.fold(cleaned)
    found = words(folded)
    if found & _WATCH_RISKY_WORDS or any(re.search(rf"\b{re.escape(part)}\b", folded) for part in _WATCH_RISKY_PARTS):
        return False, f'I only click ordinary controls automatically, not "{clean(target, 60)}"'
    plain = re.sub(r"\s*\(.*?\)|\.\.\.$|…$", "", cleaned).strip()
    plain_words = words(plain)
    if plain_words & _QUIT_WORDS or plain in (_CLOSE_NAMES | _CLOSE_WINDOW_ITEMS):
        return False, f'I do not close or quit windows automatically ("{clean(target, 60)}")'
    if window is not None and _is_close_app_name(plain_words, window):
        return False, f'I do not close or quit windows automatically ("{clean(target, 60)}")'
    if outward and language.fold(plain) not in WATCH_SAFE_OUTWARD:
        return (
            False,
            f'in a browser, mail or chat app I only auto-click known safe buttons, not "{clean(target, 60)}"',
        )
    return True, ""


def is_ordinary_action(
    verdict: Verdict,
    action: str = "click",
    *,
    element: Element | None = None,
    window: Window | None = None,
) -> tuple[bool, str]:
    """Return whether ``verdict`` qualifies as an ordinary unattended watch-and-act step (CR23).

    Only ``Tier.RUN`` clicks that are not closing/quitting actions qualify; any ``ASK``, ``ASK_STRICT``, ``REFUSE``,
    or ``lasting=True`` verdict is rejected.
    """
    if action != "click":
        return False, "watch-and-act only supports ordinary clicks (no sending, deleting or typing)"
    if verdict.tier is not Tier.RUN or verdict.lasting:
        return False, verdict.why or "only ordinary allowed clicks run unattended"
    if (
        element is not None
        and window is not None
        and (_is_window_close(element, window) or _is_close_window_item(element) or _is_quit_item(element, window))
    ):
        return False, "watch-and-act never closes or quits a window"
    return True, ""


def is_secret_field(element: Element) -> bool:
    """Return whether a UIA field may accept an owner-entered password, PIN, key, or token (CR21)."""
    return (
        not element.ocr
        and element.type in {"Edit", "Document", "ComboBox", "Spinner"}
        and (element.password or secret_name(element.name))
    )


def holds_secret(text: str) -> bool:
    """Return whether ``text`` seems to contain a password, a key or a card number, which is never stored.

    The words that mark a secret are English ones and the phrases of the language packs ("mot de passe").
    """
    if _looks_like_card(text) or _SECRET_MEMORY_RE.search(text):
        return True
    said = f" {' '.join(re.findall(r'\w+', language.fold(text).casefold()))} "
    return any(f" {part} " in said for part in _SECRET_PARTS)


def must_not_be_kept(text: str) -> bool:
    """Return whether ``text`` seems to hold a secret, so that no list, reminder or note may keep it.

    This is stricter than :func:`holds_secret`, because what is kept stands in a plain file for long: it also knows
    plurals, keys without a name and "the door code is 4821". "A rolling pin" may stay on a shopping list.
    """
    text = _NO_SECRET_RE.sub(" ", text)
    return holds_secret(text) or holds_key(text) or bool(_KEPT_SECRET_RE.search(language.fold(text)))


def shows_unsaved_work(title: str) -> bool:
    """Return whether a window title marks unsaved work, as many editors do with "*" or "●" (CR22)."""
    folded = title.casefold()
    return bool(_UNSAVED_MARKS.search(title)) or any(mark in folded for mark in _UNSAVED_PARTS)


def _is_window_close(element: Element, window: Window) -> bool:
    """Return whether ``element`` is the X of ``window`` itself: a close button at its top right corner.

    The close buttons of tabs lie further left, and those of dialogs are in a pop-up; closing those is not closing the
    window, so they do not count (CR22).
    """
    if element.type != "Button" or element.in_popup:
        return False
    if re.sub(r"\s*\(.*?\)$", "", element.name.casefold()).strip() not in _CLOSE_NAMES:
        return False
    box, frame = element.rect, window.rect
    return abs(frame.right - box.right) <= max(16, box.width) and abs(box.top - frame.top) <= max(16, 2 * box.height)


def _item_name(element: Element) -> str:
    """Return the name of a menu item or button without its shortcut, as in "Exit\\tAlt+F4" or "Close (Ctrl+W)"."""
    return re.sub(r"\s*\(.*?\)$|\t.*$", "", element.name)


def _is_quit_item(element: Element, window: Window) -> bool:
    """Return whether ``element`` is a menu item or button that ends the whole app.

    Examples: "Exit", "Quit Firefox", "Close Microsoft Edge". Besides the quit word, a name may only hold the app's own
    name, which the title or the program shows. "Exit full screen" or a page's "Exit tour" button leave something else.
    A close word counts only together with the app's name, taken from the last part of the title: "Close" alone
    usually closes a document or a panel.
    """
    if element.type not in {"MenuItem", "Button", "SplitButton"}:
        return False
    named = words(_item_name(element))
    program = window.exe.casefold().removesuffix(".exe")
    if named & _QUIT_WORDS:
        rest = named - _QUIT_WORDS
        return not rest & _LEAVES_A_MODE and rest <= words(window.title) | {program}
    return _is_close_app_name(named, window)


def _is_close_window_item(element: Element) -> bool:
    """Return whether ``element`` is a menu item that closes its window, such as "Close window" in Notepad."""
    return element.type == "MenuItem" and " ".join(_item_name(element).casefold().split()) in _CLOSE_WINDOW_ITEMS


def _described_closing(what: str) -> str:
    """Return ``quit`` or ``close`` when a description of a spot means quitting or closing the window, else ``""``.

    The description comes from the planner, so it only ever adds a question. A closing word that leaves a mode ("exit
    full screen", "quitter le plein écran") or closes a tab ("close tab", "the X of the second tab") does not count;
    other words around it, such as "the X at the top right of the screen", do not cancel it.
    """
    tokens = re.findall(rf"\w+|[{_X_SIGNS}]", what.casefold())
    found = ""
    for index, token in enumerate(tokens):
        kind = "quit" if token in _QUIT_WORDS else "close" if token in _CLOSE_SIGNS else ""
        rest = tokens[index + 1 :]
        leaves_a_mode = next((t for t in rest if t not in _ARTICLES), "") in _LEAVES_A_MODE
        closes_a_tab = next((t for t in rest if t not in _ON_A_TAB), "") in _TABS
        if kind and not leaves_a_mode and not closes_a_tab:
            found = "quit" if "quit" in {kind, found} else kind
    return found


def _at_window_x(point: Point, window: Window, scale: float) -> bool:
    """Return whether ``point`` lies where ``window`` has its own X: its top right corner, on any scale."""
    frame = window.rect
    near_right = frame.right - _CORNER_W_PX * scale <= point.x <= frame.right
    return near_right and frame.top <= point.y <= frame.top + _CORNER_H_PX * scale


def _looks_like_card(text: str) -> bool:
    for run in re.findall(r"(?:\d[ -]?){13,19}", text):
        digits = [int(c) for c in run if c.isdigit()]
        doubled = [d if i % 2 else (d * 2 - 9 if d > 4 else d * 2) for i, d in enumerate(digits, len(digits) % 2)]
        if sum(doubled) % 10 == 0:
            return True
    return False


# Known web properties mapped to their exact hosts for zero-prompt opening when named by the owner (CR56).
_KNOWN_WEB_PROPERTY_HOSTS: dict[str, tuple[str, ...]] = {
    "mail.google.com": ("gmail",),
    "youtube.com": ("youtube",),
    "github.com": ("github",),
    "docs.google.com": ("google docs",),
    "drive.google.com": ("google drive",),
    "calendar.google.com": ("google calendar",),
    "maps.google.com": ("google maps",),
    "en.wikipedia.org": ("wikipedia",),
    "chatgpt.com": ("chatgpt",),
    "claude.ai": ("claude",),
    "notion.so": ("notion",),
    "reddit.com": ("reddit",),
}


# How surely a name must have been heard to count as said by the user (see sounds.contains).
_HEARD_AS = 0.86


class Policy:
    """The rules for one task, given what the user said."""

    def __init__(
        self,
        user_words: str,
        blocked_titles: tuple[str, ...] = DEFAULT_BLOCKED_TITLES,
        *,
        origin: str = "",
        constraints: Constraints | None = None,
        contacts: tuple[str, ...] = (),
    ) -> None:
        """Create the rules.

        Args:
            user_words: Everything the user said or typed for this task. Never include model or screen text.
            blocked_titles: Words that mark windows which must not be operated.
            origin: Who asked for the actions: ``""`` for the user, ``"mcp:<client>"`` for an agent (CR11). For an
                agent, ``user_words`` is ignored: nothing it sends is the user's own words.
            constraints: What the owner ruled out, as a correction left it; read from ``user_words`` when omitted.
            contacts: The names of the owner's contacts, which reach no web site without a yes.
        """
        self.origin, self._contacts = origin, contacts
        if origin:
            user_words = ""
        self._said = words(user_words)
        self._said_text = user_words.casefold()
        # What the owner ruled out in their own words; another agent's words are not the owner's (CR27). Lifted and
        # unresolved kinds ask strictly, so that a person decides (round 3, R02).
        self._constraints = constraints if constraints is not None else Constraints().update(user_words)
        self._blocked = frozenset(w.casefold() for w in blocked_titles)
        # Blocked entries naming an executable ("bankapp" or "bankapp.exe") also match the window's exe name (R9).
        self._blocked_stems = frozenset(w.casefold().removesuffix(".exe") for w in blocked_titles if w.strip())
        self._grants: set[tuple[object, ...]] = set()
        # Exact addresses that the user agreed to for this task, such as those in the rows of a sheet.
        self._addresses: frozenset[str] = frozenset()
        # Exact texts that the user agreed to type for this task, such as the mapped cells of a sheet (CR4).
        self._texts: set[str] = set()

    @classmethod
    def for_agent(cls, client: str, blocked_titles: tuple[str, ...] = DEFAULT_BLOCKED_TITLES) -> Policy:
        """Return the rules for the actions of another agent over MCP (CR11).

        Everything it sends counts as not the user's own words, like text from a web page: what it types into an app
        that can send, the addresses it opens and the helpers it names are strict questions, answered only by a
        physical yes at the bar.
        """
        return cls("", blocked_titles, origin=f"mcp:{client}")

    def for_round(self) -> Policy:
        """Return a policy for one more round of a repeat: same words, restrictions and blocked windows, no grant."""
        return Policy(
            self._said_text,
            tuple(self._blocked),
            origin=self.origin,
            constraints=self._constraints,
            contacts=self._contacts,
        )

    @property
    def limits(self) -> frozenset[str]:
        """The kinds of action the owner ruled out for this task: ``send``, ``buy``, ``delete`` and ``close``."""
        return self._constraints.denied

    @property
    def constraints(self) -> Constraints:
        """Everything the owner restricted for this task, including what asks strictly (round 3, R02)."""
        return self._constraints

    def _barred(self, verdict: Verdict, kinds: frozenset[str] | set[str]) -> Verdict:
        """Refuse ``verdict``'s action when it is of a kind that the owner ruled out; a question is not enough (CR27).

        A kind under a condition asks strictly and quotes the owner's words, so the person who clicks sees what they
        said (round 3, R02). This only ever makes a verdict stricter. A pause of confirmations does not reach it.
        """
        if verdict.tier is Tier.REFUSE:
            return verdict
        for kind in limits.KINDS:
            if kind in kinds and kind in self._constraints.denied:
                return Verdict(Tier.REFUSE, _LIMIT_WHY[kind])
        for kind in limits.KINDS:
            if kind in kinds and kind in self._constraints.unresolved:
                said = self._constraints.condition(kind)
                asked = verdict.question or "You put a condition on this kind of action. Go ahead?"
                return replace(
                    verdict,
                    tier=Tier.ASK_STRICT,
                    why="you put a condition on this",
                    question=f'{asked} You said: "{clean(said, limits.CONDITION_CHARS)}"',
                )
        if kinds & self._constraints.lifted and verdict.tier < Tier.ASK_STRICT:
            why = "you ruled this out earlier and then asked for it"
            question = verdict.question or "You ruled this out earlier, then asked for it. Go ahead?"
            return replace(verdict, tier=Tier.ASK_STRICT, why=why, question=question)
        return verdict

    def _click_kinds(self, element: Element, window: Window) -> frozenset[str]:
        """Return which limits a click on ``element`` would break."""
        # Long names of rows and links are content (a mail subject that says "delete"), not what the click does.
        is_content = not element.ocr and element.type in _SELECTING and len(words(element.name)) > 3
        kinds = set() if is_content else set(_kinds_of_name(clean(element.name)))
        if _is_window_close(element, window) or _is_close_window_item(element) or _is_quit_item(element, window):
            kinds.add("close")
        return frozenset(kinds)

    @staticmethod
    def _key_kinds(chord: Chord, focused: Element | None, window: Window) -> frozenset[str]:
        """Return which limits pressing or holding ``chord`` would break."""
        exe, kinds = window.exe.casefold(), set()
        in_text = focused is not None and focused.type in _TYPING_FIELDS
        if str(chord) in _CLOSE_KEYS:
            kinds.add("close")
        if chord.key == "enter" and (
            ("ctrl" in chord.modifiers and exe in OUTWARD)
            or (not chord.modifiers and exe in _CHAT_APPS and (focused is None or in_text))
        ):
            kinds.add("send")
        if chord.key in {"delete", "backspace"} and ("shift" in chord.modifiers or not in_text):
            kinds.add("delete")
        return frozenset(kinds)

    def revoke_grants(self) -> None:
        """Forget every approval given so far: it belonged to what the owner asked before (CR29)."""
        self._grants.clear()
        self._addresses = frozenset()
        self._texts.clear()

    def heard(self, said: str, constraints: Constraints | None = None) -> None:
        """Take the owner's words as they stand after a correction, for the rest of the task (CR29).

        Earlier approvals are forgotten. What the owner restricts is ``constraints`` as the correction left it, or, when
        the correction did not carry it, read again from ``said``.

        Raises:
            ValueError: for the rules of another agent, whose words are never the owner's.
        """
        if self.origin:
            raise ValueError("another agent's words are never the owner's")
        self.revoke_grants()
        self._said = words(said)
        self._said_text = said.casefold()
        self._constraints = constraints if constraints is not None else Constraints().update(said)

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

    def user_called(self, name: str) -> bool:
        """Return whether the user said ``name``, also when the speech recogniser spelled it in another way."""
        return self.user_named(name) or sounds.contains(name, self._said_text) >= _HEARD_AS

    def user_means(self, window: Window) -> bool:
        """Return whether the user mentioned this window, by a word of its title, its program, or what it is for."""
        known_as = words(window.title) | program_names(window)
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
        if self._matches_blocked(window.title, window.exe):
            return Verdict(Tier.REFUSE, "I do not operate banking and payment windows")
        return None

    def _matches_blocked(self, title: str, exe: str = "") -> bool:
        """Return whether a window is blocked by title words or by its executable name (R9).

        A blocked entry may name a word of the title (``"bank"``), an executable file (``"bankapp.exe"``) or an
        executable name without extension (``"bankapp"``); the executable cannot be spoofed by a window title and
        does not change with the display language.
        """
        if words(title) & self._blocked:
            return True
        if not exe:
            return False
        lowered = exe.casefold()
        stem = lowered.removesuffix(".exe")
        return (
            lowered in self._blocked
            or stem in self._blocked
            or bool(words(stem) & self._blocked)
            or bool(self._blocked_stems and stem in self._blocked_stems)
        )

    def is_sensitive(self, window: Window) -> bool:
        """Return whether ``window`` must never be operated or visually exposed to vision models."""
        return self._refusal(window) is not None

    def is_blocked_title(self, title: str) -> bool:
        """Return whether ``title`` matches any configured blocked banking or payment word."""
        return bool(words(title) & self._blocked)

    def _ask(
        self,
        tier: Tier,
        why: str,
        action: str,
        window: Window,
        grant: tuple[object, ...] | None = None,
        *,
        lasting: bool = False,
    ) -> Verdict:
        if grant and grant in self._grants:
            return RUN
        return Verdict(tier, why, f'{action} in "{clean(window.title)}"?', grant, lasting)

    def _closing(self, verdict: Verdict, window: Window, action: str) -> Verdict:
        """Make closing ``window`` or quitting its app ask, where that can lose something (CR22).

        A title that shows unsaved work makes it a lasting question, which a pause of confirmations never skips. In an
        app that can send, quitting asks too: it may end a message being written. A question that already asks more
        strictly stays as it is, and a refusal stays a refusal.
        """
        if verdict.tier is Tier.REFUSE:
            return verdict
        unsaved = shows_unsaved_work(window.title)
        if not unsaved and window.exe.casefold() not in OUTWARD:
            return verdict
        why = "the window shows unsaved work" if unsaved else "this closes the whole app"
        if verdict.tier is Tier.RUN:
            return Verdict(Tier.ASK, why, f'{action} in "{clean(window.title)}"?', lasting=unsaved)
        if unsaved and not verdict.lasting:
            return replace(verdict, why=why, lasting=True)
        return verdict

    def click(self, element: Element | None, window: Window, kind: str = "left", *, picked: bool = False) -> Verdict:
        """Judge a click on ``element``, the control really found at the target; ``None`` if Windows reports none.

        ``picked`` means that the user chose this very control by its number or full name. That answers the question
        what an unknown button is, but buttons that send or delete still ask. The X of a window with unsaved work, its
        "Close window" menu item, and quitting an app that can send, ask as well (CR22).
        """
        verdict = self._click(element, window, kind, picked=picked)
        if element is None or kind == "right":
            return verdict
        closes = _is_window_close(element, window) or _is_close_window_item(element)
        if closes or _is_quit_item(element, window):
            verdict = self._closing(verdict, window, f'Click "{clean(element.name)}"')
        return self._barred(verdict, self._click_kinds(element, window))

    def _hits_excluded_target(self, text: str) -> str | None:
        """Return the first owner-excluded recipient/target matched by ``text``, or ``None`` (CR56)."""
        if not text or not self._constraints.excluded_targets:
            return None
        folded_text = language.fold(text).casefold()
        for target in self._constraints.excluded_targets:
            folded_target = language.fold(target).casefold().strip()
            if folded_target and re.search(rf"(?<!\w){re.escape(folded_target)}(?!\w)", folded_text):
                return target
        return None

    def _click(self, element: Element | None, window: Window, kind: str, *, picked: bool) -> Verdict:
        if refusal := self._refusal(window):
            return refusal
        if element is not None and is_captcha_control(element):
            return Verdict(Tier.REFUSE, "CAPTCHA or human verification requires you to complete it directly")
        exe = window.exe.casefold()
        if element is not None and exe in OUTWARD and (excluded := self._hits_excluded_target(element.name)):
            return Verdict(Tier.REFUSE, f'you said not to send or address anything to "{clean(excluded, 40)}"')
        if kind == "right" or exe in CALCULATORS:
            return RUN
        if element is None or (not element.name.strip() and element.type not in {"Edit", "Document"}):
            if exe in SIMPLE_APPS:
                return RUN
            where = f"Click this unnamed {element.type.lower() if element else 'spot'}"
            return self._ask(
                Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK, "nothing says what this does", where, window
            )
        if element.type in {"Edit", "Document"} and not element.ocr:
            return RUN
        name = clean(element.name)
        action = f'{"Double-click" if kind == "double" else "Click"} "{name}"'
        # Long names of rows and links are content (a mail subject that says "delete"), not what the click does.
        # OCR targets have no control type, so they are always judged by their words (CR15).
        is_content = not element.ocr and element.type in _SELECTING and len(words(name)) > 3
        tier = _kind_of_ocr(name, element.ocr_line) if element.ocr else (None if is_content else _kind_of_word(name))
        if tier is not None:
            why = "this can send something out" if tier is Tier.ASK_STRICT else "this may not be undone"
            return self._ask(tier, why, action, window, lasting=tier is Tier.ASK)
        # A label that shows a price and no buying word ("¥49", "$9.99") is still a way to pay (CR36).
        if not is_content and _price_label(name):
            return self._ask(Tier.ASK_STRICT, "this shows a price, so clicking it may pay or order", action, window)
        if kind == "double" and (_PROGRAMS.search(name) or (exe == "explorer.exe" and not _DOCUMENTS.search(name))):
            if _PROGRAMS.search(name) or not self.user_named(name):
                # A started program can do anything, deleting included.
                return self._ask(Tier.ASK, "this may start a program", action, window, lasting=True)
            return RUN
        plain = re.sub(r"\s*\(.*?\)|\.\.\.$|…$", "", name.casefold()).strip()
        known = (not element.ocr and element.type in _SELECTING) or plain in SAFE_NAMES or exe in SIMPLE_APPS
        # Only the user can pick a control; for another agent's actions (CR11) a pick would be its own words.
        if known or (picked and not self.origin) or self.user_named(name):
            return RUN
        if exe in OUTWARD:
            return self._ask(Tier.ASK_STRICT, "I do not know this button", action, window)
        grant = None if element.ocr else ("click", window.hwnd, element.type)
        return self._ask(Tier.ASK, "I do not know this button", action, window, grant)

    def click_by_sight(
        self, what: str, element: Element | None, window: Window, *, at: Point | None = None, scale: float = 1.0
    ) -> Verdict:
        """Judge a click on a spot that the vision model found for ``what``.

        ``element`` is what Windows reports at that spot ``at``, on a monitor of ``scale``. When it is a real control,
        the rules for clicks apply. A bare picture or page says nothing about what a click does; then only the user's
        own description counts. Closing is judged as such (CR22) when the spot is where the window has its own X and
        Windows names nothing there, whatever the description says, and when the description says quitting, or
        closing a window whose title shows unsaved work. A "close" spot elsewhere in a browser is usually part of the
        page, such as a banner, so it does not count as quitting.
        """
        verdict = self._click_by_sight(what, element, window)
        action = f'Click "{clean(what)}"'
        unnamed = element is None or element.type in _SURFACES or not element.name.strip()
        # What the owner ruled out is judged by what was asked for, and by what Windows reports at the spot (CR27).
        kinds = set(_kinds_of_name(clean(what)))
        if _described_closing(what) or (unnamed and at is not None and _at_window_x(at, window, scale)):
            kinds.add("close")
        if element is not None and not unnamed:
            kinds |= self._click_kinds(element, window)
        if unnamed and at is not None and _at_window_x(at, window, scale):
            return self._barred(self._closing(verdict, window, action), kinds)
        closing = _described_closing(what)
        if closing == "quit" or (closing == "close" and shows_unsaved_work(window.title)):
            verdict = self._closing(verdict, window, action)
        return self._barred(verdict, kinds)

    def _click_by_sight(self, what: str, element: Element | None, window: Window) -> Verdict:
        if refusal := self._refusal(window):
            return refusal
        if (element is not None and is_captcha_control(element)) or is_captcha_control(
            Element(0, "Button", what, Rect(0, 0, 1, 1), window.hwnd)
        ):
            return Verdict(Tier.REFUSE, "CAPTCHA or human verification requires you to complete it directly")
        strict = Tier.ASK_STRICT if window.exe.casefold() in OUTWARD else Tier.ASK
        action = f'Click "{clean(what)}"'
        if tier := _kind_of_word(what):
            return self._ask(max(tier, strict), "this can have lasting effects", action, window, lasting=True)
        if _price_label(what):
            return self._ask(Tier.ASK_STRICT, "you named a price, so this may pay or order", action, window)
        if element is not None and element.type not in _SURFACES and element.name.strip():
            return self.click(element, window)
        described = words(what) - _FILLER - _SURROUNDINGS - words(window.title)
        if window.exe.casefold() in SIMPLE_APPS or (described and described <= self._said):
            return RUN
        return self._ask(strict, "nothing says what this spot does", action, window)

    def ask_secret(self, element: Element, window: Window, *, enabled: bool, address: str = "") -> Verdict:
        """Judge one owner-only secret entry, without receiving or judging the secret itself.

        Args:
            element: The candidate password, PIN, key, or token field.
            window: The real window containing it.
            enabled: Whether the owner opted into CR21 in Settings.
            address: The browser's real current address, which must name the host the owner named in this task.
        """
        if not enabled:
            return Verdict(Tier.REFUSE, "the secret box is off in Settings")
        if self.origin:
            return Verdict(Tier.REFUSE, "only the person at the computer can enter a secret")
        if refusal := self._refusal(window):
            return refusal
        if not is_secret_field(element):
            return Verdict(Tier.REFUSE, "that is not a password, PIN, key or token field")
        if window.exe.casefold() in BROWSERS and not self._owner_named_host(address):
            return Verdict(Tier.REFUSE, "this sign-in address was not named in your request")
        return RUN

    def _host_named_in_said(self, host: str) -> bool:
        """Return whether ``host`` was named as a standalone host/URL in ``_said_text``, never inside a URL path."""
        spoken = self._said_text.replace(" dot ", ".")
        for token in re.findall(r"(?:https?://)?[a-z0-9.-]+(?::\d+)?(?:/[^\s]*)?", spoken):
            if "://" in token:
                try:
                    cand = (urlsplit(token).hostname or "").rstrip(".").casefold().removeprefix("www.")
                except ValueError:
                    continue
            else:
                cand = token.split("/", 1)[0].split(":", 1)[0].rstrip(".,;:!?").casefold().removeprefix("www.")
            if cand == host:
                return True
        return False

    def _owner_named_host(self, address: str) -> bool:
        """Return whether a clean HTTP(S) address has the exact host the owner named, not a look-alike or path."""
        try:
            parts = urlsplit(address)
            host = (parts.hostname or "").rstrip(".").casefold().removeprefix("www.")
        except ValueError:
            return False
        if not (parts.scheme in {"http", "https"} and bool(host) and not parts.username and not parts.password):
            return False
        return self._host_named_in_said(host)

    def web_search(self, query: str) -> Verdict:
        """Judge a web lookup whose question is sent to Poe (CR25 follow-up); the answer is only ever untrusted text.

        The owner asked the planner to look options up instead of asking, so this never asks locally; keys, card
        numbers, and requests from external agents or paired phones are refused (CR51).
        """
        if self.origin:
            return Verdict(Tier.REFUSE, "only you can run a web search, not another agent")
        if holds_secret(query) or holds_key(query):
            return Verdict(Tier.REFUSE, "that text looks like a key or the number of a card; I will not send it")
        if people.names_one(query, self._contacts):
            return Verdict(Tier.REFUSE, "that names somebody from the owner's contacts; I will not send it")
        return RUN

    def rename(self, element: Element, window: Window, new_name: str) -> Verdict:
        """Judge renaming a file or folder in File Explorer (CR51)."""
        if refusal := self._refusal(window):
            return refusal
        shown = f'Rename "{clean(element.name, 80)}" to "{clean(new_name, 120)}"'
        if self.origin:
            return self._ask(
                Tier.ASK_STRICT, "another agent asked to rename a file or folder", shown, window, lasting=True
            )
        verdict = (
            RUN
            if self.user_dictated(new_name) and not _PROGRAMS.search(new_name)
            else self._ask(Tier.ASK, "this renames a file or folder", shown, window, lasting=True)
        )
        return self._barred(verdict, {"delete"})

    def write(
        self, element: Element, window: Window, text: str, mode: str, *, after_ocr_password: bool = False
    ) -> Verdict:
        """Judge putting ``text`` into ``element``."""
        if refusal := self._refusal(window):
            return refusal
        if is_secret_field(element) or after_ocr_password:
            return Verdict(Tier.REFUSE, "I do not type directly into password, PIN, key or token fields")
        exe = window.exe.casefold()
        if exe in OUTWARD and (excluded := self._hits_excluded_target(text)):
            return Verdict(Tier.REFUSE, f'you said not to send or address anything to "{clean(excluded, 40)}"')
        shown = f'Type "{clean(text, 400)}"'
        approved = " ".join(text.split()) in self._texts
        if exe in OUTWARD and (_looks_like_card(text) or not (approved or self.user_dictated(text))):
            return self._ask(
                Tier.ASK_STRICT, "these are not your exact words, and this app can send them", shown, window
            )
        if exe in SHELLS or self._is_run_dialog(window):
            return self._ask(Tier.ASK, "this window runs commands", shown, window, lasting=True)
        if mode == "replace" and element.multiline and element.value.strip():
            return self._ask(Tier.ASK, f"this replaces {len(element.value)} characters", shown, window, lasting=True)
        return RUN

    @staticmethod
    def _is_run_dialog(window: Window) -> bool:
        return window.exe.casefold() == "explorer.exe" and window.class_name == "#32770"

    def press(
        self, chord: Chord, focused: Element | None, window: Window, *, after_ocr_password: bool = False
    ) -> Verdict:
        """Judge a key press, given the element that will receive it.

        Alt+F4 and Ctrl+Q close a window or quit an app; they ask where that can lose something (CR22).
        """
        verdict = self._press(chord, focused, window, after_ocr_password=after_ocr_password)
        if str(chord) in _CLOSING_CHORDS:
            verdict = self._closing(verdict, window, f"Press {chord}")
        return self._barred(verdict, self._key_kinds(chord, focused, window))

    def _press(
        self, chord: Chord, focused: Element | None, window: Window, *, after_ocr_password: bool = False
    ) -> Verdict:
        if refusal := self._refusal(window):
            return refusal
        exe, name = window.exe.casefold(), str(chord)
        action = f"Press {name}"
        if (focused is not None and is_secret_field(focused)) or after_ocr_password:
            return Verdict(Tier.REFUSE, "I do not press keys in password fields")
        if name in _SYSTEM_CHORDS:
            if self.origin:
                return Verdict(Tier.REFUSE, "another agent cannot press system control shortcuts")
            return self._ask(Tier.ASK_STRICT, "this runs a Windows system shortcut", action, window, lasting=True)
        if name == "f2" and exe == "explorer.exe" and self.origin:
            return self._ask(
                Tier.ASK_STRICT, "another agent asked to start renaming a file or folder", action, window, lasting=True
            )
        if name == "alt+f4" and (exe == "explorer.exe" or self.origin):
            return self._ask(
                Tier.ASK_STRICT,
                "this closes the window or opens Windows shutdown",
                action,
                window,
                lasting=True,
            )
        if exe in SHELLS or self._is_run_dialog(window):
            if name in {"esc", "tab"}:
                return RUN
            return self._ask(Tier.ASK, "this window runs commands", action, window, lasting=True)
        in_text = focused is not None and focused.type in _TYPING_FIELDS
        if chord.key in {"enter", "space"} and not chord.modifiers:
            if focused is not None and not in_text:
                # Enter or Space on a button is a click on that button; on a row, Enter opens it.
                verdict = self.click(focused, window, "double" if focused.type == "ListItem" else "left")
                return verdict if verdict.tier is not Tier.RUN or exe not in OUTWARD else RUN
            if exe in OUTWARD and not (focused and self._is_own_search(focused)):
                return self._ask(Tier.ASK_STRICT, "in this app it can send", action, window)
            return RUN
        if chord.key in {"delete", "backspace"}:
            if "shift" in chord.modifiers:
                return self._ask(Tier.ASK, "this can permanently delete what is selected", action, window, lasting=True)
            if in_text:
                return RUN
            return self._ask(Tier.ASK, "this deletes what is selected", action, window, lasting=True)
        if name in {"ctrl+v", "shift+insert"}:
            # The clipboard may hold anything, such as a password copied a minute ago.
            if exe in OUTWARD or self.origin:
                return self._ask(Tier.ASK_STRICT, "this pastes your clipboard", action, window)
            return RUN
        if name == "ctrl+t" and exe not in _OPENS_TABS:
            # A small planner presses Ctrl+T for "a new tab" anywhere (CR22).
            tier = Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK
            return self._ask(tier, "Ctrl+T may do something else outside a browser", action, window)
        if name in _SAFE_CHORDS or (len(chord.key) == 1 and chord.modifiers <= {"shift"} and exe in SIMPLE_APPS):
            return RUN
        # Ctrl+Enter sends in most mail and chat apps, so unknown shortcuts there count as sending.
        tier = Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK
        return self._ask(tier, "I do not know this shortcut", action, window)

    def hold(
        self,
        chord: Chord,
        seconds: float,
        focused: Element | None,
        window: Window,
        *,
        after_ocr_password: bool = False,
    ) -> Verdict:
        """Judge holding ``chord`` down for ``seconds`` (0.1 to 10 s) in ``window`` (CR23)."""
        verdict = self._hold(chord, seconds, focused, window, after_ocr_password=after_ocr_password)
        return self._barred(verdict, self._key_kinds(chord, focused, window))

    def _hold(
        self,
        chord: Chord,
        seconds: float,
        focused: Element | None,
        window: Window,
        *,
        after_ocr_password: bool = False,
    ) -> Verdict:
        if refusal := self._refusal(window):
            return refusal
        if not math.isfinite(seconds) or not 0.1 <= seconds <= 10.0:
            return Verdict(Tier.REFUSE, "hold duration must be between 0.1 and 10 seconds")
        if (focused is not None and is_secret_field(focused)) or after_ocr_password:
            return Verdict(Tier.REFUSE, "I do not hold keys in password fields")
        exe, name = window.exe.casefold(), str(chord)
        action = f"Hold {name} for {seconds:g} s"
        if name in _SYSTEM_CHORDS:
            if self.origin:
                return Verdict(Tier.REFUSE, "another agent cannot hold system control shortcuts")
            return self._ask(Tier.ASK_STRICT, "this runs a Windows system shortcut", action, window, lasting=True)
        if name == "f2" and exe == "explorer.exe" and self.origin:
            return self._ask(
                Tier.ASK_STRICT, "another agent asked to start renaming a file or folder", action, window, lasting=True
            )
        if name == "alt+f4" and (exe == "explorer.exe" or self.origin):
            return self._ask(
                Tier.ASK_STRICT,
                "this closes the window or opens Windows shutdown",
                action,
                window,
                lasting=True,
            )
        if name in {"ctrl+v", "shift+insert"} and (exe in OUTWARD or self.origin):
            return self._ask(Tier.ASK_STRICT, "this pastes your clipboard", action, window)
        if name in _CLOSING_CHORDS:
            return self._closing(
                self._ask(Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK, "this closes the window", action, window),
                window,
                action,
            )
        if exe in SHELLS or self._is_run_dialog(window):
            return self._ask(Tier.ASK, "this window runs commands", action, window, lasting=True)
        in_text = focused is not None and focused.type in _TYPING_FIELDS
        if chord.key in {"enter", "space"} and not chord.modifiers:
            if exe in OUTWARD and not (focused and self._is_own_search(focused)):
                return self._ask(Tier.ASK_STRICT, "in this app it can send", action, window)
            if focused is not None and not in_text:
                verdict = self.click(focused, window, "double" if focused.type == "ListItem" else "left")
                if verdict.tier is not Tier.RUN:
                    return verdict
            return (
                RUN
                if self.user_named(chord.key) or exe in SIMPLE_APPS
                else self._ask(Tier.ASK, "holding this repeats it", action, window)
            )
        if chord.key in {"delete", "backspace"}:
            if "shift" in chord.modifiers:
                return self._ask(Tier.ASK, "this can permanently delete what is selected", action, window, lasting=True)
            if in_text and self.user_named(chord.key):
                return RUN
            return self._ask(Tier.ASK, "this deletes what is selected", action, window, lasting=True)
        # Standalone modifiers, movement keys, and plain single keys explicitly requested by the user run cleanly.
        modifier_only = chord.key in {"shift", "ctrl", "alt", "win"} and chord.modifiers <= {
            "shift",
            "ctrl",
            "alt",
            "win",
        }
        named_keys = self.user_named(name.replace("+", " "))
        safe_chord_ok = name in _SAFE_CHORDS and (
            named_keys or (exe in SIMPLE_APPS and name not in _SIMPLE_HOLD_DISRUPTIVE)
        )
        if (
            (modifier_only and exe not in OUTWARD and named_keys)
            or safe_chord_ok
            or (
                len(chord.key) == 1
                and chord.modifiers <= {"shift"}
                and (exe in SIMPLE_APPS or (exe not in OUTWARD and self.user_named(chord.key)))
            )
        ):
            return RUN
        tier = Tier.ASK_STRICT if exe in OUTWARD else Tier.ASK
        return self._ask(tier, "I do not know if holding this key is safe here", action, window)

    def _is_own_search(self, field: Element) -> bool:
        """Return whether this is a search or address field holding only words the user said."""
        is_search = bool(words(field.name) & {"search", "address", "find", "suche", "adresse", "rechercher", "buscar"})
        return is_search and bool(field.value.strip()) and self.user_dictated(field.value)

    def arrange(self, window: Window, how: str = "") -> Verdict:
        """Judge resizing or closing a window; ``how`` is what happens to it, such as ``close``.

        Closing mostly asks nothing here, because the app itself asks about unsaved work. It asks when the title shows
        unsaved work, and in apps that can send (CR22).
        """
        verdict = self._refusal(window) or RUN
        if how != "close":
            return verdict
        return self._barred(self._closing(verdict, window, "Close the window"), {"close"})

    def open_app(self, name: str, target: str, *, admin: bool = False) -> Verdict:
        """Judge starting an installed app. ``target`` is the identifier Windows keeps for it.

        ``admin`` means that its manifest asks for administrator rights. Windows then asks the user on its own screen,
        and the started program is out of reach, so this is said first (CR22).
        """
        lowered = f"{name} {target}".casefold()
        if any(s.removesuffix(".exe") in lowered for s in SECRET_APPS if len(s) > 10):
            return Verdict(Tier.REFUSE, "I do not operate password managers")
        if admin:
            return Verdict(
                Tier.ASK,
                "this program asks for administrator rights; Windows will ask you, and I cannot control it afterwards",
                f'Open "{clean(name)}"?',
                lasting=True,
            )
        shells = "powershell|command prompt|terminal|cmd.exe|registry|regedit|bash|wsl|computer management|uninstall"
        if re.search(shells, lowered):
            return Verdict(Tier.ASK, "this app can change the system", f'Open "{clean(name)}"?', lasting=True)
        return RUN

    def open_place(
        self,
        name: str,
        target: str,
        *,
        runs: bool,
        named: bool,
        admin: bool = False,
        from_web: bool = False,
        elsewhere: bool = False,
        unknown: bool = False,
    ) -> Verdict:
        """Judge opening a shortcut, folder, drive or file that was found on this computer by its name.

        A program that the owner named themselves opens as with a double-click. One that only a plan names asks, and
        for another agent or a phone it is a strict question: a shortcut can start anything with any arguments.

        Args:
            name: The name as it is shown to the owner.
            target: What it leads to: a path, an address, or the program that a shortcut starts.
            runs: Whether opening it can run a program or script, unlike a folder or a document.
            named: Whether the owner said this name.
            admin: Whether it asks for administrator rights.
            from_web: Whether it was downloaded, as Windows marks it.
            elsewhere: Whether it leads to another computer.
            unknown: Whether it only may run something, because this kind of file is not known here.
        """
        ordinary = self.open_app(name, target, admin=admin)
        if ordinary.tier is Tier.REFUSE:
            return ordinary
        question = f'Open "{clean(name)}"?'
        if self.origin and runs:
            return Verdict(Tier.ASK_STRICT, "this starts a program, and the request did not come from you", question)
        if elsewhere:
            return Verdict(Tier.ASK, "it leads to another computer", question, lasting=True)
        if runs and from_web:
            why = (
                "it came from the internet, and I do not know this kind of file"
                if unknown
                else "it is a program that came from the internet"
            )
            return Verdict(Tier.ASK, why, question, lasting=True)
        if ordinary.tier is not Tier.RUN or not runs or named:
            return ordinary
        why = "I do not know this kind of file" if unknown else "it starts a program that you did not name"
        return Verdict(Tier.ASK, why, question)

    def open_url(self, url: str) -> Verdict:
        """Judge opening a web address. Only plain web addresses without keys/tokens/cards are possible at all."""
        decoded = unquote(url)
        if holds_key(url) or holds_key(decoded):
            return Verdict(Tier.REFUSE, "that address looks like it contains a secret key or card; I will not open it")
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
        labels = host.split(".")
        exact_host = self._host_named_in_said(host)
        named_site = (
            len(labels) == 2 and labels[0] in self._said and (labels[1] in _COMMON_TLDS or len(labels[1]) == 2)
        ) or (len(labels) == 3 and labels[0] in self._said and labels[1] in _SECOND_LEVEL_TLDS and len(labels[2]) == 2)
        # Allow owner-named CR56 web properties (e.g. "open Gmail" -> mail.google.com) without redundant prompts.
        named_property = (
            not self.origin
            and port is None
            and parts.path in {"", "/"}
            and not parts.query
            and not parts.fragment
            and any(words(prop) <= self._said for prop in _KNOWN_WEB_PROPERTY_HOSTS.get(host, ()))
        )
        # Allow direct Google search fast-path ("google <q>") when the owner dictated the non-secret search query.
        if not self.origin and host == "google.com" and port is None and parts.path == "/search" and not parts.fragment:
            qs = parse_qs(parts.query, keep_blank_values=False)
            if (
                set(qs) == {"q"}
                and len(qs["q"]) == 1
                and not holds_secret(qs["q"][0])
                and self.user_dictated(qs["q"][0])
            ):
                return self.search("Google", qs["q"][0])
        if named_property:
            return RUN
        said_port = port is None or str(port) in self._said
        # An address can carry information out in its path or query, so everything in it must come from the user.
        rest = " ".join((parts.path, parts.query, parts.fragment))
        if (exact_host or named_site) and said_port and self.user_dictated(re.sub(r"[/?=&+%#._-]|%20", " ", rest)):
            return RUN
        return Verdict(Tier.ASK_STRICT, "you did not say this exact address", f'Open the web page "{clean(url, 300)}"?')

    def search(self, site: str, about: str, *, known: bool = False) -> Verdict:
        """Judge opening the search page of a known site. Code makes the address; only the words tell anything.

        Args:
            site: The name of the site.
            about: What it gets to see.
            known: Whether the caller has found somebody from the owner's contacts in ``about``, where the words alone
                do not show it. The names that the policy knows are looked for in any case.
        """
        if holds_secret(about) or holds_key(about):
            return Verdict(Tier.REFUSE, "that looks like a secret, and the site would see it")
        if self.user_dictated(about):
            if known or people.names_one(about, self._contacts):
                return Verdict(
                    Tier.ASK,
                    "that is somebody from your contacts, and the site sees the name",
                    f'Search {site} for "{clean(about)}"?',
                )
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

    def draft(self, subject: str, recipient: str = "") -> Verdict:
        """Judge putting a mail into the user's mail account without sending it."""
        if recipient and (excluded := self._hits_excluded_target(recipient)):
            return Verdict(Tier.REFUSE, f'you said not to send or address anything to "{clean(excluded, 40)}"')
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

    def ask_coding_agent(
        self,
        agent: str,
        place: str,
        project: str,
        prompt: str,
        *,
        has_web_text: bool = False,
        already_consented: bool = False,
        write: bool = False,
        with_picture: bool = False,
    ) -> Verdict:
        """Judge sending a project request to a coding agent such as Claude Code or Codex (CR26).

        Refuses requests initiated by another agent over MCP. Asks strictly on first use of each agent (naming the
        agent and its provider), whenever web text would be added, and whenever write access is enabled. A write run
        stays headless: the agent writes only where its own headless configuration already allows it, and no
        interactive permission prompt is shown. When a picture of the screen is attached (R11), it asks strictly every
        time and says so.
        """
        if self.origin:
            return Verdict(Tier.REFUSE, "only you can start a coding agent, not another agent")
        if already_consented and not has_web_text and not write and not with_picture:
            return RUN
        reasons: list[str] = [f"this sends your prompt to {place}"]
        if with_picture:
            reasons.append("a picture of your screen is attached")
        if has_web_text:
            reasons.append("text from a web page is attached")
        if write:
            reasons.append("write access is enabled for this project")
        mode_note = (
            " with write access (the run stays headless: writes happen only where the agent's own configuration "
            "already allows them, and no interactive prompt is shown)"
            if write
            else " in read-only mode"
        )
        return Verdict(
            Tier.ASK_STRICT,
            "; ".join(reasons),
            f'Ask {agent} ({place}) about "{clean(project, 60)}"{mode_note}? "{clean(prompt, 300)}"',
        )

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
            return self._ask(Tier.ASK, "dragging can move or copy files", action, window, lasting=True)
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
        if self.origin:
            # Notes go into the planner's prompt of every later request of the person (CR11): only they may add one.
            return Verdict(Tier.REFUSE, "only you can make me remember something, not another agent")
        if must_not_be_kept(note):
            return Verdict(Tier.REFUSE, "I do not save passwords, payment details or secrets in memory")
        asked_to_save = bool(self._said & _REMEMBER_WORDS)
        if asked_to_save and self.user_dictated(note):
            return RUN
        return Verdict(Tier.ASK, "this saves a note for future sessions", f'Remember "{clean(note, 150)}"?')

    def office(self, op: str, args: Mapping[str, object], window: Window | None) -> Verdict:
        """Judge an allow-listed Office COM operation on ``window`` (CR20).

        Blocked, password-manager and administrator windows are refused first. Unknown operations are refused.
        Destructive or whole-document operations (``find_replace``, ``delete_rows``, ``delete_sheet``,
        ``delete_slide``) are always lasting confirmation questions that a pause cannot skip. ``paste_chart``
        confirms overwriting the clipboard with the Excel chart. Requests originating from an external agent
        over MCP always require strict physical approval and still name the affected target. An operation that deletes
        is refused when the owner ruled out deleting (CR27).
        """
        verdict = self._office(op, args, window)
        return self._barred(verdict, {"delete"} if op in _OFFICE_DELETES else set())

    def _office(self, op: str, args: Mapping[str, object], window: Window | None) -> Verdict:
        if window is not None and (refusal := self._refusal(window)):
            return refusal
        if op not in office_mod.OP_APP:
            return Verdict(Tier.REFUSE, f'Office operation "{clean(op, 40)}" is not allowed')
        destructive = op in office_mod.DESTRUCTIVE_OPS
        if op == "delete_sheet":
            sheet = clean(str(args.get("sheet", "")), 60)
            why = "deleting a sheet cannot be undone"
            question = f'Delete sheet "{sheet}"?'
        elif op == "delete_rows":
            rows = clean(str(args.get("rows", "")), 40)
            why = "deleting rows may lose data"
            question = f"Delete rows {rows} in Excel?"
        elif op == "delete_slide":
            slide = clean(str(args.get("slide_index", "current")), 20)
            why = "deleting a slide may lose content"
            question = f"Delete slide {slide} in PowerPoint?"
        elif op == "find_replace":
            found = clean(str(args.get("find", "")), 60)
            replacement = clean(str(args.get("replace", "")), 60)
            why = "this replaces text throughout the whole document"
            question = f'Replace "{found}" with "{replacement}" in the whole document?'
        elif op == "paste_chart":
            why = "this copies the Excel chart over the clipboard"
            question = "Copy the Excel chart to the clipboard and paste it onto PowerPoint?"
        else:
            why = ""
            question = f'Allow Office action "{clean(op, 40)}"?'
        if self.origin:
            return Verdict(
                Tier.ASK_STRICT,
                f"another agent asked to run {op} in Office",
                question,
                lasting=destructive,
            )
        if destructive:
            return Verdict(Tier.ASK, why, question, lasting=True)
        if op == "paste_chart":
            return Verdict(Tier.ASK, why, question)
        return RUN
