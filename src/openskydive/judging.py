"""Reads everyday requests that the word table does not know, by asking the local decision model which one it is.

"Nap time, computer" and "my laptop moves like a snail today" have no word that a table could hold. The decision model
sees the request and one line for each action (:data:`MEANINGS`), and it can only choose among them, so it cannot
invent anything. It chooses in two steps: which action, if any, and then whether that action alone is all that was
asked. Both have to be sure, or the request goes to the planner like any other.

What it returns is an ordinary :class:`~openskydive.wishes.Wish`; :mod:`openskydive.everyday` carries it out and asks
before it shuts down, restarts, signs out or empties anything, just as if the words had been plain.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection
from typing import Protocol

from openskydive import wishes
from openskydive.decider import Choice, DeciderError
from openskydive.language import fold
from openskydive.wishes import Do, Wish

log = logging.getLogger(__name__)

# A longer request has more in it than one small action.
MAX_WORDS = 34
# Chosen on two sets of phrases written by others; see evals/eval_everyday.py for what they give on a third.
SURE, ALL = 0.6, 0.5
# Two actions that are alike, such as "next" and "previous", share the first answer between them. A narrower choice is
# enough if the second answer leaves no doubt.
NARROW, CERTAIN = 0.5, 0.95
NAMED = 0.5
# "Hold it two minutes" means a moment. Anything longer is a time that has to be kept.
_A_MOMENT_S = 180
OTHER = "other"
# The actions of wishes.IN_FRONT are left out on purpose. With them the model had a hundred to choose from, less sure
# of all others and took "scroll until you see the price" for one. The planner sees the window and does those well.
MEANINGS: dict[Do, str] = {
    "volume_up": "make the sound of the computer louder, or they can hardly hear it",
    "volume_down": "make the sound of the computer quieter, or it is too loud",
    "volume_set": "set the volume to a certain number, or to the middle or the maximum",
    "mute": "switch the sound of the computer off",
    "unmute": "switch the sound of the computer back on",
    "volume_tell": "tell how loud the volume is set",
    "no_sound": "find out why there is no sound at all",
    "sound_output": "play the sound through other speakers or headphones",
    "mic_off": "switch the microphone off so that others cannot hear them",
    "mic_on": "switch the microphone on again",
    "mic_tell": "tell whether the microphone is on or muted",
    "play": "play music or a video, go on playing it, or take it off pause",
    "pause": "pause or stop the music or video",
    "next": "skip to the next song or video",
    "previous": "go back to the song before",
    "restart_track": "play this song or video again from its beginning",
    "seek": "jump some seconds forward or back in what is playing",
    "shuffle": "play the songs in random order",
    "repeat_track": "play the same song again and again",
    "what_plays": "tell which song is playing or who sings it",
    "brighter": "make the screen brighter, or it is too dark",
    "dimmer": "make the screen less bright, or it is too bright",
    "brightness_set": "set the brightness to a certain number, or to the middle or the maximum",
    "night_light": "make the colours of the screen warmer, less blue light",
    "dark": "use dark colours in Windows: dark mode",
    "light": "use light colours in Windows: light mode",
    "text_size": "make all text on the computer bigger because it is hard to read",
    "pointer": "make the mouse pointer easier to see because they lose it",
    "wallpaper": "change the picture behind the icons on the desktop",
    "screen_off": "switch only the screen off, the computer goes on working",
    "lock": "lock the computer because they leave it for a moment",
    "sleep": "put the computer to sleep",
    "restart": "restart the computer",
    "shut_down": "switch the computer off",
    "cancel_shutdown": "cancel a shutdown or restart that is coming",
    "sign_out": "sign out of Windows",
    "stay_awake": "keep the computer or its screen from going to sleep",
    "battery_saver": "save battery so that it lasts longer",
    "wifi_off": "switch Wi-Fi off",
    "wifi_on": "switch Wi-Fi on",
    "wifi_list": "show which Wi-Fi networks there are",
    "network_tell": "tell which network the computer is connected to, or whether it is online",
    "no_internet": "find out why the internet is slow or does not work",
    "bluetooth_off": "switch Bluetooth off",
    "bluetooth_on": "switch Bluetooth on",
    "bluetooth_add": "connect a Bluetooth device such as headphones, a keyboard or a speaker",
    "airplane": "use airplane mode",
    "hotspot": "share the internet of the computer with a phone or tablet",
    "screenshot": "take a picture of the whole screen",
    "screenshot_area": "take a picture of a part of the screen that they choose",
    "screenshot_window": "take a picture of only the window they are in",
    "last_screenshot": "show the last screenshot",
    "record_screen": "record a video of the screen",
    "battery": "tell how full the battery is or whether it is charging",
    "disk": "tell how much free space the disk has",
    "load": "find out why the computer is slow or which program uses so much",
    "address": "tell the IP address",
    "about": "tell what the computer has: processor, memory, model",
    "version": "tell which Windows is installed",
    "updates": "look whether Windows has updates",
    "uptime": "tell how long the computer has been on",
    "camera_use": "tell which program uses the camera",
    "clipboard_tell": "tell what they copied last",
    "clipboard_clear": "delete what was copied",
    "bin_empty": "empty the recycle bin",
    "bin_tell": "tell what or how much is in the recycle bin",
    "bin_restore": "get a deleted file back from the recycle bin",
    "free_space": "make space on the disk by removing what is not needed",
    "quiet": "stop the notifications for a while",
    "show_desktop": "put all windows away to see the desktop",
    "windows_back": "bring the windows back that were put away",
    "help": "tell what this assistant can do",
    "did_what": "tell what the assistant has just done",
    "undo": "undo what the assistant has just done",
    "joke": "tell a joke",
    "coin": "flip a coin",
    "dice": "roll a dice",
    "thanks": "nothing, they only say thank you",
    "hello": "nothing, they only say hello",
    "how_are_you": "nothing, they only ask how the assistant is",
}
_NONE = (
    "anything else: open, find or look up something, write or send something, work in a document, program or page, "
    "something at a later time or under a condition, another device such as a phone, lamp or television, a general "
    "question, or more than one thing"
)
_ASKS = (
    "Somebody says this to the assistant on their Windows computer, perhaps with a reason or a remark. "
    "What should the assistant do?"
)


# What an everyday action cannot honour, whatever the model thinks of it. Written without accents, an apostrophe is a
# space. The actions behind each pattern are those for which the words are ordinary.
_MEDIA: frozenset[Do] = frozenset({
    "play", "pause", "next", "previous", "restart_track", "seek", "shuffle", "repeat_track", "what_plays",
})  # fmt: skip
_PICTURES: frozenset[Do] = frozenset({
    "wallpaper", "screenshot", "screenshot_area", "screenshot_window", "last_screenshot", "record_screen",
})  # fmt: skip
_VETOES: tuple[tuple[str, Collection[Do]], ...] = (
    # a condition, or something that comes again
    (r"if|when(?! (?:did|was))|whenever|unless|as soon as|once(?! in a while| more)|every(?! (?:window|thing))|"
     r"each time|"
     r"si(?! ca te| c est possible| possible| tu peux| lent)|quand(?! est ce que j ai| j ai| meme)|lorsque|des qu\w*|"
     r"une fois qu\w*|chaque|tous les|if so",
     frozenset({"load", "uptime"})),
    # later
    (r"tomorrow|tonight|later on|in (?:an?|half|\d+|two|three|five|ten|twenty) (?:hours?|minutes?|half)|at \d+|"
     r"demain|ce soir|tout a l heure|dans (?:une?|\d+|deux|trois|cinq|dix|vingt) (?:heures?|minutes?|demi\w*)|"
     r"(?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|monday|tuesday|wednesday|thursday|friday|saturday|"
     r"sunday)",
     frozenset({"stay_awake"})),
    # another thing than this computer
    (r"(?:phone|telephone|mobile|iphone|smartphone|tablet|tablette)(?: s)?",
     frozenset({"hotspot", "bluetooth_add", "address", "mute", "volume_down", "pause", "mic_off"})),
    (r"tv|telly|television|tele|lamps?|lampes?|lights|lumiere (?:du|de la)|(?<!in the )car|(?<!dans la )voiture|"
     r"walls?|mur|autoradio|clio|oven|four|heating|"
     r"heater|chauffage|fridge|frigo|box|router|routeur|printer|imprimante|doorbell|alarm|alarme|telecommande|mac|"
     r"macbook|"
     r"ipad|console|voisine?|neighbou?r",
     frozenset({"screenshot_area", "no_internet", "network_tell"})),
    # a part of a document, a page or a picture, or what is done with one
    (r"photos?|images?|pictures?|drawing|dessin|poster|affiche|layer|calque|icon|logo", _PICTURES),
    (r"documents?|slides?|diapos?|diapositives?|paragraph\w*|headings?|columns?|colonnes?|rows?|cells?|cellules?|"
     r"tables?|tableaux?|spreadsheets?|charts?|graphi(?:que|c)s?|reports?|rapports?|articles?|contracts?|contrats?|cv|"
     r"montage|introduction|invitation|poem|poeme|(?:web ?)?forms?|formulaires?|facture|invoice|pdf|"
     r"quiz|agenda|planning|calendar|calendrier|meeting on|rendez vous|appointment|recipe|recette",
     frozenset({"about"})),
    (r"(?:my|the|this|ma|la|cette) presentation", frozenset({"stay_awake", "quiet", "mute", "mic_off", "lock"})),
    (r"tabs?|onglets?|shortcuts?|raccourcis?", _PICTURES | {"no_internet"}),
    # the page or the window in front, which the planner sees
    (r"(?:the|this|my|web|that) (?:page|site|article|website)|(?:la|cette|ma|ce) (?:page|site)|(?:l|cet) article|"
     r"(?:the|this|that|my) window|(?:la|cette|ma) fenetre",
     frozenset({"screenshot_window", "no_internet", "windows_back", "dark", "light"})),
    # the battery of something else, and a figure of speech
    (r"batter(?:y|ies|ie) (?:has |have |does |do |of |in |on |a |de |du |dans )?(?:a |the |my |this |that |l |la |le |"
     r"ma |mon )"
     r"(?!laptop|computer|pc|machine|ordi|ordinateur|notebook|battery|batterie|thing|life)\w+|brain|cerveau|my life|"
     r"ma vie",
     frozenset({"battery_saver", "stay_awake"})),
    # only a part of it
    (r"only (?:the|from|for|my|those|in)|uniquement|seulement (?:les?|la|entre|pour|sur|dans)|except|sauf",
     _PICTURES | {"screen_off", "sound_output"}),
    # something to do at the same time
    (r"while you|as you|pendant que tu|le temps que tu", frozenset()),
    (r"emails?|mails?|messages?|sms|letters? to|lettre a|group chat|everyone|everybody|tout le monde|the others|"
     r"les autres",
     frozenset({"quiet", "thanks", "hello"})),
    # a program or a site by its name
    (r"word|excel|powerpoint|outlook|teams|zoom|slack|discord|chrome|firefox|edge|photoshop|whatsapp|facebook|"
     r"instagram|"
     r"twitter|linkedin|netflix|youtube|spotify|steam|skype|notepad|gmail",
     _MEDIA | {"no_sound", "no_internet", "load"}),
    # what somebody says, and what has to be written, found or bought
    (r"(?:he|she|they|\w+er|\w+band|wife|boss|mum|dad|people|guy) (?:says?|said|told|tells|keeps? saying)|"
     r"(?:il|elle|on|ils|mari|frere|soeur|femme|chef|gens) (?:m a |a |ont |me )?(?:dit|disent|repete|raconte)|"
     r"called|titled|appelle|intitule|il parait|apparently",
     frozenset({"seek", "what_plays"})),
    (r"(?<!and )write|and write (?:to|a|an|him|her|it|that|down)|draft|text (?:my|to|him|her|them|\w+ (?:that|to))|"
     r"send|mail|reply|remind|translate|summari[sz]e|sum up|"
     r"find me|search|look up|look for|order (?:a|an|me|us|some|the)|buy|book|print|save (?:it|this|that|the)|"
     r"note for|add an?|add the|"
     r"ecris|ecrire|envoie|envoyer|redige|reponds|rappelle|traduis|resume|cherche|commande|achete|reserve|imprime|"
     r"enregistre (?:ca|le fichier|sous)|ajoute|note (?:ca|que)|previens|explique",
     frozenset({"hotspot", "sound_output"})),
    (r"open|ouvre|ouvrir|close|ferme|fermer|uninstall|install|desinstalle|installe|download|telecharge",
     frozenset({"stay_awake", "screen_off", "sign_out", "updates", "airplane"})),
    # general knowledge
    (r"is it true|c est vrai|what s the difference|c est quoi la difference|difference entre|what does|ca veut dire|"
     r"ca sert|do people|are you supposed|should i (?:get|buy)|comment on|how do (?:you|people)|is \w+ (?:bad|"
     r"good) for|"
     r"mauvais pour|bon pour|combien ca coute|ca coute|how much (?:does|is) (?:a|an|the)|myth|pretend|joue le role|"
     r"synonym|spell|pronounce|en anglais|in french|for school|pour l ecole|near me|pres de chez moi",
     frozenset()),
    # not to do it
    (r"i (?:do not|don t) want (?:the |my |any )?(?:dark|light|night|airplane|flight) (?:mode|light)|"
     r"je (?:ne )?veux pas (?:du |de |le |la )?(?:mode|theme) (?:sombre|clair|nuit|avion)",
     frozenset()),
    (r"(?:don t|do not|never|dont)(?: you dare| ever| even)? (?:turn|lock|restart|reboot|touch|shut|switch|mute|put|"
     r"close|"
     r"stop|play|change|cut|empty|delete)|leave (?:it|the \w+|my \w+) (?:as|like|alone|on|how)|"
     r"(?:eteins|coupe|baisse|monte|verrouilles?|touches?|redemarre|mets|ferme|arrete|change|vide|"
     r"bouge) (?:surtout )?pas|"
     r"laisse (?:ca|le|la|les|l|mon|ma)(?: \w+)? comme|(?:surtout|stp) (?:tu )?\w+ pas|i have(?:n t| not) (?:said|"
     r"asked)|j ai rien dit",
     frozenset({"stay_awake", "cancel_shutdown", "screen_off"})),
)  # fmt: skip
_VETO = tuple((re.compile(rf"\b(?:{pattern})\b"), ordinary) for pattern, ordinary in _VETOES)


# "Bring back what I had before me" may be a window; only a word for a picture makes it the last screenshot. What cannot
# be taken back needs its own word too: "delete item three" empties neither the clipboard nor the recycle bin.
_PICTURE = re.compile(r"\b(?:screen ?shots?|captures?|pictures?|photos?|images?|snaps?|shots?|snipped)\b")
_NEEDED: dict[Do, re.Pattern[str]] = {
    "last_screenshot": _PICTURE,
    "screenshots_folder": _PICTURE,
    "clipboard_clear": re.compile(r"\b(?:clip ?board|clip|cop(?:y|ied|ie|iee|ier)|cut|coupe|presse ?papiers?)\b"),
    "bin_empty": re.compile(
        r"\b(?:(?:recycle |recycling )?bin|trash|rubbish|garbage|junk|corbeille|poubelles?|ordures|dechets)\b"
    ),
}


def speaks_against(text: str, do: Do) -> bool:
    """Return whether ``text`` has something that ``do`` alone would not honour, such as a condition or a document."""
    said = " ".join(re.sub(r"[^a-z0-9]+", " ", fold(text).casefold()).split())
    if (do in _NEEDED and not _NEEDED[do].search(said)) or wishes.is_no_order(text, do):
        return True
    return any(do not in ordinary and pattern.search(said) for pattern, ordinary in _VETO)


class Judge(Protocol):
    """The two questions that are asked; :class:`openskydive.decider.Decider` answers them."""

    def choose(self, state: object, instructions: str, options: dict[str, str]) -> Choice:
        """Pick one of ``options``."""

    def probability(self, state: object, instructions: str, yes: str, no: str) -> float:
        """Return how likely ``yes`` is."""


def which(text: str, judge: Judge) -> Choice:
    """Return the action that ``judge`` takes ``text`` for, or :data:`OTHER`.

    Raises:
        DeciderError: if the model does not answer.
    """
    options: dict[str, str] = {str(do): meaning for do, meaning in MEANINGS.items()}
    return judge.choose({"they_say": text}, _ASKS, {**options, OTHER: _NONE})


def names_music(text: str, judge: Judge) -> float:
    """Return how likely it is that ``text`` asks for certain music, which a player that is only paused cannot give.

    Raises:
        DeciderError: if the model does not answer.
    """
    return judge.probability(
        {"they_say": text},
        "Which music does the person ask for?",
        "They name what to play: a song, an album, an artist, a film, a playlist or a kind of music",
        "They name nothing: just go on, start, or play whatever there is",
    )


def is_all(text: str, do: Do, judge: Judge) -> float:
    """Return how likely it is that ``do`` alone, now and on this computer, is what ``text`` asks for.

    Raises:
        DeciderError: if the model does not answer.
    """
    return judge.probability(
        {"they_say": text, "the_assistant_would": MEANINGS[do]},
        "Would the person be content if the assistant did exactly this, now, on this computer, and nothing else?",
        "Yes, that is what they want, and it is all they want",
        "No, they want something else or something more, do not want it, want it later, or mean another thing",
    )


def read(text: str, judge: Judge, *, surprising: bool = False) -> Wish | None:
    """Return the one everyday action that ``text`` asks for, as ``judge`` understands it; ``None`` if in doubt.

    Args:
        text: The request as it was said.
        judge: The decision model.
        surprising: Whether the request seems to be of another kind, so that only near certainty counts.
    """
    if len(text.split()) > MAX_WORDS or all(speaks_against(text, do) for do in MEANINGS):
        return None
    try:
        choice = which(text, judge)
        if choice.option == OTHER or choice.probability < NARROW:
            return None
        do = next(do for do in MEANINGS if do == choice.option)
        needed = ALL if choice.probability >= SURE and not surprising else CERTAIN
        if speaks_against(text, do) or is_all(text, do, judge) < needed:
            return None
        if do == "play" and names_music(text, judge) >= NAMED:
            return None
    except DeciderError as exc:
        log.info("no judgement about an everyday request: %s", exc)
        return None
    return wishes.with_details(do, text, longest_s=_A_MOMENT_S)
