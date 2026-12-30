"""watch_and_click: area mode inside a region, control mode for one control that stays put (CR63)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import desktop, tools, watch_click
from openskydive.desktop import EffectStatus, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.guard import Interrupted, Stopped
from openskydive.mcp_server import AGENT_ACTIONS
from openskydive.policy import Policy
from openskydive.repeat import LoopApprover
from openskydive.tools import Call, Choices, InvalidCallError
from test_cr59_typed_undo import FieldUia
from test_safety_parity import Asker, FixedGrounder, fake_desktop

NOTEPAD = window("Untitled - Notepad", "notepad.exe")
AREA = Rect(80, 90, 480, 390)
WIN = Rect(0, 0, 800, 600)
RED = (210, 30, 30)
BG = (25, 25, 25)


# --- pure parts: region, guard and blobs -------------------------------------------------------------------------


def test_region_parsing_and_rect() -> None:
    assert watch_click.parse_region("100, 200, 500, 800") == (100, 200, 500, 800)
    assert watch_click.region_rect(Rect(0, 0, 800, 600), (100, 100, 500, 500)) == Rect(80, 60, 400, 300)
    for bad in ("1,2,3", "0,0,-5,10", "300,0,200,100", "0,100,500,50", "a,b,c,d", "0,0,1001,500"):
        with pytest.raises(ValueError):
            watch_click.parse_region(bad)


def test_region_guard_spots_dialogs_but_not_scores() -> None:
    base = Image.new("L", (640, 480), 30)
    ref = watch_click.grid(base)
    dialog = base.copy()
    ImageDraw.Draw(dialog).rectangle((0, 0, 640, 160), fill=240)
    assert watch_click.outside(ref, watch_click.grid(dialog), Rect(160, 160, 480, 320)) is not None

    small = base.copy()
    ImageDraw.Draw(small).rectangle((600, 440, 620, 460), fill=60)  # ~30 grey levels: below DIFFERS, or tiny
    small2 = base.copy()
    ImageDraw.Draw(small2).rectangle((590, 430, 630, 470), fill=230)
    why = watch_click.outside(ref, watch_click.grid(small2), Rect(160, 160, 480, 320))
    assert why is None  # one 32 px block outside 1 % of the window is a score, not a dialog
    assert watch_click.outside(ref, watch_click.grid(small), Rect(160, 160, 480, 320)) is None

    over_base = base.copy()
    ImageDraw.Draw(over_base).rectangle((150, 150, 490, 330), fill=200)
    assert watch_click.over(ref, watch_click.grid(over_base), Rect(160, 160, 480, 320)) is not None
    tiny_inside = base.copy()
    ImageDraw.Draw(tiny_inside).rectangle((170, 170, 195, 195), fill=200)
    assert watch_click.over(ref, watch_click.grid(tiny_inside), Rect(160, 160, 480, 320)) is None


def test_blobs_in_finds_sized_blobs_only_inside() -> None:
    img = Image.new("RGB", (200, 200), BG)
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 10, 34, 34), fill=RED)  # 25 x 25
    draw.rectangle((120, 80, 145, 105), fill=RED)  # 26 x 26
    draw.rectangle((60, 160, 64, 164), fill=RED)  # tiny
    draw.rectangle((160, 150, 198, 198), fill=RED)  # too big
    rects = watch_click.blobs_in(img, RED, (24, 24), Point(100, 100))
    assert len(rects) == 2
    assert sorted(r.center for r in rects) == [Point(122, 122), Point(233, 193)]
    only_one = watch_click.blobs_in(img, RED, (24, 24), Point(100, 100), inside=Rect(90, 90, 160, 160))
    assert len(only_one) == 1 and only_one[0].center == Point(122, 122)


# --- the area loop -------------------------------------------------------------------------------------------------


class Scene:
    """A region where a red square appears at a list of stages; clicking advances the stage."""

    def __init__(self, stages: list[list[Point]], *, window_patch: tuple[int, object] | None = None) -> None:
        self.stages = stages
        self.stage = 0
        self.front = 100
        self.stop = False
        self.interrupt_on: int | None = None
        self.clicks: list[Point] = []
        self.window_patch = window_patch  # (stage from which it shows, fill colour for a big patch outside the area)
        self.over_patch_from: int | None = None

    def region_image(self, rect: Rect = AREA) -> Image.Image:
        img = Image.new("RGB", (rect.width, rect.height), BG)
        draw = ImageDraw.Draw(img)
        points = self.stages[min(self.stage, len(self.stages) - 1)]
        for p in points:
            x, y = p.x - rect.left, p.y - rect.top
            draw.rectangle((x - 12, y - 12, x + 11, y + 11), fill=RED)
        if self.over_patch_from is not None and self.stage >= self.over_patch_from:
            draw.rectangle((0, 0, rect.width, rect.height), fill=(220, 220, 220))
        return img

    def window_image(self) -> Image.Image:
        img = Image.new("RGB", (WIN.width, WIN.height), BG)
        sub = self.region_image()
        img.paste(sub, (AREA.left - WIN.left, AREA.top - WIN.top))
        if self.window_patch is not None and self.stage >= self.window_patch[0]:
            ImageDraw.Draw(img).rectangle((0, 0, 700, 80), fill=self.window_patch[1])  # type: ignore[arg-type]
        return img

    def hooks(self) -> watch_click.AreaHooks:
        def click(point: Point) -> None:
            self.clicks.append(point)
            if self.interrupt_on is not None and len(self.clicks) == self.interrupt_on:
                raise Interrupted("user mouse")
            self.stage += 1

        return watch_click.AreaHooks(
            capture_region=lambda: (AREA, self.region_image()),
            window_shot=lambda: (WIN, self.window_image()),
            click=click,
            foreground=lambda: self.front,
            check_running=lambda: (_ for _ in ()).throw(Stopped("stop")) if self.stop else None,
            clock=__import__("time").monotonic,
            sleep=lambda _s: None,
        )


def area_loop(scene: Scene, **kw) -> watch_click.LoopResult:
    first = scene.stages[0][0]
    return watch_click.run_area_loop(scene.hooks(), AREA, first, 100, "red square", **kw)


def test_area_loop_clicks_the_target_at_each_new_place_until_it_is_gone() -> None:
    scene = Scene([[Point(150, 150)], [Point(300, 200)], []])
    res = area_loop(scene)
    assert res.reason == "gone" and res.count == 2, res
    assert len(scene.clicks) == 2
    for got, want in zip(scene.clicks, (Point(150, 150), Point(300, 200)), strict=True):
        assert abs(got.x - want.x) <= 2 and abs(got.y - want.y) <= 2
    assert all(AREA.contains(p) for p in scene.clicks)


def test_area_loop_stops_when_a_dialog_appears_around_the_area() -> None:
    scene = Scene([[Point(150, 150)], [Point(300, 200)], [Point(250, 250)]], window_patch=(1, (240, 240, 240)))
    res = area_loop(scene)
    assert res.reason == "outside" and res.count == 1 and len(scene.clicks) == 1


def test_area_loop_stops_when_something_comes_over_the_area() -> None:
    scene = Scene([[Point(150, 150)], [Point(300, 200)]])
    scene.over_patch_from = 1
    res = area_loop(scene)
    assert res.reason == "over" and res.count == 1


def test_area_loop_stops_for_another_window_the_user_and_limits() -> None:
    # Another window to the front.
    scene = Scene([[Point(150, 150)], [Point(300, 200)]])
    orig_click = scene.hooks().click

    def change_front(point: Point) -> None:
        orig_click(point)
        scene.front = 999

    hooks = scene.hooks()
    hooks.foreground = lambda: scene.front
    hooks.click = change_front
    res = watch_click.run_area_loop(hooks, AREA, Point(150, 150), 100, "red square")
    assert res.reason == "front" and res.count == 1

    # The person moves the mouse.
    scene = Scene([[Point(150, 150)], [Point(300, 200)], [Point(350, 250)]])
    scene.interrupt_on = 2
    res = area_loop(scene)
    assert res.reason == "user" and res.count == 1

    # Limits.
    scene = Scene([[Point(150, 150)], [Point(150, 150)], [Point(150, 150)], [Point(150, 150)]])
    res = area_loop(scene, max_clicks=2)
    assert res.reason == "count" and res.count == 2

    scene = Scene([[Point(150, 150)]])
    scene.stop = True
    res = area_loop(scene)
    assert res.reason == "stopped" and res.count == 0


# --- the control loop ----------------------------------------------------------------------------------------------


class ControlHands:
    def __init__(self, button) -> None:
        self.button = button
        self._ui = Asker(answer=True)
        self.calls: list[Call] = []
        self.on_perform = lambda _self: None

    def observe(self, goal: str):
        return snapshot(self.button, active=NOTEPAD) if self.button is not None else snapshot(active=NOTEPAD)

    def perform(self, call: Call, seen, goal: str) -> Outcome:
        self.calls.append(call)
        self.on_perform(self)
        return Outcome("ok", "clicked", effect=EffectStatus.VERIFIED)


def test_control_loop_clicks_while_the_control_stays_put_and_stops_when_it_moves_or_is_gone() -> None:
    from dataclasses import replace

    box = element("Button", "Next", id=1, hwnd=100)
    hands = ControlHands(box)
    res = watch_click.run_control_loop(
        hands, SimpleNamespace(check_running=lambda: None), hands._ui, "Next", "go", max_clicks=3, interval_s=0
    )
    assert res.reason == "count" and res.count == 3 and len(hands.calls) == 3

    hands = ControlHands(box)
    hands.on_perform = lambda h: setattr(h, "button", replace(box, rect=Rect(400, 400, 500, 430)))
    res = watch_click.run_control_loop(
        hands, SimpleNamespace(check_running=lambda: None), hands._ui, "Next", "go", max_clicks=5, interval_s=0
    )
    assert res.reason == "moved" and res.count == 1 and len(hands.calls) == 1

    hands = ControlHands(box)
    hands.on_perform = lambda h: setattr(h, "button", None)
    res = watch_click.run_control_loop(
        hands, SimpleNamespace(check_running=lambda: None), hands._ui, "Next", "go", max_clicks=5, interval_s=0
    )
    assert res.reason == "gone" and res.count == 1


def test_loop_approver_asks_again_for_strict_questions_only() -> None:
    calls: list[Question] = []

    class Recording(Asker):
        def confirm(self, question):
            calls.append(question)
            return True

    approver = LoopApprover(Recording())  # type: ignore[arg-type]
    approver.begin_round("click", "Send", 100, "Mail")
    strict = SimpleNamespace(strict=True, lasting=False, text="Send?", why="")
    ordinary = SimpleNamespace(strict=False, lasting=False, text="Click?", why="")
    approver.confirm(strict)
    approver.confirm(strict)
    assert len(calls) == 2
    approver.confirm(ordinary)
    approver.confirm(ordinary)
    assert len(calls) == 3


# --- through Desktop.perform ---------------------------------------------------------------------------------------


class AdvancingInputs:
    """Records clicks and moves the scene on after each one."""

    def __init__(self, scene: Scene) -> None:
        self.scene = scene
        self.clicks: list[Point] = []

    def click(self, point: Point, _kind: str, _layout: object, _since: float) -> None:
        self.clicks.append(point)
        self.scene.stage += 1

    def press(self, *_args: object) -> None:
        return None

    def wheel(self, *_args: object) -> None:
        return None


def make_area_desk(monkeypatch: pytest.MonkeyPatch, scene: Scene, point: Point, asker: Asker | None = None) -> Any:
    asker = asker or Asker(answer=True)
    hands = fake_desktop(Policy("watch and click"), asker, grounder=FixedGrounder(point))
    hands._inputs = AdvancingInputs(scene)  # type: ignore[assignment]
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _own=frozenset(): [NOTEPAD])
    monkeypatch.setattr(desktop.windows, "foreground", lambda _own=frozenset(): scene.front)
    monkeypatch.setattr(desktop.windows, "rect_of", lambda _hwnd: WIN)
    monkeypatch.setattr(desktop.win32, "capture_blocked", lambda _hwnd: False)
    monkeypatch.setattr(desktop.screens, "capture", lambda rect: scene.region_image(rect))
    hands._pixels = lambda _w, _layout=None: (WIN, scene.window_image())  # type: ignore[method-assign]
    hands._picture_mask = lambda _s, **_kw: []  # type: ignore[method-assign]
    return hands


def test_desktop_area_mode_clicks_and_asks_once(monkeypatch: pytest.MonkeyPatch) -> None:
    scene = Scene([[Point(150, 150)], [Point(250, 200)], []])
    asker = Asker(answer=True)
    hands = make_area_desk(monkeypatch, scene, Point(150, 150), asker)
    seen = snapshot(active=NOTEPAD)
    outcome = hands.perform(  # type: ignore[attr-defined]
        Call(
            "watch_and_click",
            {"what": "red square", "region": "100,150,600,650", "max_seconds": "10", "max_clicks": "20"},
        ),
        seen,
        "watch and click",
    )
    assert outcome.status == "ok", outcome.text
    assert "2 times" in outcome.text
    # RecordingInputs recorded the clicks, and only the approval question was asked.
    assert len(hands._inputs.clicks) == 2  # type: ignore[attr-defined]
    assert len(asker.asked) <= 1


def test_desktop_area_mode_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    scene = Scene([[Point(150, 150)]])
    hands = make_area_desk(monkeypatch, scene, Point(150, 150))
    seen = snapshot(active=NOTEPAD)

    bad_region = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "square", "region": "1,2,3"}), seen, "watch"
    )
    assert bad_region.status == "failed"

    tiny = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "square", "region": "0,0,10,10"}), seen, "watch"
    )
    assert tiny.status == "failed" and "too small" in tiny.text

    hands._picture_mask = lambda _s, **_kw: [Rect(70, 80, 100, 120)]  # type: ignore[method-assign]
    secret = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "square", "region": "100,150,600,650"}), seen, "watch"
    )
    assert secret.status == "failed" and "protected" in secret.text
    assert scene.clicks == []

    hands._picture_mask = lambda _s, **_kw: []  # type: ignore[method-assign]
    hands._scope = SimpleNamespace(refusal=lambda: "only in Notepad", holds=lambda *_a, **_k: False)  # type: ignore[attr-defined]
    private = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "square", "region": "100,150,600,650"}), seen, "watch"
    )
    assert private.refused and hands._inputs.clicks == []  # type: ignore[attr-defined]

    hands._scope = None  # type: ignore[attr-defined]
    hands._grounder = None  # type: ignore[attr-defined]
    blind = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "square", "region": "100,150,600,650"}), seen, "watch"
    )
    assert blind.status == "failed" and "vision model" in blind.text


class ButtonUia(FieldUia):
    """Accessibility that can also activate a control the way the real one does."""

    def activate(self, _element: object, background: bool = False) -> bool:
        return True


def test_desktop_control_mode_clicks_a_named_control(monkeypatch: pytest.MonkeyPatch) -> None:
    next_button = element("Button", "Next", id=1, hwnd=100, rect=Rect(300, 200, 360, 230))
    uia = ButtonUia({100: (next_button,)})
    hands = fake_desktop(Policy("click Next three times"), Asker(answer=True), uia=uia)
    seen = snapshot(next_button, active=NOTEPAD)
    monkeypatch.setattr(desktop.screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(desktop.windows, "list_windows", lambda _own=frozenset(): [NOTEPAD])
    monkeypatch.setattr(desktop.windows, "foreground", lambda _own=frozenset(): NOTEPAD.hwnd)
    monkeypatch.setattr(desktop.windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(desktop.win32, "wake_accessibility", lambda _hwnd: False)
    result = hands.perform(  # type: ignore[attr-defined]
        Call("watch_and_click", {"what": "Next", "max_clicks": "3", "max_seconds": "5"}), seen, "click Next"
    )
    assert result.status == "ok" and "3 times" in result.text


# --- schema and limits ---------------------------------------------------------------------------------------------


def test_watch_and_click_schema_bounds() -> None:
    call = tools.validate(
        {"action": {"tool": "watch_and_click", "what": "red square", "region": "100,100,500,500"}}, Choices()
    )
    assert call.tool == "watch_and_click"
    for args in (
        {"what": "x", "region": "10,10,5,20"},
        {"what": "x", "max_seconds": "500"},
        {"what": "x", "max_clicks": "0"},
        {"what": "x", "max_clicks": "many"},
    ):
        with pytest.raises(InvalidCallError):
            tools.validate({"action": {"tool": "watch_and_click", **args}}, Choices())
    assert "watch_and_click" not in AGENT_ACTIONS
