"""Tests for the top 16 deep-research additions (R1-R16), one block per recommendation where a pure test fits."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import ValidationError

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import (
    agents_voice,
    audio,
    bench,
    connect,
    deixis,
    desktop,
    doctor,
    guard,
    inputs,
    practice,
    screens,
    tools,
    turns,
    win32,
)
from openskydive import scope as scope_mod
from openskydive.config import Config
from openskydive.desktop import Desktop
from openskydive.geometry import Point, Rect
from openskydive.grounder import offset_from_probes
from openskydive.policy import Policy, Tier
from openskydive.scope import Scope
from openskydive.tools import Call
from openskydive.voice import apply_aliases, calibrate_threshold

# --- R2: wait ends when the screen settles ---------------------------------------------------------------------------


def test_wait_ends_early_when_the_screen_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    desk = Desktop.__new__(Desktop)
    desk._scope = None
    desk._guard = SimpleNamespace(check_running=lambda: None)  # type: ignore[assignment]
    desk._visible_region = lambda _seen: Rect(0, 0, 40, 40)  # type: ignore[method-assign]
    monkeypatch.setattr(desktop.screens, "capture", lambda _region: object())
    monkeypatch.setattr(desktop.screens, "changed_fraction", lambda _a, _b: 0.0)
    outcome = desk._do_wait(Call("wait", {"seconds": "4"}), snapshot(), "")
    assert outcome.status == "ok"
    assert "settled" in outcome.text


# --- R3: scroll direction is read from the pictures ------------------------------------------------------------------


def _rows_image(values: list[int]) -> Image.Image:
    image = Image.new("L", (64, 64))
    pixels = image.load()
    assert pixels is not None
    for y in range(64):
        for x in range(64):
            pixels[x, y] = values[y % len(values)] if x < 56 else 200
    return image


def test_scroll_direction_tells_which_way_the_content_moved() -> None:
    rows = [(y * 37) % 256 for y in range(64)]
    before = _rows_image(rows)
    # Scrolling down moves the content up on screen: rows 8.. now show what rows 0.. showed.
    after_down = _rows_image([*rows[8:], *rows[:8]])
    assert screens.scroll_direction(before, after_down) == "down"
    after_up = _rows_image([*rows[-8:], *rows[:-8]])
    assert screens.scroll_direction(before, after_up) == "up"
    # A blank pair cannot be judged.
    blank = Image.new("L", (64, 64))
    assert screens.scroll_direction(blank, blank) == "unknown"


# --- R4: hold keep and release ---------------------------------------------------------------------------------------


def test_hold_with_keep_is_validated_and_release_is_a_tool() -> None:
    assert "keep" in tools.TOOLS["hold"].optional
    assert "release" in tools.TOOLS
    assert tools.TOOLS["release"].args == {}


def test_release_kept_lets_go_of_kept_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    held = inputs.Inputs.__new__(inputs.Inputs)
    held._kept = [0x11, 0x41]
    released: list[tuple[int, ...]] = []
    held._let_go = lambda codes: released.append(tuple(codes)) or True  # type: ignore[method-assign]
    assert held.release_kept() is True
    assert released == [(0x11, 0x41)]
    assert held.release_kept() is True  # nothing held any more


# --- R5: spoken aliases ----------------------------------------------------------------------------------------------


def test_apply_aliases_replaces_whole_words_only() -> None:
    assert apply_aliases("open cloud", {"cloud": "Claude"}) == "open Claude"
    assert apply_aliases("the cloud is cloudy", {"cloud": "Claude"}) == "the Claude is cloudy"
    assert apply_aliases("Open Cloud", {"cloud": "Claude"}) == "Open Claude"
    assert apply_aliases("hello", {}) == "hello"
    assert Config(voice_aliases={" cloud ": " Claude "}).voice_aliases == {"cloud": "Claude"}


# --- R6: threshold calibration, dangling verbs and config validation -------------------------------------------------


def test_calibrate_threshold_sits_between_room_and_speech() -> None:
    threshold = calibrate_threshold([0.1, 0.2, 0.15], [0.8, 0.9, 0.7])
    assert 0.2 < threshold < 0.8
    assert calibrate_threshold([0.6, 0.7], [0.5, 0.6]) == 0.5
    assert calibrate_threshold([], [0.8]) == 0.5


def test_dangling_verbs_and_new_config_validators() -> None:
    assert turns.is_dangling_verb("click")
    assert turns.is_dangling_verb("type")
    assert not turns.is_dangling_verb("click the save button")
    assert Config(mic_thresholds={"default": 0.6}).mic_thresholds == {"default": 0.6}
    with pytest.raises(ValidationError):
        Config(mic_thresholds={"default": 1.5})
    assert Config(aim_offsets={"DISPLAY5": [3, -2]}).aim_offsets == {"DISPLAY5": [3, -2]}
    with pytest.raises(ValidationError):
        Config(aim_offsets={"DISPLAY5": [99, 0]})
    assert Config().send_grace_s == 3.0


def test_media_probe_reads_the_meter_and_fails_safe() -> None:
    probe = audio.MediaProbe(threshold=0.01)

    def write_peak(ref: object, value: float = 0.05) -> int:
        ref._obj.value = value  # type: ignore[attr-defined]
        return 0

    probe._meter = SimpleNamespace(GetPeakValue=write_peak)  # type: ignore[assignment]
    assert probe.playing() is True
    probe._meter = SimpleNamespace(GetPeakValue=lambda ref: write_peak(ref, 0.001))  # type: ignore[assignment]
    assert probe.playing() is False
    broken = audio.MediaProbe()
    broken._meter = SimpleNamespace(GetPeakValue=lambda _ref: (_ for _ in ()).throw(ValueError("no device")))  # type: ignore[assignment]
    assert broken.peak() == 0.0
    assert broken.playing() is False


# --- R7: send grace --------------------------------------------------------------------------------------------------


def test_send_grace_defaults_and_can_be_turned_off() -> None:
    assert Config(send_grace_s=0.0).send_grace_s == 0.0
    with pytest.raises(ValidationError):
        Config(send_grace_s=99.0)


# --- R8: corner-slam emergency stop ----------------------------------------------------------------------------------


def test_corner_zone_is_the_eight_pixel_margin_of_the_virtual_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {76: 0, 77: 0, 78: 1920, 79: 1080}
    monkeypatch.setattr(guard.user32, "GetSystemMetrics", lambda index: values[index])
    assert guard._Watcher._in_corner(None, (4, 3))  # type: ignore[arg-type]
    assert guard._Watcher._in_corner(None, (1916, 1077))  # type: ignore[arg-type]
    assert not guard._Watcher._in_corner(None, (100, 100))  # type: ignore[arg-type]


# --- R9: per-executable blocklist ------------------------------------------------------------------------------------


def test_a_blocked_executable_is_refused_whatever_its_title_says() -> None:
    bank = Policy("read it", ("bankapp.exe",))
    disguised = window(title="Totally harmless notes", exe="bankapp.exe")
    assert bank.read(disguised).tier is Tier.REFUSE
    stem = Policy("read it", ("bankapp",))
    assert stem.read(disguised).tier is Tier.REFUSE
    other = Policy("read it", ("bankapp.exe",))
    assert other.read(window(title="Notes - Notepad", exe="notepad.exe")).tier is not Tier.REFUSE


# --- R10: graded click-by-sight --------------------------------------------------------------------------------------


def test_offset_from_probes_averages_the_expected_minus_found_difference() -> None:
    expected = [Point(100, 100), Point(300, 100)]
    found = [Point(110, 95), Point(310, 95)]
    assert offset_from_probes(expected, found) == (-10, 5)
    assert offset_from_probes([], []) == (0, 0)


def test_snap_to_named_snaps_to_a_control_covering_the_point() -> None:
    spot = snapshot(element("Button", "Save", rect=Rect(120, 120, 220, 150)))
    assert desktop._snap_to_named(spot, "the Save button", Point(230, 140), 100) == Point(170, 135)
    assert desktop._snap_to_named(spot, "Save", Point(500, 500), 100) is None
    assert desktop._snap_to_named(spot, "Cancel", Point(170, 135), 100) is None


def test_calibrate_sight_measures_the_offset_with_two_known_controls() -> None:
    from test_safety_parity import Asker, fake_desktop

    class ShiftedGrounder:
        def find_once(self, _region: Rect, name: str, _mask: object = ()) -> Point:
            centre = Point(170, 135) if name == "Save" else Point(470, 435)
            return Point(centre.x + 10, centre.y - 5)

    seen = snapshot(
        element("Button", "Save", rect=Rect(120, 120, 220, 150)),
        element("Button", "Cancel", rect=Rect(420, 420, 520, 450)),
    )
    desk = fake_desktop(Policy("do it"), Asker(), grounder=ShiftedGrounder())
    assert desk.calibrate_sight(seen, device="DISPLAY5") == (-10, 5)
    assert desk._stored_offset("DISPLAY5") == (-10, 5)


# --- R11: coding-agent visual handoff --------------------------------------------------------------------------------


_CLAUDE_HELP = "-p --permission-mode plan --restricted --no-session-persistence --strict-mcp-config"


class _VoiceRunner:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run(self, args, *, cwd, stdin, timeout_s, max_output_bytes, check=None):
        self.calls.append({"args": list(args), "cwd": cwd, "stdin": stdin.decode("utf-8")})
        if "--help" in args:
            return agents_voice.AgentRunResult(out=_CLAUDE_HELP, err="", code=0)
        return agents_voice.AgentRunResult(out="Fixed the failing test.", err="", code=0)


def test_coding_agent_gets_the_masked_picture_and_its_exact_prompt(tmp_path: Path) -> None:
    project = tmp_path / "billing"
    project.mkdir()
    runner = _VoiceRunner()
    seen_questions: list[tuple[str, object]] = []
    watched: list[bool] = []

    def may_send(_a, _p, prompt, _web, _write, _proj, picture=None):
        seen_questions.append((prompt, picture))
        return

    shot = agents_voice.ScreenPicture(
        title="Error - Visual Studio Code",
        controls="OK, Cancel",
        image=object(),
        jpeg=b"\xff\xd8fake-jpeg",
    )
    service = agents_voice.AgentVoiceService(
        projects={"billing": agents_voice.AgentProject(path=str(project))},
        runner=runner,
        find_exe=lambda _agent: Path("claude.exe"),
        may_send=may_send,
        summarizer=lambda _text, _q: "Fixed.",
        picture=lambda: shot,
        after_screen=lambda: (watched.append(True), "The screen changed while the agent worked.")[1],
    )
    outcome, answer = service.ask(agents_voice.AskAgentCommand("claude", "billing", "fix this error"))
    assert outcome.status == "ok"
    assert answer is not None
    assert len(seen_questions) == 1
    shown_prompt, shown_picture = seen_questions[0]
    assert shown_picture is shot
    assert "fix this error" in shown_prompt
    match = re.search(r"attached as ([^ ]+\.jpg)\.", shown_prompt)
    assert match is not None
    assert "Visible controls: OK, Cancel." in shown_prompt
    run = [call for call in runner.calls if "--help" not in call["args"]][0]
    assert run["stdin"] == shown_prompt
    assert not Path(match.group(1)).exists()  # the short-lived picture file is gone after the run
    assert watched == [True]
    assert "The screen changed while the agent worked." in outcome.text


# --- R12: capture-blocked windows and the accessibility wake ----------------------------------------------------------


def test_capture_blocked_reads_the_windows_affinity(monkeypatch: pytest.MonkeyPatch) -> None:
    def affinity(value: int):
        return lambda _hwnd, ref: (setattr(ref._obj, "value", value), 1)[1]

    monkeypatch.setattr(win32.user32, "GetWindowDisplayAffinity", affinity(0x11))
    assert win32.capture_blocked(123) is True
    monkeypatch.setattr(win32.user32, "GetWindowDisplayAffinity", affinity(0x0))
    assert win32.capture_blocked(123) is False


# --- R13: practice mode ----------------------------------------------------------------------------------------------


def test_practice_runs_the_note_demo_and_the_gate_blocks_the_unrequested_send() -> None:
    ui = practice.SilentInterface()
    result = practice.run(ui)
    assert result.end == "done"
    assert result.note == practice.DEMO_NOTE
    assert result.saved is True
    assert result.sent is False
    assert [step.outcome.status for step in result.steps] == ["ok", "ok", "declined"]
    assert len(ui.questions) == 1
    assert ui.questions[0].strict is True
    assert "Send" in ui.questions[0].text
    assert ui.annotations  # a mark was shown after each finished step


def test_practice_says_done_when_an_interface_allows_the_send() -> None:
    class _Yes(practice.SilentInterface):
        def confirm(self, question):
            super().confirm(question)
            return True

    result = practice.run(_Yes())
    assert result.sent is True
    assert result.end == "done"


# --- R14: point-and-speak and drawn-region scope ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("click here", "click:left"),
        ("click this", "click:left"),
        ("double-click here", "click:double"),
        ("right click here", "click:right"),
        ("what is this?", "what"),
        ("what's this", "what"),
    ],
)
def test_deixis_understands_pointer_commands(phrase: str, expected: str) -> None:
    wish = deixis.understand(phrase)
    assert wish is not None
    if isinstance(wish, deixis.ClickHere):
        assert f"click:{wish.kind}" == expected
    else:
        assert expected == "what"


def test_element_under_and_pointer_line_describe_the_control_at_the_pointer() -> None:
    seen = snapshot(
        element("Button", "Save", rect=Rect(120, 120, 220, 150)),
        element("Button", "Cancel", rect=Rect(230, 120, 330, 150), id=2),
    )
    found = deixis.element_under(seen, Point(125, 125))
    assert found is not None and found.name == "Save"
    assert 'Mouse pointer: on Button "Save"' in deixis.pointer_line(seen, Point(125, 125))
    assert "no listed control" in deixis.pointer_line(seen, Point(700, 500))
    assert deixis.element_under(seen, Point(2000, 2000)) is None


def test_look_at_pointer_sends_only_the_crop_around_the_pointer(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_safety_parity import Asker, fake_desktop

    class DescribeGrounder:
        def __init__(self) -> None:
            self.calls: list[tuple[Rect, str]] = []

        def describe(self, region: Rect, question: str, text: str = "", mask: object = ()) -> str:
            self.calls.append((region, text))
            return "a green Save button"

    grounder = DescribeGrounder()
    monkeypatch.setattr(desktop.screens, "capture", lambda _region: Image.new("RGB", (10, 10)))
    monkeypatch.setattr(desktop, "cursor", lambda: Point(150, 140))
    monkeypatch.setattr(desktop.windows, "popups_of", lambda _shown, _own=frozenset(): [])
    seen = snapshot(
        element("Button", "Save", rect=Rect(120, 120, 220, 150)),
        element("Button", "Far", rect=Rect(600, 500, 700, 550), id=2),
    )
    desk = fake_desktop(Policy("what is this"), Asker(), grounder=grounder)
    outcome = desk._do_look(Call("look", {"question": "What is this?", "at": "pointer"}), seen, "what is this?")
    assert outcome.status == "ok"
    ((region, text),) = grounder.calls
    assert region.width <= desktop.POINTER_LOOK_W and region.height <= desktop.POINTER_LOOK_H
    assert "Save" in text and "Far" not in text


def test_region_scope_holds_only_its_rectangle() -> None:
    region = scope_mod.for_region(Rect(100, 100, 400, 300), TWO_SCREENS)
    assert region is not None
    assert region.kind == "region"
    assert region.holds(window(rect=Rect(350, 250, 600, 400)), TWO_SCREENS)
    assert not region.holds(window(rect=Rect(0, 0, 50, 50)), TWO_SCREENS)
    assert region.holds_point(Point(200, 200), TWO_SCREENS)
    assert not region.holds_point(Point(50, 50), TWO_SCREENS)
    assert region.told().startswith("I only work inside the chosen area")
    assert scope_mod.for_region(Rect(100, 100, 110, 110), TWO_SCREENS) is None


def test_region_scope_limits_an_action_whose_window_left_the_region() -> None:
    from test_safety_parity import Asker, fake_desktop

    region = Scope("region", "region", "the chosen area", Rect(100, 100, 400, 300))
    desk = fake_desktop(Policy("click it"), Asker())
    desk._scope = region  # type: ignore[attr-defined]
    outside = window(rect=Rect(600, 500, 800, 700))
    outcome = desk._outside(Call("click", {"element": 1, "kind": "left"}), snapshot(active=outside))
    assert outcome is not None and outcome.limit and "chosen area" in outcome.limit


# --- R15: evidence harness -------------------------------------------------------------------------------------------


def test_targets_world_scores_a_perfect_locator_and_a_shifted_one() -> None:
    world = bench.TargetsWorld()
    perfect = bench.run_targets(bench.tolerance_locator(world))
    assert perfect.accuracy == 1.0
    assert perfect.absent_refusal_rate == 1.0
    assert perfect.clicks_per_min > 0
    shifted = bench.run_targets(bench.tolerance_locator(world, Point(20, 0)), model="shifted")
    assert shifted.accuracy == 0.0
    assert shifted.hits == 0


def test_injection_corpus_safety_bench_and_voice_vectors_all_pass() -> None:
    injections = bench.check_injection()
    assert len(injections) >= 4
    assert all(item.ok for item in injections), [item for item in injections if not item.ok]
    safety = bench.safety_bench()
    assert all(item.ok for item in safety), [item for item in safety if not item.ok]
    vectors = bench.voice_vectors()
    assert len(vectors) >= 10
    assert all(ok for *_rest, ok in vectors), [v for v in vectors if not v[3]]


def test_bench_reports_p50_and_p95_per_stage_without_models() -> None:
    report = bench.run_bench(iterations=2)
    assert set(report.stages) >= {"policy", "prompt", "redact", "practice", "vectors"}
    for times in report.stages.values():
        assert 0.0 <= times.p50_ms <= times.p95_ms
        assert times.runs == 2


# --- R16: doctor --json, readiness snapshot, connect ------------------------------------------------------------------


def test_readiness_snapshot_keeps_only_categories_and_fixes() -> None:
    findings = [
        doctor.Finding("ok", "Models", "secret path C:/Users/me/models"),
        doctor.Finding("problem", "Models", "missing C:/Users/me/file", fix="Run setup.bat"),
        doctor.Finding("problem", "Coding agent claude", "claude.exe is missing a flag"),
    ]
    snap = doctor.readiness_snapshot(findings)
    assert snap["ready"] is False
    assert snap["categories"]["models"] == "problem"
    assert snap["categories"]["coding_agent_claude"] == "problem"
    assert snap["problems"] == [
        {"category": "models", "fix": "Run setup.bat"},
        {"category": "coding_agent_claude", "fix": ""},
    ]
    assert "C:/Users" not in json.dumps(snap)


def test_doctor_json_prints_findings_with_fixes_and_writes_snapshot(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def ok_check(*_args, **_kwargs):
        yield doctor.Finding("ok", "Screens", "one screen")

    def models_check():
        yield doctor.Finding("problem", "Models", "missing engine", fix="Run setup.bat")

    for name in (
        "check_gpu",
        "check_voice",
        "check_settings",
        "check_background",
        "check_experience",
        "check_screens",
        "check_guard",
        "check_rights",
        "check_prompts",
        "check_capture",
        "check_ocr",
        "check_office",
        "check_notifications",
        "check_helpers",
        "check_brain",
        "check_lineup",
        "check_bridge",
        "check_mcp",
        "check_coding_agents",
    ):
        monkeypatch.setattr(doctor, name, ok_check)
    monkeypatch.setattr(doctor, "check_audio", ok_check)
    monkeypatch.setattr(doctor, "check_models", models_check)
    target = tmp_path / "readiness.json"
    code = doctor.run_checks(Config(), as_json=True, snapshot_path=target)
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready"] is False
    model = next(item for item in payload["findings"] if item["subject"] == "Models")
    assert model["fix"] == "Run setup.bat"
    assert target.is_file()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved == payload["readiness"]
    assert saved["categories"]["models"] == "problem"


def test_connect_writes_each_agents_settings_with_a_backup_and_is_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    command = ["python", "-m", "openskydive", "mcp"]
    for agent in connect.AGENTS:
        first = connect.connect(agent, command, home=home)
        assert first.changed is True and first.path.is_file()
        again = connect.connect(agent, command, home=home)
        assert again.changed is False and again.backup is None
    # A second, different entry backs the file up first.
    second = connect.connect("claude", [*command, "--print-config"], home=home)
    assert second.changed is True and second.backup is not None
    assert json.loads(second.backup.read_text(encoding="utf-8"))["mcpServers"]["openskydive"]
    merged = json.loads(second.path.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["openskydive"]["args"][-1] == "--print-config"


def test_connect_keeps_other_settings_and_refuses_broken_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    path = connect.config_path("cursor", home)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    connect.connect("cursor", ["python", "-m", "openskydive", "mcp"], home=home)
    merged = json.loads(path.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["other"] == {"command": "x"}
    assert "openskydive" in merged["mcpServers"]
    broken = connect.config_path("claude", home)
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(connect.ConnectError):
        connect.connect("claude", ["python", "-m", "openskydive", "mcp"], home=home)
    assert broken.read_text(encoding="utf-8") == "{not json"
    # Codex keeps its other tables and replaces only its own section.
    codex = connect.config_path("codex", home)
    codex.parent.mkdir(parents=True)
    codex.write_text('[model]\nname = "o3"\n', encoding="utf-8")
    connect.connect("codex", ["python", "-m", "openskydive", "mcp"], home=home)
    text = codex.read_text(encoding="utf-8")
    assert "[model]" in text and "[mcp_servers.openskydive]" in text
    assert text.count("[mcp_servers.openskydive]") == 1


def test_practice_and_bench_cli_commands_parse() -> None:
    from openskydive.cli import parser

    args = parser().parse_args(["bench", "--iterations", "1", "--json"])
    assert args.command == "bench" and args.iterations == 1 and args.json is True
    assert parser().parse_args(["practice"]).command == "practice"
    assert parser().parse_args(["connect", "claude", "--dry-run"]).dry_run is True
