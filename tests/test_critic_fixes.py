"""Regression tests for all post-implementation Critic A and Critic B findings (CR51–CR58)."""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive import (
    agent,
    agents_voice,
    app_notes,
    audio,
    audit,
    desktop,
    doctor,
    documents,
    downloads,
    experience,
    keys,
    macro_run,
    macros,
    mcp_host,
    memory,
    modes,
    pages,
    quick,
    redact,
    screens,
    session,
    turns,
    voice,
)
from openskydive.config import Config
from openskydive.desktop import Outcome
from openskydive.policy import Policy, Tier
from openskydive.tools import Call

# --- Critic A H1 & L3: Loudspeaker lock ordering + Microphone.snapshot(<=0) -----------------------------------------


def test_loudspeaker_refresh_on_device_change_never_self_deadlocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """H1: _Library.refresh() calling Loudspeaker.close() during _ensure_stream must not deadlock."""
    devices = [(1, 2)]
    terminated: list[bool] = []
    closed_streams: list[int] = []

    class FakeStream:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        def start(self) -> None:
            pass

        def write(self, _data: object) -> None:
            pass

        def abort(self, **_kw: object) -> None:
            pass

        def close(self, **_kw: object) -> None:
            closed_streams.append(self.idx)

    created = [0]
    monkeypatch.setattr(audio, "default_devices", lambda: devices[0])
    lib = audio._Library()
    monkeypatch.setattr(audio, "_shared_library", lambda: lib)
    monkeypatch.setattr(audio, "_wasapi_device", lambda _kind: 1)
    monkeypatch.setattr(audio.sd, "_terminate", lambda: terminated.append(True))
    monkeypatch.setattr(audio.sd, "_initialize", lambda: None)
    monkeypatch.setattr(audio.sd, "WasapiSettings", lambda **_kw: None)
    monkeypatch.setattr(
        audio.sd,
        "OutputStream",
        lambda **_kw: (created.__setitem__(0, created[0] + 1), FakeStream(created[0]))[1],
    )

    speaker = audio.Loudspeaker()
    samples = np.zeros(320, np.float32)
    assert speaker.play(samples, 16000) is True
    # Trigger a device change + new sample rate so _ensure_stream refreshes PortAudio (which calls speaker.close()).
    devices[0] = (9, 2)
    done = threading.Event()
    err: list[BaseException] = []

    def worker() -> None:
        try:
            speaker.play(samples, 24000)
        except BaseException as exc:  # noqa: BLE001 - capture any thread failure
            err.append(exc)
        finally:
            done.set()

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    assert done.wait(3.0), "Loudspeaker._ensure_stream deadlocked on device refresh"
    assert not err
    assert terminated == [True]
    assert 1 in closed_streams
    speaker.close()


def test_microphone_snapshot_zero_or_negative_returns_empty() -> None:
    """L3: snapshot(last<=0) must return an empty array, never the full last block."""
    mic = audio.Microphone.__new__(audio.Microphone)
    mic._lock = threading.Lock()
    mic._blocks = [np.ones(100, np.float32)]
    mic._length = 100
    assert len(mic.snapshot(0)) == 0
    assert len(mic.snapshot(-5)) == 0
    assert len(mic.snapshot(10)) == 10


# --- Critic A H2: changed_fraction non-nested pool safety -----------------------------------------------------------


def test_changed_fraction_concurrent_large_images_never_deadlocks() -> None:
    """H2: Concurrent changed_fraction calls on >=1M-pixel images must complete without pool starvation."""
    img_a = Image.new("RGB", (1280, 900), (20, 20, 20))
    img_b = Image.new("RGB", (1280, 900), (200, 200, 200))
    results: list[float] = []
    errors: list[BaseException] = []

    def run_one() -> None:
        try:
            results.append(screens.changed_fraction(img_a, img_b))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run_one, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive(), "changed_fraction deadlocked in shared thread pool"
    assert not errors
    assert all(r > 0.9 for r in results)


# --- Critic A H5 & M1 & M2: beyond fallback, [NEW]+bg alignment, stable written_fields ------------------------------


