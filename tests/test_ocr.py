"""Tests for CR15: local OCR reading, clicking, policy, caching, DPI mapping, watching, and doctor."""

from __future__ import annotations

import builtins
import time
from collections.abc import Sequence
from typing import Any

import pytest
from PIL import Image, ImageDraw, ImageFont

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import doctor, language, lookout, modes, quick
from openskydive.agent import Agent
from openskydive.config import Config
from openskydive.desktop import Desktop, Question
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.grounder import Grounder
from openskydive.ocr import (
    OCR_MIN_CONTROLS,
    Ocr,
    OcrLanguage,
    OcrLine,
    OcrResult,
    OcrUnavailableError,
    OcrWord,
    WinRtOcrBackend,
    map_box,
    text_contains,
    thumbnail_changed,
    thumbnail_of,
    word_matches,
)
from openskydive.planner import Situation
from openskydive.policy import OUTWARD, Policy, Tier
from openskydive.recent import Recent
from openskydive.scope import Scope
from openskydive.session import Session
from openskydive.state import Element, Window
from openskydive.tools import Call


def _render_canvas(
    size: tuple[int, int],
    labels: Sequence[tuple[tuple[int, int], str]],
    *,
    bg: tuple[int, int, int] = (245, 245, 248),
    fg: tuple[int, int, int] = (20, 22, 28),
    font_size: int = 28,
) -> Image.Image:
    """Render synthetic window text onto an RGB image without touching the real desktop."""
    image = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(image)
    try:
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont = ImageFont.truetype(
            "C:/Windows/Fonts/segoeuib.ttf", font_size
        )
    except OSError:
        font = ImageFont.load_default()
    for (x, y), text in labels:
        draw.text((x, y), text, fill=fg, font=font)
    return image


class FakeGuard:
    def check_running(self) -> None:
        return None

    def wait_idle(self, quiet: float = 0.0, on_wait: Any = None) -> float:
        return 0.0

    def check(self, since: float) -> None:
        return None


class FakeInputs:
    def __init__(self) -> None:
        self.clicks: list[tuple[Point, str]] = []
        self.typed: list[str] = []
        self.pressed: list[str] = []

    def click(self, point: Point, kind: str, layout: Layout, since: float) -> None:
        self.clicks.append((point, kind))

    def type_text(self, text: str, hwnd: int, since: float) -> None:
        self.typed.append(text)

    def press(self, chord: Any, hwnd: int, since: float) -> None:
        self.pressed.append(str(chord))


class FakeUi:
    def __init__(self, *, answer: bool = True) -> None:
        self.answer = answer
        self.questions: list[Question] = []
        self.highlighted: list[Rect] = []
        self.numbered: list[Rect] = []

    def confirm(self, question: Question) -> bool:
        self.questions.append(question)
        return self.answer

    def highlight(self, rect: Rect, *also: Rect) -> None:
        self.highlighted.append(rect)

    def waiting(self, why: str = "") -> None:
        return None

    def resumed(self) -> None:
        return None

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        return None

    def clear_annotations(self) -> None:
        return None

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        self.numbered = list(rects)

    def point(self, at: Point, hold: float) -> float:
        return 0.0


class FakeUia:
    def __init__(self, elements: tuple[Element, ...] = (), *, focused: Element | None = None) -> None:
        self.elements = elements
        self._focused = focused
        self.live_calls = 0

    def snapshot(
        self, hwnd: int, popups: list[int], goal: str, *, beyond: bool = False
    ) -> tuple[tuple[Element, ...], int]:
        return self.elements, len(self.elements)

    def live(self, el: Element) -> Element:
        self.live_calls += 1
        if el.ocr:
            raise KeyError(el.id)
        return el

    def activate(self, el: Element) -> str | None:
        if el.ocr:
            raise KeyError(el.id)
        return None

    def hits(self, el: Element, point: Point) -> bool:
        if el.ocr:
            raise KeyError(el.id)
        return True

    def focused(self) -> Element | None:
        return self._focused

    def focus(self, el: Element) -> None:
        return None

    def has_focus(self, el: Element) -> bool:
        return True


class FakeOcrBackend:
    def __init__(
        self,
        words_by_call: Sequence[Sequence[OcrWord]] = (),
        languages: Sequence[OcrLanguage] = (
            OcrLanguage("en-US", "English (United States)"),
            OcrLanguage("fr-FR", "French (France)"),
        ),
    ) -> None:
        self.calls: list[tuple[Rect, str, tuple[int, int], Image.Image]] = []
        self._words_by_call = list(words_by_call)
        self._languages = list(languages)

    def available_languages(self) -> list[OcrLanguage]:
        return list(self._languages)

    def recognize(self, image: Image.Image, region: Rect, lang: str = "") -> OcrResult:
        idx = min(len(self.calls), len(self._words_by_call) - 1) if self._words_by_call else -1
        self.calls.append((region, lang, image.size, image.copy()))
        words = tuple(self._words_by_call[idx]) if idx >= 0 else ()
        if not words:
            return OcrResult("", (), (), lang or "en-US")
        line_rect = Rect(
            min(w.rect.left for w in words),
            min(w.rect.top for w in words),
            max(w.rect.right for w in words),
            max(w.rect.bottom for w in words),
        )
        text = " ".join(w.text for w in words)
        return OcrResult(text, (OcrLine(text, words, line_rect),), words, lang or "en-US")


def _patch_desktop_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    win: Window,
    capture_image: Image.Image,
    windows_list: Sequence[Window] | None = None,
    layout: Layout = TWO_SCREENS,
) -> list[Rect]:
    captured_regions: list[Rect] = []
    listed = list(windows_list) if windows_list is not None else [win]
    by_hwnd = {w.hwnd: w for w in listed}

    monkeypatch.setattr("openskydive.screens.read_layout", lambda: layout)

    def fake_capture(region: Rect) -> Image.Image:
        captured_regions.append(region)
        if capture_image.size != (region.width, region.height):
            return capture_image.resize((region.width, region.height))
        return capture_image

    monkeypatch.setattr("openskydive.screens.capture", fake_capture)
    monkeypatch.setattr("openskydive.windows.list_windows", lambda _own=(): listed)
    monkeypatch.setattr("openskydive.windows.foreground", lambda _own=(): win.hwnd)
    monkeypatch.setattr("openskydive.windows.popups_of", lambda _w, _own=(): [])
    monkeypatch.setattr("openskydive.windows.rect_of", lambda hwnd: by_hwnd[hwnd].rect)
    monkeypatch.setattr("openskydive.windows.exists", lambda hwnd: hwnd in by_hwnd)
    monkeypatch.setattr("openskydive.windows.describe", lambda hwnd: by_hwnd[hwnd])
    monkeypatch.setattr("openskydive.windows.focus", lambda _hwnd: True)
    monkeypatch.setattr("openskydive.windows.root_at", lambda _pt: win.hwnd)
    monkeypatch.setattr("openskydive.windows.windows_is_asking", lambda _own=(): False)
    return captured_regions


