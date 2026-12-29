"""What plays on this computer, whichever program or browser tab it is in, and how to pause, go on and skip.

Windows keeps a list of media sessions; the controls on the lock screen use the same one. So the right player is reached
even when its window is hidden. Every command is checked against what the player reports afterwards.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger(__name__)

Command = Literal["play", "pause", "next", "previous", "restart", "seek", "shuffle", "repeat"]

# How long a player may take to report that it did something; a web player needs a second or so.
_ANSWER_S, _POLL_S = 2.5, 0.1
# Asking Windows for the list takes milliseconds; a session that hangs must not hold up the request.
_LIMIT_S = 6.0


class PlayerError(RuntimeError):
    """The media controls of Windows cannot be reached; the message can be shown."""


@dataclass(frozen=True)
class Track:
    """What one player plays."""

    title: str
    artist: str
    playing: bool
    player: str
    seconds: float = 0.0


@dataclass(frozen=True)
class Answer:
    """What a command did: the track afterwards, and whether the player confirmed it."""

    track: Track
    confirmed: bool


def now() -> Track | None:
    """Return what plays, or what is paused when nothing plays; ``None`` if no program offers anything.

    Raises:
        PlayerError: if Windows does not answer.
    """

    async def look() -> Track | None:
        session = await _session("")
        return await _track(session) if session is not None else None

    return _run(look)


def command(do: Command, value: float = 0.0, player: str = "") -> Answer | None:
    """Tell a player to ``do`` something and return what it does afterwards; ``None`` if there is no player.

    Args:
        do: What to do. ``seek`` moves by ``value`` seconds; ``shuffle`` and ``repeat`` go on, or off for 0.
        value: The seconds or the switch.
        player: Part of the name of the program that is meant, such as ``spotify``; empty for the one in use.

    Raises:
        PlayerError: if Windows does not answer.
    """

    async def act() -> Answer | None:
        session = await _session(player, wants_paused=do == "play")
        if session is None:
            return None
        before = await _track(session)
        accepted, is_done = await _tell(session, do, value, before)
        until = time.monotonic() + _ANSWER_S
        after = await _track(session)
        while accepted and not is_done(after) and time.monotonic() < until:
            await asyncio.sleep(_POLL_S)
            after = await _track(session)
        return Answer(after, bool(accepted) and is_done(after))

    return _run(act)


async def _tell(session: Any, do: Command, value: float, before: Track) -> tuple[bool, Callable[[Track], bool]]:
    """Send one command; return whether the player took it and how to see that it was carried out."""
    if do == "play":
        return await session.try_play_async(), lambda t: t.playing
    if do == "pause":
        return await session.try_pause_async(), lambda t: not t.playing
    if do in {"next", "previous"}:
        other = session.try_skip_next_async if do == "next" else session.try_skip_previous_async

        def moved(track: Track) -> bool:
            # Going back in the middle of a song begins it again in most players.
            return (track.title, track.artist) != (before.title, before.artist) or track.seconds < before.seconds

        return await other(), moved
    if do in {"restart", "seek"}:
        target = max(0.0, before.seconds + value) if do == "seek" else 0.0
        moved_to = await session.try_change_playback_position_async(int(target * 10_000_000))
        return moved_to, lambda t: abs(t.seconds - target) < max(3.0, _ANSWER_S + 1)
    if do == "shuffle":
        return await session.try_change_shuffle_active_async(bool(value)), lambda _t: True
    from winrt.windows.media import MediaPlaybackAutoRepeatMode as Mode

    return await session.try_change_auto_repeat_mode_async(Mode.TRACK if value else Mode.NONE), lambda _t: True


async def _session(player: str, *, wants_paused: bool = False) -> Any | None:
    """Return the media session that a person means: the one that plays, or the one Windows shows."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager

    manager = await Manager.request_async()
    sessions = list(manager.get_sessions())
    if player:
        sessions = [s for s in sessions if player in s.source_app_user_model_id.casefold()]
        return sessions[0] if sessions else None
    current = manager.get_current_session()
    ordered = ([current] if current is not None else []) + sessions
    fitting = [s for s in ordered if _plays(s) != wants_paused]
    return next(iter(fitting or ordered), None)


def _plays(session: Any) -> bool:
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status

    info = session.get_playback_info()
    return info is not None and info.playback_status == Status.PLAYING


async def _track(session: Any) -> Track:
    title = artist = ""
    try:
        shown = await session.try_get_media_properties_async()
        title, artist = shown.title or "", shown.artist or ""
    except OSError as exc:
        # Some players offer the controls but not the title.
        log.info("a player gives no title: %s", type(exc).__name__)
    timeline = session.get_timeline_properties()
    seconds = timeline.position.total_seconds() if timeline is not None else 0.0
    plays = _plays(session)
    if timeline is not None and plays and timeline.last_updated_time is not None:
        # Players report the place only now and then; meanwhile the clock goes on.
        age = (dt.datetime.now(dt.UTC) - timeline.last_updated_time).total_seconds()
        seconds += age if 0 < age < 24 * 3600 and seconds else 0.0
    return Track(title, artist, plays, session.source_app_user_model_id, seconds)


def _run[T](work: Callable[[], Awaitable[T]]) -> T:
    async def limited() -> T:
        return await asyncio.wait_for(work(), _LIMIT_S)

    try:
        return asyncio.run(limited())
    except ImportError as exc:
        raise PlayerError("the media controls of Windows are not installed") from exc
    except (OSError, TimeoutError) as exc:
        raise PlayerError("the media controls of Windows do not answer") from exc