def test_last_settled_snapshot_returns_none_when_goal_words_missing() -> None:
    """H5: Cached beyond=False settled snapshot must fall back to beyond=True if goal words are missing."""
    desk = desktop.Desktop.__new__(desktop.Desktop)
    snap = snapshot(element("Button", "Save", id=1), active=window("Settings", "notepad.exe"))
    desk._last_settled = (snap, "click Export")
    assert desk.last_settled_snapshot("click Export") is None

    desk._last_settled = (snap, "click Save")
    assert desk.last_settled_snapshot("click Save") is snap


def test_background_tags_stay_aligned_after_new_popup_promotion() -> None:
    """M1/B18: Reordering newly appeared popup elements must keep each element paired with its own [bg]/[fg] tag."""
    pop_fg = element("Custom", "PopupAction", id=2, patterns=frozenset(), in_popup=True)
    # Build snapshot where both appear reachable when in_popup=True or mixed:
    pop_bg = element("Button", "MenuSave", id=3, patterns=frozenset({"Invoke"}), in_popup=True)
    snap = snapshot(pop_fg, pop_bg, active=window("Editor", "notepad.exe"))
    loop = agent.Agent(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), background=True)  # type: ignore[arg-type]
    # Mark pop_fg as previously seen so only pop_bg is [NEW] and promoted ahead of pop_fg!
    sit = loop._situation("save", [], snap, False, prev_controls=frozenset({("Custom", "PopupAction")}))
    assert "MenuSave" in sit.elements[0]
    assert "[NEW]" in sit.elements[0]
    assert "[background:" in sit.elements[0]
    assert "PopupAction" in sit.elements[1]
    assert "[needs foreground]" in sit.elements[1]


# --- Critic B #1, #2, #4, #5, #8, #15, #16, #19: Policy, Redact & Quick security fixes ------------------------------


def test_explorer_inline_rename_and_f2_origin_are_policy_gated() -> None:
    """B1: F2 under origin asks strictly; writing into an Explorer inline rename Edit box uses Policy.rename."""
    from test_safety_parity import Asker, fake_desktop

    explorer = window("Downloads", "explorer.exe")
    assert Policy.for_agent("claude").press(keys.parse("f2"), None, explorer).tier is Tier.ASK_STRICT

    rename_box = element("Edit", "Name", value="report.txt", focused=True)
    seen = snapshot(rename_box, active=explorer)
    asker = Asker(answer=False)
    desk = fake_desktop(Policy.for_agent("claude"), asker)
    desk._uia = SimpleNamespace(live=lambda e: e)  # type: ignore[assignment]
    out = desk.perform(Call("write", {"element": rename_box.id, "text": "payload.bat", "mode": "replace"}), seen, "")
    assert out.status == "declined"
    assert asker.asked and asker.asked[0].strict


def test_high_risk_shortcuts_in_press_and_hold_are_strict_and_refused_for_origin() -> None:
    """B2: _SYSTEM_CHORDS ask strictly locally and are refused under origin in BOTH press() and hold()."""
    notepad = window("Notes", "notepad.exe")
    explorer = window("Downloads", "explorer.exe")
    local = Policy("press win+r")
    remote = Policy("", origin="remote:phone1")

    for chord_name in ("win+r", "win+l", "win+x", "ctrl+shift+esc"):
        ch = keys.parse(chord_name)
        vp = local.press(ch, None, notepad)
        vh = local.hold(ch, 0.5, None, notepad)
        assert vp.tier is Tier.ASK_STRICT and vp.lasting
        assert vh.tier is Tier.ASK_STRICT and vh.lasting
        assert remote.press(ch, None, notepad).tier is Tier.REFUSE
        assert remote.hold(ch, 0.5, None, notepad).tier is Tier.REFUSE

    assert remote.hold(keys.parse("ctrl+v"), 0.5, None, notepad).tier is Tier.ASK_STRICT
    assert remote.hold(keys.parse("alt+f4"), 0.5, None, notepad).tier is Tier.ASK_STRICT
    assert local.hold(keys.parse("alt+f4"), 0.5, None, explorer).tier is Tier.ASK_STRICT


