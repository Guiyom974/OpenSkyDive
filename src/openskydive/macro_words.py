"""Understands what the user says about macros: making, running and changing them. No model is involved.

Entry points: :func:`understand` for requests at any time, :func:`arguments` for "... for the first 15 rows",
:func:`understand_edit` while a macro is being reviewed, and :func:`steering` while one is running.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal

from openskydive import language
from openskydive.language import fold
from openskydive.macros import MAX_TURNS, Condition, Input, Macro, MacroError, Step, macro_name
from openskydive.macros import ClickResult as _Click
from openskydive.macros import OpenPage as _Open
from openskydive.macros import SetCell as _Cell
from openskydive.macros import Wait as _Wait
from openskydive.pages import public_address
from openskydive.sheets import find_sheet
from openskydive.state import word_list

# Stands for whichever sheet is in front when the macro starts.
THIS_SHEET = "this sheet"

_FLAGS = re.IGNORECASE | re.DOTALL
_POLITE = (
    r"(?:(?:please|now|ok|okay|hey|then|can you|could you|would you|i want (?:you )?to|"
    r"i(?:['’]d| would) like (?:you )?to|let(?:['’]?s| us))[ ,]+)*"
)
_ONES = "one|two|three|four|five|six|seven|eight|nine"
_TEENS = "ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|a dozen|(?:a |one )?hundred"
_TENS = "twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety"
NUMBER = rf"(?:\d{{1,4}}|(?:{_TENS})(?:[ -](?:{_ONES}))?|{_TEENS}|{_ONES})"
_THINGS = (
    r"(?:rows?|lines?|entries|items?|times|turns?|iterations?|rounds?|websites?|sites?|links?|pages?|urls?|addresses|"
    r"records?|people|contacts?|companies|products?)"
)
_URL = re.compile(r"(?:https?://|www\.)[^\s\"'<>]+|\bdocs\.google\.com/\S+", re.IGNORECASE)
_THIS_SHEET = re.compile(
    r"\b(?:this|the open|the current|the front|my open|that) (?:google )?(?:sheet|spreadsheet|table)\b"
    r"|\bthe (?:google )?(?:sheet|spreadsheet) (?:that is |that['’]s |which is )?(?:open|in front)\b",
    re.IGNORECASE,
)

_WORTH = {w: i for i, w in enumerate(_ONES.split("|"), 1)}
_WORTH |= {w: i for i, w in enumerate(_TEENS.split("|")[:10], 10)}
_WORTH |= {w: i * 10 for i, w in enumerate(_TENS.split("|"), 2)}


def number(text: str) -> int | None:
    """Read a number from 1 to 9999 in digits or, up to a hundred, in words."""
    text = text.strip().casefold()
    if not re.fullmatch(NUMBER, text):
        return None
    if text.isdecimal():
        return int(text) or None
    if text.endswith("hundred"):
        return 100
    return 12 if text.endswith("dozen") else sum(_WORTH[part] for part in re.split(r"[ -]", text))


# --- at any time ------------------------------------------------------------------------------------------------------

Kind = Literal["enter", "create", "record", "list", "show", "edit", "delete", "run", "unknown"]


@dataclass(frozen=True)
class Command:
    """What the user wants to do with macros."""

    kind: Kind
    name: str = ""
    # The description of a new macro, or everything that was said after the name of one to run.
    what: str = ""
    dry: bool = False


_NAMED = r"(?:,? (?:called|named) (?P<name>\"[^\"]+\"|[\w-]+(?: [\w-]+){0,5}?))?"
_A_MACRO = r"(?:a |an |the |my |another )?(?:new )?macro"
_MODE = re.compile(
    _POLITE + r"(?:(?:enter|start|open|go (?:in)?to|switch (?:on|to)|turn on|activate|use) )?(?:the )?macro mode"
    r"(?:[ ,.:;]+(?:and )?(?P<what>.+))?",
    _FLAGS,
)
_CREATE = re.compile(
    _POLITE + rf"(?:create|make|build|define|set up|write|add|new) {_A_MACRO}{_NAMED}"
    r"(?:(?: ?[,:;.] ?| (?=that |to |which |where |from ))(?:that |to |which |where )?(?P<what>.+))?",
    _FLAGS,
)
_RECORD = re.compile(_POLITE + rf"(?:start |begin )?record(?:ing)? {_A_MACRO}{_NAMED}", _FLAGS)
_LIST = re.compile(
    _POLITE + r"(?:(?:list|show(?: me)?|tell me|read)(?: all)?(?: of)? (?:my |the )?(?:saved )?macros|"
    r"(?:what|which) macros (?:do i have|are there|have i saved|do you know|can you run|exist)|"
    r"what are my (?:saved )?macros)",
    _FLAGS,
)
_ABOUT = {
    "delete": r"(?:delete|forget|remove|erase)",
    "show": r"(?:show(?: me)?|describe|explain|read|what is in|what(?:['’]s| is))",
    "edit": r"(?:edit|change|update|modify|adjust|refine|correct|open)",
}
_WHICH = r"(?:the |my )?(?:macro (?:called |named )?(?P<after>.+)|(?P<before>.+?) macro)"
_DOES = re.compile(_POLITE + r"what does (?:the |my )?(?P<before>.+?)(?: macro)? do", _FLAGS)
_WOULD = re.compile(_POLITE + r"what would (?:the |my )?(?:macro )?(?P<rest>.+)", _FLAGS)
_RUN = re.compile(
    _POLITE + r"(?P<verb>run|start|use|execute|launch|do|play|call|repeat|try|apply|test|preview|simulate|dry[- ]?run|"
    r"do a dry[- ]?run (?:of|with|for))\b:? (?:a dry[- ]?run (?:of|with|for) )?(?:the |my )?"
    r"(?P<macro>macro (?:called |named )?)?",
    _FLAGS,
)
_DRY_VERB = re.compile(r"test|preview|simulate|dry|a dry", re.IGNORECASE)
_DRY = re.compile(
    r",?\s*(?:\b(?:but |and )?(?:only |just )?(?:as |in |with )?(?:a )?(?:dry[- ]?run|preview)(?: only| mode)?\b|"
    r"\bwithout (?:actually )?(?:clicking|doing|changing|writing|touching)(?: or \w+)? anything\b|"
    r"\b(?:only |just )?(?:show|tell) me what (?:it|you) would do\b)",
    re.IGNORECASE,
)
# What may follow the name of a macro. "run report designer" must not run the macro "report".
_GOES_ON = re.compile(
    rf"\s*(?:$|[,;:.!?]|(?:macro|for|with|on|from|in|starting|beginning|using|at|again|please|now|and|but|as|"
    rf"without|only|just|first|the first|rows?|lines?|{NUMBER}|https?://\S+|\")(?:\b|\s|$))",
    re.IGNORECASE,
)
# The macro is then one step of a longer request, which is split as usual.
_LONGER = re.compile(r"\b(?:and |, ?)?(?:then|after that|afterwards|when (?:it|that) is (?:done|finished))\b", re.I)


def find_name(text: str, names: Collection[str]) -> tuple[str, int, int] | None:
    """Find the name of a macro at the beginning of ``text``; return it with its place.

    Speech recognition may join or split words, so "sheetlink checker" is found as ``sheet_link_checker``.
    """
    wanted = {name.replace("_", ""): name for name in names}
    joined = ""
    best: tuple[str, int, int] | None = None
    for token in re.finditer(r"[^\W_]+", text):
        if not joined and re.search(r"\w", text[: token.start()]):
            break
        # Names are stored without accents; "vérificateur" is said with one (CR10).
        joined += "".join(word_list(fold(token[0])))
        if name := wanted.get(joined):
            best = (name, 0, token.end())
    return best


def understand(request: str, known: Collection[str]) -> Command | None:
    """Return what ``request`` asks for, or ``None`` if it has nothing to do with macros.

    Args:
        request: The user's words.
        known: Names of the saved macros.
    """
    text = " ".join(request.replace("`", "").split()).rstrip(".!? ")
    if found := _MODE.fullmatch(text):
        what = found["what"] or ""
        if re.match(r"(?:and )?(?:start |begin )?record", what, re.IGNORECASE):
            return Command("record")
        return Command("create", what=what) if len(what.split()) > 2 else Command("enter")
    if found := _RECORD.fullmatch(text):
        return Command("record", _new_name(found["name"]))
    if found := _CREATE.fullmatch(text):
        what = (found["what"] or "").strip()
        return Command("create" if what else "enter", _new_name(found["name"]), what)
    if _LIST.fullmatch(text):
        return Command("list")
    for kind, verb in _ABOUT.items():
        if found := re.fullmatch(f"{_POLITE}{verb} {_WHICH}", text, _FLAGS):
            # "open the calculator macro" and "change the macro X" ask about a macro in either case.
            return _about(kind, found["after"] or found["before"], known)  # type: ignore[arg-type]
    if (found := _DOES.fullmatch(text)) and (known_name := _exactly(found["before"], known)):
        return Command("show", known_name)
    return None if _LONGER.search(text) else _run(text, known)


def _run(text: str, known: Collection[str]) -> Command | None:
    if found := _WOULD.match(text):
        rest, dry, says_macro = re.sub(r"\s+do\b", "", found["rest"], count=1, flags=re.I), True, False
    elif found := _RUN.match(text):
        rest, dry, says_macro = text[found.end() :], bool(_DRY_VERB.match(found["verb"])), bool(found["macro"])
    else:
        rest, dry, says_macro = text, False, False
    if not (named := find_name(rest, known)):
        if found and (unknown := re.match(r"(.+?) macro\b", rest, re.I) or (says_macro and re.match(r"(\S+)", rest))):
            return _loosely(unknown[1], rest[unknown.end() :], known, dry)
        return None
    name, _, end = named
    after = rest[end:]
    if not says_macro and not _GOES_ON.match(after):
        return None
    if not found and "_" not in name and after.strip():
        # A single word at the beginning of a sentence is too little to go by: "report the first error".
        return None
    after = re.sub(r"^[\s\"']*macro\b", "", after, flags=re.IGNORECASE).lstrip("\"' ")
    without = _DRY.sub(" ", after)
    return Command("run", name, " ".join(without.split()).strip(" ,;:"), dry or without != after)


def _loosely(said: str, after: str, known: Collection[str], dry: bool) -> Command:
    """Find the only macro whose name contains all words of ``said``: "the link checker macro"."""
    words = set(word_list(fold(said).replace("_", " ")))
    fitting = [name for name in known if words and words <= set(name.split("_"))]
    if len(fitting) != 1:
        return Command("unknown", said.strip(' "'))
    without = _DRY.sub(" ", after)
    return Command("run", fitting[0], " ".join(without.split()).strip(" ,;:"), dry or without != after)


def _about(kind: Kind, said: str, known: Collection[str]) -> Command:
    name = _exactly(said, known)
    return Command(kind, name) if name else Command("unknown", said.strip(' "'))


def _exactly(said: str, known: Collection[str]) -> str | None:
    joined = "".join(word_list(fold(said).replace("_", " ")))
    return next((name for name in known if name.replace("_", "") == joined), None)


def _new_name(text: str | None) -> str:
    """Return a valid name for a new macro, or nothing, so that one is made up from its description."""
    try:
        return macro_name(text) if text else ""
    except MacroError:
        return ""


def says_this_sheet(text: str) -> bool:
    """Return whether ``text`` means the sheet that is open in front, such as "this sheet"."""
    return bool(_THIS_SHEET.search(text))


def wants_rest(text: str) -> bool:
    """Return whether the user wants to see the second half of a long summary."""
    return bool(
        re.fullmatch(r"(?:show|read)(?: me)? the (?:rest|other steps|remaining steps)|more", text.strip(" .!"), re.I)
    )


def mentioned(request: str, known: Collection[str]) -> list[str]:
    """Return the saved macros whose names occur in ``request``."""
    joined = "".join(word_list(fold(request).replace("_", " ")))
    return [name for name in known if name.replace("_", "") in joined]


# --- inputs for a run -------------------------------------------------------------------------------------------------


@dataclass
class Arguments:
    """What was said about the inputs of a macro."""

    values: dict[str, str] = field(default_factory=dict)
    # Words that fit nowhere. Running anyway could do something else than what the user meant.
    unclear: str = ""


_FILLERS = frozenset(
    "a an the for with on in of to and but please now again it me my only just using use from at by about rows row "
    "sheet spreadsheet google table macro set where over through as is are i want".split()
)


class _Said:
    """A text from which recognised parts are taken out one after another."""

    def __init__(self, text: str) -> None:
        self.text = text

    def take(self, pattern: str | re.Pattern[str]) -> re.Match[str] | None:
        found = re.compile(pattern, _FLAGS).search(self.text) if isinstance(pattern, str) else pattern.search(self.text)
        if found:
            # The mark keeps words apart that did not stand next to each other.
            self.text = f"{self.text[: found.start()]} | {self.text[found.end() :]}"
        return found


def arguments(said: str, macro: Macro) -> Arguments:
    """Read the values for the inputs of ``macro`` from what was said after its name."""
    rest, result = _Said(said), Arguments()
    values = result.values
    _limits(rest, macro, values)
    for item in sorted(macro.inputs, key=lambda i: -len(i.name)):
        if item.name not in values and (value := _named_value(rest, item, macro)):
            values[item.name] = value
    while found := rest.take(_URL):
        url = found[0].rstrip(".,;:)")
        kind = "sheet" if find_sheet(url) else "address"
        target = next((i for i in macro.inputs if i.type == kind and i.name not in values), None)
        if target is None:
            result.unclear = url
            return result
        values[target.name] = url
    sheet = next((i for i in macro.inputs if i.type == "sheet" and i.name not in values), None)
    if sheet and rest.take(_THIS_SHEET):
        values[sheet.name] = THIS_SHEET
    elif sheet and (
        found := rest.take(r"\b(?:sheet|spreadsheet) (?:called |named )?\"(?P<t>[^\"]+)\"")
        or rest.take(r"\b(?:sheet|spreadsheet) (?:called|named) (?P<t>[^,;|]+)")
        or rest.take(r"\b(?:in|on|with|for|from|of) (?:the |my )?(?P<t>[^,;|]+?) (?:sheet|spreadsheet)\b")
    ):
        values[sheet.name] = found["t"].strip()
    _leftovers(rest, macro, result)
    return result


def _limits(rest: _Said, macro: Macro, values: dict[str, str]) -> None:
    """Read "the first 15 rows", "rows 5 to 9", "from row 5" and "all rows"."""
    start, count = macro.limit_inputs()
    n = NUMBER
    if (
        count
        and start
        and (found := rest.take(rf"\b(?:from )?rows? (?P<a>{n}) (?:to|until|through|till|-) (?:row )?(?P<b>{n})\b"))
    ):
        first, last = number(found["a"]) or 0, number(found["b"]) or 0
        if first and last >= first:
            values[start.name], values[count.name] = str(first), str(last - first + 1)
            return
    if start and (
        found := rest.take(
            rf"\b(?:(?:start|begin)(?:ing|ning)?(?: at| from| with| in)?|from) (?:the )?(?:row |line )?(?P<a>{n})\b"
        )
    ):
        values[start.name] = str(number(found["a"]))
    if count and (
        found := rest.take(rf"\b(?:the )?(?:first|next|top) (?P<n>{n})(?: {_THINGS})?\b")
        or rest.take(rf"\b(?P<n>{n}) (?:more )?{_THINGS}\b")
    ):
        values[count.name] = str(number(found["n"]))
    elif count and rest.take(rf"\b(?:all|every|each)(?: of)?(?: the| my)? (?:{_THINGS}|them)\b"):
        values[count.name] = str(MAX_TURNS)
    elif count and start and start.name not in values and (found := rest.take(rf"\b(?:only )?row (?P<a>{n})\b")):
        values[start.name], values[count.name] = str(number(found["a"])), "1"


def _named_value(rest: _Said, item: Input, macro: Macro) -> str | None:
    """Read a value that follows the name of its input: "with city Paris", "rows = 15", 'title: "News"'."""
    name = r"[\s_]+".join(re.escape(part) for part in item.name.split("_"))
    lead = rf"(?:\b(?:with|and|the|set|use|using|where|for)\s+)*\b{name}\b"
    link = r"\s*(?:=|:|\b(?:is|to|as|of|called|named|should be|be)\b)"
    if item.type == "number":
        found = rest.take(rf"{lead}{link}\s*(?P<v>{NUMBER})\b")
        return str(number(found["v"])) if found else None
    if item.type in {"address", "sheet"}:
        found = rest.take(rf"{lead}(?:{link})?\s*(?P<v>(?:https?://|www\.|docs\.)\S+)")
        if found is None and item.type == "sheet":
            # A file on this computer (CR7): "with sheet Documents/links.xlsx".
            found = rest.take(rf"{lead}(?:{link})?\s*(?P<v>(?:[A-Za-z]:)?[\w ./\\-]+?\.(?:xlsx|csv)(?:#[\w -]+)?)\b")
        return found["v"].rstrip(".,;)") if found else None
    if found := rest.take(rf"{lead}(?:{link})?\s*\"(?P<v>[^\"]+)\""):
        return found["v"].strip()
    others = "|".join(r"[\s_]+".join(i.name.split("_")) for i in macro.inputs if i is not item) or r"\Z"
    found = rest.take(rf"{lead}(?:{link})?\s+(?P<v>[^,;|]+?)(?=\s*(?:[,;|]|$|\band (?:the )?(?:{others})\b))")
    return found["v"].strip() if found else None


def _leftovers(rest: _Said, macro: Macro, result: Arguments) -> None:
    """Give what is left to the only input that can mean it, as in "run the weather macro for Paris"."""
    parts = [part.strip(" ,;:.") for part in rest.text.split("|")]
    parts = [part for part in parts if set(word_list(part)) - _FILLERS]
    if not parts:
        return
    open_ones = [i for i in macro.inputs if i.type in {"text", "address"} and i.name not in result.values]
    needed = [i for i in open_ones if i.default is None] or open_ones
    if len(parts) == 1 and len(needed) == 1:
        value = re.sub(r"^(?:(?:for|with|about|on|in|using|and|to|of)\s+)+", "", parts[0], flags=re.IGNORECASE)
        result.values[needed[0].name] = value.strip(' "')
    else:
        result.unclear = ", ".join(parts)


def answer(text: str, item: Input) -> str | None:
    """Read the answer to the question for one input, or ``None`` if it does not fit."""
    text = text.strip()
    if item.type == "number":
        if re.search(r"\b(?:all|every|everything)\b", text, re.IGNORECASE):
            return str(MAX_TURNS)
        found = re.search(rf"\b{NUMBER}\b", text, re.IGNORECASE)
        return str(number(found[0])) if found and number(found[0]) else None
    if item.type == "sheet" and (_THIS_SHEET.search(text) or re.fullmatch(r"(?:this|that)(?: one)?[.!]?", text, re.I)):
        return THIS_SHEET
    url = _URL.search(text)
    if item.type in {"address", "sheet"} and url:
        return url[0].rstrip(".,;)")
    if item.type == "address":
        return public_address(text.rstrip("."))
    return text.strip('" ') or None


# --- while reviewing --------------------------------------------------------------------------------------------------

EditKind = Literal[
    "run", "save", "cancel", "show", "undo", "dry run", "rename", "delete", "move", "swap", "change", "add", "skip",
    "no skip", "on error", "default", "ask each time", "input", "repeat", "column",
]  # fmt: skip


@dataclass(frozen=True)
class Edit:
    """One change that the user wants, with the numbers of the steps as the summary shows them.

    For "run", ``number`` is 1 if the user has also said to save it, and 0 otherwise.
    """

    kind: EditKind
    number: int = 0
    other: int = 0
    text: str = ""
    name: str = ""
    condition: Condition | None = None


_N = rf"(?:step |number |step number )?(?P<n>{NUMBER})"
_M = rf"(?:step |number |step number )?(?P<m>{NUMBER})"
_IT = r"(?:it|this|that|them|the macro|this macro|the draft|everything)"
_EDITS: tuple[tuple[EditKind, str], ...] = (
    ("run", rf"(?:(?:yes|ok|okay)[ ,]+)?(?P<how>(?:save|approve)(?: {_IT})?(?: as (?P<name>.+?))?,? (?:and |then )+)?"
            rf"(?:run|start|execute|launch|do)(?: {_IT}|$)(?: now)?(?:[ ,]+(?P<text>.+))?"),
    ("save", rf"(?:(?:yes|yeah|ok|okay|perfect|great|good|fine)[ ,]*)*(?:save|approve|keep|accept|confirm)(?: {_IT})?"
             r"(?: (?:as|under the name) (?P<name>.+))?"),
    ("save", r"(?:(?:yes|yeah|yep|ok|okay|perfect|great|good|fine|approved?|correct|"
             r"(?:that|it|this)? ?(?:looks|is|'s|’s) (?:good|right|fine|correct|perfect)|"
             r"that['’]s (?:it|right|correct))[ ,.]*)+"),
    ("cancel", rf"(?:cancel|discard|throw (?:it )?away|forget|drop|quit|exit|leave|never ?mind)(?: {_IT}|"
               r" (?:the )?macro mode)?"),
    ("show", rf"(?:show|read|repeat|say)(?: me)?(?: {_IT}| the steps| the summary)?(?: again)?"),
    ("undo", r"(?:undo(?: that| it| the last change)?|(?:go )?back|take (?:that|it) back|"
             r"no,? (?:undo|go back)(?: that)?)"),
    ("dry run", rf"(?:do |make |run )?(?:a |as a )?(?:test|try|preview|simulate|dry[- ]?run)(?: {_IT})?(?: out| first)?"
                r"(?:[ ,]+(?P<text>.+))?"),
    ("rename", r"(?:call|name|rename)(?: (?:it|this|that|the macro))?(?: to| as)? (?P<name>.+)"),
    ("delete", rf"(?:delete|remove|drop|take out|leave out|get rid of) {_N}"),
    ("swap", rf"(?:swap|switch|exchange) (?:steps )?{_N} (?:and|with) {_M}"),
    ("move", rf"(?:move|put) {_N} (?:to )?(?P<where>before|above|after|below|behind) {_M}"),
    ("repeat", rf"(?:repeat|loop)(?: over)? (?:steps? )?{_N}(?: (?:to|through|until|and|-) {_M})? "
               rf"(?P<how>for (?:each|every|all)(?: of)?(?: the)? (?:rows?|lines?).*|(?P<count>{NUMBER}) times|"
               r"(?:several|some|a number of|many) times)"),
    ("change", rf"(?:change|replace|edit|correct|make) {_N}(?: ?[,:;]| to| into| with| by| so that it)? (?P<text>.+)"),
    ("add", rf"(?:add|insert|put)(?: a| another)?(?: new)?(?: step)? (?P<where>before|above|after|below|behind) {_N}"
            r"(?: ?[,:;] ?| that says | to | that | )(?P<text>.+)"),
    ("add", rf"(?:(?P<where>before|after) {_N},? )(?:add|insert|also|do)? ?:? ?(?P<text>.+)"),
    ("add", rf"(?:add|insert|put) (?P<text>.+) (?P<where>before|after) {_N}"),
    ("add", r"(?:(?:and )?(?:at the end|finally|then)(?: also)?[ ,]+(?:add |insert )?|"
            r"(?:add|insert)(?: a| another)?(?: new)?(?: last| final)?(?: step)?"
            r"(?: at the end)?(?: ?[,:;] ?| to | that | ))(?P<text>.+)"),
    ("no skip", r"(?:do not|don['’]?t|never) skip(?: any(?:thing)?| the)?(?: rows?)?"),
    ("skip", r"(?:skip|leave out|ignore)(?: (?:it|a|the|every|any|all|those|that))?(?: (?:rows?|lines?|ones?|sites?))?"
             r" (?:when(?:ever)?|if|where|whose|with) (?P<text>.+)"),
    ("on error", r"(?P<how>stop|end|abort|quit|continue|go on|carry on|keep going|note it and go on)"
                 r"(?: (?:it|the loop|there))? (?:when(?:ever)?|if|on|after|at) "
                 r"(?:.*\b(?:fails?|failures?|errors?|goes wrong|not work|works?)\b.*)"),
    ("ask each time", r"(?:always )?ask(?: me)?(?: each time| every time)?(?: for| about)? (?:the )?(?P<name>.+?)"
                      r"(?: each time| every time)?"),
    ("input", r"(?:make|turn) \"(?P<text>[^\"]+)\" (?:into )?(?:an?|the) (?:input|parameter|variable)"
              r"(?: (?:called|named) (?P<name>.+))?"),
    ("column", r"(?:use |take )(?:the )?column \"?(?P<name>[^\"]+?)\"?"
               r"(?: (?:instead of|not|rather than) (?:the )?(?:column )?\"?(?P<text>[^\"]+?)\"?)?"),
    ("column", r"the column(?: \"?(?P<text>[^\"]+?)\"?)? is (?:really |actually )?(?:called|named) "
               r"\"?(?P<name>[^\"]+?)\"?"),
    ("default", rf"(?:use|take|go through|do) (?P<n>{NUMBER}) (?P<name>rows|times|turns)"
                r"(?: by default| normally| usually)?"),
    ("default", r"(?:set|use) (?:the )?(?P<name>.+?) (?:to|=|as) (?P<text>.+?)(?: by default| normally| usually)?"),
    ("default", r"(?:the )?(?:usual|default)(?: value)?(?: for| of)? (?:the )?(?P<name>.+?) "
                r"(?:is|=|should be) (?P<text>.+)"),
)  # fmt: skip
_PATTERNS = [(kind, re.compile(_POLITE + pattern, _FLAGS)) for kind, pattern in _EDITS]


def understand_edit(request: str) -> Edit | None:
    """Return the change that ``request`` asks for, or ``None`` if it takes the model to understand it."""
    text = " ".join(request.split()).rstrip(".!? ")
    for kind, pattern in _PATTERNS:
        if (found := pattern.fullmatch(text)) and (edit := _edit(kind, {"n": None, **found.groupdict()})):
            return edit
    return None


def _edit(kind: EditKind, parts: dict[str, str | None]) -> Edit | None:
    """Build the change from the parts of its sentence; ``None`` lets the next pattern try."""
    n, m = (number(parts.get(key) or "") or 0 for key in ("n", "m"))
    text, name = (parts.get("text") or "").strip(), (parts.get("name") or "").strip(' "')
    how, where = (parts.get("how") or "").casefold(), (parts.get("where") or "after").casefold()
    where = "before" if where in {"before", "above"} else "after"
    if kind == "run":
        without = _DRY.sub(" ", text)
        return Edit(
            "run" if without == text else "dry run", text=" ".join(without.split()), name=name, number=bool(how)
        )
    if kind == "skip":
        condition = parse_condition(text)
        return Edit(kind, condition=condition) if condition else None
    if kind == "on error":
        return Edit(kind, text="stop" if how in {"stop", "end", "abort", "quit"} else "continue")
    if kind == "repeat":
        rows = how.startswith("for")
        return Edit(kind, n, m or n, text="rows" if rows else "times", name=str(number(parts.get("count") or "") or ""))
    if kind in {"move", "add"}:
        return Edit(kind, n, m, text, name=where)
    if kind == "default":
        return Edit(kind, text=text or str(n), name="times" if name == "turns" else name)
    if kind == "dry run" and re.match(r"(?:step|that|whether|if)\b", text, re.IGNORECASE):
        return None
    return Edit(kind, n, m, text, name)


_TESTS = (
    (r"(?:is|are) (?:not|n't) (?:empty|blank|filled(?: in)?)|isn['’]?t (?:empty|blank)", "is not empty"),
    (r"(?:is|are) (?:already |still )?(?:empty|blank)|has nothing|says nothing|is missing", "is empty"),
    (r"(?:is|are|has been|was) (?:already |been )*(?:marked|filled(?: in)?|set)|has (?:something|anything|a value)"
     r"(?: in it)?|is there", "is not empty"),
    (r"(?:does not|doesn['’]?t) (?:contain|include|have)", "does not contain"),
    (r"(?:contains|includes|has)", "contains"),
    (r"(?:is not|isn['’]?t|does not say|doesn['’]?t say|is different from)", "is not"),
    (r"(?:is already|is|says|equals|=|reads|are)", "is"),
)  # fmt: skip


def parse_condition(text: str) -> Condition | None:
    """Read a condition on a column, such as "the status is done" or "the column Boosted is not empty"."""
    text = text.strip().rstrip(".!?")
    subject = r"(?:the |its |their |in the )?(?:column )?\"?(?P<column>[\w][\w /-]{0,40}?)\"?(?: column)?"
    for pattern, test in _TESTS:
        ends = "empty" in test
        tail = "" if ends else r" \"?(?P<than>[^\"]+?)\"?"
        if found := re.fullmatch(rf"{subject} (?:{pattern}){tail}", text, _FLAGS):
            than = "" if ends else found["than"].strip()
            return Condition(value=f"{{row.{found['column'].strip()}}}", test=test, than=than)  # type: ignore[arg-type]
    return None


def plain_step(text: str) -> Step | None:
    """Read a step that is said in one of the usual ways; ``None`` leaves it to the model."""
    text = " ".join(text.split()).rstrip(".!? ")
    if found := re.fullmatch(r"(?:open|visit|go to) (?P<a>\{[^{}]+\}|https?://\S+)", text, _FLAGS):
        return _Open(address=found["a"])
    if re.fullmatch(
        r"(?:click|open)(?: on)? the first (?:search )?(?:result|link|hit)(?: link)?(?: on the page)?", text, _FLAGS
    ):
        return _Click()
    if found := re.fullmatch(r"click(?: on)? the link \"?(?P<a>[^\"]+?)\"?", text, _FLAGS):
        return _Click(name=found["a"])
    if (found := re.fullmatch(rf"wait(?: for)? (?P<a>{NUMBER}) seconds?", text, _FLAGS)) and (n := number(found["a"])):
        return _Wait(seconds=min(n, 120))
    if found := re.fullmatch(
        r"wait until (?:the page (?:says|shows) \"?(?P<a>[^\"]+?)\"?|\"(?P<b>[^\"]+)\" appears)", text, _FLAGS
    ):
        return _Wait(text=found["a"] or found["b"])
    if found := re.fullmatch(
        r"(?:write|put|enter|set) \"?(?P<a>[^\"]+?)\"? (?:in|into|to) (?:the )?(?:column \"?(?P<b>[^\"]+?)\"?|"
        r"\"?(?P<c>[^\"]+?)\"? column)(?: of (?:this|the) row)?",
        text,
        _FLAGS,
    ):
        return _Cell(column=found["b"] or found["c"], value=found["a"])
    return None


# --- descriptions -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repetition:
    """What a description says about repeating, apart from the steps themselves."""

    over: Literal["", "rows", "times"] = ""
    count: int | None = None
    start: int | None = None
    # Whether some rows are to be left out, and whether one failure ends everything.
    skips: bool = False
    stops: bool = False
    # Whether something is done once after the last turn.
    ends: bool = False


# Each cue below also has its French words (CR10): descriptions of macros are said in French as well.
_FR_NUMBER = r"(?:\d{1,4}|[a-zéèêàâîôûç]+(?:[- ](?:et[- ])?[a-zéèêàâîôûç]+){0,3})"
_ENDS = re.compile(
    r"\b(?:at the end|in the end|finally|lastly|afterwards|at last|(?:once|when|after) (?:all|everything|that|it|they|"
    r"the (?:loop|last|rows))\b)|"
    r"\b(?:à la fin|pour finir|enfin|finalement|une fois (?:fini|terminé|que tout est fait))\b",
    re.IGNORECASE,
)
_TIMES = re.compile(
    rf"\b(?:(?P<n>{NUMBER})|n|x|several|many|some|a number of|a few) (?:more )?(?:times|rounds|iterations)\b|"
    r"\b(?:again and again|over and over)\b|"
    rf"\b(?:(?P<fr>{_FR_NUMBER})|plusieurs) fois\b|\bencore et encore\b",
    re.IGNORECASE,
)
_IN_ROWS = re.compile(
    rf"\b(?:each|every|all|per|through|over|first|next|{NUMBER}|n)(?: of)?(?: the| my)?(?: \w+)? (?:rows?|lines?)\b|"
    r"\b(?:in|into|from|of|under|to) (?:the |its )?(?:column\b|[\w-]+ column\b)|\b(?:at|from|in|with) row\b|"
    r"\b(?:chaque|toutes les|tous les|par|les \w+ premières|les \w+ prochaines) (?:\w+ )?(?:lignes?|rangées?)\b|"
    r"\b(?:dans|de|depuis|sous) (?:la )?colonne\b|\b(?:à|de|dans|depuis) la ligne\b",
    re.IGNORECASE,
)
_SHEETS = re.compile(
    r"\b(?:google )?(?:spread)?sheets?\b|docs\.google\.com/spreadsheets|\btable\b|\b(?:feuilles?|tableur|tableau)\b",
    re.IGNORECASE,
)
_LOOPING = re.compile(
    r"\b(?:each|every|all|loop|one by one|one after another|go(?:es|ing)? (?:through|over|down)|walk|work through|"
    r"iterate|rows?|for the)\b|"
    r"\b(?:chaque|tous|toutes|boucle|une par une|l'une après l'autre|parcour\w+|lignes?)\b",
    re.IGNORECASE,
)
_STOPS = re.compile(
    r"\b(?:stop|end|abort|quit)\b[^.,;]{0,30}\b(?:if|when|on|at|after|as soon as)\b[^.;]{0,40}"
    r"\b(?:fails?|failures?|errors?|wrong|not work|problems?)\b|"
    r"\b(?:arrête\w*|stoppe\w*|interromp\w*)\b[^.,;]{0,30}\b(?:si|quand|dès que|en cas d)\b[^.;]{0,40}"
    r"\b(?:échou\w*|erreurs?|ne marche pas|ne fonctionne pas|problèmes?|plant\w*)",
    re.IGNORECASE,
)
_SKIPS = re.compile(
    r"\b(?:skip\w*|leav\w+ out|ignor\w+|except|unless|omit\w*|already|not yet|only (?:if|when|for|those|the rows)|"
    r"but not)\b|\b(?:row|one|line)s? (?:where|whose|with|that|in which)\b|"
    r"\b(?:saut\w*|sauf|à part|omet\w*|déjà|pas encore|seulement (?:si|quand)|uniquement (?:si|quand))\b|"
    r"\b(?:lignes?|produits?|ceux|celles) (?:où|dont|qui)\b",
    re.IGNORECASE,
)
_FR_SKIP = re.compile(
    r"\b(?:ignore|saute|passe|sauf)\b (?:les |la |le )?(?:\w+ )?(?:où|dont|pour lesquel\w+) (?:la colonne )?"
    r"(?P<column>\w[\w /-]{0,40}?) (?P<test>est vide|n'est pas vide|est remplie?|est renseignée?|contient|vaut|est)"
    r"(?: (?P<value>[^.,;]+))?",
    re.IGNORECASE,
)
_FR_TESTS = {"est vide": "is empty", "n'est pas vide": "is not empty", "est rempli": "is not empty",
             "est remplie": "is not empty", "est renseigné": "is not empty", "est renseignée": "is not empty",
             "contient": "contains", "vaut": "is", "est": "is"}  # fmt: skip


# Where a new clause begins, so that "skip rows where the status is done, stop if one fails" has two parts. A comma
# alone is no sign of that, because the value that is compared may contain one.
_NEXT_CLAUSE = re.compile(
    r",? (?:and|then|but) (?:then )?(?=[a-z]+ )|, ?(?=(?:stop|end|abort|quit|open|visit|go|click|set|write|put|mark|"
    r"update|start|begin|wait|continue|do|use|log|for|otherwise|else|if|when)\b)",
    re.IGNORECASE,
)


def repetition(text: str) -> Repetition:
    """Read from a description whether its steps repeat, how often, and from which row."""
    n = NUMBER
    flags = {"skips": bool(_SKIPS.search(text)), "stops": bool(_STOPS.search(text)), "ends": bool(_ENDS.search(text))}
    if _IN_ROWS.search(text) or (_SHEETS.search(text) and _LOOPING.search(text)):
        count = re.search(rf"\b(?:first|next|top) (?P<n>{n})\b|\b(?P<m>{n}) {_THINGS}\b", text, re.IGNORECASE)
        start = re.search(
            rf"\b(?:(?:start|begin)\w*(?: at| from| with| in)?|from) (?:the )?(?:row|line) (?P<n>{n})\b", text, re.I
        )
        found = number(count["n"] or count["m"]) if count else _french_number(_FR_COUNT.search(text))
        first = number(start["n"]) if start else _french_number(_FR_START.search(text))
        return Repetition("rows", found, first, **flags)
    if times := _TIMES.search(text):
        return Repetition("times", number(times["n"] or "") or _french_number(times, "fr"), None, **flags)
    return Repetition()


_FR_COUNT = re.compile(rf"\b(?P<n>{_FR_NUMBER}) (?:premières|prochaines) (?:lignes|rangées)\b", re.IGNORECASE)
_FR_START = re.compile(
    rf"\b(?:à partir de|depuis|commen\w+ (?:à|par)) la (?:ligne|rangée) (?P<n>{_FR_NUMBER})\b", re.IGNORECASE
)


def _french_number(found: re.Match[str] | None, group: str = "n") -> int | None:
    """Read the number of ``found`` in French words or digits; ``None`` if there is none."""
    said = found[group] if found and found[group] else ""
    words = said.split()
    read = language.numbers_of("fr")
    # The pattern may take a word before the number too ("les quinze"); the longest end that reads as one counts.
    return next((value for i in range(len(words)) if (value := read(" ".join(words[i:])))), None)


def without_settled(text: str) -> str:
    """Leave out what :func:`repetition` and :func:`skip_condition` have understood, so that no model repeats it."""
    n = NUMBER
    settled = [
        rf"[,;]? ?(?:and )?\b(?:start|begin)\w*(?: at| from| with| in)? (?:the )?(?:row|line) {n}\b",
        rf"[,;.]? ?(?:and |but )?{_STOPS.pattern}",
        rf"\b(?:do this )?for the (?:first|next|top) {n} {_THINGS}(?: (?:of|in) (?:the|my|this) (?:google )?sheet)?\b",
        rf"[,;]? ?(?:et )?\b(?:à partir de|depuis|commen\w+ (?:à|par)) la (?:ligne|rangée) {_FR_NUMBER}\b",
        rf"\b(?:pour|sur) les {_FR_NUMBER} (?:premières|prochaines) (?:lignes|rangées)"
        r"(?: de (?:la|cette|ma) feuille)?\b",
    ]
    if skip_condition(text):
        settled.append(r"[,;.]? ?(?:and |but )?\b(?:skip|leave out|ignore)\b[^.,;]*")
        settled.append(r"[,;.]? ?(?:et |mais )?\b(?:saute|passe|sauf)\b[^.,;]*")
    for pattern in settled:
        text = re.sub(pattern, "", text, flags=re.IGNORECASE)
    return text.strip(" ,;:.")


def skip_condition(text: str) -> Condition | None:
    """Return the condition of a sentence such as "skip rows where the status is done", if one is that clear."""
    for found in re.finditer(r"\b(?:skip|leave out|ignore)\b[^.;]*", text, re.IGNORECASE):
        clause = _NEXT_CLAUSE.split(found[0])[0]
        edit = understand_edit(clause)
        if edit and edit.condition and re.search(r"\b(?:column|status|\w+ is|\w+ contains)\b", clause, re.IGNORECASE):
            return edit.condition
    if french := _FR_SKIP.search(text):
        # "ignore les produits où En stock est rempli" says the same as "skip rows where the column En stock is not
        # empty", which the English grammar reads.
        value = (french["value"] or "").strip() if french["test"].casefold() in {"contient", "vaut", "est"} else ""
        test = _FR_TESTS[french["test"].casefold()]
        edit = understand_edit(f"skip rows where the column {french['column']} {test} {value}".strip())
        return edit.condition if edit else None
    return None


# --- while recording or running ---------------------------------------------------------------------------------------

_END_RECORDING = re.compile(
    _POLITE + r"(?:(?:stop|end|finish|done with|close)(?: the)? (?:recording|macro)(?: the macro| now)?|"
    r"(?:that['’]?s (?:it|all)|(?:i(?:['’]m| am) )?(?:done|finished))(?: recording)?|save (?:it|the macro|this macro))",
    _FLAGS,
)
_DISCARD = re.compile(
    _POLITE
    + r"(?:(?:cancel|discard|throw away|abort)(?: (?:it|this|that|the (?:macro|recording)|recording|everything))?|"
    r"(?:leave|exit|quit) (?:the )?macro mode)",
    _FLAGS,
)
_FORGET_LAST = re.compile(
    _POLITE
    + r"(?:forget|delete|remove|undo|drop|scratch|leave out) (?:the last (?:step|one|thing|request)|that(?: step)?)",
    _FLAGS,
)
_PAUSE = re.compile(_POLITE + r"(?:pause|hold on|hold it|wait(?: a (?:moment|minute|second|bit))?|one moment)(?: (?:it|"
                    r"the macro|the loop|there|please|for a moment))*", _FLAGS)  # fmt: skip
_RESUME = re.compile(_POLITE + r"(?:continue|resume|go on|carry on|keep going|unpause|proceed)"
                     r"(?: (?:it|with (?:it|the macro)|the macro|the loop|please|now))*", _FLAGS)  # fmt: skip


def while_recording(request: str) -> Literal["end", "discard", "forget last"] | None:
    """Return what ``request`` means for the recording, or ``None`` if it is something to do and record."""
    text = " ".join(request.split()).rstrip(".!? ")
    if _END_RECORDING.fullmatch(text):
        return "end"
    if _DISCARD.fullmatch(text):
        return "discard"
    return "forget last" if _FORGET_LAST.fullmatch(text) else None


def discards(request: str) -> bool:
    """Return whether ``request`` gives up a macro that is being described or asked about."""
    return bool(_DISCARD.fullmatch(" ".join(request.split()).rstrip(".!? ")))


def starts_recording(request: str) -> bool:
    """Return whether ``request``, said in macro mode, asks to record instead of describe."""
    return bool(
        re.fullmatch(
            _POLITE + r"(?:start |begin )?record(?:ing)?(?: (?:it|the steps|me|a macro))?", request.strip(" .!"), _FLAGS
        )
    )


def steering(request: str) -> Literal["pause", "resume"] | None:
    """Return whether ``request`` only holds a running macro or lets it go on."""
    text = " ".join(request.split()).rstrip(".!? ")
    return "pause" if _PAUSE.fullmatch(text) else "resume" if _RESUME.fullmatch(text) else None
