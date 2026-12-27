"""Regression tests for CR53 (hot-path compute/UIA) and CR54 (latency, KV-cache, idle thrash).

All tests run hermetically on synthetic data, fake UIA/audio/HTTP objects, and temporary directories without
touching the real desktop, network, microphone, or user configuration.
"""

from __future__ import annotations

import datetime as dt
import json
import ssl
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from openskydive import (
    desktop,
    experience,
    grounder,
    guard,
    loopback,
    marks,
    notifications,
    planner,
    quick,
    screens,
)
from openskydive import uia as uia_mod
from openskydive import windows as win_mod
from openskydive.app_notes import AppMemoryStore
from openskydive.audio import RATE, Loudspeaker
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.memory import MemoryStore
from openskydive.planner import VISION_SLOT, Situation
from openskydive.reminders import Reminders
from openskydive.schedule import Schedule, Scheduler, ScheduleStore, When
from openskydive.state import Element, Snapshot, Window
from openskydive.uia import UIA, Uia, _References, _Worker
from openskydive.voice import BargeInDetector


def _main_layout() -> Layout:
    """Return a single 1920x1080 primary monitor layout for synthetic tests."""
    rect = Rect(0, 0, 1920, 1080)
    return Layout((Monitor("main", rect, rect, 1.0, True),))