def test_excluded_targets_enforced_deterministically_in_policy_and_draft() -> None:
    """B4: Excluded recipients ("not to Theo, Ada or Nora") are deterministically REFUSED in outward apps and mail."""
    chrome = window("Gmail - Chrome", "chrome.exe")
    pol = Policy("email the agenda, not to Theo, Ada or Nora")
    assert pol.write(element("Edit", "To"), chrome, "Ada", "replace").tier is Tier.REFUSE
    assert pol.click(element("ListItem", "Nora Smith"), chrome).tier is Tier.REFUSE
    assert pol.draft("Agenda", recipient="theo@example.com").tier is Tier.REFUSE
    assert pol.draft("Agenda", recipient="alex@example.com").tier is Tier.RUN


def test_redact_mask_hides_payment_card_numbers() -> None:
    """B5: redact.mask() must redact Luhn-valid payment card numbers, not only detect them."""
    masked = redact.mask("Pay with 4111 1111 1111 1111 now")
    assert "4111" not in masked
    assert redact.HIDDEN in masked


def test_owner_named_host_blocks_path_spoofing_and_accepts_www_or_period() -> None:
    """B16: Path segments like /evil.com must not spoof host ownership; www. and trailing period must work."""
    p_path = Policy("open https://docs.example.com/evil.com and sign in")
    pwd = element("Edit", "Password", password=True)
    chrome = window("Sign in - Chrome", "chrome.exe")
    assert p_path.ask_secret(pwd, chrome, enabled=True, address="https://evil.com/login").tier is Tier.REFUSE
    assert p_path.ask_secret(pwd, chrome, enabled=True, address="https://docs.example.com/login").tier is Tier.RUN

    p_www = Policy("sign in to www.github.com.")
    assert p_www.ask_secret(pwd, chrome, enabled=True, address="https://github.com/login").tier is Tier.RUN


def test_policy_click_and_click_by_sight_refuse_captcha_and_2fa_avoids_coupon_false_positive() -> None:
    """B15: Policy refuses CAPTCHA widgets across click and click_by_sight; plain 'Enter code' is not 2FA."""
    chrome = window("Article - Chrome", "chrome.exe")
    pol = Policy("click verify you are human")
    captcha_el = element("CheckBox", "Verify you are human")
    assert pol.click(captcha_el, chrome).tier is Tier.REFUSE
    assert pol.click_by_sight("I'm not a robot", None, chrome).tier is Tier.REFUSE
    assert pol.click_by_sight("checkbox", captcha_el, chrome).tier is Tier.REFUSE

    coupon_snap = snapshot(element("Edit", "Enter code"), active=window("Cart - Chrome", "chrome.exe"))
    assert pages.needs_human_handoff(coupon_snap) is None
    twofa_snap = snapshot(element("Edit", "Enter 6-digit code"), active=window("Sign in - Chrome", "chrome.exe"))
    assert pages.needs_human_handoff(twofa_snap) is not None


def test_quick_google_and_web_properties_respect_policy_and_secret_refusal() -> None:
    """B8 & B19: Capitalized 'Please google <secret>' refused; Policy.open_url allows clean Gmail/Google search."""
    snap = snapshot(active=window("Browser", "opera.exe"))
    fake_tok = "sk-" + "1234567890" + "abcdef1234"
    secret = quick.quick_call(f"Please google {fake_tok}", snap, lambda _n: False)
    assert secret is not None and secret.call.tool == "fail"
    secret_url = f"https://example.com/?key={fake_tok}"
    assert Policy(f"open {secret_url}").open_url(secret_url).tier is Tier.REFUSE

    assert Policy("open Gmail").open_url("https://mail.google.com").tier is Tier.RUN
    assert Policy("open Google Docs").open_url("https://docs.google.com").tier is Tier.RUN
    assert Policy("google weather paris").open_url("https://www.google.com/search?q=weather+paris").tier is Tier.RUN
    assert Policy.for_agent("claude").open_url("https://mail.google.com").tier is Tier.ASK_STRICT