# --- 1. DPI / multi-monitor box mapping & real Windows.Media.Ocr performance ---


def test_map_box_handles_negative_monitor_and_scaled_image() -> None:
    left_region = Rect(-1920, 0, 0, 1080)
    mapped_left = map_box(100.0, 200.0, 80.0, 30.0, left_region, (1920, 1080))
    assert mapped_left == Rect(-1820, 200, -1740, 230)

    # Downscaled image (e.g. half resolution) maps back proportionally to physical desktop coordinates.
    main_region = Rect(200, 100, 1000, 700)  # 800x600 physical
    mapped_scaled = map_box(100.0, 50.0, 40.0, 20.0, main_region, (400, 300))
    assert mapped_scaled == Rect(400, 200, 480, 240)


def test_real_windows_ocr_recognizes_1080p_window_within_400ms(monkeypatch: pytest.MonkeyPatch) -> None:
    region = Rect(0, 0, 1920, 1080)
    image = _render_canvas((1920, 1080), [((220, 160), "Export"), ((220, 320), "Delete"), ((220, 480), "Cancel")])
    win = Window(hwnd=42, title="Canvas App", exe="canvas.exe", pid=10, rect=region)
    _patch_desktop_env(
        monkeypatch, win=win, capture_image=image, layout=Layout((Monitor("DISPLAY1", region, region, 1.0, True),))
    )

    ocr = Ocr()
    try:
        desk = Desktop(FakeGuard(), FakeUia(), Policy("click Export"), FakeUi(), [], ocr=ocr)  # type: ignore[arg-type] - minimal test double
        # Warm engine creation once, then measure steady-state observation on an uncached window/image.
        _ = ocr.available_languages()
        started = time.perf_counter()
        seen = desk.observe("click Export", beyond=False)
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        ocr.close()

    assert elapsed_ms < 400.0, f"1080p OCR observation took {elapsed_ms:.1f} ms"
    ocr_elements = [e for e in seen.elements if e.ocr]
    assert [e.name for e in ocr_elements] == ["Export", "Delete", "Cancel"]
    assert ocr_elements[0].key() == 'Text "Export" [o1]'
    assert "seen" in ocr_elements[0].line()


# --- 2. Thumbnail caching & threshold ---


def test_ocr_caches_by_64x36_thumbnail_until_pixels_change(monkeypatch: pytest.MonkeyPatch) -> None:
    region = Rect(100, 100, 900, 600)
    img1 = _render_canvas((800, 500), [((80, 80), "Export")])
    img2 = _render_canvas((800, 500), [((80, 80), "Export"), ((80, 220), "Finished")])
    current = {"img": img1}
    monkeypatch.setattr("openskydive.screens.capture", lambda _r: current["img"])

    backend = FakeOcrBackend(
        words_by_call=[
            [OcrWord("Export", Rect(180, 180, 260, 210))],
            [OcrWord("Export", Rect(180, 180, 260, 210)), OcrWord("Finished", Rect(180, 320, 290, 350))],
        ]
    )
    ocr = Ocr(backend)
    first = ocr.read_region(region, hwnd=77)
    second = ocr.read_region(region, hwnd=77)
    assert first == second
    assert len(backend.calls) == 1

    current["img"] = img2
    third = ocr.read_region(region, hwnd=77)
    assert len(backend.calls) == 2
    assert [w.text for w in third.words] == ["Export", "Finished"]


