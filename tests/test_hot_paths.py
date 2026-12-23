"""The fast versions of the hot paths give exactly what the plain ones gave, and speech wastes no time between parts.

The ``plain_*`` functions are the straightforward formulas that the product used before it was made faster. They stay
here as the reference: every comparison runs over made-up data, with no screen, sound device, model or real app.
"""

from __future__ import annotations

import queue
import random
import re
import threading
import time
import unicodedata
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from openskydive import audio, paths, screens, voice
from openskydive import uia as uia_module
from openskydive.app import AUDIO_QUEUE_FRAMES, App
from openskydive.audio import RATE, TAIL_S, AudioError, Microphone
from openskydive.geometry import Point, Rect
from openskydive.state import clean
from openskydive.tools import TOOLS, Choices, action_schema
from openskydive.uia import UIA, Uia, _References, _Worker

# --- text ------------------------------------------------------------------------------------------------------------


def plain_clean(text: str, limit: int = 80) -> str:
    """Clean ``text`` character by character."""
    text = "".join(" " if c in "\r\n\t" else c for c in text if c in "\r\n\t" or unicodedata.category(c)[0] != "C")
    text = re.sub(r"<\s*\|+|\|+\s*>|</?\s*(?:s|think|tool_call|im_start|im_end)\s*>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip().replace('"', "'")
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def test_every_character_is_cleaned_as_before() -> None:
    # One character at a time between letters, over all of Unicode: nothing dangerous may slip through a shortcut.
    assert [n for n in range(0x110000) if clean(f"a{chr(n)}b") != plain_clean(f"a{chr(n)}b")] == []


def test_mixed_text_is_cleaned_as_before() -> None:
    rng = random.Random(11)  # noqa: S311 - made-up test data, not a secret
    pieces = [
        "Save", " ", "  ", "\t", "\r\n", "\n", "\u00a0", "\u2028", "\u200b", "\u202e", "\x00", "\x1c", "\ufffc",
        "\ud800", "<|im_end|>", "<", "|", ">", "< |", "| >", "</think>", "<S>", "< / s >", "<tool_call>",
        '"', "é", "東京", "🙂",
    ]  # fmt: skip
    for _ in range(4000):
        text = "".join(rng.choices(pieces, k=rng.randrange(0, 14)))
        limit = rng.choice([5, 24, 80, 300])
        assert clean(text, limit) == plain_clean(text, limit), repr(text)


# --- the grammar -----------------------------------------------------------------------------------------------------


def test_the_schema_offers_exactly_the_tools_that_have_something_to_act_on() -> None:
    def offered(choices: Choices, **options: Any) -> set[str]:
        return {
            o["properties"]["tool"]["const"] for o in action_schema(choices, **options)["properties"]["action"]["anyOf"]
        }

    needs = {name: {s["from"] for s in tool.args.values() if "from" in s} for name, tool in TOOLS.items()}
    assert offered(Choices()) == {name for name, sources in needs.items() if not sources}
    full = Choices({"b": 1}, {"f": 2}, {"w": 1}, ["s"], {"p": 3})
    assert offered(full) == set(TOOLS)
    assert offered(full, exclude={"hold"}) == set(TOOLS) - {"hold"}


# --- pictures --------------------------------------------------------------------------------------------------------


def plain_drawn_share(before: Image.Image, after: Image.Image, strokes: list[list[Point]], region: Rect) -> float:
    """Follow the strokes over filtered copies of the whole picture."""
    old, new = np.asarray(before.convert("RGB")).astype(np.int16), np.asarray(after.convert("RGB")).astype(np.int16)
    changed = np.abs(new - old).max(axis=2) > 40
    colours, counts = np.unique(old[::7, ::7].reshape(-1, 3), axis=0, return_counts=True)
    inked = np.abs(old - colours[counts.argmax()]).max(axis=2) > 40
    reach = ImageFilter.MaxFilter(9)
    near = np.asarray(Image.fromarray((changed * 255).astype(np.uint8)).filter(reach)) > 0
    occupied = np.asarray(Image.fromarray((inked * 255).astype(np.uint8)).filter(reach)) > 0
    hits = total = 0
    for stroke in strokes:
        for start, end in zip(stroke, stroke[1:], strict=False):
            parts = max(1, max(abs(end.x - start.x), abs(end.y - start.y)) // 6)
            for index in range(parts):
                x = start.x + (end.x - start.x) * index // parts - region.left
                y = start.y + (end.y - start.y) * index // parts - region.top
                if 0 <= x < region.width and 0 <= y < region.height and (near[y, x] or not occupied[y, x]):
                    total += 1
                    hits += bool(near[y, x])
    return hits / total if total else 0.0


def test_the_drawing_check_gives_the_same_share() -> None:
    rng = random.Random(4)  # noqa: S311 - made-up test data, not a secret
    region = Rect(-50, 30, 190, 210)
    shares = set()
    for _ in range(120):
        # Points on and beyond the edge, older ink under the lines, and colours close to the limit of 40.
        strokes = [
            [Point(rng.randrange(-70, 210), rng.randrange(10, 230)) for _ in range(rng.randrange(1, 6))]
            for _ in range(rng.randrange(0, 4))
        ]
        before = Image.new("RGB", (region.width, region.height), rng.choice(["white", (200, 10, 90), "black"]))
        pen = ImageDraw.Draw(before)
        for _ in range(rng.randrange(0, 4)):
            corner = (rng.randrange(200), rng.randrange(150))
            pen.rectangle((*corner, corner[0] + 60, corner[1] + 40), fill=tuple(rng.choices(range(256), k=3)))
        after = before.copy()
        pen = ImageDraw.Draw(after)
        for stroke in strokes[: rng.randrange(0, 4)]:
            shade = rng.choice([(0, 0, 0), (214, 255, 255), (215, 255, 255), (216, 255, 255)])
            pen.line([(p.x - region.left, p.y - region.top) for p in stroke], fill=shade, width=rng.randrange(1, 5))
        share = screens.drawn_share(before, after, strokes, region)
        assert share == plain_drawn_share(before, after, strokes, region)
        shares.add(round(share, 1))
    assert len(shares) > 4, "the made-up drawings were all alike, so the comparison proved little"


def plain_scroll_direction(before: Image.Image, after: Image.Image) -> str:
    """Compare whole rows of both pictures, then pick the columns."""
    if before.size != after.size or before.width < 8 or before.height < 16:
        return "unknown"
    a = np.asarray(before.convert("L"), dtype=np.float32)
    b = np.asarray(after.convert("L"), dtype=np.float32)
    height, width = a.shape
    columns = [x for x in range(width // 12, width - width // 12, max(1, width // 10))][:9]
    if not columns or float(a[:, columns].std()) + float(b[:, columns].std()) < 4.0:
        return "unknown"
    stride = max(1, height // 160)
    limit = max(4, height // 2)

    def cost(shift: int) -> float | None:
        top, bottom = max(0, -shift), min(height, height - shift)
        if bottom - top < height // 4:
            return None
        rows_a = a[top:bottom:stride][:, columns]
        rows_b = b[top + shift : bottom + shift : stride][:, columns]
        return float(np.mean(np.abs(rows_a - rows_b)))

    zero = cost(0)
    if zero is None:
        return "unknown"
    best_shift, best = 0, zero
    for shift in range(-limit, limit + 1, 2):
        value = cost(shift)
        if value is not None and value < best:
            best_shift, best = shift, value
    if abs(best_shift) <= 2:
        return "none"
    if best > zero * 0.85 or best > 25.0:
        return "unknown"
    return "down" if best_shift > 0 else "up"


def test_the_scroll_direction_is_judged_as_before() -> None:
    rng = np.random.default_rng(8)
    seen = set()
    for turn in range(60):
        width, height = int(rng.integers(8, 260)), int(rng.integers(16, 240))
        tall = np.repeat(rng.integers(0, 255, (height * 2, 1, 3)), width, axis=1)
        tall = np.clip(tall + rng.integers(0, 30, tall.shape), 0, 255).astype(np.uint8)
        shift = int(rng.integers(-height // 2, height // 2 + 1)) if turn % 4 else 0
        middle = height // 2
        before = Image.fromarray(tall[middle : middle + height])
        after = Image.fromarray(tall[middle + shift : middle + shift + height])
        if turn % 10 == 9:
            after = Image.fromarray(rng.integers(0, 255, (height, width, 3), dtype=np.uint8))
        verdict = screens.scroll_direction(before, after)
        assert verdict == plain_scroll_direction(before, after)
        seen.add(verdict)
    assert seen == {"up", "down", "none", "unknown"}


# --- reading controls ------------------------------------------------------------------------------------------------


class Ref:
    """A cached control that counts what is asked of it."""

    def __init__(self, kind: str, name: str, place: int, **properties: Any) -> None:
        self.reads = self.searches = 0
        self._properties = {
            UIA.UIA_ControlTypePropertyId: getattr(UIA, f"UIA_{kind}ControlTypeId"),
            UIA.UIA_NamePropertyId: name,
            UIA.UIA_BoundingRectanglePropertyId: (100.0, 100.0 + place, 200.5, 20.0),
            UIA.UIA_RuntimeIdPropertyId: (42, place),
            UIA.UIA_IsEnabledPropertyId: True,
            **{getattr(UIA, f"UIA_{key}PropertyId"): value for key, value in properties.items()},
        }

    def GetCachedPropertyValue(self, prop: int) -> Any:
        """Answer from the made-up cache."""
        self.reads += 1
        return self._properties.get(prop)

    def GetCachedPropertyValueEx(self, prop: int, _ignore_default: bool) -> Any:
        """Answer from the made-up cache."""
        return self.GetCachedPropertyValue(prop)

    def FindFirst(self, _scope: int, _condition: object) -> Any:
        """Return the parent, as a question to the other app would."""
        self.searches += 1
        return SimpleNamespace(GetRuntimeId=lambda: (7, 7))


def controls() -> list[Ref]:
    """A window with everything that is treated specially, and far more buttons than can be listed."""
    made = [
        Ref("MenuItem", "System", 0, BoundingRectangle=(102.0, 4.0, 30.0, 20.0)),
        Ref("Edit", "Title", 1, IsValuePatternAvailable=True, ValueValue="Report", HasKeyboardFocus=True),
        Ref("Edit", "Column", 2, IsValuePatternAvailable=True, ValueValue="row 1", ValueIsReadOnly=True),
        Ref("Edit", "Name", 3, IsValuePatternAvailable=True, ValueValue="row 1"),
        Ref("ListItem", "row 1", 4, IsSelectionItemPatternAvailable=True, SelectionItemIsSelected=True),
        Ref("Edit", "Password", 5, IsPassword=True, IsValuePatternAvailable=True, ValueValue="never shown"),
        Ref("Edit", "Old password", 6, IsPassword=True, IsEnabled=False),
        Ref("CheckBox", "Wrap", 7, IsTogglePatternAvailable=True, ToggleToggleState=1, AutomationId="wrap"),
        Ref("Slider", "Volume", 8, IsRangeValuePatternAvailable=True, RangeValueValue=4.0, RangeValueIsReadOnly=True),
        Ref("Document", "Page", 9, IsValuePatternAvailable=True, ValueValue="line\ufffc\nline"),
        Ref("ComboBox", "Font", 10, IsExpandCollapsePatternAvailable=True, ExpandCollapseExpandCollapseState=1),
        Ref("Button", "", 11, HelpText="Bold"),
        Ref("Text", "Wrap", 12),
        Ref("Text", "3 results", 13),
        Ref("Button", "Disabled", 14, IsEnabled=False),
    ]
    return made + [Ref("Button", f"Button {i}", 20 + i, IsInvokePatternAvailable=True) for i in range(300)]


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[Uia]:
    """The real reader and worker without a connection to Windows."""
    made = Uia.__new__(Uia)
    made._worker, made._worker_lock, made._closed = _Worker(), threading.Lock(), False
    made._references, made._mine, made.check = _References(), threading.local(), None
    made._request, made.read_parents = None, False
    made._automation = SimpleNamespace(CreateTrueCondition=lambda: None)
    monkeypatch.setattr(uia_module, "_frame_of", lambda _hwnd: Rect(100, 0, 900, 700))
    monkeypatch.setattr(uia_module, "_is_browser_window", lambda _hwnd: False)
    yield made
    made.close()


def test_a_look_reads_the_chosen_controls_in_full_and_the_rest_in_outline(reader: Uia) -> None:
    shown = controls()
    reader._descendants = lambda _hwnd: shown  # type: ignore[method-assign] - stand-in for the tree
    listed, total = reader.snapshot(1, [], "set the volume and results to 250")
    reads = sum(ref.reads for ref in shown)

    # Each listed control is exactly what a full read of that control says.
    by_id = {ref._properties[UIA.UIA_RuntimeIdPropertyId]: ref for ref in shown}
    full = [reader._read(by_id[e.runtime_id], e.id, e.hwnd) for e in listed]
    assert list(listed) == full
    names = [e.name for e in listed]
    assert len(listed) == 60 and total == 310
    assert "Button 250" in names and "Bold" in names and "3 results" in names
    assert not {"System", "Disabled", "Old password", "Name"} & set(names)
    # Masking covers the disabled password field as well, although it is not listed.
    assert len(reader.last_password_rects) == 2
    before = sum(ref.reads for ref in shown) - reads
    assert before > 0 and reads < 60 * 22 + len(shown) * 8, "controls that are not listed were read in full"


def test_controls_out_of_view_are_completed_too(reader: Uia) -> None:
    far = [Ref("CheckBox", f"Option {i}", i, IsTogglePatternAvailable=True, ToggleToggleState=1) for i in range(40)]
    found = SimpleNamespace(Length=len(far), GetElement=lambda i: far[i])
    window = SimpleNamespace(FindAllBuildCache=lambda *_args: found)
    reader._descendants = lambda _hwnd: controls()[:3]  # type: ignore[method-assign] - stand-in for the tree
    reader._automation.ElementFromHandle = lambda _hwnd: window
    reader._hidden_condition = None
    listed, _ = reader.snapshot(1, [], "tick option 31", beyond=True)
    option = next(e for e in listed if e.name == "Option 31")
    assert option.offscreen and option.on is True and option.patterns == {"Toggle"}


def test_the_parent_is_asked_for_only_when_batching_needs_it(reader: Uia) -> None:
    field = Ref("Edit", "Title", 1, IsValuePatternAvailable=True, ValueValue="Report")
    reader._descendants = lambda _hwnd: [field]  # type: ignore[method-assign] - stand-in for the tree
    assert reader.snapshot(1, [], "")[0][0].parent_identity == () and field.searches == 0
    reader.read_parents = True
    assert reader.snapshot(1, [], "")[0][0].parent_identity == (7, 7) and field.searches == 1


# --- speaking --------------------------------------------------------------------------------------------------------


class Stage:
    """A mouth with a made-up model and loudspeaker, and a record of what happened in which order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.go_on = threading.Event()
        self.playing = threading.Event()
        self.made = {name: threading.Event() for name in ("One.", "Two.", "Three.", "New.")}
        self.mouth = voice.Mouth.__new__(voice.Mouth)
        self.mouth.make = self._make  # type: ignore[method-assign] - stands in for the model
        self.mouth._speaker = SimpleNamespace(play=self._play)  # type: ignore[assignment] - no sound device
        self.mouth.on_speaking = lambda on: self.events.append(f"speaking {on}")
        self.mouth._begin()

    def _make(self, text: str) -> tuple[Any, int]:
        if text == "Broken.":
            raise ValueError("no sound for this")
        self.made[text].set()
        return text, RATE

    def _play(self, samples: Any, _rate: int, wanted: Any) -> bool:
        self.events.append(samples)
        self.playing.set()
        while wanted() and not self.go_on.wait(0.005):
            pass
        return True


@pytest.fixture
def stage() -> Iterator[Stage]:
    """A mouth that ends with the test."""
    made = Stage()
    yield made
    made.go_on.set()
    made.mouth.close()


def test_the_next_sentence_is_made_while_one_plays(stage: Stage) -> None:
    stage.mouth.say("One. Two. Three.")
    assert stage.playing.wait(5)
    assert stage.made["Two."].wait(5), "the next sentence was not made while the first one played"
    assert stage.events == ["speaking True", "One."] and stage.mouth.speaking
    stage.go_on.set()
    assert stage.mouth.wait(5)
    # The last note comes right after waiting ends, from the playing thread.
    _until(lambda: len(stage.events) == 5)
    assert stage.events == ["speaking True", "One.", "Two.", "Three.", "speaking False"]


def test_a_hush_drops_what_was_made_ahead(stage: Stage) -> None:
    stage.mouth.say("One. Two. Three.")
    assert stage.playing.wait(5) and stage.made["Two."].wait(5)
    stage.mouth.hush()
    assert not stage.mouth.speaking
    stage.go_on.set()
    stage.mouth.say("New.")
    assert stage.mouth.wait(5)
    _until(lambda: stage.events[-1] == "speaking False" and "New." in stage.events)
    assert [e for e in stage.events if e.endswith(".")] == ["One.", "New."]


def test_a_sentence_that_cannot_be_made_does_not_end_the_speech(stage: Stage) -> None:
    stage.go_on.set()
    stage.mouth.say("One. Broken. Two.")
    assert stage.mouth.wait(5)
    assert [e for e in stage.events if e.endswith(".")] == ["One.", "Two."]


def test_a_missing_loudspeaker_does_not_end_the_worker(stage: Stage) -> None:
    def refuse(*_args: Any) -> bool:
        raise AudioError("I cannot use the loudspeaker")

    works, stage.mouth._speaker.play = stage.mouth._speaker.play, refuse  # type: ignore[method-assign] - as above
    stage.mouth.say("One. Two.")
    assert stage.mouth.wait(5)
    stage.mouth._speaker.play = works  # type: ignore[method-assign] - as above
    stage.go_on.set()
    stage.mouth.say("New.")
    assert stage.mouth.wait(5) and "New." in stage.events


def _until(true: Any, timeout: float = 5.0) -> None:
    """Wait until ``true()`` holds, for things that another thread does a moment later."""
    deadline = time.monotonic() + timeout
    while not true():
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.002)


# --- listening -------------------------------------------------------------------------------------------------------


@pytest.fixture
def microphone(monkeypatch: pytest.MonkeyPatch) -> tuple[Microphone, SimpleNamespace]:
    """A microphone without a device, and a clock that only sleeping and the test move."""
    clock = SimpleNamespace(now=100.0, slept=[])

    def sleep(seconds: float) -> None:
        clock.slept.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(audio, "time", SimpleNamespace(perf_counter=lambda: clock.now, sleep=sleep))
    made = Microphone.__new__(Microphone)
    made._lock, made._stream, made._on_block = threading.Lock(), None, None
    made._blocks, made._length, made._recording, made._overflowed = [], 0, False, False
    made._released_at, made.level = None, 0.0
    monkeypatch.setattr(made, "_start_stream", lambda: None)
    return made, clock


@pytest.mark.parametrize(("busy", "rest"), [(0.0, TAIL_S), (0.05, TAIL_S - 0.05), (0.4, 0.0)])
def test_the_tail_counts_from_the_release(
    microphone: tuple[Microphone, SimpleNamespace], busy: float, rest: float
) -> None:
    mic, clock = microphone
    mic.start()
    mic.release()
    clock.now += busy
    mic.stop()
    assert clock.slept == [pytest.approx(rest)]


def test_without_a_release_the_whole_tail_is_recorded(microphone: tuple[Microphone, SimpleNamespace]) -> None:
    mic, clock = microphone
    mic.start()
    mic.release()
    clock.now += 1
    # The key went down again: the earlier release says nothing about this recording.
    mic.start()
    mic.stop()
    assert clock.slept == [pytest.approx(TAIL_S)]


def test_a_worker_that_falls_behind_drops_frames_instead_of_piling_them_up(caplog: pytest.LogCaptureFixture) -> None:
    app = object.__new__(App)
    app._audio_queue = queue.Queue(maxsize=AUDIO_QUEUE_FRAMES)
    app._monitoring, app._audio_drops, app._audio_drop_log = True, 0, -10.0
    for _ in range(AUDIO_QUEUE_FRAMES + 3):
        app._enqueue_audio_frame(np.zeros(512, np.float32))
    assert app._audio_queue.qsize() == AUDIO_QUEUE_FRAMES and app._audio_drops == 3
    assert "audio frames dropped" in caplog.text
    # Long enough for a recognition pass on the same worker: no word is lost in ordinary use.
    assert AUDIO_QUEUE_FRAMES * 512 / RATE > 9


def test_all_audio_is_joined_only_when_live_words_are_due(monkeypatch: pytest.MonkeyPatch) -> None:
    joined = []
    whole = voice.EarlyEndpoint.audio
    monkeypatch.setattr(voice.EarlyEndpoint, "audio", lambda self: joined.append(1) or whole(self))
    heard: list[int] = []
    listener = voice.HandsFreeListener(
        SimpleNamespace(speech_probability=lambda _frame: 1.0),
        lambda samples: heard.append(len(samples)) or "words",  # type: ignore[func-returns-value] - notes, then answers
        lambda _text, _at: None,
        on_partial=lambda _text: None,
    )
    listener.start_capture()
    for _ in range(4 * RATE // 512):
        listener.feed(np.full(512, 0.1, np.float32))
    # Four seconds of speech with live words every 0.4 s.
    assert 8 <= len(heard) <= 11 and len(joined) == len(heard)


# --- the test run itself ---------------------------------------------------------------------------------------------


def test_no_test_can_reach_the_owners_data() -> None:
    from openskydive import app, audit, history, session

    real = paths.APP_DIR / "data"
    for folder in (paths.DATA_DIR, paths.MEMORY_PATH, app.LOG_DIR, audit.LOG_DIR, history.LOG_DIR, session.LOG_DIR):
        assert not folder.is_relative_to(real)