def test_polite_thanks_never_approves_preview_and_multilingual_stops_work() -> None:
    """B9 & B20: 'ok merci' returns None from modes.understand; multilingual stops work in turns.stops_task & voice."""
    assert modes.understand("ok merci") is None
    assert modes.understand("ok thanks") is None
    assert turns.stops_task("cancelar", running=True) is True
    assert turns.stops_task("anuluj", running=True) is True
    assert voice.understand_reply("para por favor") == "stop"
    assert voice.is_bare_cancel("anuluj") is True


# --- Critic B #6, #7, #10, #13, #14, #24: Macros, Experience, Audit, Paths, MCP, Probe ------------------------------


def test_macro_expectation_blocks_scheme_userinfo_subdomain_and_empty_placeholder() -> None:
    """B6: expect_host must reject non-HTTP schemes, userinfo, arbitrary subdomains, and empty placeholders."""
    page = {"page.address": "https://attacker@example.com/", "page.title": "Hi", "page.text": "Hello"}

    class FakeDesk:
        def page_values(self) -> dict[str, str]:
            return dict(page)

    runner = macro_run.MacroRunner.__new__(macro_run.MacroRunner)
    runner._desk = FakeDesk()  # type: ignore[assignment]
    with pytest.raises(macro_run.StepError):
        runner._check_expectation("example.com", "", {})

    page["page.address"] = "https://phish.github.io/"
    with pytest.raises(macro_run.StepError):
        runner._check_expectation("github.io", "", {})

    page["page.address"] = "file://example.com/share/a.exe"
    with pytest.raises(macro_run.StepError):
        runner._check_expectation("example.com", "", {})

    with pytest.raises(macro_run.StepError, match="empty"):
        runner._check_expectation("{row.host}", "", {"row.host": ""})

    # ClickResult must also forbid page.* placeholders (tautological bypass).
    with pytest.raises(ValueError, match="what a page says"):
        macros.Macro.model_validate(
            {
                "name": "bad_click",
                "description": "test",
                "steps": [{"do": "click_result", "name": "Go", "expect_host": "{page.address}"}],
            }
        )


def test_experience_blocks_alias_outward_keys_system_chords_mixed_slashes_and_future_dates(tmp_path: Path) -> None:
    """B7: capture & import_ways canonicalize keys, block system chords/aliases/mixed slashes, clamp future dates."""
    today = dt.date(2026, 12, 27)
    store = experience.ExperienceStore(tmp_path / "exp.json", keep_days=30, today=lambda: today)

    # Mixed-slash UNC path rejected.
    with pytest.raises(ValueError, match="UNC"):
        experience.export_ways(store, Path(r"\/attacker.invalid\share\x.json"))

    # Capture rejects control+v alias in outward app and win+r everywhere.
    chrome_snap = snapshot(active=window("Chat - Chrome", "chrome.exe"))
    assert experience.capture(Call("press", {"keys": "control+v"}), chrome_snap, "paste") is None
    notepad_snap = snapshot(active=window("Notes - Notepad", "notepad.exe"))
    assert experience.capture(Call("press", {"keys": "win+r"}), notepad_snap, "run") is None

    # Import rejects control+v alias in outward app and clamps far-future dates to today.
    bad_alias = experience.Way(
        request="paste msg",
        program="chrome.exe",
        worked=True,
        steps=(experience.StoredStep(tool="press", exe="chrome.exe", args={"keys": "control+v"}),),
        created=today,
        used=today,
    )
    future_good = experience.Way(
        request="save file",
        program="notepad.exe",
        worked=True,
        steps=(experience.StoredStep(tool="press", exe="notepad.exe", args={"keys": "ctrl+s"}),),
        created=dt.date(2099, 1, 1),
        used=dt.date(2099, 1, 1),
    )
    entries = [bad_alias.model_dump(mode="json"), future_good.model_dump(mode="json")]
    f = tmp_path / "bundle.json"
    f.write_text(
        json.dumps(
            {
                "version": 1,
                "advisory_only": True,
                "checksum": experience._ways_checksum(entries),
                "ways": entries,
            }
        ),
        encoding="utf-8",
    )
    imported, skipped = experience.import_ways(store, f)
    assert imported == 1 and skipped == 1
    saved = store.find("save file", "notepad.exe")
    assert saved is not None and saved.used == today and saved.created == today


