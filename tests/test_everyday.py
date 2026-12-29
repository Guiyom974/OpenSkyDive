"""Everyday requests are carried out on the spot, checked, answered in the right language, and can be taken back."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from openskydive import shell
from openskydive.agent import Result, Step
from openskydive.everyday import PAGES, Everyday
from openskydive.machine import Battery, Network
from openskydive.mixer import Level
from pretend_pc import Later, PretendPC, Screen

NOW = dt.datetime(2026, 12, 29, 21, 15, tzinfo=dt.timezone(dt.timedelta(hours=1)))


class Room:
    """The feature under test with its pretend surroundings."""

    def __init__(self) -> None:
        self.pc, self.screen, self.later, self.seconds = PretendPC(), Screen(), Later(), 0.0
        self.steps: list[Step] = []
        self.everyday = Everyday(
            self.pc,  # type: ignore[arg-type]
            clock=lambda: self.seconds,
            now=lambda: NOW,
            later=self.later,
            window=lambda: 77,
            is_app=lambda name: "Winamp" if name == "winamp" else "",
        )

    def ask(self, said: str, *, french: bool = False) -> Result | None:
        return self.everyday.handle((said,), self.screen, self.screen, self.steps.append, french=french)  # type: ignore[arg-type]

    def say(self, said: str) -> str:
        result = self.ask(said)
        assert result is not None, f"{said!r} is not understood"
        return result.message


@pytest.fixture
def room() -> Room:
    return Room()


# --- sound -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "percent", "told"),
    [
        ("turn it down", 30, "Volume 30 percent."),
        ("turn it down a bit", 35, "Volume 35 percent."),
        ("a lot louder", 65, "Volume 65 percent."),
        ("volume up by 15", 55, "Volume 55 percent."),
        ("set the volume to 10", 10, "Volume 10 percent."),
        ("full volume", 100, "Volume 100 percent."),
        ("baisse un peu le son", 35, "Volume à 35 pour cent."),
        ("mets le son à fond", 100, "Volume à 100 pour cent."),
    ],
)
def test_the_volume(room: Room, said: str, percent: int, told: str) -> None:
    assert room.say(said) == told
    assert room.pc.speakers.percent == percent


def test_quieter_never_turns_a_low_volume_silent(room: Room) -> None:
    room.pc.speakers = Level(8, False)
    for _ in range(6):
        room.say("quieter")
    assert room.pc.speakers.percent >= 1


def test_the_volume_stays_between_nothing_and_full(room: Room) -> None:
    room.pc.speakers = Level(95, False)
    room.say("much louder")
    assert room.pc.speakers.percent == 100
    assert room.say("louder") == "The volume is already at 100 percent."


def test_louder_also_unmutes(room: Room) -> None:
    room.pc.speakers = Level(40, True)
    room.say("louder")
    assert room.pc.speakers == Level(50, False)


def test_mute_and_unmute(room: Room) -> None:
    assert room.say("shut the sound off") == "Muted."
    assert room.pc.speakers.muted
    assert room.say("remets le son") == "Le son est remis, à 40 pour cent."
    assert not room.pc.speakers.muted


def test_unmuting_at_zero_makes_it_audible(room: Room) -> None:
    room.pc.speakers = Level(0, True)
    room.say("unmute")
    assert not room.pc.speakers.muted and room.pc.speakers.percent >= 20


@pytest.mark.parametrize(
    ("before", "told"),
    [
        (Level(40, True), "The sound was muted. It is on now, at 40 percent."),
        (Level(3, False), "The volume was only 3 percent. It is at 30 percent now."),
    ],
)
def test_no_sound_is_repaired(room: Room, before: Level, told: str) -> None:
    room.pc.speakers = before
    assert room.say("I can't hear anything") == told


def test_no_sound_with_a_fine_volume_leads_to_the_output_page(room: Room) -> None:
    assert "40 percent" in room.say("there's no sound")
    assert room.screen.opened == [PAGES["sound_output"].target]


def test_one_program_gets_quieter_and_the_rest_stays(room: Room) -> None:
    assert room.say("turn down Spotify but not the call") == "Spotify is at 75 percent."
    assert room.pc.apps == {"spotify.exe": 75, "chrome.exe": 70}
    assert room.pc.speakers.percent == 40


def test_a_misheard_program_is_still_found(room: Room) -> None:
    room.say("mute krome")
    assert room.pc.apps["chrome.exe"] == 0


def test_a_program_that_plays_nothing_is_said_so(room: Room) -> None:
    assert room.say("turn down winamp") == "Winamp plays no sound at the moment."


def test_another_thing_to_turn_down_is_left_to_the_planner(room: Room) -> None:
    assert room.ask("turn down the invitation") is None
    assert room.pc.speakers.percent == 40


def test_the_microphone(room: Room) -> None:
    assert "cannot hear you" in room.say("mute my microphone")
    assert room.pc.microphone.muted
    assert room.say("unmute my mic") == "The microphone is on."


# --- media -----------------------------------------------------------------------------------------------------------


def test_media(room: Room) -> None:
    assert room.say("stop the music") == "Paused."
    assert room.say("resume the music") == "Playing Slow River by The Paper Boats."
    assert room.say("skip this song") == "Next: Second Wind by The Paper Boats."
    room.say("skip ahead 30 seconds")
    room.say("go back 10 seconds")
    assert room.pc.did == ["pause", "play", "next", "seek 30", "seek -10"]


def test_what_plays(room: Room) -> None:
    assert room.say("what's this song") == "Slow River by The Paper Boats, in Spotify."
    room.pc.song = None
    assert room.say("what's this song") == "Nothing is playing that I can see."


def test_a_bare_word_is_for_the_player(room: Room) -> None:
    assert room.say("pause") == "Paused."
    room.pc.song = None
    assert room.say("pause") == "Nothing is playing."
    assert room.say("stop the music") == "Nothing is playing."
    # The planner can start a player; this module cannot.
    assert room.ask("play some music") is None


def test_the_music_stops_later(room: Room) -> None:
    assert room.say("stop the music in 20 minutes") == "I will pause it in 20 minutes, at 9:35 pm."
    assert room.pc.did == []
    assert room.later.waiting[0][0] == 1200
    room.later.pass_time()
    assert room.pc.did == ["pause"]


def test_stopping_later_can_be_taken_back(room: Room) -> None:
    room.say("stop the music in 20 minutes")
    room.say("undo that")
    assert room.later.waiting == []


# --- the screen ------------------------------------------------------------------------------------------------------


def test_brightness(room: Room) -> None:
    assert room.say("the screen is too bright") == "Brightness 45 percent."
    assert room.say("luminosité à 80") == "Luminosité à 80 pour cent."
    assert room.pc.bright == 80


def test_a_screen_without_brightness_control(room: Room) -> None:
    room.pc.bright = None
    assert "cannot be changed from here" in room.say("dim the screen")


def test_dark_mode(room: Room) -> None:
    assert room.say("turn on dark mode") == "Dark mode is on."
    assert room.say("dark mode") == "Dark mode is already on."
    assert room.say("remets le mode clair") == "Le mode clair est activé."


def test_the_screen_goes_off_after_the_answer(room: Room) -> None:
    room.say("turn the screen off")
    assert room.pc.did == []
    room.later.pass_time()
    assert room.pc.did == ["screen off"]


# --- power -----------------------------------------------------------------------------------------------------------


def test_locking_needs_no_question(room: Room) -> None:
    assert room.say("lock it") == "Locked."
    assert (room.pc.did, room.screen.asked) == (["lock"], [])


@pytest.mark.parametrize(
    ("said", "seconds", "restart"),
    [("shut down the computer", 10, False), ("restart the pc", 10, True), ("shut down in an hour", 3600, False),
     ("éteins le PC à 23 heures", 6300, False), ("turn off at 11 tonight", 6300, False),
     ("shut down at 7", 35100, False)],
)  # fmt: skip
def test_shutting_down_asks_first(room: Room, said: str, seconds: int, restart: bool) -> None:
    room.say(said)
    assert room.pc.shutting == (seconds, restart)
    assert len(room.screen.asked) == 1 and room.screen.asked[0].lasting, "unsaved work can be lost"


def test_a_no_to_the_question_changes_nothing(room: Room) -> None:
    room.screen.yes = False
    for said in ("shut down", "restart the computer", "sign me out", "empty the recycle bin"):
        assert room.say(said) == "Okay, I left it as it is."
    assert room.pc.shutting is None and room.pc.bin[0] == 12 and room.pc.did == []


def test_a_shutdown_is_cancelled(room: Room) -> None:
    room.say("shut down in an hour")
    assert room.say("no wait, don't turn it off") == "The shutdown is cancelled."
    assert room.pc.shutting is None
    assert room.say("cancel the shutdown") == "No shutdown was waiting."


def test_undo_also_cancels_a_shutdown(room: Room) -> None:
    room.say("shut down in an hour")
    room.say("undo that")
    assert room.pc.shutting is None


def test_a_second_shutdown_is_refused_honestly(room: Room) -> None:
    room.say("shut down in an hour")
    result = room.ask("shut down in 2 hours")
    assert result is not None and result.end == "fail" and "already waiting" in result.message


def test_bare_sleep_is_asked_about(room: Room) -> None:
    room.screen.yes = False
    room.say("sleep")
    assert len(room.screen.asked) == 1
    room.say("put the computer to sleep")
    assert len(room.screen.asked) == 1, "with the computer named it is clear"
    room.later.pass_time()
    assert room.pc.did == ["sleep"]


def test_staying_awake(room: Room) -> None:
    assert room.say("keep the screen on for 2 hours") == "The screen stays on for 2 hours, until 11:15 pm."
    assert room.pc.awake == 2
    room.say("you can sleep again")
    assert room.pc.awake == 0


# --- radios and network ----------------------------------------------------------------------------------------------


def test_radios(room: Room) -> None:
    assert room.say("turn the wifi off") == "Wi-Fi is off."
    assert room.say("bluetooth off") == "Bluetooth is off."
    assert room.pc.radios == {"wifi": False, "bluetooth": False}
    assert room.say("rallume le wifi") == "Le Wi-Fi est activé."


def test_a_radio_that_does_not_obey(room: Room, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(room.pc, "set_radio", lambda _kind, _on: True)
    result = room.ask("wifi off")
    assert result is not None and result.end == "fail"
    assert "still on" in result.message


def test_a_computer_without_that_radio(room: Room) -> None:
    room.pc.radios["bluetooth"] = None
    assert room.say("turn on bluetooth") == "This computer has no Bluetooth that I can switch."


def test_network(room: Room) -> None:
    assert room.say("which wifi am I on") == "You are on the Wi-Fi network Harbour, and it has internet."
    room.pc.net = Network()
    assert room.say("am I connected") == "No, this computer is not connected to a network."


def test_internet_trouble_is_looked_into(room: Room) -> None:
    assert room.say("the internet isn't working").startswith("Windows reaches the internet through Harbour.")
    room.pc.net = Network("Harbour", True, False)
    assert "Harbour has no internet" in room.say("the internet isn't working")
    room.pc.net, room.pc.radios["wifi"] = Network(), False
    told = room.say("the internet isn't working")
    assert told == "The Wi-Fi was switched off. It is on again; connecting takes a moment."
    assert room.pc.radios["wifi"]


# --- what the computer says about itself -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "told"),
    [
        ("how much battery do I have left", "41 percent, about 2 hours 10 minutes left."),
        ("il me reste combien de batterie", "41 pour cent, encore 2 heures 10 minutes environ."),
        ("how much space is left on my disk", "C: has 120 GB free of 931 GB. D: has 90 GB free of 465 GB."),
        ("what's my IP address", "192.0.2.7"),
        ("which version of windows do I have", "Windows 11 (10.0.26100)."),
        ("how long has the pc been on", "2 days and 14 hours, since Sunday 27 December at 7 am."),
        ("what's in the trash", "The Recycle Bin holds 12 things, 340 MB."),
        ("is something using my camera", "No program is using the camera."),
    ],
)
def test_facts(room: Room, said: str, told: str) -> None:
    assert room.say(said) == told


def test_a_nearly_empty_battery(room: Room) -> None:
    room.pc.power = Battery(9, False, 12)
    assert "Plug it in" in room.say("battery")
    room.pc.power = Battery(80, True)
    assert room.say("battery") == "80 percent, and charging."
    room.pc.power = None
    assert room.say("battery") == "This computer has no battery."


def test_what_slows_it_down(room: Room) -> None:
    told = room.say("why is my computer so slow")
    assert "39 percent" in told and "65 percent" in told and "Browser" in told


# --- clipboard, recycle bin, windows ---------------------------------------------------------------------------------


def test_the_clipboard(room: Room) -> None:
    assert room.say("what's on my clipboard") == "You copied: lunch at noon"
    room.pc.clip = "password: Tr0ub4dor&3"
    assert "lunch" not in room.say("read what I copied")
    assert "Tr0ub4dor" not in room.say("read what I copied")
    assert room.say("clear my clipboard") == "The clipboard is empty."
    assert room.pc.clip == ""


def test_the_recycle_bin_is_emptied_only_after_a_yes(room: Room) -> None:
    assert room.say("empty the trash") == "The Recycle Bin is empty."
    question = room.screen.asked[0]
    assert "12" in question.text and question.lasting
    assert room.say("empty the trash") == "The Recycle Bin is already empty."
    assert len(room.screen.asked) == 1


def test_the_desktop_and_back(room: Room) -> None:
    room.say("show the desktop")
    room.say("undo that")
    assert room.pc.did == ["minimize all", "restore all"]


def test_screenshots(room: Room, tmp_path: Path) -> None:
    result = room.ask("take a screenshot")
    assert result is not None and result.message == "Screenshot saved in your Screenshots folder."
    assert "Screenshot 1.png" in result.detail
    room.say("take a screenshot of this window")
    assert room.pc.did == ["screenshot", "screenshot 77"]
    room.pc.pictures = tmp_path
    assert room.say("show me my last screenshot") == "There are no screenshots yet."
    (tmp_path / "a.png").write_bytes(b"x")
    room.say("show me my last screenshot")
    assert room.screen.opened == [str(tmp_path / "a.png")]


# --- pages, talk, and how it behaves ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "said", ["turn on night light", "active le mode avion", "turn on do not disturb", "change my wallpaper"]
)
def test_what_only_the_person_can_switch_is_said_so(room: Room, said: str) -> None:
    told = room.say(said)
    assert len(room.screen.opened) == 1
    assert "opened" in told or "ouvert" in told
    assert not told.startswith(("Done", "Night light is on"))


def test_every_page_has_a_fixed_address() -> None:
    for page in PAGES.values():
        assert shell.address_of(page.target).startswith(
            ("ms-settings:", "ms-screenclip:", "ms-availablenetworks:", "shell:")
        )


def test_talk(room: Room) -> None:
    assert room.say("thanks") == "You're welcome."
    assert room.say("bonjour").startswith("Bonjour")
    assert room.say("flip a coin") in {"Heads.", "Tails."}
    assert 1 <= int(room.say("pick a number between 1 and 100").strip(".")) <= 100
    help_text = room.ask("what can you do")
    assert help_text is not None and "volume" in help_text.detail


def test_sums_are_answered_here_too(room: Room) -> None:
    assert room.say("what's 48 times 17") == "That is 816."


def test_two_things_at_once(room: Room) -> None:
    assert room.say("mute the sound and lock the pc") == "Muted. Locked."
    assert room.pc.speakers.muted and room.pc.did == ["lock"]
    assert [step.number for step in room.steps] == [1, 2]


def test_when_the_first_of_two_fails_the_second_is_left(room: Room) -> None:
    room.pc.broken = "sound"
    result = room.ask("mute the sound and lock the pc")
    assert result is not None and result.end == "fail"
    assert room.pc.did == []


def test_more_and_less_follow_what_was_done(room: Room) -> None:
    room.say("turn it down")
    room.say("a bit more")
    assert room.pc.speakers.percent == 25
    room.say("no, less than that")
    assert room.pc.speakers.percent == 30
    room.say("dim the screen")
    room.say("turn it up a bit")
    assert (room.pc.bright, room.pc.speakers.percent) == (50, 30), '"it" is the screen now'


def test_more_means_something_else_when_nothing_was_done_lately(room: Room) -> None:
    assert room.ask("a bit more") is None
    room.say("turn it down")
    room.seconds += 300
    assert room.ask("a bit more") is None


def test_undo_takes_the_last_change_back_once(room: Room) -> None:
    room.say("set the volume to 90")
    assert room.say("undo that") == "The volume is back at 40 percent."
    assert room.pc.speakers.percent == 40
    assert room.ask("undo that") is None, "then it is for the program in front"


def test_undo_after_another_task_is_for_that_task(room: Room) -> None:
    room.say("turn on dark mode")
    room.everyday.forget()
    assert room.ask("undo that") is None
    assert room.pc.dark


def test_the_owner_hears_why_it_did_not_work(room: Room) -> None:
    room.pc.broken = "sound"
    result = room.ask("turn it down")
    assert result is not None
    assert (result.end, result.message) == ("fail", "Windows does not answer about the sound.")
    french = room.ask("baisse le son")
    assert french is not None and french.message.startswith("Ça n'a pas marché")


def test_everything_that_was_done_is_recorded(room: Room) -> None:
    room.say("turn it down")
    room.say("what's this song")
    assert [str(step.call) for step in room.steps] == ["system(do='volume_down')", "system(do='what_plays')"]
    assert all(step.outcome.status == "ok" for step in room.steps)


def test_what_did_you_do(room: Room) -> None:
    assert room.say("what did you just do") == "Nothing yet."
    room.say("turn it down")
    assert room.say("what did you just do") == "You said: turn it down. My answer was: Volume 30 percent."


@pytest.mark.parametrize(
    "said", ["open the calculator", "don't mute the sound", "write mute the sound in the document"]
)
def test_other_requests_are_left_alone(room: Room, said: str) -> None:
    assert room.ask(said) is None
    assert room.steps == []


def test_the_first_wording_that_is_understood_counts(room: Room) -> None:
    said, screen = ("coupe le son", "cut the sound"), room.screen
    result = room.everyday.handle(said, screen, screen, room.steps.append, french=True)  # type: ignore[arg-type]
    assert result is not None and result.message == "Le son est coupé."


def test_nobody_answers(room: Room, monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive.approval import QuestionExpired

    def expire(_question: Any) -> bool:
        raise QuestionExpired

    monkeypatch.setattr(room.screen, "confirm", expire)
    result = room.ask("shut down")
    assert result is not None and room.pc.shutting is None
    assert "Nobody answered" in result.message


# --- which day, taking back, and pausing for a while ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "seconds", "question"),
    [
        ("shut down the computer at 9 pm tomorrow", 85500, "Shut down the computer tomorrow at 9 pm?"),
        ("éteins le pc à 9 h demain", 42300, "Éteindre l'ordinateur demain à 9 h ?"),
        ("restart the computer at 7", 35100, "Restart the computer tomorrow at 7 am?"),
        ("shut down at 11 tonight", 6300, "Shut down the computer at 11 pm?"),
        ("shut down the computer in 4 hours", 14400, "Shut down the computer tomorrow at 1:15 am?"),
    ],
)
def test_the_question_names_the_day_if_it_is_not_today(room: Room, said: str, seconds: int, question: str) -> None:
    message = room.say(said)
    assert room.screen.asked[0].text == question
    assert room.pc.shutting is not None and room.pc.shutting[0] == seconds
    assert ("tomorrow" in message or "demain" in message) == ("tomorrow" in question or "demain" in question)


def test_the_music_stops_on_the_right_day(room: Room) -> None:
    assert "tomorrow at 8 pm" in room.say("stop the music at 8 pm tomorrow")
    assert room.later.waiting[0][0] == 81900


def test_mute_me_leaves_the_speakers_on(room: Room) -> None:
    room.say("mute me")
    assert room.pc.microphone.muted and not room.pc.speakers.muted
    room.say("unmute me")
    assert not room.pc.microphone.muted


def test_undo_does_not_open_a_microphone_that_was_muted_before(room: Room) -> None:
    room.pc.microphone = Level(80, True)
    assert room.say("mute my microphone") == "The microphone was already off."
    assert room.ask("undo that") is None, "nothing was changed, so nothing is taken back"
    assert room.pc.microphone.muted


def test_undo_does_not_start_music_that_was_paused_before(room: Room) -> None:
    room.say("pause the music")
    room.say("pause the music")
    room.ask("undo that")
    assert room.pc.song is not None and not room.pc.song.playing


def test_undo_puts_the_microphone_and_the_music_back(room: Room) -> None:
    room.say("mute my microphone")
    assert room.say("undo that") == "The microphone is as it was."
    assert not room.pc.microphone.muted
    room.say("pause the music")
    assert room.say("undo that") == "As it was before."
    assert room.pc.song is not None and room.pc.song.playing


@pytest.mark.parametrize("said", ["turn off the wifi", "turn off bluetooth", "set the volume to 90", "dark mode"])
def test_an_undo_that_windows_refuses_is_admitted(room: Room, monkeypatch: pytest.MonkeyPatch, said: str) -> None:
    room.say(said)
    monkeypatch.setattr(room.pc, "set_radio", lambda kind, _on: room.pc.radios[kind])
    monkeypatch.setattr(room.pc, "set_level", lambda _percent, side="speakers": room.pc.level(side))
    monkeypatch.setattr(room.pc, "set_dark", lambda _dark: room.pc.dark)
    result = room.ask("undo that")
    assert result is not None and result.end == "fail"
    assert result.message == "Windows did not let me put it back as it was."


@pytest.mark.parametrize(
    ("said", "seconds", "told"),
    [
        ("pause the music for 10 minutes", 600, "Paused. It goes on in 10 minutes, at 9:25 pm."),
        ("pause for 5 minutes", 300, "Paused. It goes on in 5 minutes, at 9:20 pm."),
        ("stop the music for an hour", 3600, "Paused. It goes on in 1 hour, at 10:15 pm."),
        ("coupe la musique pendant 5 minutes", 300, "En pause. Ça reprend dans 5 minutes, à 21 h 20."),
    ],
)
def test_a_pause_for_a_while_is_now_and_ends(room: Room, said: str, seconds: int, told: str) -> None:
    assert room.say(said) == told
    assert room.pc.song is not None and not room.pc.song.playing
    assert room.later.waiting[0][0] == seconds
    room.later.pass_time()
    assert room.pc.song.playing


def test_the_music_that_was_paused_for_a_while_goes_on_at_once_with_undo(room: Room) -> None:
    room.say("pause the music for 10 minutes")
    room.say("undo that")
    assert room.pc.song is not None and room.pc.song.playing and room.later.waiting == []


def test_the_end_of_a_pause_does_not_start_what_was_silent_before(room: Room) -> None:
    room.pc.media("pause")
    room.say("pause the music for 10 minutes")
    assert room.later.waiting == []


def test_muting_what_is_muted_changes_nothing_that_undo_could_take_back(room: Room) -> None:
    room.pc.speakers = Level(40, True)
    assert room.say("mute the sound") == "The sound was already muted."
    room.ask("undo that")
    assert room.pc.speakers.muted


def test_a_longer_pause_replaces_the_first_one(room: Room) -> None:
    room.say("pause the music for 10 minutes")
    assert room.say("pause the music for 20 minutes") == "Paused. It goes on in 20 minutes, at 9:35 pm."
    ((seconds, _work),) = room.later.waiting
    assert seconds == 1200
    room.later.pass_time()
    assert room.pc.song is not None and room.pc.song.playing