def _fake_uia(monkeypatch: pytest.MonkeyPatch) -> Uia:
    """Build a real Uia reader without opening a Windows COM connection."""
    reader = Uia.__new__(Uia)
    reader._worker = _Worker()
    reader._worker_lock = threading.Lock()
    reader._closed = False
    reader._references = _References()
    reader._mine = threading.local()
    reader.check = None
    reader._request = None
    reader.read_parents = False
    reader._true_condition = None
    reader._automation = SimpleNamespace(CreateTrueCondition=lambda: None, ElementFromHandle=lambda _hwnd: None)
    reader._awake = {1}
    monkeypatch.setattr(uia_mod, "_frame_of", lambda _hwnd: Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(uia_mod, "_is_browser_window", lambda _hwnd: False)
    return reader


class _CountingRef:
    """Fake cached UIA COM element that counts every cached property read and live TextPattern RPC."""

    def __init__(
        self,
        kind: str,
        name: str,
        index: int,
        *,
        text_pattern: bool = False,
        value_pattern: bool = False,
        value: str = "",
        read_only: bool = False,
        password: bool = False,
    ) -> None:
        self.reads = 0
        self.text_rpcs = 0
        type_ids = {
            "Button": UIA.UIA_ButtonControlTypeId,
            "Edit": UIA.UIA_EditControlTypeId,
            "Text": UIA.UIA_TextControlTypeId,
            "MenuItem": UIA.UIA_MenuItemControlTypeId,
        }
        self._props: dict[int, Any] = {
            UIA.UIA_IsEnabledPropertyId: True,
            UIA.UIA_IsOffscreenPropertyId: False,
            UIA.UIA_BoundingRectanglePropertyId: (20, 40 + (index % 15) * 32, 180, 26),
            UIA.UIA_ControlTypePropertyId: type_ids[kind],
            UIA.UIA_NamePropertyId: name,
            UIA.UIA_HelpTextPropertyId: "",
            UIA.UIA_HasKeyboardFocusPropertyId: False,
            UIA.UIA_IsPasswordPropertyId: password,
            UIA.UIA_IsValuePatternAvailablePropertyId: value_pattern,
            UIA.UIA_ValueValuePropertyId: value,
            UIA.UIA_ValueIsReadOnlyPropertyId: read_only,
            UIA.UIA_IsTextPatternAvailablePropertyId: text_pattern,
            UIA.UIA_IsInvokePatternAvailablePropertyId: kind == "Button",
            UIA.UIA_IsTogglePatternAvailablePropertyId: False,
            UIA.UIA_IsSelectionItemPatternAvailablePropertyId: False,
            UIA.UIA_IsExpandCollapsePatternAvailablePropertyId: False,
            UIA.UIA_IsScrollPatternAvailablePropertyId: False,
            UIA.UIA_IsRangeValuePatternAvailablePropertyId: False,
            UIA.UIA_IsLegacyIAccessiblePatternAvailablePropertyId: False,
            UIA.UIA_RuntimeIdPropertyId: (42, index),
            UIA.UIA_AutomationIdPropertyId: f"auto-{index}",
        }

    def GetCachedPropertyValue(self, prop: int) -> Any:  # noqa: N802 - COM method name
        self.reads += 1
        return self._props.get(prop)

    def GetCachedPropertyValueEx(self, prop: int, _ignore_default: bool = True) -> Any:  # noqa: N802 - COM name
        self.reads += 1
        return self._props.get(prop)


def test_uia_minimal_edit_outline_defers_text_of_and_reduces_com_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR53: Unranked Edit controls never trigger live _text_of() RPCs and read only minimal outline properties."""
    reader = _fake_uia(monkeypatch)
    try:
        refs: list[_CountingRef] = [
            _CountingRef("Edit", "Target Budget Field", 0, text_pattern=True, value_pattern=False),
        ]
        for i in range(1, 150):
            refs.append(_CountingRef("Edit", f"Unrelated Field {i}", i, text_pattern=True, value_pattern=False))
        for i in range(150, 400):
            refs.append(_CountingRef("Button", f"Action {i}", i))

        text_calls: list[int] = []

        def fake_text_of(ref: _CountingRef) -> str:
            ref.text_rpcs += 1
            text_calls.append(ref._props[UIA.UIA_RuntimeIdPropertyId][1])
            return "Live text"

        reader._descendants = lambda _hwnd: refs  # type: ignore[method-assign]
        reader._text_of = fake_text_of  # type: ignore[method-assign]

        listed, total = reader.snapshot(1, [], "fill Target Budget Field")
        assert total == 400
        assert len(listed) <= 60
        # Unranked Edit controls must never pay for live cross-process _text_of() RPCs.
        chosen_ids = {e.runtime_id[1] for e in listed}
        assert all(idx in chosen_ids for idx in text_calls)
        unranked_edits = [r for idx, r in enumerate(refs[:150]) if idx not in chosen_ids and r.text_rpcs > 0]
        assert unranked_edits == []
        # Unranked controls read only the minimal outline properties (<= 10 reads each, not 20+).
        unranked_reads = [r.reads for idx, r in enumerate(refs) if idx not in chosen_ids]
        assert unranked_reads
        assert max(unranked_reads) <= 10
    finally:
        reader.close()


def test_uia_beyond_true_skips_hidden_walk_when_no_missing_goal_words(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR54: Uia._snapshot(beyond=True) skips the hidden offscreen walk when all goal words are already visible."""
    reader = _fake_uia(monkeypatch)
    monkeypatch.setattr(uia_mod, "_is_browser_window", lambda _hwnd: True)
    try:
        refs = [_CountingRef("Button", "Save Budget", 0)]
        front_calls = 0

        def fake_front_page(_hwnd: int) -> Any:
            nonlocal front_calls
            front_calls += 1
            return None

        reader._descendants = lambda _hwnd: refs  # type: ignore[method-assign]
        reader._front_page = fake_front_page  # type: ignore[method-assign]

        # Goal words ("save", "budget") are already on screen -> zero offscreen walk.
        reader.snapshot(1, [], "save budget", beyond=True)
        assert front_calls == 0

        # Goal word ("export") is missing -> offscreen walk runs once.
        reader.snapshot(1, [], "export invoice", beyond=True)
        assert front_calls == 1
    finally:
        reader.close()


def test_single_enum_windows_per_desktop_observe(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR53: Desktop.observe() enumerates top-level HWNDs once and shares them with popups_of()."""
    top_calls = 0
    window = Window(101, "Notepad", "notepad.exe", "Notepad", Rect(0, 0, 800, 600), True, False, 1001)

    def fake_top_level() -> list[int]:
        nonlocal top_calls
        top_calls += 1
        return [101]

    monkeypatch.setattr(win_mod, "_top_level", fake_top_level)
    monkeypatch.setattr(win_mod, "foreground", lambda _exclude=frozenset(): 101)
    monkeypatch.setattr(
        win_mod,
        "list_windows",
        desktop._ORIG_LIST_WINDOWS,
    )
    monkeypatch.setattr(
        win_mod,
        "popups_of",
        desktop._ORIG_POPUPS_OF,
    )
    monkeypatch.setattr(win_mod.user32, "IsWindowVisible", lambda _h: True)
    monkeypatch.setattr(win_mod.user32, "IsIconic", lambda _h: False)
    monkeypatch.setattr(win_mod.user32, "GetWindow", lambda _h, _cmd: 0)
    monkeypatch.setattr(win_mod.user32, "GetWindowLongW", lambda _h, _idx: 0)
    monkeypatch.setattr(win_mod, "_pid_of", lambda _h: 1001)
    monkeypatch.setattr(win_mod, "_is_cloaked", lambda _h: False)
    monkeypatch.setattr(win_mod, "describe", lambda hwnd, **_kw: window if hwnd == 101 else None)
    monkeypatch.setattr(win_mod.win32, "window_text", lambda _h: "Notepad")
    monkeypatch.setattr(win_mod.win32, "class_name", lambda _h: "Notepad")
    monkeypatch.setattr(screens, "read_layout", _main_layout)

    fake_uia = SimpleNamespace(snapshot=lambda _hwnd, _popups, _goal, beyond=True: ((), 0))
    fake_guard = SimpleNamespace()
    fake_policy = SimpleNamespace()
    fake_ui = SimpleNamespace()
    desk = desktop.Desktop(fake_guard, fake_uia, fake_policy, fake_ui, [])  # type: ignore[arg-type]

    snap = desk.observe("click save")
    assert snap.active is not None and snap.active.hwnd == 101
    assert top_calls == 1


def test_vectorized_barge_in_matches_reference_correlation() -> None:
    """CR53: Vectorized BargeInDetector.feed() matches the scalar sliding-lag correlation formula."""
    rng = np.random.default_rng(42)
    t = np.arange(RATE, dtype=np.float32) / RATE
    echo = (0.3 * np.sin(2 * np.pi * 240 * t) + 0.1 * rng.standard_normal(RATE).astype(np.float32)).astype(np.float32)

    class AlwaysSpeechVad:
        def speech_probability(self, _frame: np.ndarray) -> float:
            return 0.95

    def ref_max_corr(frame: np.ndarray, ref_echo: np.ndarray) -> float:
        n = len(frame)
        f_norm = float(np.linalg.norm(frame))
        if f_norm <= 1e-6 or len(ref_echo) < n:
            return 0.0
        best = 0.0
        for start in range(0, len(ref_echo) - n + 1, 16):
            seg = ref_echo[start : start + n]
            s_norm = float(np.linalg.norm(seg))
            if s_norm > 1e-6:
                c = abs(float(np.dot(frame, seg))) / (f_norm * s_norm)
                if c > best:
                    best = c
        return best

    # Case 1: pure delayed echo must be gated (never triggers barge-in).
    now = [0.0]
    det = BargeInDetector(AlwaysSpeechVad(), clock=lambda: now[0])  # type: ignore[arg-type]
    delayed = echo[320 : 320 + 512] * 0.4
    assert ref_max_corr(delayed, echo[:6400]) > 0.95
    for _ in range(10):
        now[0] += 0.032
        assert det.feed(delayed, echo[:6400]) is False

    # Case 2: orthogonal user speech triggers barge-in after sustained frames.
    user = (0.4 * np.sin(2 * np.pi * 777 * t[:512])).astype(np.float32)
    assert ref_max_corr(user, echo[:6400]) < 0.25
    fired = False
    for _ in range(10):
        now[0] += 0.032
        if det.feed(user, echo[:6400]):
            fired = True
            break
    assert fired is True


def test_situation_prompt_kv_cache_prefix_stability_and_budget() -> None:
    """CR54: Stable sections precede volatile screen state for KV-cache reuse, and prompt length stays bounded."""
    from openskydive.tools import Choices

    choices = Choices(elements={"1": 1}, fields={}, windows={"1": 1}, screens=["main"])
    stable_kwargs: dict[str, Any] = {
        "memory": "- Prefer metric units\n- Save reports in Q4 folder",
        "found": "File path: C:/Reports/q4.xlsx",
        "examples": '- "save report": click Button "Save"',
        "tip": "Use Ctrl+S to save quickly.",
        "app_notes": "- Totals live on sheet 2.",
    }
    p1 = Situation(
        "save the file",
        [],
        ["main: 1920x1080"],
        ["1 * Doc A (notepad.exe)"],
        ['1 Button "Save"'],
        choices,
        **stable_kwargs,
    ).prompt()
    p2 = Situation(
        "save the file",
        [],
        ["main: 1920x1080"],
        ["1 * Doc B (notepad.exe)"],
        ['1 Button "Close"'],
        choices,
        **stable_kwargs,
    ).prompt()

    common = 0
    for c1, c2 in zip(p1, p2, strict=False):
        if c1 != c2:
            break
        common += 1
    # All stable sections must appear before the first volatile Windows/Elements difference.
    assert common >= sum(len(s) for s in (stable_kwargs["memory"], stable_kwargs["examples"], stable_kwargs["tip"]))
    assert p1.index("Remembered user preferences") < p1.index("Windows:")
    assert p1.index(stable_kwargs["examples"]) < p1.index("Windows:")

    # Budget guard trims huge examples/elements while keeping Goal and Note intact.
    huge_elements = [f'{i} Document "Section {i}" value="{"x" * 200}"' for i in range(1, 120)]
    trimmed = Situation(
        "finish the quarterly report",
        [f"step {i}: clicked button" for i in range(25)],
        ["main: 1920x1080"],
        ["1 * Doc A (notepad.exe)"],
        huge_elements,
        choices,
        examples="E" * 2000,
        note="Do not send anything.",
        memory=stable_kwargs["memory"],
    ).prompt(max_chars=4000)
    assert len(trimmed) <= 4000
    assert "Goal: finish the quarterly report" in trimmed
    assert "Do not send anything." in trimmed


def test_planner_answer_uses_vision_slot_and_grounder_caches_prompt() -> None:
    """CR54: Planner.answer() routes to VISION_SLOT and Grounder enables cache_prompt with early stop_after."""
    captured: list[dict[str, Any]] = []

    class FakeAnswerStream:
        status_code = 200

        def __enter__(self) -> FakeAnswerStream:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "42"}, "finish_reason": "stop"}]}'
            yield "data: [DONE]"

    class FakeClient:
        def stream(self, _method: str, _path: str, json: dict[str, Any], **_kw: Any) -> FakeAnswerStream:
            captured.append(json)
            return FakeAnswerStream()

    p = planner.Planner(FakeClient(), slot=0)  # type: ignore[arg-type]
    assert p.answer("what is 6*7?") == "42"
    assert captured[-1]["id_slot"] == VISION_SLOT

    # Grounder._ask() streams with cache_prompt=True and exits immediately when stop_after matches.
    ground_payloads: list[dict[str, Any]] = []
    stream_lines = [
        'data: {"choices": [{"delta": {"content": "<point x=\\"10\\" y=\\"20\\">target</point>"}}]}',
        'data: {"choices": [{"delta": {"content": " trailing tokens that must not be read"}}]}',
        "data: [DONE]",
    ]
    lines_read = 0

    class FakeStream:
        status_code = 200

        def __enter__(self) -> FakeStream:
            return self

        def __exit__(self, *_a: object) -> bool:
            return False

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self):
            nonlocal lines_read
            for line in stream_lines:
                lines_read += 1
                yield line

    class FakeGroundClient:
        def stream(self, _method: str, _path: str, json: dict[str, Any], **_kw: Any) -> FakeStream:
            ground_payloads.append(json)
            return FakeStream()

    g = grounder.Grounder(FakeGroundClient())  # type: ignore[arg-type]
    text = g._ask(b"jpeg", "find target", max_tokens=60, stop_after=lambda s: "</point>" in s)
    assert ground_payloads[-1]["cache_prompt"] is True
    assert text == '<point x="10" y="20">target</point>'
    assert lines_read == 1


def test_local_client_caches_verified_ssl_context() -> None:
    """CR54: default_ssl_context() caches one verified TLS context reused across local_client instances."""
    ctx1 = loopback.default_ssl_context()
    ctx2 = loopback.default_ssl_context()
    assert ctx1 is ctx2
    assert ctx1.verify_mode == ssl.CERT_REQUIRED
    assert ctx1.check_hostname is True
    clients = [loopback.local_client("http://127.0.0.1:18080") for _ in range(5)]
    try:
        assert len(clients) == 5
    finally:
        for client in clients:
            client.close()


def test_scheduler_zero_writes_when_empty_and_throttled_when_populated(tmp_path: Path) -> None:
    """CR54: Empty Scheduler performs 0 writes/lock checks; populated Scheduler throttles last_seen writes to 120 s."""
    path = tmp_path / "schedule.json"
    store = ScheduleStore(path)
    writes = 0
    orig_save = store.save

    def counting_save(schedules: list[Schedule], last_seen: dt.datetime | None = None) -> None:
        nonlocal writes
        writes += 1
        orig_save(schedules, last_seen)

    store.save = counting_save  # type: ignore[method-assign]
    lock_checks = 0

    def counting_lock() -> bool:
        nonlocal lock_checks
        lock_checks += 1
        return False

    tz = dt.timezone(dt.timedelta(hours=8))
    now = [dt.datetime(2026, 12, 27, 8, 0, tzinfo=tz)]
    sched = Scheduler(store, lambda _due: True, lambda _msg: None, now=lambda: now[0], idle=lambda: 60.0,
                      locked=counting_lock)  # fmt: skip
    sched.begin()
    for _ in range(60):
        now[0] += dt.timedelta(seconds=5)
        sched.check()
    assert writes == 0
    assert lock_checks == 0

    # Add one schedule: 20 checks over 100 s should write at most once (initial or throttled).
    orig_save(
        [
            Schedule(
                name="prices",
                request="run prices macro",
                when=When(every="day", at="09:00"),
                expires=dt.date(2027, 6, 1),
            )
        ],
        now[0],
    )
    writes = 0
    sched.begin()
    assert writes == 1
    for _ in range(20):
        now[0] += dt.timedelta(seconds=5)
        sched.check()
    assert writes == 1  # 100 s < 120 s LAST_SEEN_FLUSH_S
    # Stopping flushes the pending last_seen timestamp once.
    sched.stop()
    assert writes == 2


def test_store_stat_caches_hit_for_experience_memory_app_notes_and_reminders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR54: Stat-validated caches avoid re-reading unchanged JSON/Markdown stores and invalidate on write."""
    # ExperienceStore
    exp_path = tmp_path / "experience.json"
    today = dt.date(2026, 12, 27)
    exp = experience.ExperienceStore(exp_path, today=lambda: today)
    step = experience.StoredStep(tool="click", exe="notepad.exe", window_class="Notepad", type="Button", name="Save",
                                 args={"kind": "left"})  # fmt: skip
    way = experience.Way(request="save budget file", program="notepad.exe", worked=True, steps=(step,),
                         created=today, used=today)  # fmt: skip
    exp.keep(way)

    json_loads_calls = 0
    orig_loads = json.loads

    def counting_loads(s: str, *a: Any, **kw: Any) -> Any:
        nonlocal json_loads_calls
        json_loads_calls += 1
        return orig_loads(s, *a, **kw)

    monkeypatch.setattr(experience.json, "loads", counting_loads)
    assert len(exp.ways()) == 1
    assert json_loads_calls == 1
    # Repeated ways() + examples() hit the stat cache (0 additional JSON parses).
    assert exp.find("save budget file", "notepad.exe") is not None
    assert "save budget file" in experience.examples(exp, "save budget sheet", "notepad.exe")
    assert json_loads_calls == 1

    # MemoryStore
    mem = MemoryStore(tmp_path / "memory.md")
    mem.add("Use dark mode")
    reads = 0
    orig_read_text = Path.read_text

    def counting_read(self: Path, *a: Any, **kw: Any) -> str:
        nonlocal reads
        reads += 1
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", counting_read)
    assert mem.prompt_text() == "- Use dark mode"
    assert reads == 1
    assert mem.prompt_text() == "- Use dark mode"
    assert mem.load() == ["Use dark mode"]
    assert reads == 1
    mem.add("Metric units")
    assert len(mem.load()) == 2
    assert reads == 2

    # AppMemoryStore
    notes = AppMemoryStore(tmp_path / "app_memory.json")
    notes.add("excel.exe", "Totals are on sheet 2")
    reads = 0
    assert notes.notes("excel.exe") == ["Totals are on sheet 2"]
    assert reads == 1
    assert notes.prompt_text("excel.exe") == "- Totals are on sheet 2"
    assert reads == 1

    # Reminders
    rem = Reminders(tmp_path / "reminders.json")
    now = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.UTC)
    rem.handle("Set a timer for 10 minutes", now)
    reads = 0
    assert rem.has_due(now + dt.timedelta(minutes=5)) is False
    assert rem.has_due(now + dt.timedelta(minutes=10)) is True
    assert reads == 0  # _save() already warmed the cache


def test_guard_watcher_caches_monitor_bounds_for_mousemove(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR54: _Watcher._in_corner() uses cached per-monitor bounds with 0 GetSystemMetrics calls per move."""
    metric_calls = 0

    def fail_metrics(_idx: int) -> int:
        nonlocal metric_calls
        metric_calls += 1
        return 1920

    monkeypatch.setattr(guard.user32, "GetSystemMetrics", fail_metrics)
    shared = guard._Shared()
    watcher = guard._Watcher(shared, SimpleNamespace(), 0xA5, 0)  # type: ignore[arg-type]
    watcher._monitor_rects = [(0, 0, 1919, 1079), (1920, 0, 3839, 1079)]

    assert watcher._in_corner((2, 2)) is True
    assert watcher._in_corner((3837, 1077)) is True
    assert watcher._in_corner((960, 540)) is False
    assert metric_calls == 0


def test_loudspeaker_reuses_single_stream_across_three_sentence_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR54: Loudspeaker opens 1 OutputStream across a 3-sentence turn and closes it on end_turn()."""
    created = 0
    closed = 0

    class FakeStream:
        def __init__(self, **_kw: Any) -> None:
            nonlocal created
            created += 1

        def start(self) -> None:
            return None

        def write(self, _data: np.ndarray) -> None:
            return None

        def abort(self, **_kw: Any) -> None:
            return None

        def close(self, **_kw: Any) -> None:
            nonlocal closed
            closed += 1

    lib = SimpleNamespace(refresh=lambda: None, users=[], lock=threading.RLock())
    monkeypatch.setattr("openskydive.audio._shared_library", lambda: lib)
    monkeypatch.setattr("openskydive.audio._wasapi_device", lambda _k, _n="": 0)
    monkeypatch.setattr("openskydive.audio.sd.OutputStream", FakeStream)

    speaker = Loudspeaker()
    tone = np.zeros(RATE // 10, dtype=np.float32)
    for _ in range(3):
        assert speaker.play(tone, RATE) is True
    assert created == 1
    assert closed == 0
    speaker.end_turn()
    assert closed == 1


def test_board_expire_returns_changed_and_notification_fallback_backs_off() -> None:
    """CR54: Board.expire() reports whether marks changed; FallbackNotificationSource backs off denied probes."""
    now = [10.0]
    board = marks.Board(clock=lambda: now[0])
    board.add(Rect(0, 0, 50, 50), "box", "Save", ttl=5.0)
    assert board.expire() is False
    now[0] = 16.0
    assert board.expire() is True
    assert board.expire() is False

    status_calls = 0

    class DeniedPrimary:
        source_name = "WinRT"

        def status(self) -> notifications.AccessStatus:
            nonlocal status_calls
            status_calls += 1
            return "denied"

        def request_access(self) -> notifications.AccessStatus:
            return "denied"

        def fetch(self) -> list[notifications.RawNotification]:
            return []

    clock = [100.0]
    src = notifications.FallbackNotificationSource(
        DeniedPrimary(),
        notifications.UiaToastSource(read_toasts=list),
        clock=lambda: clock[0],
        backoff_s=60.0,
    )
    for _ in range(10):
        src.fetch()
        clock[0] += 1.0
    assert status_calls == 1
    clock[0] += 60.0
    src.fetch()
    assert status_calls == 2


def test_desktop_settled_snapshot_reuse_and_window_quick_call_zero_uia() -> None:
    """CR54: last_settled_snapshot consumes once and rejects stale goals; window_quick_call needs no UIA."""
    layout = _main_layout()
    win = Window(1, "Untitled - Notepad", "notepad.exe", "Notepad", Rect(0, 0, 800, 600), True, False, 10)
    snap = Snapshot(layout, (win,), win, (), 0)

    desk = desktop.Desktop(
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        SimpleNamespace(),
        [],  # type: ignore[arg-type]
    )
    desk._last_settled = (snap, "save file")
    # Wrong goal returns None and clears cache.
    assert desk.last_settled_snapshot("other goal") is None
    assert desk.last_settled_snapshot("save file") is None

    # Matching fresh goal returns snapshot once and consumes it.
    desk._last_settled = (snap, "save file")
    assert desk.last_settled_snapshot("save file") is snap
    assert desk.last_settled_snapshot("save file") is None

    # Stale (>2 s) snapshot is rejected.
    stale = Snapshot(layout, (win,), win, (), 0, taken_at=time.monotonic() - 5.0)
    desk._last_settled = (stale, "save file")
    assert desk.last_settled_snapshot("save file") is None

    # Zero-UIA window quick calls resolve press/scroll/arrange without any elements.
    found = quick.window_quick_call("scroll down", snap, lambda _name: False)
    assert found is not None and found.call.tool == "scroll" and found.call.args["direction"] == "down"
    found_key = quick.window_quick_call("press ctrl+s", snap, lambda _name: False)
    assert found_key is not None and found_key.call.tool == "press"
    # Element-dependent clicks return None so full UIA runs.
    assert quick.window_quick_call("click Save", snap, lambda _name: False) is None


def test_click_by_sight_preserves_r10_two_look(monkeypatch: pytest.MonkeyPatch) -> None:
    """CR54: Overlapping uia.at_point() and decider.matches() still enforces R10's second sight look before click."""
    layout = _main_layout()
    win = Window(1, "Editor", "editor.exe", "EditWin", Rect(0, 0, 800, 600), True, False, 10)
    snap = Snapshot(layout, (win,), win, (), 0)

    from PIL import Image

    from openskydive import win32
    from openskydive.policy import RUN, Verdict

    img = Image.new("RGB", (800, 600), (240, 240, 240))
    monkeypatch.setattr(screens, "capture", lambda region: img.resize((region.width, region.height)))
    monkeypatch.setattr(screens, "capture_lazy", lambda region: img.resize((region.width, region.height)))
    monkeypatch.setattr(win_mod, "foreground", lambda _excl=frozenset(): 1)
    monkeypatch.setattr(win_mod, "rect_of", lambda _hwnd: Rect(0, 0, 800, 600))
    monkeypatch.setattr(win32, "capture_blocked", lambda _hwnd: False)

    find_calls = 0

    class FakeGrounder:
        def find(self, _region: Rect, _target: str, _mask: Any = ()) -> Point:
            nonlocal find_calls
            find_calls += 1
            return Point(200, 150)

    class FakeDecider:
        def matches(self, _target: str, _jpeg: bytes) -> float:
            return 0.95

    class FakeUia:
        def at_point(self, _pt: Point, _hwnd: int) -> Element:
            return Element(0, "Button", "Save", Rect(180, 130, 220, 170), 1)

    class FakePolicy:
        def read(self, _window: Window) -> Verdict:
            return RUN

        def click_by_sight(self, *_a: Any, **_kw: Any) -> Verdict:
            return RUN

        def is_sensitive(self, _window: Window) -> bool:
            return False

    clicked: list[Point] = []
    desk = desktop.Desktop(
        SimpleNamespace(
            check_running=lambda: None,
            check=lambda _s: None,
            wait_idle=lambda *_a, **_kw: 0.0,
        ),  # type: ignore[arg-type]
        FakeUia(),  # type: ignore[arg-type]
        FakePolicy(),  # type: ignore[arg-type]
        SimpleNamespace(highlight=lambda *_a: None, point=lambda _p, _h: 0.0),  # type: ignore[arg-type]
        [],
        grounder=FakeGrounder(),  # type: ignore[arg-type]
        decider=FakeDecider(),  # type: ignore[arg-type]
        calibrated={"main"},
    )
    desk._inputs = SimpleNamespace(
        click=lambda pt, *_a, **_kw: clicked.append(pt),
    )  # type: ignore[assignment]
    desk._require_hit = lambda _pt, _w: None  # type: ignore[method-assign]
    desk._verify = lambda _s, _g, _b, _t: desktop.Outcome("ok", "clicked")  # type: ignore[method-assign]

    from openskydive.tools import Call

    out = desk._do_click_by_sight(Call("click_by_sight", {"what": "Save icon"}), snap, "click Save icon")
    assert out.status == "ok"
    assert find_calls == 2  # R10 two-look strictly preserved!
    assert clicked == [Point(200, 150)]