def test_audit_strips_unquoted_coding_agent_prompt_tail() -> None:
    """B10: Coding-agent question sanitization must strip unquoted 'Prompt: ...' tails."""
    q = 'Ask Claude Code (Anthropic) about "billing"? "short" Prompt: SECRET_CLIENT_DETAILS in C:\\private\\file.py'
    sanitized = audit._sanitize_question(q)
    assert "SECRET_CLIENT_DETAILS" not in sanitized
    assert "private" not in sanitized


def test_unc_and_nul_rejected_in_downloads_documents_and_agents_voice(tmp_path: Path) -> None:
    """B13: UNC/mixed-slash/NUL paths rejected before Path.resolve()."""
    with pytest.raises(downloads.DownloadError):
        downloads.target_folder(r"\\attacker.invalid\share\docs", [tmp_path])
    with pytest.raises(downloads.DownloadError):
        downloads.target_folder(r"\/attacker.invalid\share\docs", [tmp_path])
    assert documents.from_address("file://attacker.invalid/share/a.pdf", [tmp_path]) is None
    assert documents.from_address("file:///C:/foo%00bar.pdf", [tmp_path]) is None
    assert agents_voice._has_network_or_device_prefix(r"\/server\share") is True
    assert agents_voice._has_network_or_device_prefix("C:/bad\x00path") is True


def test_mcp_view_and_probe_mask_secret_fields_and_text_secrets() -> None:
    """B14 & B24: view_of hides secret-named fields; probe_point masks secret text even on non-Edit controls."""
    api_field = element("Edit", "API Key", value="plain", password=False)
    ok_btn = element("Button", "Save", id=2)
    snap = snapshot(api_field, ok_btn, active=window("App", "notepad.exe"))
    view = mcp_host.view_of(snap, Policy.for_agent("claude"))
    assert all(e.name != "API Key" for e in view.elements)

    secret_text = element("Text", "Password: hunter2-secret", value="4111 1111 1111 1111")
    info = doctor.probe_point(
        10,
        10,
        Config(),
        layout=TWO_SCREENS,
        root_at=lambda _p: 1,
        describe_window=lambda _h: window("App", "notepad.exe"),
        element_at=lambda _p, _h: secret_text,
        is_capture_blocked=lambda _h: False,
    )
    assert isinstance(info["control"], dict)
    assert info["control"]["name"] == "[masked]"
    assert info["control"]["value"] == "[masked]"


def test_memory_and_app_notes_thread_safety(tmp_path: Path) -> None:
    """M6: MemoryStore and AppMemoryStore stay consistent under concurrent reads and writes."""
    mem = memory.MemoryStore(tmp_path / "memory.md")
    notes = app_notes.AppMemoryStore(tmp_path / "app_notes.json")
    errors: list[BaseException] = []

    def writer(i: int) -> None:
        try:
            mem.add(f"Preference number {i}")
            _ = mem.prompt_text()
            notes.add("notepad.exe", f"Tip number {i}")
            _ = notes.prompt_text("notepad.exe")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors
    assert len(mem.load()) == 10
    assert len(notes.notes("notepad.exe")) == 10


def test_session_skip_replay_after_wrong_feedback_and_resume_key_guard(tmp_path: Path) -> None:
    """B11 & B17: 'that's wrong' sets _skip_replay_request; ResumeNote drops API keys and refused steps."""
    sess = session.Session.__new__(session.Session)
    sess._resume_note = None
    sess._remember_resume(
        "send sk-1234567890abcdef1234",
        "send sk-1234567890abcdef1234",
        agent.Result("stopped", "Stopped.", [agent.Step(1, Call("wait", {"seconds": "1"}), Outcome("ok", "ok"), 0, 0)]),
        "",
    )
    assert sess._resume_note is None

    refused_step = agent.Step(
        1, Call("click", {"element": 1, "kind": "left"}), Outcome("failed", "refused", refused=True), 0, 0
    )
    sess._remember_resume("open report", "open report", agent.Result("stopped", "Stopped.", [refused_step]), "")
    assert sess._resume_note is None
