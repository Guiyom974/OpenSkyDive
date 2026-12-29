"""Carries out everyday requests on the spot: sound, media, screen, power, network, screenshots, facts and sums.

:class:`Everyday` takes a whole request. :mod:`openskydive.wishes` understands it, :class:`openskydive.machine.Machine`
does it and reads back what is true afterwards, and the answer says that, in the language of the request. Anything that
is not understood completely is left to the other ways by returning ``None``.

Four habits:

* What loses work or cannot be taken back (shutting down, signing out, emptying the Recycle Bin) is asked about first.
  Everything else happens at once, because "undo that" takes it back.
* What Windows lets only the person switch, such as the night light, is said so: the right page opens, and the answer
  never claims more than that.
* "A bit more", "less" and "undo that" follow the last thing that was done here, for a short time.
* A complaint is looked into ("I can't hear anything"), and repaired when the cause is plain.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from openskydive import sums, wishes
from openskydive.agent import Result, Step
from openskydive.approval import QuestionExpired
from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.language import fold
from openskydive.machine import Machine, MachineError, RadioKind
from openskydive.mixer import AppLevel, MixerError
from openskydive.newfolder import PLACE_NAMES, problem
from openskydive.places import Place
from openskydive.playing import PlayerError, Track
from openskydive.policy import holds_secret
from openskydive.redact import holds_key
from openskydive.sounds import closeness
from openskydive.state import clean
from openskydive.tools import Call
from openskydive.when import format_clock, spoken_day, spoken_duration
from openskydive.wishes import Do, Wish

log = logging.getLogger(__name__)

# How long "a bit more" and "undo that" still mean what was done here.
FOLLOW_UP_S, UNDO_S = 60.0, 120.0
# The answer is spoken before the screen or the computer goes off.
AFTER_ANSWER_S = 3.0
# Time to change one's mind after a yes.
SHUTDOWN_S = 10
AWAKE_HOURS = 4.0
_STEPS = {"volume": {"bit": 5, "some": 10, "lot": 25}, "brightness": {"bit": 5, "some": 15, "lot": 30}}
# Below this somebody who hears nothing has simply turned it down too far.
_BARELY, _AUDIBLE = 10, 30
_SAME_NAME = 0.8
_WAIT_S = 1.0

# These need no window, no question and no focus, so they can be done while a task has the mouse and the keyboard.
MEANWHILE: frozenset[Do] = frozenset({
    "volume_up", "volume_down", "volume_set", "volume_tell", "mute", "unmute", "mic_on", "mic_off", "mic_tell",
    "play", "pause", "next", "previous", "restart_track", "seek", "shuffle", "repeat_track", "what_plays",
    "brighter", "dimmer", "brightness_set", "brightness_tell", "wifi_on", "bluetooth_on", "bluetooth_tell",
    "network_tell", "battery", "disk", "load", "address", "version", "uptime", "camera_use", "stay_awake", "may_sleep",
    "cancel_shutdown", "more", "less", "joke", "coin", "dice", "number", "thanks", "hello", "how_are_you", "there",
})  # fmt: skip
_TALK: frozenset[Do] = frozenset({
    "joke", "coin", "dice", "number", "thanks", "hello", "how_are_you", "there", "help", "did_what",
})  # fmt: skip
# Not for somebody who limited the work to one program or screen.
_USES_WINDOWS: frozenset[Do] = frozenset({
    "screenshot", "screenshot_window", "last_screenshot", "screenshots_folder", "show_desktop", "windows_back",
})  # fmt: skip

Later = Callable[[float, Callable[[], None]], Callable[[], None]]


@dataclass(frozen=True)
class Page:
    """Where the person can switch something that Windows does not let programs switch."""

    # A name in :data:`openskydive.shell.PAGES` or ``PLACES``.
    target: str
    said: str
    dit: str


PAGES: dict[Do, Page] = {
    "sound_output": Page("sound settings", "I opened the sound page; choose the output at the top.",
                         "J'ai ouvert la page du son ; choisis la sortie en haut."),
    "night_light": Page("night light settings", "I opened the night light page; its switch is at the top.",
                        "J'ai ouvert la page de l'éclairage nocturne ; le bouton est en haut."),
    "text_size": Page("text size settings", "I opened the text size page; drag the slider and choose Apply.",
                      "J'ai ouvert la page de la taille du texte ; déplace le curseur, puis Appliquer."),
    "pointer": Page("mouse pointer settings", "I opened the pointer page; its size is the first slider.",
                    "J'ai ouvert la page du pointeur ; la taille est le premier curseur."),
    "wallpaper": Page("background settings", "I opened the background page; choose a picture there.",
                      "J'ai ouvert la page de l'arrière-plan ; choisis une image."),
    "battery_saver": Page("battery settings", "I opened the power page; energy saver is on it.",
                          "J'ai ouvert la page de l'alimentation ; l'économiseur d'énergie s'y trouve."),
    "wifi_list": Page("wi-fi networks", "I opened the list of Wi-Fi networks.",
                      "J'ai ouvert la liste des réseaux Wi-Fi."),
    "bluetooth_add": Page("bluetooth settings", "I opened the Bluetooth page; choose the device there, or Add device "
                          "for a new one.", "J'ai ouvert la page Bluetooth ; choisis l'appareil, ou « Ajouter un "
                          "appareil » pour un nouveau."),
    "airplane": Page("airplane mode settings", "Only you can switch airplane mode. I opened its page.",
                     "Toi seul·e peux changer le mode avion. J'ai ouvert sa page."),
    "hotspot": Page("hotspot settings", "I opened the hotspot page; its switch is at the top.",
                    "J'ai ouvert la page du partage de connexion ; le bouton est en haut."),
    "updates": Page("windows update settings", "I opened Windows Update; it shows whether something is waiting.",
                    "J'ai ouvert Windows Update ; on y voit si quelque chose attend."),
    "quiet": Page("notification settings", "Only you can switch do not disturb. I opened its page; the switch is at "
                  "the top.", "Windows ne laisse que toi changer « Ne pas déranger ». J'ai ouvert sa page ; "
                  "le bouton est en haut."),
    "clipboard_history": Page("clipboard settings", "Windows and V together show what you copied before. I opened the "
                              "page where that history is switched on.", "Windows et V ensemble montrent ce que tu as "
                              "copié avant. J'ai ouvert la page où cet historique s'active."),
    "bin_restore": Page("recycle bin", "I opened the Recycle Bin. Right-click the file and choose Restore; it goes "
                        "back to where it was.", "J'ai ouvert la corbeille. Clic droit sur le fichier, puis Restaurer "
                        ": il retourne à sa place."),
    "screenshot_area": Page("screen snip", "Drag over the part that you want.", "Trace un cadre autour de la partie "
                            "voulue."),
    "record_screen": Page("screen recorder", "I opened the screen recorder. Drag over the part that you want and "
                          "choose Start.", "J'ai ouvert l'enregistreur. Trace un cadre autour de la partie voulue, "
                          "puis Démarrer."),
}  # fmt: skip

_EXAMPLES = (
    "Open anything by its name: an app, a file, a folder, a shortcut, a web site\n"
    "Find it: where is my CV, find the invoice from March, make a new folder called Taxes on the desktop\n"
    "On the web: search YouTube for jazz, directions to the station, will it rain tomorrow, how tall is Mont Blanc\n"
    "Sound: turn it down a bit, volume 30, mute, turn down Spotify, I can't hear anything\n"
    "Music: play some jazz, pause, next song, what's playing, stop the music in 20 minutes\n"
    "Screen: dim the screen, dark mode, turn the screen off, take a screenshot\n"
    "Computer: lock it, shut down in an hour, turn Bluetooth off, how much battery is left, why is it so slow\n"
    "Questions: 18 percent of 225, 10 miles in kilometres, days until Christmas, the time in Tokyo\n"
    "Reminders: set a timer for 10 minutes, remind me at 5 to call Anna\n"
    "Lists: add milk to my shopping list, what's on my to-do list\n"
    "Anything in a program: say what you want, and I look at the screen and do it"
)
_EXEMPLES = (
    "Ouvrir par le nom : une appli, un fichier, un dossier, un raccourci, un site\n"
    "Retrouver : où est mon CV, trouve la facture de mars, crée un dossier Impôts sur le bureau\n"
    "Sur le web : cherche du jazz sur YouTube, l'itinéraire pour la gare, va-t-il pleuvoir demain\n"
    "Son : baisse un peu le son, volume à 30, coupe le son, baisse Spotify, je n'entends rien\n"
    "Musique : mets du jazz, pause, chanson suivante, c'est quoi cette chanson, arrête la musique dans 20 minutes\n"
    "Écran : baisse la luminosité, mode sombre, éteins l'écran, fais une capture\n"
    "Ordinateur : verrouille, éteins le PC dans une heure, coupe le Bluetooth, combien de batterie\n"
    "Questions : 18 pour cent de 225, 10 miles en kilomètres, combien de jours avant Noël, l'heure à Tokyo\n"
    "Rappels : minuteur de 10 minutes, rappelle-moi à 17 h d'appeler Anna\n"
    "Listes : ajoute du lait à ma liste de courses, qu'est-ce qu'il y a sur ma liste de courses\n"
    "Dans un programme : dis ce que tu veux, je regarde l'écran et je le fais"
)
_JOKES = (
    "Why did the computer go to the doctor? It had a virus.",
    "I would tell you a joke about the clipboard, but I would only be repeating myself.",
    "Why was the computer cold? It left its Windows open.",
    "There are ten kinds of people: those who read binary, and those who don't.",
    "Why do programmers prefer dark mode? Because light attracts bugs.",
    "My keyboard and I broke up. It said I pushed its buttons.",
    "What is a computer's favourite snack? Microchips.",
    "I tried to catch some fog yesterday. I mist.",
)
_BLAGUES = (
    "Pourquoi l'ordinateur a-t-il froid ? Il a laissé ses fenêtres ouvertes.",
    "Que dit un informaticien quand il s'ennuie ? Je me fichier.",
    "Quel est le comble pour un électricien ? Ne pas être au courant.",
    "Pourquoi les plongeurs plongent-ils en arrière ? Parce que sinon ils tomberaient dans le bateau.",
    "Que fait une fraise sur un cheval ? Tagada, tagada.",
    "Quel est le comble pour un jardinier ? Raconter des salades.",
    "Pourquoi les souris n'aiment pas l'informatique ? À cause des puces du chat.",
)
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_MONTHS = ("January February March April May June July August September October November December").split()
_MOIS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()


@dataclass(frozen=True)
class _Told:
    """What to say in both languages, and how to take it back."""

    said: str
    dit: str
    detail: str = ""
    ok: bool = True
    # What is said after taking it back, and what does that.
    undo: tuple[str, str, Callable[[], object]] | None = None
    # Whether something on the computer changed, as opposed to an answer.
    changed: bool = False


@dataclass
class _Last:
    """What was done last, for "a bit more" and "undo that"."""

    # ``None`` if another part of the app did it, such as the lists; then there is nothing that "a bit more" continues.
    wish: Wish | None
    when: float
    undo: list[tuple[str, str, Callable[[], object]]] = field(default_factory=list)


class _NotMeantError(Exception):
    """The words fit, but what they are about does not exist here, so another way may understand them better."""


_AGAIN = re.compile(
    r"(?:(?:sorry|what|pardon|excuse me|can you|could you|hein|quoi|tu peux|s'il te plait|please),? )*"
    r"(?:(?:say|repeat) (?:that|it|this)(?: again)?|say again|repeat what you (?:just )?said|come again|"
    r"what did you (?:just )?say|what was that again|i (?:didn't|did not) (?:hear|catch|get) (?:that|you)|"
    r"repete(?:r)?(?: ca| ce que tu (?:as|viens de) dire?t?)?|redis(?:[- ]moi)?(?: ca)?|(?:tu as|t'as) dit quoi|"
    r"qu'est[- ]ce que (?:tu as|t'as) dit|(?:j'ai|je n'ai) pas (?:compris|entendu)(?: ce que (?:tu as|t'as) dit)?)"
    r"(?:,? (?:please|again|s'il te plait|stp))*"
)


def asks_again(text: str) -> bool:
    """Return whether ``text`` asks to hear the last answer once more: "say that again", "répète"."""
    return _AGAIN.fullmatch(fold(text.replace("’", "'")).casefold().strip(" .!?")) is not None


def start_later(seconds: float, work: Callable[[], None]) -> Callable[[], None]:
    """Call ``work`` after ``seconds`` in a thread of its own; return what cancels that."""

    def run() -> None:
        try:
            work()
        except (MachineError, MixerError, PlayerError) as exc:
            log.warning("something planned for later did not work: %s", exc)

    timer = threading.Timer(seconds, run)
    timer.daemon = True
    timer.start()
    return timer.cancel


class Everyday:
    """Understands and carries out everyday requests."""

    def __init__(
        self,
        machine: Machine,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now().astimezone(),
        later: Later = start_later,
        window: Callable[[], int] = lambda: 0,
        is_app: Callable[[str], str] = lambda _name: "",
        app_seen: Callable[[str], str] | None = None,
        folder: Callable[[str], Path | None] = lambda _name: None,
    ) -> None:
        """Act on ``machine``.

        Args:
            machine: The computer, or a stand-in for tests.
            clock: Seconds that never run backwards.
            now: The local time with its time zone.
            later: Calls something after some seconds and returns what cancels it.
            window: Returns the window that the person works in, for a picture of it.
            is_app: Returns the full name of an installed program for a spoken one, or nothing.
            app_seen: Does the same without reading the programs again; :meth:`knows` runs where nothing may wait.
            folder: Returns the folder that is called by a name, if there is exactly one that must be meant.
        """
        self._pc, self._clock, self._now, self._later = machine, clock, now, later
        self._window, self._is_app, self._folder = window, is_app, folder
        self._app_seen = app_seen or is_app
        self._last: _Last | None = None
        self._told: tuple[str, str] | None = None
        # A task may run in one thread while something small is done for the owner in another.
        self._busy = threading.Lock()
        # The wish that is carried out, after "more" and "it" were replaced by what they stand for.
        self._doing: Wish | None = None
        # Cancels the end of "pause for ten minutes", as long as that is still to come.
        self._goes_on: Callable[[], None] | None = None

    def forget(self) -> None:
        """Another task ran, so "undo that" and "a bit more" are about that one now."""
        self._last = None

    def remember(self, request: str, answer: str) -> None:
        """Keep what another way did, for "what did you just do?"."""
        self._told = (request, answer)

    def did(self, request: str, answer: str, back: Callable[[], bool] | None) -> None:
        """Keep what the lists, reminders or notes did, so that "undo that" is about it and about nothing older.

        Args:
            request: What the owner said.
            answer: What they were told.
            back: Takes it back and returns whether it could; ``None`` if nothing was changed.
        """
        self._told = (request, answer)
        if back is not None:
            self._last = _Last(None, self._clock(), [("Okay, I took that back.", "D'accord, c'est annulé.", back)])

    def wipe(self) -> None:
        """Forget what was said and done, because the owner deletes what is kept about them."""
        self._last = self._told = None

    def knows(self, said: Sequence[str], *, meanwhile: bool = False) -> bool:
        """Return whether one of the wordings in ``said`` is an everyday request for certain; does nothing yet.

        Args:
            said: The request in every wording there is.
            meanwhile: Count only what can be done while a task runs, because it needs neither a window nor an answer.
        """
        for text in dict.fromkeys(said):
            if sums.asked(text, self._now()):
                return True
            if wanted := wishes.meant(text, lambda name: self._is_known(name, self._app_seen)):
                return all(wish.sure and (not meanwhile or wish.do in MEANWHILE) for wish in wanted)
        return False

    def handle(
        self,
        said: Sequence[str],
        hands: Any,
        interface: Any,
        on_step: Callable[[Step], None],
        *,
        french: bool = False,
        hear_ms: float = 0.0,
        limited: bool = False,
    ) -> Result | None:
        """Carry out a request, or answer it; ``None`` if it is about something else.

        Args:
            said: The request in every wording there is: as it was said, and in English. The first that fits counts.
            hands: The desktop, with ``open_place``.
            interface: The bar, with ``confirm``.
            on_step: Records what was done.
            french: Whether the owner spoke French, for words that both languages have.
            hear_ms: How long hearing the request took, for the step log.
            limited: Whether the owner limited the work to one program or screen; other windows are then not touched.
        """
        for text in dict.fromkeys(said):
            if found := sums.asked(text, self._now()):
                self._told = (text, found.text)
                return Result("done", found.text, detail=found.detail)
            if (wanted := wishes.meant(text, self._is_known)) and (
                result := self.do(
                    wanted, text, hands, interface, on_step, french=french, hear_ms=hear_ms, limited=limited
                )
            ):
                return result
        return None

    def do(
        self,
        wanted: tuple[Wish, ...],
        text: str,
        hands: Any,
        interface: Any,
        on_step: Callable[[Step], None],
        *,
        french: bool = False,
        hear_ms: float = 0.0,
        limited: bool = False,
    ) -> Result | None:
        """Carry out what ``text`` was understood as; ``None`` if it cannot be done here. See :meth:`handle`."""
        if any(wish.do in wishes.IN_FRONT for wish in wanted):
            return None  # for the hands that work with windows, which the session has
        if limited and any(wish.do in _USES_WINDOWS or wish.do in PAGES for wish in wanted):
            return None
        # Another request that waits for an answer holds this; then the ordinary way takes over.
        if not self._busy.acquire(timeout=_WAIT_S):
            return None
        try:
            result = self._do_all(wanted, hands, interface, on_step, french or wanted[0].french, hear_ms)
        finally:
            self._busy.release()
        if result is not None and wanted[0].do != "did_what":
            self._told = (text, result.message)
        return result

    def _is_known(self, name: str, is_app: Callable[[str], str] | None = None) -> bool:
        """Return whether ``name`` is a program: an installed one, or one that plays sound now."""
        if (is_app or self._is_app)(name):
            return True
        try:
            return _named(name, self._pc.app_levels()) is not None
        except (MachineError, MixerError):
            return False

    def _do_all(
        self,
        wanted: Iterable[Wish],
        hands: Any,
        interface: Any,
        on_step: Callable[[Step], None],
        french: bool,
        hear_ms: float,
    ) -> Result | None:
        steps: list[Step] = []
        told: list[_Told] = []
        end = "done"
        for wish in wanted:
            started = time.perf_counter()
            try:
                answer = self._carry_out(wish, hands, interface, french)
            except _NotMeantError:
                return None
            except (MachineError, MixerError, PlayerError) as exc:
                log.info("an everyday request failed: %s", exc)
                answer = _Told(f"{str(exc)[:1].upper()}{str(exc)[1:]}.", "Ça n'a pas marché : Windows a refusé.",
                               detail=str(exc) if french else "", ok=False)  # fmt: skip
            except Stopped:
                return Result("stopped", "Stopped.", steps)
            except (Interrupted, GuardDead) as exc:
                return Result("fail", f"I had to stop: {exc}.", steps)
            except QuestionExpired:
                answer = _Told("Nobody answered, so I left it as it is.", "Personne n'a répondu, je n'ai rien changé.",
                               ok=False)  # fmt: skip
            told.append(answer)
            if wish.do in _TALK:
                continue  # nothing was done that a log or a routine should keep
            effect = EffectStatus.VERIFIED if answer.ok else EffectStatus.NOT_DISPATCHED
            outcome = Outcome("ok" if answer.ok else "failed", wish.do.replace("_", " "), effect=effect)
            step = Step(len(steps) + 1, _call(wish), outcome, 0.0, (time.perf_counter() - started) * 1000,
                        mode="act", hear_ms=0.0 if steps else hear_ms)  # fmt: skip
            steps.append(step)
            on_step(step)
            if not answer.ok:
                end = "fail"
                break
        undo = [answer.undo for answer in told if answer.undo is not None]
        if undo or any(answer.changed for answer in told):
            self._last = _Last(self._doing or wish, self._clock(), undo)
        message = " ".join(answer.dit if french else answer.said for answer in told)
        details = "\n".join(answer.detail for answer in told if answer.detail)
        return Result("fail" if end == "fail" else "done", message, steps, detail=details)

    def _carry_out(self, wish: Wish, hands: Any, interface: Any, french: bool) -> _Told:
        do = wish.do
        last = self._recent(FOLLOW_UP_S)
        if do in {"more", "less"} or (wish.vague and last is not None and last.wish is not None):
            wish = self._follow_up(wish)
            do = wish.do
        self._doing = wish
        if do in PAGES:
            return self._page(PAGES[do], hands)
        ways: dict[str, Callable[[Wish, Any, Any, bool], _Told]] = {
            "volume_up": self._volume, "volume_down": self._volume, "volume_set": self._volume,
            "mute": self._mute, "unmute": self._mute, "volume_tell": self._volume_tell, "no_sound": self._no_sound,
            "mic_on": self._microphone, "mic_off": self._microphone, "mic_tell": self._microphone_tell,
            "play": self._media, "pause": self._media, "next": self._media, "previous": self._media,
            "restart_track": self._media, "seek": self._media, "shuffle": self._media, "repeat_track": self._media,
            "what_plays": self._what_plays,
            "brighter": self._brightness, "dimmer": self._brightness, "brightness_set": self._brightness,
            "brightness_tell": self._brightness_tell, "dark": self._colours, "light": self._colours,
            "screen_off": self._screen_off,
            "screenshot": self._screenshot, "screenshot_window": self._screenshot,
            "last_screenshot": self._last_screenshot, "screenshots_folder": self._screenshots_folder,
            "lock": self._lock, "sleep": self._sleep, "restart": self._shut_down, "shut_down": self._shut_down,
            "cancel_shutdown": self._cancel_shutdown, "sign_out": self._sign_out,
            "stay_awake": self._stay_awake, "may_sleep": self._may_sleep,
            "wifi_on": self._radio, "wifi_off": self._radio, "bluetooth_on": self._radio, "bluetooth_off": self._radio,
            "bluetooth_tell": self._bluetooth_tell, "network_tell": self._network, "no_internet": self._no_internet,
            "battery": self._battery, "disk": self._disk, "load": self._load, "address": self._address,
            "about": self._about, "version": self._version, "uptime": self._uptime, "camera_use": self._camera_use,
            "clipboard_tell": self._clipboard, "clipboard_clear": self._clear_clipboard,
            "bin_empty": self._empty_bin, "bin_tell": self._bin, "free_space": self._free_space,
            "show_desktop": self._show_desktop, "windows_back": self._windows_back,
            "new_folder": self._new_folder,
            "undo": self._undo, "did_what": self._did_what,
        }  # fmt: skip
        return ways[do](wish, hands, interface, french) if do in ways else _talk(wish)

    # --- following up ------------------------------------------------------------------------------------------------

    def _recent(self, seconds: float) -> _Last | None:
        last = self._last
        return last if last is not None and self._clock() - last.when <= seconds else None

    def _follow_up(self, wish: Wish) -> Wish:
        """Turn "a bit more", "less" and "turn it up" into the action that they continue."""
        last = self._recent(FOLLOW_UP_S)
        if last is None or last.wish is None:
            raise _NotMeantError
        before = last.wish
        opposite: dict[str, Do] = {
            "volume_up": "volume_down", "volume_down": "volume_up", "brighter": "dimmer", "dimmer": "brighter"
        }  # fmt: skip
        about_screen = before.do in {"brighter", "dimmer", "brightness_set"}
        if wish.do in {"volume_up", "volume_down"}:
            if not about_screen:
                return wish
            return replace(wish, do="brighter" if wish.do == "volume_up" else "dimmer")
        if before.do == "seek" and before.seconds:
            return replace(before, seconds=before.seconds if wish.do == "more" else -before.seconds)
        if before.do not in opposite:
            raise _NotMeantError
        do = before.do if wish.do == "more" else opposite[before.do]
        return Wish(do, size="lot" if wish.size == "lot" else "bit", name=before.name, french=wish.french)

    def _undo(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        last, self._last = self._recent(UNDO_S), None
        if last is not None and last.undo:
            # Each says whether the computer is as it was before; what has nothing to report returns None.
            if [work() for _said, _dit, work in reversed(last.undo)].count(False):
                if last.wish is None:
                    return _Told("I cannot take that back.", "Je ne peux pas revenir là-dessus.", ok=False)
                return _Told("Windows did not let me put it back as it was.",
                             "Windows ne m'a pas laissé tout remettre comme avant.", ok=False)  # fmt: skip
            return _Told(" ".join(said for said, _, _ in last.undo), " ".join(dit for _, dit, _ in last.undo))
        # Nothing of ours to take back: the text a task typed over in a field may still be put back (CR59).
        put_back = getattr(hands, "undo_typed", None)
        outcome: Any = put_back() if callable(put_back) else None
        if outcome is None:
            raise _NotMeantError
        if outcome.status == "ok":
            return _Told(
                f"{outcome.text[0].upper()}{outcome.text[1:]}.", "J'ai remis le texte d'avant.", detail=outcome.text
            )
        return _Told(
            f"I did not take that back: {outcome.text}.", "Je n'ai pas pu remettre le texte d'avant.", ok=False
        )

    def _did_what(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        if self._told is None:
            return _Told("Nothing yet.", "Rien pour l'instant.")
        request, answer = clean(self._told[0], 120), clean(self._told[1], 200)
        return _Told(f"You said: {request}. My answer was: {answer}", f"Tu as dit : {request}. J'ai répondu : {answer}")

    def _new_folder(self, wish: Wish, hands: Any, _interface: Any, french: bool) -> _Told:
        wanted = wish.folder
        assert wanted is not None  # noqa: S101 - wishes.meant makes both together
        where, ou = PLACE_NAMES.get(wanted.place or "desktop", ("", ""))
        if where:
            parent = self._pc.folder(wanted.place or "desktop")
        elif parent := self._folder(wanted.place):
            where, ou = f"in {clean(parent.name, 60)}", f"dans {clean(parent.name, 60)}"
        if parent is None:
            other = clean(wanted.place or "desktop", 60)
            return _Told(f'I found no folder called "{other}".', f"Je n'ai trouvé aucun dossier « {other} ».", ok=False)
        name = clean(wanted.name, 120)
        if wanted.name and (why := problem(wanted.name)):
            return _Told(f'"{name}" cannot be the name of a folder: {why}.',
                         f"« {name} » ne peut pas être un nom de dossier sous Windows.", ok=False)  # fmt: skip
        standard = "Nouveau dossier" if french else "New folder"
        # Without a name it gets the one that Windows gives, and a number if that is taken.
        names = [wanted.name] if wanted.name else [standard, *(f"{standard} ({n})" for n in range(2, 100))]
        for name in names:
            try:
                path = self._pc.new_folder(parent, name)
                break
            except FileExistsError:
                continue
        else:
            return _Told(f'There is already something called "{name}" {where}.',
                         f"Il y a déjà quelque chose qui s'appelle « {name} » {ou}.", ok=False)  # fmt: skip
        if wanted.opens:
            hands.open_place(Place(name, "folder", str(path)), named=True)
        undo = ("The folder is gone again.", "Le dossier est de nouveau supprimé.",
                lambda: self._pc.remove_empty_folder(path))  # fmt: skip
        return _Told(f'I made the folder "{name}" {where}.', f"J'ai créé le dossier « {name} » {ou}.", undo=undo)

    # --- sound -------------------------------------------------------------------------------------------------------

    def _volume(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        if wish.name:
            return self._app_volume(wish)
        before = self._pc.level()
        wanted = _moved(before.percent, wish, "volume", up=wish.do == "volume_up")
        if wanted == before.percent and not before.muted:
            return _Told(f"The volume is already at {wanted} percent.", f"Le volume est déjà à {wanted} pour cent.",
                         changed=True)  # fmt: skip
        now = self._pc.set_level(wanted)
        muted = now.muted
        if muted and wish.do != "volume_down":
            muted = self._pc.set_muted(False).muted

        def back() -> bool:
            self._pc.set_level(before.percent)
            after = self._pc.set_muted(before.muted)
            return after.muted == before.muted and abs(after.percent - before.percent) <= 1

        still = (" It is still muted.", " Il est encore coupé.") if muted else ("", "")
        return _Told(
            f"Volume {now.percent} percent.{still[0]}",
            f"Volume à {now.percent} pour cent.{still[1]}",
            undo=(
                f"The volume is back at {before.percent} percent.",
                f"Le volume est revenu à {before.percent} pour cent.",
                back,
            ),
        )

    def _app_volume(self, wish: Wish) -> _Told:
        """Change the volume of one program only."""
        app = _named(wish.name, self._pc.app_levels())
        if app is None:
            if name := self._is_app(wish.name):
                name = clean(name, 40)
                return _Told(f"{name} plays no sound at the moment.", f"{name} n'émet aucun son en ce moment.")
            raise _NotMeantError
        name = _title(app.exe)
        if wish.do in {"mute", "unmute"}:
            wanted = 0 if wish.do == "mute" else max(app.percent, _AUDIBLE) if app.percent < _BARELY else app.percent
        elif wish.do == "volume_set":
            wanted = min(max(wish.number or 0, 0), 100)
        else:
            step = {"bit": 10, "some": 25, "lot": 45}[wish.size] if wish.number is None else wish.number
            wanted = min(max(app.percent + (step if wish.do == "volume_up" else -step), 0), 100)
        now = self._pc.set_app_level(app.exe, wanted)
        if now is None:
            return _Told(f"{name} plays no sound at the moment.", f"{name} n'émet aucun son en ce moment.")
        return _Told(
            f"{name} is muted." if now == 0 else f"{name} is at {now} percent.",
            f"{name} est coupé." if now == 0 else f"{name} est à {now} pour cent.",
            undo=(
                f"{name} is back at {app.percent} percent.",
                f"{name} est revenu à {app.percent} pour cent.",
                lambda: self._pc.set_app_level(app.exe, app.percent) == app.percent,
            ),
        )

    def _mute(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        if wish.name:
            return self._app_volume(wish)
        before = self._pc.level()
        if wish.do == "mute":
            if before.muted:
                return _Told("The sound was already muted.", "Le son était déjà coupé.", changed=True)
            now = self._pc.set_muted(True)
            if not now.muted:
                return _Told("Windows did not mute the sound.", "Windows n'a pas coupé le son.", ok=False)
            undo = (
                "The sound is on again.",
                "Le son est remis.",
                lambda: self._pc.set_muted(before.muted).muted == before.muted,
            )
            return _Told("Muted.", "Le son est coupé.", undo=undo)
        now = self._pc.set_muted(False)
        if now.percent < _BARELY:
            now = self._pc.set_level(_AUDIBLE)
        if now.muted:
            return _Told("Windows did not switch the sound on.", "Windows n'a pas remis le son.", ok=False)
        return _Told(f"The sound is on, at {now.percent} percent.", f"Le son est remis, à {now.percent} pour cent.",
                     changed=True)  # fmt: skip

    def _volume_tell(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        now = self._pc.level()
        if now.muted:
            return _Told(f"The sound is muted. Its volume is {now.percent} percent.",
                         f"Le son est coupé. Le volume est à {now.percent} pour cent.")  # fmt: skip
        return _Told(f"The volume is at {now.percent} percent.", f"Le volume est à {now.percent} pour cent.")

    def _no_sound(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        """Look into "I can't hear anything" and repair what is plainly the cause."""
        before = self._pc.level()
        if before.muted:
            now = self._pc.set_muted(False)
            if now.percent < _BARELY:
                now = self._pc.set_level(_AUDIBLE)
            return _Told(f"The sound was muted. It is on now, at {now.percent} percent.",
                         f"Le son était coupé. Il est remis, à {now.percent} pour cent.", changed=True)  # fmt: skip
        if before.percent < _BARELY:
            now = self._pc.set_level(_AUDIBLE)
            return _Told(
                f"The volume was only {before.percent} percent. It is at {now.percent} percent now.",
                f"Le volume n'était qu'à {before.percent} pour cent. Il est à {now.percent} pour cent.",
                changed=True,
            )
        opened = self._page(PAGES["sound_output"], hands)
        if not opened.ok:
            return opened
        return _Told(
            f"The sound is on, at {before.percent} percent, so it probably plays somewhere else. I opened the sound "
            "page; check which output is chosen at the top.",
            f"Le son est activé, à {before.percent} pour cent ; il sort sans doute ailleurs. J'ai ouvert la page du "
            "son ; vérifie la sortie choisie en haut.",
        )

    def _microphone(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        off = wish.do == "mic_off"
        if self._pc.level("microphone").muted == off:
            # Nothing to take back either: "undo that" must not open a microphone that was closed before.
            return _Told(f"The microphone was already {'off' if off else 'on'}.",
                         f"Le micro était déjà {'coupé' if off else 'activé'}.", changed=True)  # fmt: skip
        now = self._pc.set_muted(off, "microphone")
        if now.muted != off:
            return _Told("Windows did not switch the microphone.", "Windows n'a pas changé le micro.", ok=False)
        undo = ("The microphone is as it was.", "Le micro est comme avant.",
                lambda: self._pc.set_muted(not off, "microphone").muted != off)  # fmt: skip
        if off:
            return _Told('The microphone is off. I cannot hear you either; type "unmute my microphone" to turn it on.',
                         "Le micro est coupé. Je ne t'entends plus non plus ; écris « réactive mon micro » pour le "
                         "remettre.", undo=undo)  # fmt: skip
        return _Told("The microphone is on.", "Le micro est activé.", undo=undo)

    def _microphone_tell(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        now = self._pc.level("microphone")
        if now.muted:
            return _Told("The microphone is muted.", "Le micro est coupé.")
        return _Told(
            f"The microphone is on, at {now.percent} percent.", f"Le micro est activé, à {now.percent} pour cent."
        )

    # --- media -------------------------------------------------------------------------------------------------------

    def _media(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        # A pause that would have ended by itself: "pause it for twenty minutes" said again only moves its end.
        waited = self._goes_on is not None
        if self._goes_on is not None:
            # Whatever is wanted from the player now counts more than the end of a pause from before.
            self._goes_on()
            self._goes_on = None
        seconds = wish.seconds
        if wish.do == "pause" and wish.at is not None:
            seconds = self._until(wish.at, wish.days)
        if wish.do == "pause" and seconds is not None and not wish.lasting:
            return self._pause_later(seconds)
        track = self._pc.track() if wish.do in {"play", "pause"} else None
        was_playing = None if track is None else track.playing
        do = {"restart_track": "restart", "repeat_track": "repeat"}.get(wish.do, wish.do)
        value = (wish.seconds or 0.0) if do == "seek" else float(not wish.off) if do in {"shuffle", "repeat"} else 0.0
        answer = self._pc.media(do, value)  # type: ignore[arg-type]
        if answer is None:
            # "Play some music" without a player is for the planner, which can start one; "pause" alone means a player.
            if do == "seek" and not wish.sure or do == "play" and wish.sure:
                raise _NotMeantError
            return _Told("Nothing is playing.", "Rien n'est en cours de lecture.")
        said, dit = _media_words(do, answer.track, wish)
        if not answer.confirmed:
            player = _title(answer.track.player) or "The player"
            return _Told(
                f"I told {player}, but it did not react.", f"J'ai transmis à {player}, sans réaction.", ok=False
            )
        if do == "pause" and (was_playing or waited) and seconds is not None:
            return self._pause_for(seconds, said, dit)
        undo = None
        if was_playing is not None and do == ("pause" if was_playing else "play"):
            undo = (
                "As it was before.",
                "Comme avant.",
                lambda: self._told_the_player("play" if was_playing else "pause"),
            )
        return _Told(said, dit, undo=undo, changed=True)

    def _told_the_player(self, do: Literal["play", "pause"]) -> bool:
        answer = self._pc.media(do)
        return answer is not None and answer.confirmed

    def _pause_for(self, seconds: float, said: str, dit: str) -> _Told:
        """Have what was just paused go on after ``seconds``."""

        def go_on() -> None:
            self._goes_on = None
            track = self._pc.track()
            if track is not None and not track.playing:
                self._pc.media("play")

        cancel = self._goes_on = self._later(seconds, go_on)
        at, quand = self._moment(seconds)

        def back() -> bool:
            cancel()
            self._goes_on = None
            return self._told_the_player("play")

        return _Told(
            f"{said} It goes on in {spoken_duration(seconds, False)}, {at}.",
            f"{dit} Ça reprend dans {spoken_duration(seconds, True)}, {quand}.",
            undo=("It goes on.", "Ça reprend.", back),
        )

    def _pause_later(self, seconds: float) -> _Told:
        def pause() -> None:
            self._pc.media("pause")

        cancel = self._later(seconds, pause)
        at, quand = self._moment(seconds)
        return _Told(
            f"I will pause it in {spoken_duration(seconds, False)}, {at}.",
            f"Je mettrai en pause dans {spoken_duration(seconds, True)}, {quand}.",
            undo=("Okay, it goes on playing.", "D'accord, ça continue.", cancel),
        )

    def _moment(self, seconds: float) -> tuple[str, str]:
        """Say when it is ``seconds`` from now, with the day unless that is today: "at 9 pm", "tomorrow at 7 am"."""
        now = self._now()
        moment = now + dt.timedelta(seconds=seconds)
        day, jour = ("", "") if moment.date() == now.date() else (
            f"{spoken_day(moment.date(), now.date(), False)} ", f"{spoken_day(moment.date(), now.date(), True)} "
        )  # fmt: skip
        return f"{day}at {format_clock(moment, False)}", f"{jour}à {format_clock(moment, True)}"

    def _what_plays(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        track = self._pc.track()
        if track is None or not track.title:
            return _Told("Nothing is playing that I can see.", "Je ne vois rien en cours de lecture.")
        player = _title(track.player)
        paused = ("", "") if track.playing else (", paused", ", en pause")
        return _Told(f"{_song(track, 'by')}{f', in {player}' if player else ''}{paused[0]}.",
                     f"{_song(track, 'de')}{f', dans {player}' if player else ''}{paused[1]}.")  # fmt: skip

    # --- the screen --------------------------------------------------------------------------------------------------

    def _brightness(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        before = self._pc.brightness()
        if before is None:
            return _NO_BRIGHTNESS
        wanted = _moved(before, wish, "brightness", up=wish.do == "brighter")
        if wanted == before:
            return _Told(f"The brightness is already at {before} percent.",
                         f"La luminosité est déjà à {before} pour cent.", changed=True)  # fmt: skip
        now = self._pc.set_brightness(wanted)
        if now is None:
            return _NO_BRIGHTNESS
        return _Told(
            f"Brightness {now} percent.",
            f"Luminosité à {now} pour cent.",
            undo=(
                f"The brightness is back at {before} percent.",
                f"La luminosité est revenue à {before} pour cent.",
                lambda: self._pc.set_brightness(before) == before,
            ),
        )

    def _brightness_tell(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        now = self._pc.brightness()
        if now is None:
            return _NO_BRIGHTNESS
        return _Told(f"The brightness is at {now} percent.", f"La luminosité est à {now} pour cent.")

    def _colours(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        dark = wish.do == "dark"
        name, nom = ("Dark mode", "Le mode sombre") if dark else ("Light mode", "Le mode clair")
        if self._pc.is_dark() == dark:
            return _Told(f"{name} is already on.", f"{nom} est déjà activé.")
        if self._pc.set_dark(dark) != dark:
            return _Told(
                f"Windows did not switch to {name.lower()}.", f"Windows n'a pas activé {nom.lower()}.", ok=False
            )
        undo = ("The colours are as they were.", "Les couleurs sont comme avant.",
                lambda: self._pc.set_dark(not dark) != dark)  # fmt: skip
        return _Told(f"{name} is on.", f"{nom} est activé.", undo=undo)

    def _screen_off(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._later(AFTER_ANSWER_S, self._pc.screen_off)
        return _Told("The screen goes off. Move the mouse to bring it back.",
                     "L'écran s'éteint. Bouge la souris pour le rallumer.")  # fmt: skip

    def _screenshot(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        window = self._window() if wish.do == "screenshot_window" else 0
        if wish.do == "screenshot_window" and not window:
            return _Told("No window is in front.", "Aucune fenêtre n'est au premier plan.", ok=False)
        path = self._pc.screenshot(window)
        return _Told("Screenshot saved in your Screenshots folder.",
                     "Capture enregistrée dans ton dossier Captures d'écran.", detail=path.name)  # fmt: skip

    def _last_screenshot(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        try:
            pictures = [p for p in self._pc.screenshots().iterdir() if p.suffix.casefold() in {".png", ".jpg"}]
            newest = max(pictures, key=lambda path: path.stat().st_mtime, default=None)
        except OSError:
            newest = None
        if newest is None:
            return _Told("There are no screenshots yet.", "Il n'y a pas encore de capture.")
        return self._open(Place(newest.stem, "file", str(newest)), hands, "Here is your last screenshot.",
                          "Voici ta dernière capture.")  # fmt: skip

    def _screenshots_folder(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        folder = self._pc.screenshots()
        if not folder.is_dir():
            return _Told("There are no screenshots yet.", "Il n'y a pas encore de capture.")
        return self._open(
            Place(folder.name, "folder", str(folder)),
            hands,
            "They are in this folder; I opened it.",
            "Elles sont dans ce dossier ; je l'ai ouvert.",
        )

    # --- power -------------------------------------------------------------------------------------------------------

    def _lock(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._pc.lock()
        return _Told("Locked.", "Verrouillé.")

    def _sleep(self, wish: Wish, _hands: Any, interface: Any, french: bool) -> _Told:
        if not wish.sure and not self._confirm(
            interface, french, "Put the computer to sleep?", "Mettre l'ordinateur en veille ?", "", "", lasting=False
        ):
            return _LEFT
        self._later(AFTER_ANSWER_S, self._pc.sleep)
        return _Told("Good night. The computer goes to sleep.", "Bonne nuit. L'ordinateur se met en veille.")

    def _until(self, at: tuple[int, int, bool], days: int = 0) -> float:
        """Return the seconds until the clock shows ``at``; "at 11" is whichever 11 comes first.

        Args:
            at: Hour, minute, and whether the hour is certain.
            days: How many days after today, if a day was said; else the next time that comes.
        """
        now = self._now()
        hour, minute, settled = at
        moments = [
            now.replace(hour=h % 24, minute=minute, second=0, microsecond=0) + dt.timedelta(days=day)
            for day in ((days,) if days else (0, 1))
            for h in ((hour,) if settled or hour > 12 else (hour, hour + 12))
        ]
        return min((moment - now).total_seconds() for moment in moments if moment > now)

    def _shut_down(self, wish: Wish, _hands: Any, interface: Any, french: bool) -> _Told:
        restart = wish.do == "restart"
        seconds = self._until(wish.at, wish.days) if wish.at is not None else wish.seconds
        when, quand = (f" {words}" for words in self._moment(seconds)) if seconds else ("", "")
        if not self._confirm(
            interface,
            french,
            f"{'Restart' if restart else 'Shut down'} the computer{when}?",
            f"{'Redémarrer' if restart else 'Éteindre'} l'ordinateur{quand} ?",
            "what is not saved can be lost",
            "ce qui n'est pas enregistré peut être perdu",
        ):
            return _LEFT
        self._pc.shut_down(round(seconds) if seconds else SHUTDOWN_S, restart=restart)
        undo = ("The shutdown is cancelled.", "L'arrêt est annulé.", self._pc.cancel_shutdown)
        if seconds:
            return _Told(
                f'The computer will {"restart" if restart else "shut down"}{when}. "Cancel the shutdown" stops it.',
                f"L'ordinateur va {'redémarrer' if restart else 's’éteindre'}{quand}. « Annule l'arrêt » l'en empêche.",
                undo=undo,
            )
        return _Told(
            f"{'Restarting' if restart else 'Shutting down'} in {SHUTDOWN_S} seconds. See you soon.",
            f"{'Redémarrage' if restart else 'Arrêt'} dans {SHUTDOWN_S} secondes. À bientôt.",
            undo=undo,
        )

    def _cancel_shutdown(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        if self._pc.cancel_shutdown():
            return _Told("The shutdown is cancelled.", "L'arrêt est annulé.", changed=True)
        return _Told("No shutdown was waiting.", "Aucun arrêt n'était prévu.")

    def _sign_out(self, _wish: Wish, _hands: Any, interface: Any, french: bool) -> _Told:
        if not self._confirm(
            interface,
            french,
            "Sign you out of Windows?",
            "Fermer ta session Windows ?",
            "all programs are closed",
            "tous les programmes seront fermés",
        ):
            return _LEFT
        self._later(AFTER_ANSWER_S, self._pc.sign_out)
        return _Told("Signing you out.", "Je ferme ta session.")

    def _stay_awake(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        chosen = self._until(wish.at, wish.days) if wish.at is not None else wish.seconds
        seconds = chosen or AWAKE_HOURS * 3600
        self._pc.keep_awake(seconds / 3600)
        at, quand = self._moment(seconds)
        return _Told(
            f"The screen stays on for {spoken_duration(seconds, False)}, until {at.removeprefix('at ')}.",
            f"L'écran reste allumé pendant {spoken_duration(seconds, True)}, jusqu'à {quand.removeprefix('à ')}.",
            undo=("The computer may rest again.", "L'ordinateur peut de nouveau se mettre en veille.",
                  lambda: self._pc.keep_awake(0)),
        )  # fmt: skip

    def _may_sleep(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._pc.keep_awake(0)
        return _Told("The computer may rest again.", "L'ordinateur peut de nouveau se mettre en veille.")

    # --- radios and network ------------------------------------------------------------------------------------------

    def _radio(self, wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        kind: RadioKind = "wifi" if wish.do.startswith("wifi") else "bluetooth"
        on = wish.do.endswith("_on")
        name, nom = ("Wi-Fi", "Le Wi-Fi") if kind == "wifi" else ("Bluetooth", "Le Bluetooth")
        before = self._pc.radio(kind)
        now = self._pc.set_radio(kind, on) if before is not None else None
        if now is None:
            return _Told(f"This computer has no {name} that I can switch.",
                         f"Cet ordinateur n'a pas de {name} que je puisse changer.")  # fmt: skip
        if now != on:
            still = ("on", "activé") if now else ("off", "coupé")
            return _Told(f"{name} is still {still[0]}; Windows did not let me switch it.",
                         f"{nom} est encore {still[1]} ; Windows ne m'a pas laissé le changer.", ok=False)  # fmt: skip
        if before == on:
            return _Told(
                f"{name} is already {'on' if on else 'off'}.", f"{nom} est déjà {'activé' if on else 'coupé'}."
            )
        return _Told(
            f"{name} is {'on' if on else 'off'}.",
            f"{nom} est {'activé' if on else 'coupé'}.",
            undo=(
                f"{name} is {'off' if on else 'on'} again.",
                f"{nom} est de nouveau {'coupé' if on else 'activé'}.",
                lambda: self._pc.set_radio(kind, not on) == (not on),
            ),
        )

    def _bluetooth_tell(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        on = self._pc.radio("bluetooth")
        if on is None:
            return _Told("This computer has no Bluetooth.", "Cet ordinateur n'a pas de Bluetooth.")
        return _Told(f"Bluetooth is {'on' if on else 'off'}.", f"Le Bluetooth est {'activé' if on else 'coupé'}.")

    def _network(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        net = self._pc.network()
        if not net.name:
            if self._pc.radio("wifi") is False:
                return _Told("No. The Wi-Fi is switched off.", "Non. Le Wi-Fi est coupé.")
            return _Told("No, this computer is not connected to a network.",
                         "Non, cet ordinateur n'est connecté à aucun réseau.")  # fmt: skip
        name = clean(net.name, 60)
        kind, sorte = ("the Wi-Fi network", "le réseau Wi-Fi") if net.wifi else ("the network", "le réseau")
        state = ("and it has internet", "et il a internet") if net.internet else ("but it has no internet",
                                                                                 "mais sans internet")  # fmt: skip
        return _Told(f"You are on {kind} {name}, {state[0]}.", f"Tu es sur {sorte} {name}, {state[1]}.")

    def _no_internet(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        """Look into "the internet isn't working": the radio first, then the network, then what lies behind it."""
        net = self._pc.network()
        name = clean(net.name, 60)
        if net.internet:
            return _Told(
                f"Windows reaches the internet through {name}. So it is probably the page or the program; try another "
                "page, or say why is my computer so slow.",
                f"Windows accède bien à internet par {name}. C'est donc sans doute la page ou le programme ; essaie "
                "une autre page.",
            )
        if name:
            return _Told(
                f"You are connected, but {name} has no internet. Switch the router off for ten seconds, or use another "
                "network.",
                f"Le PC est bien connecté, mais {name} n'a pas internet. Éteins la box dix secondes, ou prends "
                "un autre réseau.",
            )
        if self._pc.radio("wifi") is False and self._pc.set_radio("wifi", True):
            return _Told(
                "The Wi-Fi was switched off. It is on again; connecting takes a moment.",
                "Le Wi-Fi était coupé. Il est remis ; la connexion prend un instant.",
                changed=True,
            )
        return _Told("This computer is not connected to any network. Say show me the Wi-Fi networks to choose one.",
                     "Cet ordinateur n'est connecté à aucun réseau. Dis « montre les réseaux Wi-Fi » pour en choisir "
                     "un.")  # fmt: skip

    # --- facts -------------------------------------------------------------------------------------------------------

    def _battery(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        state = self._pc.battery()
        if state is None:
            return _Told("This computer has no battery.", "Cet ordinateur n'a pas de batterie.")
        if state.plugged_in:
            if state.percent >= 100:
                return _Told("It is full, and plugged in.", "Elle est pleine, et branchée.")
            return _Told(f"{state.percent} percent, and charging.", f"{state.percent} pour cent, en charge.")
        left = state.minutes_left * 60 if state.minutes_left else 0
        said = f"{state.percent} percent{f', about {spoken_duration(left, False)} left' if left else ''}."
        dit = f"{state.percent} pour cent{f', encore {spoken_duration(left, True)} environ' if left else ''}."
        if state.percent <= 20:
            return _Told(f"{said} Plug it in soon.", f"{dit} Branche-le bientôt.")
        return _Told(said, dit)

    def _disk(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        drives = self._pc.drives()
        if not drives:
            return _Told("Windows shows no drive.", "Windows ne montre aucun disque.", ok=False)
        said = [f"{d.name} has {_size(d.free)} free of {_size(d.total)}{_tight(d.free, d.total)[0]}." for d in drives]
        dit = [f"{d.name} a {_size(d.free, True)} libres sur {_size(d.total, True)}{_tight(d.free, d.total)[1]}."
               for d in drives]  # fmt: skip
        return _Told(" ".join(said[:2]), " ".join(dit[:2]), detail="\n".join(said[2:]))

    def _load(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        now = self._pc.load()
        busiest = [f"{_title(exe)} ({share} %)" for exe, share in now.busiest]
        largest = [f"{_title(exe)} ({_size(size)})" for exe, size in now.largest]
        worst = _title(now.largest[0][0]) if now.largest else ""
        said = f"The processor is {now.cpu_percent} percent busy and the memory {now.memory_percent} percent full."
        dit = f"Le processeur est occupé à {now.cpu_percent} pour cent et la mémoire à {now.memory_percent} pour cent."
        if now.cpu_percent < 60 and now.memory_percent < 80:
            said, dit = f"{said} That is not much.", f"{dit} Ce n'est pas beaucoup."
        if worst:
            works = f", {busiest[0].split(' (')[0]} works the most" if busiest else ""
            said = f"{said} {worst} uses the most memory{works}."
            dit = f"{dit} {worst} prend le plus de mémoire."
        return _Told(said, dit, detail=f"Memory: {', '.join(largest)}\nProcessor: {', '.join(busiest) or '-'}")

    def _address(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        address = self._pc.address()
        if not address:
            return _Told("This computer is in no network, so it has no address.",
                         "Cet ordinateur n'est sur aucun réseau, il n'a donc pas d'adresse.")  # fmt: skip
        return _Told(address, address, detail="In your own network. Web sites see the address of the router instead.")

    def _about(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        name, version = self._pc.about()
        memory = _size(self._pc.load().memory_total)
        opened = self._page(Page("about settings", "", ""), hands)
        more = (" I opened the page with the rest.", " J'ai ouvert la page avec le reste.") if opened.ok else ("", "")
        return _Told(f"{clean(name, 40)}, with {memory} of memory and {version}.{more[0]}",
                     f"{clean(name, 40)}, avec {_size(self._pc.load().memory_total, True)} de mémoire et {version}."
                     f"{more[1]}")  # fmt: skip

    def _version(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        version = f"{self._pc.about()[1]}."
        return _Told(version, version)

    def _uptime(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        since = self._pc.running_since()
        hours = int((self._now().replace(tzinfo=None) - since).total_seconds() // 3600)
        days, hours = divmod(max(hours, 0), 24)

        def length(french: bool) -> str:
            day, hour, joint = ("jour", "heure", " et ") if french else ("day", "hour", " and ")
            parts = [f"{n} {unit}{'' if n == 1 else 's'}" for n, unit in ((days, day), (hours, hour)) if n]
            return joint.join(parts) or ("moins d'une heure" if french else "less than an hour")

        # A quick start keeps the count running through a shutdown, so what is said is the last restart.
        day = f"{_WEEKDAYS[since.weekday()]} {since.day} {_MONTHS[since.month - 1]}"
        said = f"since {day} at {format_clock(since, False)}"
        dit = f"depuis {_JOURS[since.weekday()]} {since.day} {_MOIS[since.month - 1]} à {format_clock(since, True)}"
        return _Told(f"{length(False).capitalize()}, {said}.", f"{length(True).capitalize()}, {dit}.")

    def _camera_use(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        users = [clean(_title(name), 40) for name in self._pc.users_of("webcam")]
        if not users:
            return _Told("No program is using the camera.", "Aucun programme n'utilise la caméra.")
        names = ", ".join(users)
        return _Told(f"Yes, by {names}.", f"Oui : {names}.")

    # --- recycle bin, clipboard, windows -----------------------------------------------------------------------------

    def _bin(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        count, size = self._pc.rubbish()
        if not count:
            return _Told("The Recycle Bin is empty.", "La corbeille est vide.")
        self._page(PAGES["bin_restore"], hands)
        return _Told(f"The Recycle Bin holds {count} thing{'s' * (count > 1)}, {_size(size)}.",
                     f"La corbeille contient {count} élément{'s' * (count > 1)}, {_size(size, True)}.")  # fmt: skip

    def _empty_bin(self, _wish: Wish, _hands: Any, interface: Any, french: bool) -> _Told:
        count, size = self._pc.rubbish()
        if not count:
            return _Told("The Recycle Bin is already empty.", "La corbeille est déjà vide.")
        if not self._confirm(
            interface,
            french,
            f"Delete the {count} thing{'s' * (count > 1)} in the Recycle Bin for good, {_size(size)}?",
            f"Supprimer définitivement {count} élément{'s' * (count > 1)} de la corbeille, {_size(size, True)} ?",
            "this cannot be undone",
            "c'est irréversible",
        ):
            return _LEFT
        left, _ = self._pc.empty_rubbish()
        if left:
            return _Told(f"{left} things could not be deleted; a program may be using them.",
                         f"{left} éléments n'ont pas pu être supprimés ; un programme les utilise peut-être.",
                         ok=False)  # fmt: skip
        return _Told("The Recycle Bin is empty.", "La corbeille est vide.")

    def _free_space(self, _wish: Wish, hands: Any, _interface: Any, _french: bool) -> _Told:
        count, size = self._pc.rubbish()
        opened = self._page(Page("storage settings", "", ""), hands)
        if not opened.ok:
            return opened
        bin_said = f' The Recycle Bin holds {_size(size)}; say "empty the Recycle Bin".' if count else ""
        bin_dit = f" La corbeille contient {_size(size, True)} ; dis « vide la corbeille »." if count else ""
        return _Told(f"I opened the storage page; it shows what takes up space.{bin_said}",
                     f"J'ai ouvert la page du stockage ; on y voit ce qui prend de la place.{bin_dit}")  # fmt: skip

    def _clipboard(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        text = clean(self._pc.clipboard(), 400)
        if not text:
            return _Told("There is no text on the clipboard.", "Il n'y a pas de texte dans le presse-papiers.")
        if holds_secret(text) or holds_key(text):
            return _Told("It looks like a password or a key, so I do not read it out.",
                         "Ça ressemble à un mot de passe ou à une clé, je ne le lis donc pas.")  # fmt: skip
        return _Told(f"You copied: {text}", f"Tu as copié : {text}")

    def _clear_clipboard(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._pc.clear_clipboard()
        if self._pc.clipboard():
            return _Told("The clipboard could not be emptied.", "Le presse-papiers n'a pas pu être vidé.", ok=False)
        return _Told("The clipboard is empty.", "Le presse-papiers est vide.")

    def _show_desktop(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._pc.minimize_all()
        undo = ("Your windows are back.", "Tes fenêtres sont revenues.", self._pc.restore_all)
        return _Told("Here is the desktop.", "Voici le bureau.", undo=undo)

    def _windows_back(self, _wish: Wish, _hands: Any, _interface: Any, _french: bool) -> _Told:
        self._pc.restore_all()
        return _Told("Your windows are back.", "Tes fenêtres sont revenues.")

    # --- shared ------------------------------------------------------------------------------------------------------

    def _page(self, page: Page, hands: Any) -> _Told:
        return self._open(Place(page.target, "place", page.target), hands, page.said, page.dit)

    def _open(self, place: Place, hands: Any, said: str, dit: str) -> _Told:
        outcome: Outcome = hands.open_place(place, named=True)
        if outcome.status in {"ok", "unverified"}:
            return _Told(said, dit)
        text = outcome.limit or outcome.text
        return _Told(f"{text[:1].upper()}{text[1:].rstrip('.')}.", f"Ça n'a pas marché : {text.rstrip('.')}.", ok=False)

    @staticmethod
    def _confirm(
        interface: Any, french: bool, question: str, demande: str, why: str, raison: str, *, lasting: bool = True
    ) -> bool:
        return bool(
            interface.confirm(
                Question(demande if french else question, raison if french else why, False, lasting=lasting)
            )
        )


_LEFT = _Told("Okay, I left it as it is.", "D'accord, je n'ai rien changé.")
_NO_BRIGHTNESS = _Told(
    "The brightness of this screen cannot be changed from here; use the buttons on the screen.",
    "La luminosité de cet écran ne se change pas d'ici ; utilise les boutons de l'écran.",
    ok=False,
)


def _talk(wish: Wish) -> _Told:
    """Answer what is only talk, or a game of chance."""
    if wish.do == "help":
        return _Told("Tell me what you want in your own words. Some examples are on the bar.",
                     "Dis-moi ce que tu veux avec tes mots. Quelques exemples sont affichés.",
                     detail=_EXEMPLES if wish.french else _EXAMPLES)  # fmt: skip
    if wish.do == "joke":
        return _Told(secrets.choice(_JOKES), secrets.choice(_BLAGUES))
    if wish.do == "coin":
        heads = secrets.randbelow(2)
        return _Told("Heads." if heads else "Tails.", "Pile." if heads else "Face.")
    if wish.do == "dice":
        number = str(secrets.randbelow(6) + 1)
        return _Told(f"{number}.", f"{number}.")
    if wish.do == "number":
        low, high = wish.span or (1, 100)
        number = f"{low + secrets.randbelow(high - low + 1)}."
        return _Told(number, number)
    return {
        "there": _Told("Yes, I'm here.", "Oui, je suis là."),
        "thanks": _Told("You're welcome.", "Avec plaisir."),
        "hello": _Told("Hello! What can I do for you?", "Bonjour ! Que puis-je faire pour toi ?"),
        "how_are_you": _Told("All good, thanks. What can I do for you?", "Ça va, merci. Que puis-je faire pour toi ?"),
    }[wish.do]


def _call(wish: Wish) -> Call:
    """Return the step for the log; what was said is not in it, only the action and its number."""
    args: dict[str, Any] = {"do": wish.do}
    if wish.number is not None:
        args["value"] = wish.number
    return Call("system", args)


def _moved(level: int, wish: Wish, what: str, *, up: bool) -> int:
    """Return the level that ``wish`` asks for, from 0 to 100."""
    if wish.do in {"volume_set", "brightness_set"}:
        return min(max(wish.number or 0, 0), 100)
    step = wish.number if wish.number is not None else _STEPS[what][wish.size]
    if up:
        return min(level + step, 100)
    # Asking for less several times makes it very quiet or dim, but nothing vanishes without being asked to.
    if wish.number is None and level - step < step:
        return max(min(level, 1), level // 2)
    return max(level - step, 0)


def _named(name: str, apps: Sequence[AppLevel]) -> AppLevel | None:
    """Return the program in the volume mixer that ``name`` means, also when it was misheard."""
    rated = [(closeness(_title(app.exe), name, frozenset()), app) for app in apps]
    best = max(rated, key=lambda pair: pair[0], default=None)
    return best[1] if best is not None and best[0] >= _SAME_NAME else None


# Programs whose file name says nothing, or says it badly.
_TITLES = {"msedge": "Edge", "chrome": "Chrome", "firefox": "Firefox", "ms-teams": "Teams", "explorer": "File Explorer",
           "vlc": "VLC", "winword": "Word", "powerpnt": "PowerPoint", "wmplayer": "Media Player",
           "msedgewebview2": "a web view", "microsoft.media.player": "Media Player"}  # fmt: skip


def _title(exe: str) -> str:
    """Return a program's file name as people say it."""
    name = clean(exe, 60)
    name = name[:-4] if name.casefold().endswith(".exe") else name
    return _TITLES.get(name.casefold(), name[:1].upper() + name[1:])


