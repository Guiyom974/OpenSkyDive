"""A pretend computer for tests: it has a volume, a screen, a player and so on, and nothing of it is real."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.machine import Battery, Load, MachineError, Network, Space
from openskydive.mixer import AppLevel, Level
from openskydive.newfolder import problem
from openskydive.places import Place
from openskydive.playing import Answer, Track

SONG = Track("Slow River", "The Paper Boats", True, "spotify", 65.0)


@dataclass
class PretendPC:
    """Stands in for :class:`openskydive.machine.Machine`; ``did`` lists what cannot be seen in its state."""

    speakers: Level = Level(40, False)
    microphone: Level = Level(80, False)
    apps: dict[str, int] = field(default_factory=lambda: {"spotify.exe": 100, "chrome.exe": 70})
    song: Track | None = SONG
    bright: int | None = 60
    dark: bool = False
    power: Battery | None = Battery(41, False, 130)
    radios: dict[str, bool | None] = field(default_factory=lambda: {"wifi": True, "bluetooth": True})
    net: Network = Network("Harbour", True, True)
    bin: tuple[int, int] = (12, 340 * 2**20)
    clip: str = "lunch at noon"
    awake: float = 0.0
    shutting: tuple[int, bool] | None = None
    broken: str = ""
    pictures: Path = Path("C:/U/Pictures/Screenshots")
    camera_users: tuple[str, ...] = ()
    did: list[str] = field(default_factory=list)
    folders: list[tuple[str, str]] = field(default_factory=list)

    def _check(self, what: str) -> None:
        if self.broken == what:
            raise MachineError(f"Windows does not answer about the {what}")

    def level(self, side: str = "speakers") -> Level:
        self._check("sound")
        return self.speakers if side == "speakers" else self.microphone

    def set_level(self, percent: int, side: str = "speakers") -> Level:
        assert 0 <= percent <= 100
        if side == "speakers":
            self.speakers = replace(self.speakers, percent=percent)
        return self.level(side)

    def set_muted(self, muted: bool, side: str = "speakers") -> Level:
        now = replace(self.level(side), muted=muted)
        if side == "speakers":
            self.speakers = now
        else:
            self.microphone = now
        return now

    def app_levels(self) -> list[AppLevel]:
        return [AppLevel(exe, percent) for exe, percent in self.apps.items()]

    def set_app_level(self, exe: str, percent: int) -> int | None:
        if exe not in self.apps:
            return None
        self.apps[exe] = percent
        return percent

    def track(self) -> Track | None:
        return self.song

    def media(self, do: str, value: float = 0.0, player: str = "") -> Answer | None:
        if self.song is None:
            return None
        self.did.append(f"{do} {value:g}" if value else do)
        if do in {"play", "pause"}:
            self.song = replace(self.song, playing=do == "play")
        elif do == "next":
            self.song = replace(self.song, title="Second Wind")
        return Answer(self.song, True)

    def brightness(self) -> int | None:
        return self.bright

    def set_brightness(self, percent: int) -> int | None:
        assert 0 <= percent <= 100
        if self.bright is not None:
            self.bright = percent
        return self.bright

    def folder(self, name: str) -> Path | None:
        return Path("C:/U") / name

    def new_folder(self, parent: Path, name: str) -> Path:
        if problem(name):
            raise MachineError(problem(name))
        if (parent.name, name) in self.folders:
            raise FileExistsError(name)
        self.folders.append((parent.name, name))
        return parent / name

    def remove_empty_folder(self, path: Path) -> None:
        self.folders.remove((path.parent.name, path.name))

    def is_dark(self) -> bool:
        return self.dark

    def set_dark(self, dark: bool) -> bool:
        self.dark = dark
        return dark

    def screen_off(self) -> None:
        self.did.append("screen off")

    def screenshot(self, window: int = 0) -> Path:
        self.did.append(f"screenshot {window}" if window else "screenshot")
        return self.pictures / "Screenshot 1.png"

    def screenshots(self) -> Path:
        return self.pictures

    def battery(self) -> Battery | None:
        return self.power

    def lock(self) -> None:
        self.did.append("lock")

    def sleep(self) -> None:
        self.did.append("sleep")

    def shut_down(self, seconds: int, *, restart: bool = False) -> None:
        if self.shutting:
            raise MachineError("Windows did not accept it; perhaps a shutdown is already waiting")
        self.shutting = seconds, restart

    def cancel_shutdown(self) -> bool:
        waiting, self.shutting = self.shutting, None
        return waiting is not None

    def sign_out(self) -> None:
        self.did.append("sign out")

    def keep_awake(self, hours: float) -> None:
        self.awake = hours

    def radio(self, kind: str) -> bool | None:
        return self.radios[kind]

    def set_radio(self, kind: str, on: bool) -> bool | None:
        if self.radios[kind] is not None:
            self.radios[kind] = on
        return self.radios[kind]

    def network(self) -> Network:
        return self.net

    def address(self) -> str:
        return "192.0.2.7" if self.net.name else ""

    def drives(self) -> list[Space]:
        return [Space("C:", 120 * 2**30, 931 * 2**30), Space("D:", 90 * 2**30, 465 * 2**30)]

    def load(self) -> Load:
        return Load(39, 65, 64 * 2**30, (("render.exe", 20),), (("browser.exe", 7 * 2**30), ("render.exe", 3 * 2**30)))

    def running_since(self) -> dt.datetime:
        return dt.datetime(2026, 12, 27, 7, 0)

    def about(self) -> tuple[str, str]:
        return "DESK-1", "Windows 11 (10.0.26100)"

    def users_of(self, _device: str) -> tuple[str, ...]:
        return self.camera_users

    def rubbish(self) -> tuple[int, int]:
        return self.bin

    def empty_rubbish(self) -> tuple[int, int]:
        self.bin = 0, 0
        return self.bin

    def minimize_all(self) -> None:
        self.did.append("minimize all")

    def restore_all(self) -> None:
        self.did.append("restore all")

    def clipboard(self) -> str:
        return self.clip

    def clear_clipboard(self) -> None:
        self.clip = ""


@dataclass
class Screen:
    """Stands in for the desktop and the bar: records what is opened and asked, and answers ``yes``."""

    yes: bool = True
    opened: list[str] = field(default_factory=list)
    asked: list[Question] = field(default_factory=list)

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        assert named
        self.opened.append(place.target)
        return Outcome("ok", f"{place.name} opened", effect=EffectStatus.VERIFIED)

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self.yes

    def _nothing(self, *_args: object, **_kwargs: object) -> None:
        """Take what the bar would only show."""

    highlight = waiting = resumed = annotate = clear_annotations = show_numbers = point = _nothing


@dataclass
class Later:
    """Stands in for the timer: keeps what is due later until ``pass_time`` is called."""

    waiting: list[tuple[float, Callable[[], None]]] = field(default_factory=list)

    def __call__(self, seconds: float, work: Callable[[], None]) -> Callable[[], None]:
        item = (seconds, work)
        self.waiting.append(item)
        return lambda: self.waiting.remove(item) if item in self.waiting else None

    def pass_time(self) -> None:
        waiting, self.waiting = self.waiting, []
        for _seconds, work in waiting:
            work()


def anything(*_args: Any, **_kwargs: Any) -> None:
    """Take whatever is given and do nothing."""
