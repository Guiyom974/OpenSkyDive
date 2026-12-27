"""Times the local work around the models: reading controls, building prompts, comparing pictures, handling speech.

Everything is synthetic: no screenshot, no microphone, no loudspeaker, no model and no app window. The only thing asked
of Windows is the empty desktop root element of UI Automation, to price one real COM property read.

A laptop changes its speed from one run to the next. Alternate the two copies a few times and compare the fastest
rounds; a stage that nobody touched must come out equal, or the comparison says nothing.

Run it against any copy of the source, so that before and after come from the same harness::

    uv run python evals/bench_hot_paths.py                         # the working tree
    uv run python evals/bench_hot_paths.py --src <copy>/src        # another copy, such as a backup
    uv run python evals/bench_hot_paths.py --json out.json

Entry point: :func:`main`. Stages report the median and the 95th percentile in milliseconds.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

RATE = 16_000
FRAME = 512


def timed(work: Callable[[], object], runs: int, warmup: int = 2) -> dict[str, float]:
    """Return median and p95 of ``work`` in milliseconds."""
    for _ in range(warmup):
        work()
    samples = []
    for _ in range(runs):
        started = time.perf_counter_ns()
        work()
        samples.append((time.perf_counter_ns() - started) / 1e6)
    samples.sort()
    return {"p50": statistics.median(samples), "p95": samples[min(len(samples) - 1, int(len(samples) * 0.95))]}


def make_snapshot(seed: int = 1, count: int = 60) -> Any:
    """Build a busy but ordinary screen: a long document, a form, many buttons and a dozen windows."""
    from openskydive.geometry import Layout, Monitor, Rect
    from openskydive.state import Element, Snapshot, Window

    rng = random.Random(seed)  # noqa: S311 - made-up test data, not a secret
    layout = Layout(
        (
            Monitor("L", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False),
            Monitor("M", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True),
        )
    )
    windows = tuple(
        Window(100 + i, f"Quarterly report {i} – draft – Some App {i}", f"app{i}.exe", i, Rect(i * 10, 0, 1800, 1200))
        for i in range(12)
    )
    text = " ".join(
        rng.choice(["report", "naïve", "budget", "Zürich", "figures", "2026", "«total»"]) for _ in range(1100)
    )
    kinds = ["Button", "Hyperlink", "ListItem", "Edit", "CheckBox", "MenuItem", "Text"]
    elements = [Element(1, "Document", "Quarterly report", Rect(0, 0, 1700, 1100), 100, value=text[:8000])]
    for i in range(2, count + 1):
        kind = kinds[i % len(kinds)]
        value = f"value {i}" if kind == "Edit" else ""
        rect = Rect(10, i * 20, 300, i * 20 + 18)
        elements.append(Element(i, kind, f"{kind} control number {i} for figures", rect, 100, value=value))
    return Snapshot(layout, windows, windows[0], tuple(elements), 240)


class _FakeRef:
    """A cached UI Automation element that forwards each read to a real one, so that a read costs what it costs."""

    def __init__(self, real: Any, properties: dict[int, Any]) -> None:
        self._real, self._properties = real, properties

    def GetCachedPropertyValue(self, prop: int) -> Any:  # noqa: N802 - UI Automation name
        """Pay for one real read and answer with the made-up value."""
        self._real.GetCachedPropertyValue(prop)
        return self._properties.get(prop)

    def GetCachedPropertyValueEx(self, prop: int, ignore: bool) -> Any:  # noqa: N802 - UI Automation name
        """Pay for one real read and answer with the made-up value."""
        self._real.GetCachedPropertyValueEx(prop, ignore)
        return self._properties.get(prop)

    def __getattr__(self, name: str) -> Any:
        """Forward everything else, such as ``FindFirst``, to the real element."""
        return getattr(self._real, name)


def uia_stages(runs: int) -> dict[str, dict[str, float]]:
    """Time turning 400 cached controls into elements, a third of them text labels and a tenth text fields."""
    from openskydive import uia as module
    from openskydive.geometry import Rect

    ids = module.UIA
    reader = module.Uia()

    def controls() -> list[_FakeRef]:
        real = reader._automation.GetRootElementBuildCache(reader._request)
        made = []
        for i in range(400):
            kind = "Edit" if i % 10 == 0 else "Text" if i % 3 == 0 else "Button"
            made.append(
                _FakeRef(
                    real,
                    {
                        ids.UIA_ControlTypePropertyId: getattr(ids, f"UIA_{kind}ControlTypeId"),
                        ids.UIA_NamePropertyId: f"{kind} {i}",
                        ids.UIA_BoundingRectanglePropertyId: (100.0, 100.0 + i, 200.0, 20.0),
                        ids.UIA_RuntimeIdPropertyId: (42, i),
                        ids.UIA_IsEnabledPropertyId: True,
                        ids.UIA_IsPasswordPropertyId: False,
                        ids.UIA_IsInvokePatternAvailablePropertyId: kind == "Button",
                        ids.UIA_IsValuePatternAvailablePropertyId: kind == "Edit",
                        ids.UIA_ValueValuePropertyId: "typed" if kind == "Edit" else None,
                    },
                )
            )
        return made

    try:
        shown = reader._call(controls)
        reader._descendants = lambda _hwnd: shown  # type: ignore[method-assign] - stands in for a window's tree
        module._frame_of = lambda _hwnd: Rect(0, 0, 2560, 1600)
        return {
            "uia: read 400 controls": timed(lambda: reader.snapshot(1, [], "save the report"), runs),
            "uia: beyond=True (no missing words)": timed(lambda: reader.snapshot(1, [], "Button 5", beyond=True), runs),
        }
    finally:
        reader.close()


def text_stages(runs: int) -> dict[str, dict[str, float]]:
    """Time what the loop makes out of one screen for the finish check and the planner."""
    from openskydive import agent as agent_module
    from openskydive.desktop import describe_change
    from openskydive.state import rank
    from openskydive.tools import action_schema

    screens = [make_snapshot(seed) for seed in range(runs + 2)]
    turn = iter(screens)
    planner = SimpleNamespace()
    loop = agent_module.Agent(planner, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]

    def one_step() -> None:
        # What one step asks of a fresh screen: the finish check, then the planner's situation, prompt and schema.
        seen = next(turn)
        loop._shown(seen)
        situation = loop._situation("save the report", [], seen, False)
        situation.prompt()

    before, after = make_snapshot(1), make_snapshot(2)
    many = list(make_snapshot(3, 800).elements)
    choices = agent_module.choices_for(before)

    from openskydive.planner import Choices, Situation

    def kv_prefix_check() -> float:
        shared_mem = "- Prefer metric units.\n- Use ISO dates."
        shared_found = "Sheet rows loaded: 42 items from Q4 budget."
        shared_ex = "Past ways that worked:\n- open quarterly report -> click Save"
        s1 = Situation(
            goal="save the quarterly report",
            history=[],
            screens=["main"],
            windows=["* 1. Report - Word"],
            elements=['1 Button "Save"', '2 Button "Print"'],
            choices=Choices(),
            memory=shared_mem,
            found=shared_found,
            examples=shared_ex,
        ).prompt()
        s2 = Situation(
            goal="save the quarterly report",
            history=["click(element=1) -> ok"],
            screens=["main"],
            windows=["* 1. Report - Word"],
            elements=['1 Button "Save"', '2 Button "Print"'],
            choices=Choices(),
            memory=shared_mem,
            found=shared_found,
            examples=shared_ex,
        ).prompt()
        prefix = 0
        for a, b in zip(s1, s2, strict=False):
            if a != b:
                break
            prefix += 1
        share = prefix / max(1, min(len(s1), len(s2)))
        if share < 0.7:
            raise RuntimeError(f"KV prefix share regressed below 0.7: {share:.2f}")
        return share

    return {
        "text: one step's prompt": timed(one_step, runs),
        "text: grammar schema": timed(lambda: action_schema(choices), runs),
        "text: describe a change": timed(lambda: describe_change(before, after, None), runs),
        "text: rank 800 controls": timed(lambda: rank(many, "save the report number 77"), runs),
        "prompt: KV prefix shared share": timed(kv_prefix_check, runs),
    }


def picture_stages(runs: int) -> dict[str, dict[str, float]]:
    """Time the picture work on synthetic captures of a 2560x1600 and a 4K screen."""
    import numpy as np
    from PIL import Image, ImageDraw

    from openskydive import screens
    from openskydive.geometry import Point, Rect

    def page(width: int, height: int, shift: int = 0) -> Image.Image:
        rng = random.Random(7)  # noqa: S311 - made-up test data, not a secret
        image = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(image)
        for row in range(-40, height // 24 + 40):
            left = 40 + rng.randrange(0, 200)
            for _ in range(14):
                right = left + rng.randrange(20, 140)
                draw.rectangle(
                    (left, row * 24 - shift, right, row * 24 + 12 - shift), fill=(30, 30, rng.randrange(255))
                )
                left = right + 12
        return image

    laptop, moved, wide = page(2560, 1600), page(2560, 1600, 240), page(3840, 2160)
    small, large = Rect(0, 0, 2560, 1600), Rect(0, 0, 3840, 2160)
    sheet, drawn = Image.new("RGB", (1600, 1000), "white"), Image.new("RGB", (1600, 1000), "white")
    strokes = [[Point(100 + i * 12, 100 + (i * 37) % 700) for i in range(100)] for _ in range(4)]
    ImageDraw.Draw(drawn).line([(p.x, p.y) for p in strokes[0]], fill="black", width=4)
    canvas = Rect(0, 0, 1600, 1000)
    raw = np.asarray(laptop.convert("RGBA")).tobytes()
    return {
        "picture: raw to image 2560x1600": timed(
            lambda: Image.frombytes("RGB", (2560, 1600), raw, "raw", "BGRX"), runs
        ),
        "picture: for the model, 2560x1600": timed(lambda: screens.to_jpeg(screens.fit(laptop, small)[0]), runs),
        "picture: for the model, 4K": timed(lambda: screens.to_jpeg(screens.fit(wide, large)[0]), runs),
        "picture: changed share 2560x1600": timed(lambda: screens.changed_fraction(laptop, moved), runs),
        "picture: scroll direction": timed(lambda: screens.scroll_direction(laptop, moved), max(5, runs // 4)),
        "picture: drawing check": timed(lambda: screens.drawn_share(sheet, drawn, strokes, canvas), max(5, runs // 4)),
    }


def speech_stages(runs: int) -> dict[str, dict[str, float]]:
    """Time the handling around speech with stand-ins for the models and the devices."""
    import numpy as np

    from openskydive import voice

    frame = np.full(FRAME, 0.1, np.float32)

    def long_capture() -> None:
        # 20 seconds of speech after the wake word, with live words on.
        vad = SimpleNamespace(speech_probability=lambda _frame: 1.0)
        listener = voice.HandsFreeListener(
            vad, lambda _audio: "words", lambda _text, _at: None, on_partial=lambda _t: None
        )
        listener.start_capture()
        for _ in range(20 * RATE // FRAME):
            listener.feed(frame)

    def gap_between_sentences() -> float:
        """Return the silence between two sentences when making one takes 120 ms and playing one takes 200 ms."""
        mouth = voice.Mouth.__new__(voice.Mouth)
        ended: list[float] = []
        begun: list[float] = []

        def make(_text: str) -> tuple[Any, int]:
            time.sleep(0.12)
            return frame, RATE

        def play(_samples: Any, _rate: int, _wanted: Any) -> bool:
            begun.append(time.perf_counter())
            time.sleep(0.2)
            ended.append(time.perf_counter())
            return True

        _prepare_mouth(mouth, voice, make, play)
        mouth.say("One sentence. Another sentence.")
        if not mouth.wait(10):
            raise RuntimeError("the stand-in speech did not end")
        mouth.close()
        return (begun[1] - ended[0]) * 1000

    def barge_in_100_frames() -> None:
        vad = SimpleNamespace(speech_probability=lambda _frame: 0.9)
        detector = voice.BargeInDetector(vad)  # type: ignore[arg-type]
        rng = np.random.default_rng(7)
        echo_ref = rng.normal(0.0, 0.08, FRAME * 6).astype(np.float32)
        mic_frame = echo_ref[:FRAME] * 0.5
        for _ in range(100):
            detector.feed(mic_frame, echo_ref)

    gaps = sorted(gap_between_sentences() for _ in range(5))
    return {
        "speech: 20 s capture, live words": timed(long_capture, max(5, runs // 6), 1),
        "speech: silence between sentences": {"p50": statistics.median(gaps), "p95": gaps[-1]},
        "speech: BargeInDetector 100 frames": timed(barge_in_100_frames, max(5, runs // 4), 1),
    }


def infra_stages(runs: int) -> dict[str, dict[str, float]]:
    """Time CR53/CR54 local infrastructure hot paths: SSL context reuse, Experience cache, single-pass windows."""
    import datetime as dt
    import tempfile

    from openskydive import experience, loopback, windows
    from openskydive.geometry import Rect
    from openskydive.state import Window

    def ssl_reuse_5x() -> None:
        for _ in range(5):
            client = loopback.local_client("http://127.0.0.1:19999")
            client.close()

    # Build a synthetic 200-way ExperienceStore in a temporary directory, warm cache, and time cache hits.
    with tempfile.TemporaryDirectory() as tmp:
        store_path = Path(tmp) / "experience.json"
        today = dt.date.today()
        store = experience.ExperienceStore(store_path, keep_days=90, today=lambda: today)
        ways = [
            experience.Way(
                request=f"open quarterly budget report number {i}",
                program="excel.exe",
                worked=True,
                steps=(experience.StoredStep(tool="press", exe="excel.exe", args={"keys": "ctrl+s"}),),
                created=today,
                used=today,
            )
            for i in range(200)
        ]
        store._write(ways)
        store.ways()  # warm cache
        exp_times = timed(
            lambda: store.similar("open quarterly budget report number 42", "excel.exe", worked=True, limit=3),
            runs,
        )

    # Single-pass window enumeration using pre-enumerated synthetic handles (no live Win32 dependency).
    handles = list(range(1001, 1041))
    orig_user32 = windows.user32
    orig_cloaked = windows._is_cloaked
    orig_pid = windows._pid_of
    orig_cls = windows.win32.class_name
    orig_txt = windows.win32.window_text
    orig_desc = windows.describe
    orig_rect = windows.rect_of
    try:
        fake_user32 = SimpleNamespace(
            IsWindowVisible=lambda _h: True,
            GetWindowLongPtrW=lambda _h, _i: 0,
            GetWindow=lambda _h, _c: 0,
            GetAncestor=lambda _h, _f: 0,
        )
        windows.user32 = fake_user32  # type: ignore[assignment]
        windows._is_cloaked = lambda _h: False  # type: ignore[assignment]
        windows._pid_of = lambda h: 2000 + (h % 5)  # type: ignore[assignment]
        windows.win32.class_name = lambda _h: "Notepad"  # type: ignore[assignment]
        windows.win32.window_text = lambda h: f"Document {h}"  # type: ignore[assignment]
        windows.describe = lambda h, **_kw: Window(h, f"Document {h}", "notepad.exe", 2000, Rect(0, 0, 800, 600))  # type: ignore[assignment]
        windows.rect_of = lambda _h: Rect(0, 0, 800, 600)  # type: ignore[assignment]
        target_win = Window(1020, "Document 1020", "notepad.exe", 2000, Rect(0, 0, 800, 600))

        def single_pass() -> None:
            windows.list_windows(handles=handles)
            windows.popups_of(target_win, handles=handles)

        win_times = timed(single_pass, runs)
    finally:
        windows.user32 = orig_user32
        windows._is_cloaked = orig_cloaked
        windows._pid_of = orig_pid
        windows.win32.class_name = orig_cls
        windows.win32.window_text = orig_txt
        windows.describe = orig_desc
        windows.rect_of = orig_rect

    return {
        "http: 5x local_client SSL reuse": timed(ssl_reuse_5x, max(5, runs // 2), 1),
        "store: ExperienceStore 200-way cache hit": exp_times,
        "windows: single-pass observe enumeration": win_times,
    }


def _prepare_mouth(mouth: Any, voice: Any, make: Any, play: Any) -> None:
    """Build a :class:`Mouth` without its model or a loudspeaker, whichever way this copy of the source starts it."""
    import queue

    mouth.make = make
    mouth._speaker = SimpleNamespace(play=play)
    mouth.on_speaking = None
    if hasattr(voice.Mouth, "_begin"):
        mouth._begin()
        return
    mouth._queue, mouth._turn, mouth._idle = queue.SimpleQueue(), 0, threading.Event()
    mouth._idle.set()
    threading.Thread(target=mouth._work, daemon=True).start()


def main() -> int:
    """Run the stages and print them; return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--src", type=Path, help="time this copy of the source instead of the working tree")
    parser.add_argument("--runs", type=int, default=40)
    parser.add_argument("--json", type=Path, help="also write the numbers to this file")
    options = parser.parse_args()
    if options.src:
        if not (options.src / "openskydive").is_dir():
            parser.error(f"{options.src} holds no openskydive package")
        sys.path.insert(0, str(options.src.resolve()))
    import openskydive

    print(f"source: {Path(openskydive.__file__).parent}")
    stages: dict[str, dict[str, float]] = {}
    for group in (text_stages, picture_stages, uia_stages, speech_stages, infra_stages):
        stages.update(group(max(5, options.runs)))
    for name, times in stages.items():
        print(f"  {name:<38} p50 {times['p50']:9.3f} ms   p95 {times['p95']:9.3f} ms")
    if options.json:
        options.json.write_text(json.dumps(stages, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