def _song(track: Track, by: str) -> str:
    title, artist = clean(track.title, 80), clean(track.artist, 60)
    return f"{title} {by} {artist}" if artist else title


def _media_words(do: str, track: Track, wish: Wish) -> tuple[str, str]:
    """Return what to say after a command to the player."""
    title = track.title.strip()
    if do in {"next", "previous"}:
        word, mot = ("Next", "Suivant") if do == "next" else ("Back to", "Retour à")
        joint = ": " if do == "next" else " "
        if not title:
            return ("Next.", "Suivant.") if do == "next" else ("Previous.", "Précédent.")
        return f"{word}{joint}{_song(track, 'by')}.", f"{mot}{' : ' if do == 'next' else ' '}{_song(track, 'de')}."
    if do == "play":
        if not title:
            return "Playing.", "Lecture."
        return f"Playing {_song(track, 'by')}.", f"Lecture de {_song(track, 'de')}."
    if do in {"shuffle", "repeat"}:
        name, nom = ("Shuffle", "La lecture aléatoire") if do == "shuffle" else ("Repeat", "La répétition")
        return f"{name} is {'off' if wish.off else 'on'}.", f"{nom} est {'désactivée' if wish.off else 'activée'}."
    if do == "seek":
        length = abs(wish.seconds or 0)
        ahead = (wish.seconds or 0) > 0
        return (f"{'Ahead' if ahead else 'Back'} {spoken_duration(length, False)}.",
                f"{spoken_duration(length, True)} en {'avant' if ahead else 'arrière'}.")  # fmt: skip
    return {"pause": ("Paused.", "En pause."), "restart": ("From the start.", "Depuis le début.")}[do]


def _size(count: int, french: bool = False) -> str:
    """Write a number of bytes as File Explorer does."""
    units = ("o", "Ko", "Mo", "Go", "To") if french else ("bytes", "KB", "MB", "GB", "TB")
    value, step = float(count), 0
    while value >= 1000 and step < 4:
        value, step = value / 1024, step + 1
    text = f"{value:.1f}" if value < 10 and step and round(value, 1) != round(value) else f"{value:,.0f}"
    return f"{text.replace('.', ',') if french else text} {units[step]}"


def _tight(free: int, total: int) -> tuple[str, str]:
    return (", so it is nearly full", " ; il est presque plein") if total and free / total < 0.05 else ("", "")