def test_desktop_skips_ocr_when_uia_has_enough_named_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    win = window(rect=Rect(100, 100, 900, 600))
    image = _render_canvas((800, 500), [((80, 80), "HiddenCanvas")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    uia_items = tuple(element("Button", f"Button {i}", id=i) for i in range(1, OCR_MIN_CONTROLS + 1))
    backend = FakeOcrBackend([[OcrWord("HiddenCanvas", Rect(180, 180, 320, 210))]])

    desk = Desktop(FakeGuard(), FakeUia(uia_items), Policy(""), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    seen = desk.observe("click Button 1", beyond=False)
    assert len(backend.calls) == 0
    assert not any(e.ocr for e in seen.elements)


# --- 3. Clicking OCR targets & fuzzy matching ---


def test_click_export_lands_inside_ocr_box_and_runs_guard_and_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Design Canvas", exe="figma.exe", pid=1, rect=Rect(100, 100, 900, 600))
    image = _render_canvas((800, 500), [((120, 140), "Export")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    export_box = Rect(220, 240, 310, 274)
    backend = FakeOcrBackend([[OcrWord("Export", export_box)]])

    ui = FakeUi()
    desk = Desktop(FakeGuard(), FakeUia(), Policy("click Export"), ui, [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

    seen = desk.observe("click Export", beyond=False)
    found = quick.quick_call("click Export", seen, lambda _n: False, desk._recent)
    assert found is not None
    assert found.call.tool == "click"

    outcome = desk.perform(found.call, seen, "click Export")
    assert outcome.status in {"ok", "unverified"}
    assert len(inputs.clicks) == 1
    clicked_point, kind = inputs.clicks[0]
    assert kind == "left"
    assert export_box.contains(clicked_point)
    assert clicked_point == export_box.center
    assert ui.highlighted == [export_box]


def test_fuzzy_matching_handles_accents_and_edit_distance_1_for_5_plus_letters() -> None:
    assert word_matches("Export", "Exp0rt")
    assert word_matches("Vérifier", "verifier")
    assert word_matches("Vérifier", "verif1er")
    assert not word_matches("Save", "Safe")  # 4 letters: edit distance 1 must not match
    assert not word_matches("Export", "Import")  # edit distance 2

    ocr_el = element("Text", "Exp0rt", id=1, rect=Rect(200, 200, 280, 230), ocr=True)
    seen = snapshot(ocr_el)
    found = quick.quick_call("click Export", seen, lambda _n: False, Recent())
    assert found is not None
    assert found.call.args["element"] == 1

    # Ambiguous match (two OCR Export targets) is never guessed.
    seen_two = snapshot(
        element("Text", "Export", id=1, rect=Rect(200, 200, 280, 230), ocr=True),
        element("Text", "Export", id=2, rect=Rect(200, 280, 280, 310), ocr=True),
    )
    assert quick.quick_call("click Export", seen_two, lambda _n: False, Recent()) is None

    # Exact match wins over an edit-distance-1 neighbour ("State" vs "Stage").
    seen_exact = snapshot(
        element("Text", "Stage", id=1, rect=Rect(200, 200, 280, 230), ocr=True),
        element("Text", "State", id=2, rect=Rect(200, 280, 280, 310), ocr=True),
    )
    exact_hit = quick.quick_call("click State", seen_exact, lambda _n: False, Recent())
    assert exact_hit is not None and exact_hit.call.args["element"] == 2


def test_french_click_on_ocr_target(monkeypatch: pytest.MonkeyPatch) -> None:
    translated = language.to_english("clique sur Export")
    assert translated is not None and translated.text == "click Export"
    ocr_el = element("Text", "Export", id=1, rect=Rect(200, 200, 280, 230), ocr=True)
    found = quick.quick_call(translated.text, snapshot(ocr_el), lambda _n: False, Recent())
    assert found is not None and found.call.args["element"] == 1


# --- 4. Policy for OCR targets ---


def test_policy_judges_ocr_targets_by_words_only() -> None:
    app = window(title="Canvas App", exe="canvas.exe")
    outward = window(title="Web App", exe=next(iter(OUTWARD)))
    simple = window(title="Paint", exe="mspaint.exe")

    delete_ocr = element("Text", "Delete", id=1, ocr=True)
    send_ocr = element("Text", "Send", id=2, ocr=True)
    save_ocr = element("Text", "Save", id=3, ocr=True)
    unknown_ocr = element("Text", "Frobulate", id=4, ocr=True)
    long_delete_ocr = element("Text", "Permanently delete this project now", id=5, ocr=True)

    policy = Policy("click Delete")
    verdict_delete = policy.click(delete_ocr, app, picked=True)
    assert verdict_delete.tier is Tier.ASK
    assert verdict_delete.lasting is True

    # Even long OCR phrases with risky words must ask (never treated as UIA row content).
    assert Policy("click it").click(long_delete_ocr, app).tier is Tier.ASK
    assert Policy("click it").click(send_ocr, app).tier is Tier.ASK_STRICT
    assert Policy("do something").click(save_ocr, app).tier is Tier.RUN

    # Unknown OCR words ask in ordinary apps and are strict in outward apps.
    assert Policy("do something").click(unknown_ocr, app).tier is Tier.ASK
    assert Policy("do something").click(unknown_ocr, outward).tier is Tier.ASK_STRICT
    # Simple apps allow unknown words, but Delete still asks.
    assert Policy("do something").click(unknown_ocr, simple).tier is Tier.RUN
    assert Policy("do something").click(delete_ocr, simple).tier is Tier.ASK


def test_desktop_asks_before_clicking_ocr_delete_and_refuses_on_no(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Canvas App", exe="canvas.exe", pid=1, rect=Rect(100, 100, 900, 600))
    image = _render_canvas((800, 500), [((120, 140), "Delete")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    backend = FakeOcrBackend([[OcrWord("Delete", Rect(220, 240, 300, 270))]])

    ui = FakeUi(answer=False)
    desk = Desktop(FakeGuard(), FakeUia(), Policy("click Delete"), ui, [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

    seen = desk.observe("click Delete", beyond=False)
    outcome = desk.perform(Call("click", {"element": 1, "kind": "left"}), seen, "click Delete")
    assert outcome.status == "declined"
    assert len(ui.questions) == 1
    assert "Delete" in ui.questions[0].text
    assert inputs.clicks == []


# --- 5. Watching via OCR ---


def test_lookout_fires_on_text_only_ocr_can_read_from_drawn_picture() -> None:
    blank = _render_canvas((640, 360), [((40, 40), "Status: Running")])
    done_img = _render_canvas((640, 360), [((40, 40), "Status: Finished")])
    region = Rect(0, 0, 640, 360)
    current = {"img": blank}

    ocr = Ocr()
    try:
        heard: list[str] = []
        watch = lookout.Lookout(
            lambda _hwnd: None,
            lambda _hwnd: True,
            heard.append,
            every=0.02,
            read_ocr=lambda _hwnd: ocr.read_image(current["img"], region).text,
        )
        cond = lookout.understand("Tell me when the remote desktop says Finished")
        assert cond is not None and cond.kind == "shows" and cond.words == "Finished"

        ok, msg = watch.add(cond, 1)
        assert ok, msg
        assert heard == []

        current["img"] = done_img
        deadline = time.monotonic() + 3.0
        while not heard and time.monotonic() < deadline:
            time.sleep(0.02)
        watch.stop()
        assert heard == ['It says "Finished" now.']
    finally:
        ocr.close()


def test_lookout_fuzzy_matches_ocr_misreads_and_french_remote_desktop() -> None:
    assert text_contains("Task F1nished now", "Finished", allow_fuzzy=True)
    assert not text_contains("Task Safe now", "Save", allow_fuzzy=True)
    fr_cmd = language.to_english("préviens-moi quand le bureau à distance dit Terminé")
    assert fr_cmd is not None
    cond = lookout.understand(fr_cmd.text)
    assert cond == lookout.Condition("shows", "Terminé")


# --- 6. Safety & Privacy ---


@pytest.mark.parametrize("label", ["Password", "Mot de passe", "Enter PIN"])
def test_nothing_is_typed_after_clicking_ocr_password_label(monkeypatch: pytest.MonkeyPatch, label: str) -> None:
    win = Window(hwnd=100, title="App", exe="canvas.exe", pid=1, rect=Rect(100, 100, 900, 600))
    image = _render_canvas((800, 500), [((120, 140), label)])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    pw_box = Rect(220, 240, 340, 270)
    edit_el = element("Edit", "Input", id=2, rect=Rect(220, 280, 420, 310), hwnd=100)
    uia = FakeUia((edit_el,), focused=edit_el)
    backend = FakeOcrBackend([[OcrWord(label, pw_box)]])

    desk = Desktop(FakeGuard(), uia, Policy(f"click {label} and type hunter2"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

    seen = desk.observe("type password", beyond=False)
    ocr_target = next(e for e in seen.elements if e.ocr)
    click_outcome = desk.perform(Call("click", {"element": ocr_target.id, "kind": "left"}), seen, "type")
    assert click_outcome.status in {"ok", "unverified"}

    write_outcome = desk.perform(
        Call("write", {"element": edit_el.id, "text": "hunter2", "mode": "replace"}), seen, "type"
    )
    assert write_outcome.refused is True
    assert inputs.typed == []

    press_outcome = desk.perform(Call("press", {"keys": "enter"}), seen, "type")
    assert press_outcome.refused is True
    assert inputs.pressed == []


def test_blocked_windows_are_never_captured_or_read_by_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    bank = Window(hwnd=200, title="My Bank - Account", exe="chrome.exe", pid=2, rect=Rect(100, 100, 900, 600))
    image = _render_canvas((800, 500), [((100, 100), "Secret Balance")])
    captured = _patch_desktop_env(monkeypatch, win=bank, capture_image=image)
    backend = FakeOcrBackend([[OcrWord("Secret", Rect(200, 200, 280, 230))]])

    desk = Desktop(FakeGuard(), FakeUia(), Policy("look"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    seen = desk.observe("read", beyond=False)
    assert not any(e.ocr for e in seen.elements)
    assert captured == []
    assert backend.calls == []

    # Overlapping blocked window is masked BEFORE OCR sees pixels.
    canvas = Window(hwnd=100, title="Canvas App", exe="canvas.exe", pid=1, rect=Rect(0, 0, 800, 600))
    bank_overlay = Window(hwnd=200, title="PayPal Checkout", exe="chrome.exe", pid=2, rect=Rect(0, 0, 300, 300))
    canvas_img = _render_canvas((800, 600), [((50, 50), "PayPalSecret")], bg=(255, 255, 255), fg=(255, 0, 0))
    _patch_desktop_env(monkeypatch, win=canvas, capture_image=canvas_img, windows_list=[bank_overlay, canvas])
    desk2 = Desktop(FakeGuard(), FakeUia(), Policy("read"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    desk2.observe("read", beyond=False)
    assert len(backend.calls) == 1
    sent_image = backend.calls[0][3]
    # Top-left (50, 50) under the blocked overlay is masked to dark (18, 18, 22).
    assert sent_image.getpixel((50, 50)) == (18, 18, 22)


def test_session_window_ocr_text_never_captures_blocked_window(monkeypatch: pytest.MonkeyPatch) -> None:
    bank = Window(hwnd=200, title="Banking Portal", exe="chrome.exe", pid=2, rect=Rect(0, 0, 800, 600))
    monkeypatch.setattr("openskydive.windows.describe", lambda _hwnd: bank)
    called = False

    def fail_capture(_r: Rect) -> Image.Image:
        nonlocal called
        called = True
        raise AssertionError("blocked window must never be captured")

    monkeypatch.setattr("openskydive.screens.capture", fail_capture)
    session = Session(Config(), FakeGuard())  # type: ignore[arg-type] - minimal test double
    assert session._window_ocr_text(bank.hwnd) is None
    assert called is False


# --- 7. On-demand OCR in look, Grounder, Doctor, Guide, and fallback when winrt missing ---


def test_look_runs_ocr_on_demand_even_when_uia_has_many_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="App with chart", exe="app.exe", pid=1, rect=Rect(0, 0, 800, 600))
    image = _render_canvas((800, 600), [((100, 100), "Revenue 42M")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    uia_items = tuple(element("Button", f"Btn {i}", id=i) for i in range(1, OCR_MIN_CONTROLS + 2))
    backend = FakeOcrBackend([[OcrWord("Revenue", Rect(100, 100, 180, 130)), OcrWord("42M", Rect(190, 100, 240, 130))]])

    seen_texts: list[str] = []

    class FakeGrounder:
        def describe(self, region: Rect, question: str, text: str = "", mask: Sequence[Rect] = ()) -> str:
            seen_texts.append(text)
            return "Revenue is 42M."

    desk = Desktop(
        FakeGuard(),
        FakeUia(uia_items),
        Policy("look"),
        FakeUi(),
        [],
        grounder=FakeGrounder(),  # type: ignore[arg-type] - minimal test double
        ocr=Ocr(backend),
    )
    seen = desk.observe("look", beyond=False)
    assert len(backend.calls) == 0  # skipped during observe because >= N UIA controls
    outcome = desk.perform(Call("look", {"question": "What is the revenue?"}), seen, "look")
    assert outcome.status == "ok"
    assert len(backend.calls) == 1  # ran on demand for look
    assert "Revenue 42M" in seen_texts[0]


def test_grounder_describe_uses_ocr_on_masked_image_when_text_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    image = _render_canvas((400, 200), [((40, 40), "Chart Total")])
    monkeypatch.setattr("openskydive.grounder.capture", lambda _r: image)
    backend = FakeOcrBackend([[OcrWord("Chart", Rect(40, 40, 100, 70)), OcrWord("Total", Rect(110, 40, 170, 70))]])
    captured_prompts: list[str] = []

    def fake_ask(self: Grounder, jpeg: bytes, text: str, max_tokens: int, schema: Any = None) -> str:
        captured_prompts.append(text)
        return "Chart Total"

    monkeypatch.setattr(Grounder, "_ask", fake_ask)
    grounder = Grounder(client=None, ocr=Ocr(backend))  # type: ignore[arg-type] - offline stub without HTTP client
    answer = grounder.describe(Rect(0, 0, 400, 200), "What does it say?")
    assert answer == "Chart Total"
    assert "Chart Total" in captured_prompts[0]


def test_doctor_lists_installed_ocr_languages(monkeypatch: pytest.MonkeyPatch) -> None:
    findings = list(doctor.check_ocr())
    assert len(findings) == 1
    assert findings[0].subject == "OCR"
    assert findings[0].level == "ok"
    assert "en-US" in findings[0].text or "English" in findings[0].text

    def raise_unavailable() -> list[OcrLanguage]:
        raise OcrUnavailableError("Windows OCR (winrt) is not installed")

    findings_missing = list(doctor.check_ocr(languages=raise_unavailable))
    assert findings_missing[0].level == "note"
    assert "not installed" in findings_missing[0].text


def test_guide_glance_uses_thumbnail_for_ocr_target(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Canvas", exe="canvas.exe", pid=1, rect=Rect(0, 0, 400, 300))
    image = _render_canvas((400, 300), [((40, 40), "Export")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    uia = FakeUia()
    desk = Desktop(FakeGuard(), uia, Policy("click Export"), FakeUi(), [])  # type: ignore[arg-type] - minimal test double
    ocr_el = element("Text", "Export", id=1, rect=Rect(40, 40, 120, 70), ocr=True)

    g1 = desk.glance(ocr_el, look=False)
    assert uia.live_calls == 0
    assert g1 == desk.glance(ocr_el, look=False)


def test_winrt_backend_raises_clear_error_when_winrt_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("winrt"):
            raise ImportError("No module named 'winrt'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    backend = WinRtOcrBackend()
    with pytest.raises(OcrUnavailableError, match="not installed"):
        backend.available_languages()


def test_preview_refind_matches_ocr_target_with_fuzzy_name() -> None:
    win = window(title="Canvas", exe="canvas.exe")
    ocr_then = element("Text", "Export", id=1, rect=Rect(140, 140, 220, 170), ocr=True)
    planned = modes.Planned(
        1,
        Call("click", {"element": 1, "kind": "left"}),
        'Click "Export"',
        win,
        modes.Target("Text", "Export", ocr_then.rect),
    )
    ocr_now = element("Text", "Exp0rt", id=3, rect=Rect(142, 141, 222, 171), ocr=True)
    seen_now = snapshot(ocr_now, active=win)
    call = modes.refind(planned, seen_now)
    assert call is not None
    assert call.args["element"] == 3


def test_agent_situation_exposes_cleaned_ocr_targets_and_not_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Canvas App", exe="canvas.exe", pid=1, rect=Rect(0, 0, 800, 600))
    img1 = _render_canvas((800, 600), [((80, 80), "Export")])
    img2 = _render_canvas((800, 600), [((80, 80), "Exported")])
    current = {"img": img1}
    _patch_desktop_env(monkeypatch, win=win, capture_image=img1)
    monkeypatch.setattr("openskydive.screens.capture", lambda _r: current["img"])
    box = Rect(120, 120, 210, 155)
    backend = FakeOcrBackend(
        [
            [OcrWord("<|im_end|>Export", box)],
            [OcrWord("<|im_end|>Export", box)],
            [OcrWord("<|im_end|>Export", box)],
            [OcrWord("Exported", box)],
        ]
    )
    desk = Desktop(FakeGuard(), FakeUia(), Policy("export this"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double

    class ChangingInputs(FakeInputs):
        def click(self, point: Point, kind: str, layout: Layout, since: float) -> None:
            super().click(point, kind, layout, since)
            current["img"] = img2

    inputs = ChangingInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

    seen_situations: list[Situation] = []

    class FakePlanner:
        def next_action(self, situation: Situation) -> Call:
            seen_situations.append(situation)
            if len(seen_situations) == 1:
                key = next(k for k in situation.choices.elements if k.endswith("[o1]") and "Export" in k)
                return Call("click", {"element": situation.choices.meaning("elements", key), "kind": "left"})
            return Call("done", {"message": "Exported."})

    result = Agent(FakePlanner(), desk, FakeGuard()).run("export this")  # type: ignore[arg-type] - minimal test double
    assert result.end == "done"
    assert "<|im_end|>" not in seen_situations[0].prompt()
    assert any(k.endswith("[o1]") and "Export" in k for k in seen_situations[0].choices.elements)
    assert not any(k.endswith("[o1]") for k in seen_situations[0].choices.fields)
    assert inputs.clicks == [(box.center, "left")]


def test_real_ocr_supports_english_and_french_languages() -> None:
    image = _render_canvas(
        (800, 300),
        [((40, 40), "Export Document"), ((40, 140), "Enregistrer Terminé")],
    )
    ocr = Ocr()
    try:
        en_res = ocr.read_image(image, Rect(0, 0, 800, 300), lang="en")
        fr_res = ocr.read_image(image, Rect(0, 0, 800, 300), lang="fr")
    finally:
        ocr.close()
    assert "Export" in en_res.text
    assert "Terminé" in fr_res.text or "Termine" in fr_res.text


def test_session_window_text_falls_back_to_ocr_when_uia_only_has_titlebar(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Remote Desktop", exe="mstsc.exe", pid=1, rect=Rect(0, 0, 800, 600))
    image = _render_canvas((800, 600), [((80, 100), "Task Finished")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)

    class TitlebarOnlyUia:
        def snapshot(
            self, hwnd: int, popups: list[int], goal: str, *, beyond: bool = False
        ) -> tuple[tuple[Element, ...], int]:
            return (
                element("Button", "Minimize", id=1),
                element("Button", "Maximize", id=2),
                element("Button", "Close", id=3),
            ), 3

        def page(self, hwnd: int) -> Any:
            return None

        def text(self, hwnd: int) -> str:
            return "Remote Desktop"

    session = Session(Config(), FakeGuard())  # type: ignore[arg-type] - minimal test double
    session._watching_uia = TitlebarOnlyUia()  # type: ignore[assignment] - inject fake UIA watcher
    session._ocr = Ocr()
    try:
        assert session._window_text(win.hwnd) == ""
        ok, msg = session.lookout.add(lookout.Condition("shows", "Finished"), win.hwnd)
        assert ok is True
        assert msg == 'It says "Finished" already.'
    finally:
        session.lookout.stop()
        session._ocr.close()


def test_recent_worth_a_number_and_recheck_ocr_staleness(monkeypatch: pytest.MonkeyPatch) -> None:
    el1 = element("Text", "Edit", id=1, rect=Rect(110, 110, 160, 140), ocr=True)
    el2 = element("Text", "Edit", id=2, rect=Rect(110, 180, 160, 210), ocr=True)
    seen = snapshot(el1, el2)
    numbered = Recent()
    from openskydive.recent import worth_a_number

    assert worth_a_number(seen) == (el1, el2)
    numbered.pick(el1)
    assert numbered.was_picked(el1) is True
    numbered.pick(el1)
    assert numbered.was_picked(el2) is False

    win = Window(hwnd=100, title="Canvas", exe="canvas.exe", pid=1, rect=Rect(0, 0, 400, 300))
    img1 = _render_canvas((400, 300), [((40, 40), "Export")])
    img2 = _render_canvas((400, 300), [((40, 40), "Import")])
    current = {"img": img1}
    _patch_desktop_env(monkeypatch, win=win, capture_image=img1)
    monkeypatch.setattr("openskydive.screens.capture", lambda _r: current["img"])
    backend = FakeOcrBackend(
        words_by_call=[
            [OcrWord("Export", Rect(40, 40, 120, 70))],
            [OcrWord("Import", Rect(40, 40, 120, 70))],
        ]
    )
    desk = Desktop(FakeGuard(), FakeUia(), Policy("click Export"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    seen1 = desk.observe("click Export", beyond=False)
    current["img"] = img2
    outcome = desk.perform(Call("click", {"element": 1, "kind": "left"}), seen1, "click Export")
    assert outcome.status == "failed"
    assert "changed" in outcome.text


# --- 8. Review fixes regression tests ---


def test_real_ocr_splits_multiword_password_and_risky_labels_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="App", exe="canvas.exe", pid=1, rect=Rect(0, 0, 1000, 600))
    image = _render_canvas(
        (1000, 600),
        [
            ((40, 40), "Mot de passe"),
            ((40, 120), "Don't save"),
            ((40, 200), "Log in"),
            ((40, 280), "Sign out"),
            ((40, 360), "Save"),
            ((360, 360), "Delete"),
        ],
        font_size=22,
    )
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    edit_el = element("Edit", "", id=1, rect=Rect(40, 80, 260, 108), hwnd=100)
    uia = FakeUia((edit_el,), focused=edit_el)

    ocr = Ocr()
    try:
        desk = Desktop(FakeGuard(), uia, Policy("click save"), FakeUi(), [], ocr=ocr)  # type: ignore[arg-type] - minimal test double
        inputs = FakeInputs()
        desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

        seen = desk.observe("click", beyond=False)
        mot_el = next(e for e in seen.elements if e.ocr and e.name == "Mot")
        passe_el = next(e for e in seen.elements if e.ocr and e.name == "passe")
        assert "Mot de passe" in mot_el.ocr_line
        assert "Mot de passe" in passe_el.ocr_line

        # Clicking any token of "Mot de passe" arms the post-OCR password lock.
        desk.perform(Call("click", {"element": mot_el.id, "kind": "left"}), seen, "type")
        assert desk.ocr_password_hwnd == win.hwnd

        # Clicking an unlabeled UIA Edit without IsPassword does NOT clear the OCR password lock.
        desk.perform(Call("click", {"element": edit_el.id, "kind": "left"}), seen, "type")
        assert desk.ocr_password_hwnd == win.hwnd

        write_res = desk.perform(
            Call("write", {"element": edit_el.id, "text": "hunter2", "mode": "replace"}), seen, "type"
        )
        assert write_res.refused is True
        press_res = desk.perform(Call("press", {"keys": "enter"}), seen, "type")
        assert press_res.refused is True
        assert inputs.typed == []
        assert inputs.pressed == []

        # Multi-word risky phrases split into individual OCR words still ask with the right tier.
        dont_save_word = next(e for e in seen.elements if e.ocr and e.name == "save")
        log_in_word = next(e for e in seen.elements if e.ocr and e.name == "in")
        sign_out_word = next(e for e in seen.elements if e.ocr and e.name == "out")
        plain_save_word = next(e for e in seen.elements if e.ocr and e.name == "Save")

        v_dont_save = Policy("click save").click(dont_save_word, win, picked=True)
        assert v_dont_save.tier is Tier.ASK and v_dont_save.lasting is True
        assert Policy("click in").click(log_in_word, win, picked=True).tier is Tier.ASK_STRICT
        v_sign_out = Policy("click out").click(sign_out_word, win, picked=True)
        assert v_sign_out.tier is Tier.ASK and v_sign_out.lasting is True
        # Separate "Save" on the same row as "Delete" (large horizontal gap) stays RUN.
        assert Policy("click Save").click(plain_save_word, win, picked=True).tier is Tier.RUN
    finally:
        ocr.close()


def test_1080p_thumbnail_cache_detects_single_word_changes_and_ignores_caret(monkeypatch: pytest.MonkeyPatch) -> None:
    running_24 = _render_canvas((1920, 1080), [((100, 100), "Status: Running")], font_size=24)
    finished_24 = _render_canvas((1920, 1080), [((100, 100), "Status: Finished")], font_size=24)
    running_14 = _render_canvas((1920, 1080), [((100, 100), "Status: Running")], font_size=14)
    finished_14 = _render_canvas((1920, 1080), [((100, 100), "Status: Finished")], font_size=14)
    export_16 = _render_canvas((1920, 1080), [((100, 100), "Export")], font_size=16)
    send_16 = _render_canvas((1920, 1080), [((100, 100), "Send")], font_size=16)
    export_28 = _render_canvas((1920, 1080), [((100, 100), "Export")], font_size=28)
    delete_28 = _render_canvas((1920, 1080), [((100, 100), "Delete")], font_size=28)
    save_14 = _render_canvas((1920, 1080), [((100, 100), "Save")], font_size=14)
    delete_14 = _render_canvas((1920, 1080), [((100, 100), "Delete")], font_size=14)

    assert thumbnail_changed(thumbnail_of(running_24), thumbnail_of(finished_24)) is True
    assert thumbnail_changed(thumbnail_of(running_14), thumbnail_of(finished_14)) is True
    assert thumbnail_changed(thumbnail_of(export_16), thumbnail_of(send_16)) is True
    assert thumbnail_changed(thumbnail_of(export_28), thumbnail_of(delete_28)) is True
    assert thumbnail_changed(thumbnail_of(save_14), thumbnail_of(delete_14)) is True

    # A 2x18 blinking caret should not invalidate the cache on a 1080p window.
    caret_off = Image.new("RGB", (1920, 1080), (245, 245, 248))
    caret_on = caret_off.copy()
    ImageDraw.Draw(caret_on).rectangle((100, 100, 101, 118), fill=(20, 22, 28))
    assert thumbnail_changed(thumbnail_of(caret_off), thumbnail_of(caret_on)) is False

    # End-to-end Session._window_ocr_text on 1080p invalidates when "Running" turns into "Finished".
    win = Window(hwnd=100, title="Remote Desktop", exe="mstsc.exe", pid=1, rect=Rect(0, 0, 1920, 1080))
    current = {"img": running_24}
    _patch_desktop_env(
        monkeypatch,
        win=win,
        capture_image=running_24,
        layout=Layout((Monitor("DISPLAY1", win.rect, win.rect, 1.0, True),)),
    )
    monkeypatch.setattr("openskydive.screens.capture", lambda _r: current["img"])
    session = Session(Config(), FakeGuard())  # type: ignore[arg-type] - minimal test double
    session._ocr = Ocr()
    try:
        first = session._window_ocr_text(100)
        assert first is not None and "Running" in first
        current["img"] = finished_24
        second = session._window_ocr_text(100)
        assert second is not None and "Finished" in second
    finally:
        session._ocr.close()


def test_recheck_bypasses_thumbnail_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Canvas", exe="canvas.exe", pid=1, rect=Rect(0, 0, 400, 300))
    same_img = _render_canvas((400, 300), [((40, 40), "Export")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=same_img)
    backend = FakeOcrBackend(
        words_by_call=[
            [OcrWord("Export", Rect(40, 40, 120, 70))],
            [OcrWord("Delete", Rect(40, 40, 120, 70))],
        ]
    )
    desk = Desktop(FakeGuard(), FakeUia(), Policy("click Export"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    seen = desk.observe("click Export", beyond=False)
    outcome = desk.perform(Call("click", {"element": 1, "kind": "left"}), seen, "click Export")
    assert outcome.status == "failed"
    assert "changed" in outcome.text
    assert len(backend.calls) == 2


def test_root_uia_document_and_containers_do_not_hide_ocr_words(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Figma - My Design", exe="figma.exe", pid=1, rect=Rect(0, 0, 800, 600))
    image = _render_canvas((800, 600), [((120, 140), "Export"), ((260, 140), "Share")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    uia_items = (
        element("Document", "Figma - My Design", id=1, rect=Rect(0, 0, 800, 600)),
        element("Pane", "Canvas", id=2, rect=Rect(0, 0, 800, 600)),
        element("Button", "RealBtn", id=3, rect=Rect(10, 10, 90, 40)),
    )
    backend = FakeOcrBackend(
        [
            [
                OcrWord("RealBtn", Rect(15, 15, 85, 35)),
                OcrWord("Export", Rect(120, 140, 200, 170)),
                OcrWord("Share", Rect(260, 140, 340, 170)),
            ]
        ]
    )
    desk = Desktop(FakeGuard(), FakeUia(uia_items), Policy("look"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    seen = desk.observe("click Export", beyond=False)
    ocr_names = [e.name for e in seen.elements if e.ocr]
    assert ocr_names == ["Export", "Share"]


def test_describe_change_does_not_confuse_second_ocr_target_with_first(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="Canvas", exe="canvas.exe", pid=1, rect=Rect(0, 0, 400, 300))
    image = _render_canvas((400, 300), [((40, 40), "Save"), ((180, 40), "Export")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    backend = FakeOcrBackend(
        [
            [
                OcrWord("Save", Rect(40, 40, 100, 70)),
                OcrWord("Export", Rect(180, 40, 260, 70)),
            ]
        ]
    )
    desk = Desktop(FakeGuard(), FakeUia(), Policy("click it"), FakeUi(), [], ocr=Ocr(backend))  # type: ignore[arg-type] - minimal test double
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test
    seen = desk.observe("click Export", beyond=False)
    export_el = next(e for e in seen.elements if e.ocr and e.name == "Export")
    outcome = desk.perform(Call("click", {"element": export_el.id, "kind": "left"}), seen, "click Export")
    assert outcome.status == "unverified"
    assert outcome.text == "nothing changed"


def test_fuzzy_ocr_match_does_not_set_picked_or_bypass_risky_confirmation() -> None:
    app = window(title="Canvas", exe="canvas.exe")
    for spoken, ocr_word, expected_tier in [
        ("click Delete", "De1ete", Tier.ASK),
        ("click Submit", "Subm1t", Tier.ASK_STRICT),
        ("click Confirm", "C0nfirm", Tier.ASK_STRICT),
    ]:
        el = element("Text", ocr_word, id=1, rect=Rect(100, 100, 180, 130), ocr=True)
        seen = snapshot(el, active=app)
        recent = Recent()
        found = quick.quick_call(spoken, seen, lambda _n: False, recent)
        assert found is not None
        assert recent.was_picked(el) is False
        verdict = Policy(spoken).click(el, app, picked=False)
        assert verdict.tier is expected_tier
        # Even if picked=True (e.g. chosen by number), fuzzy risky OCR targets must still ask.
        assert Policy(spoken).click(el, app, picked=True).tier is expected_tier

    # Exact OCR match still sets picked=True and runs harmless user-named targets.
    export_el = element("Text", "Export", id=2, rect=Rect(100, 150, 180, 180), ocr=True)
    recent_exact = Recent()
    found_exact = quick.quick_call("click Export", snapshot(export_el, active=app), lambda _n: False, recent_exact)
    assert found_exact is not None
    assert recent_exact.was_picked(export_el) is True
    assert Policy("click Export").click(export_el, app, picked=True).tier is Tier.RUN


def test_recheck_enforces_screen_scope_and_fails_closed_on_ocr_error(monkeypatch: pytest.MonkeyPatch) -> None:
    display1 = TWO_SCREENS.monitors[1]  # DISPLAY1: Rect(0, 0, 2560, 1600)
    display2 = TWO_SCREENS.monitors[0]  # DISPLAY5: Rect(-1920, 0, 0, 1080)
    win_d1 = Window(hwnd=100, title="Canvas", exe="canvas.exe", pid=1, rect=Rect(100, 100, 500, 400))
    win_d2 = Window(
        hwnd=100,
        title="Canvas",
        exe="canvas.exe",
        pid=1,
        rect=Rect(display2.rect.left + 100, 100, display2.rect.left + 500, 400),
    )
    img = _render_canvas((400, 300), [((40, 40), "Export")])
    current_win = {"w": win_d1}
    _patch_desktop_env(monkeypatch, win=win_d1, capture_image=img)
    monkeypatch.setattr("openskydive.windows.list_windows", lambda _own=(): [current_win["w"]])
    monkeypatch.setattr("openskydive.windows.rect_of", lambda _hwnd: current_win["w"].rect)
    monkeypatch.setattr("openskydive.windows.describe", lambda _hwnd: current_win["w"])

    backend = FakeOcrBackend([[OcrWord("Export", Rect(140, 140, 220, 170))]])
    desk = Desktop(
        FakeGuard(),
        FakeUia(),  # type: ignore[arg-type] - minimal test double
        Policy("click Export"),
        FakeUi(),  # type: ignore[arg-type] - minimal test double
        [],
        scope=Scope("screen", display1.device, "the main screen"),
        ocr=Ocr(backend),
    )
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test
    seen = desk.observe("click Export", beyond=False)

    # Window moves to DISPLAY2 before click executes -> _recheck must abort, never click.
    current_win["w"] = win_d2
    outcome = desk.perform(Call("click", {"element": 1, "kind": "left"}), seen, "click Export")
    assert outcome.status == "failed"
    assert "screen" in outcome.text.lower() or "display" in outcome.text.lower()
    assert inputs.clicks == []

    # OCR failure during _recheck must also fail closed rather than clicking blindly.
    current_win["w"] = win_d1

    class FailingOcrBackend(FakeOcrBackend):
        def recognize(self, image: Image.Image, region: Rect, lang: str = "") -> OcrResult:
            if self.calls:
                from openskydive.ocr import OcrError

                raise OcrError("transient read failure")
            return super().recognize(image, region, lang=lang)

    fail_backend = FailingOcrBackend([[OcrWord("Export", Rect(140, 140, 220, 170))]])
    desk2 = Desktop(
        FakeGuard(),
        FakeUia(),  # type: ignore[arg-type] - minimal test double
        Policy("click Export"),
        FakeUi(),  # type: ignore[arg-type] - minimal test double
        [],
        ocr=Ocr(fail_backend),
    )
    inputs2 = FakeInputs()
    desk2._inputs = inputs2  # type: ignore[assignment] - inject fake inputs for offline test
    seen2 = desk2.observe("click Export", beyond=False)
    outcome2 = desk2.perform(Call("click", {"element": 1, "kind": "left"}), seen2, "click Export")
    assert outcome2.status == "failed"
    assert inputs2.clicks == []


def test_agent_flags_step_password_on_refused_write_after_ocr_password_label(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Window(hwnd=100, title="App", exe="canvas.exe", pid=1, rect=Rect(0, 0, 800, 600))
    image = _render_canvas((800, 600), [((40, 40), "Mot de passe")])
    _patch_desktop_env(monkeypatch, win=win, capture_image=image)
    edit_el = element("Edit", "", id=1, rect=Rect(40, 100, 260, 130), hwnd=100)
    backend = FakeOcrBackend(
        [
            [
                OcrWord("Mot", Rect(40, 40, 80, 65)),
                OcrWord("de", Rect(86, 40, 110, 65)),
                OcrWord("passe", Rect(116, 40, 170, 65)),
            ]
        ]
    )
    desk = Desktop(
        FakeGuard(),
        FakeUia((edit_el,), focused=edit_el),  # type: ignore[arg-type] - minimal test double
        Policy("click Mot and write hunter2"),
        FakeUi(),  # type: ignore[arg-type] - minimal test double
        [],
        ocr=Ocr(backend),
    )
    inputs = FakeInputs()
    desk._inputs = inputs  # type: ignore[assignment] - inject fake inputs for offline test

    class PasswordTestPlanner:
        def __init__(self) -> None:
            self.turn = 0

        def next_action(self, situation: Situation) -> Call:
            self.turn += 1
            if self.turn == 1:
                mot_key = next(k for k in situation.choices.elements if k.endswith("]") and "Mot" in k)
                return Call("click", {"element": situation.choices.meaning("elements", mot_key), "kind": "left"})
            if self.turn == 2:
                return Call("write", {"element": edit_el.id, "text": "hunter2", "mode": "replace"})
            return Call("done", {"message": "Blocked."})

    steps_seen: list[Any] = []
    Agent(PasswordTestPlanner(), desk, FakeGuard(), on_step=steps_seen.append).run("click Mot and write hunter2")  # type: ignore[arg-type] - minimal test double
    assert len(steps_seen) >= 2
    assert steps_seen[0].password is True
    assert steps_seen[1].outcome.refused is True
    assert steps_seen[1].password is True
    assert inputs.typed == []


def test_winrt_backend_caches_resolved_tag_and_isolates_worker_across_timeout_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    class FakeLang:
        def __init__(self, tag: str, display: str = "") -> None:
            self.language_tag = tag
            self.display_name = display or tag

    class FakeEngine:
        max_image_dimension = 4096

        def __init__(self, tag: str) -> None:
            self.recognizer_language = FakeLang(tag)

        @staticmethod
        def try_create_from_language(lang: Any) -> FakeEngine | None:
            return FakeEngine(lang.language_tag)

        @staticmethod
        def try_create_from_user_profile_languages() -> FakeEngine:
            return FakeEngine("en-US")

        available_recognizer_languages = [FakeLang("en-US", "English (United States)")]

        async def recognize_async(self, _bitmap: Any) -> Any:
            return types.SimpleNamespace(lines=[])

    class FakeBitmap:
        @staticmethod
        def create_copy_from_buffer(*_args: Any) -> object:
            return object()

    class FakeWriter:
        def write_bytes(self, _b: bytes) -> None:
            return None

        def detach_buffer(self) -> object:
            return object()

    monkeypatch.setattr(
        "openskydive.ocr._import_winrt",
        lambda: (
            lambda tag: FakeLang(tag),
            types.SimpleNamespace(PREMULTIPLIED=1),
            types.SimpleNamespace(RGBA8=1),
            FakeBitmap,
            FakeEngine,
            FakeWriter,
        ),
    )

    backend = WinRtOcrBackend()
    try:
        img = Image.new("RGB", (40, 20), (255, 255, 255))
        first = backend.recognize(img, Rect(0, 0, 40, 20), lang="en")
        second = backend.recognize(img, Rect(0, 0, 40, 20), lang="en")
        assert first.language == "en-US"
        assert second.language == "en-US"

        # An in-flight worker job receives its own worker reference rather than reading self._worker.
        seen_threads: list[int] = []

        def check_worker(worker: Any) -> int:
            backend._worker = None  # simulate concurrent close()/timeout replacement
            return worker.await_coro(asyncio_zero())

        async def asyncio_zero() -> int:
            seen_threads.append(1)
            return 42

        assert backend._call(check_worker) == 42
        assert seen_threads == [1]
    finally:
        backend.close()
