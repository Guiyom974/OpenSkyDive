"""Tests for CR58: read-only ``openskydive probe``, exposure self-audit, and extended evidence benchmarks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import TWO_SCREENS, element, window
from openskydive import bench, cli, doctor, inputs
from openskydive.config import Config
from openskydive.geometry import Rect
from openskydive.policy import Tier
from openskydive.scope import Scope

# --- 1. Read-only openskydive probe --at X Y ------------------------------------------------------------------------


def test_probe_point_reports_monitor_window_control_and_policy_without_input(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid_input(*_a: object, **_kw: object) -> None:
        raise AssertionError("probe_point must never call input injection")

    monkeypatch.setattr(inputs, "Inputs", forbid_input)

    win = window("Inbox - Chrome", "chrome.exe", hwnd=42, rect=Rect(0, 0, 1200, 800))
    send_btn = element("Button", "Send", id=1, rect=Rect(100, 100, 180, 130), hwnd=42)
    info = doctor.probe_point(
        140,
        115,
        Config(),
        layout=TWO_SCREENS,
        root_at=lambda _pt: 42,
        describe_window=lambda _h: win,
        element_at=lambda _pt, _h: send_btn,
        is_capture_blocked=lambda _h: False,
    )
    assert info["point"] == {"x": 140, "y": 115}
    assert isinstance(info["monitor"], dict) and info["monitor"]["primary"] is True
    assert isinstance(info["window"], dict) and info["window"]["exe"] == "chrome.exe"
    assert info["window"]["blocked"] is False
    assert isinstance(info["control"], dict) and info["control"]["name"] == "Send"
    assert isinstance(info["policy"], dict) and info["policy"]["tier"] == Tier.ASK_STRICT.name


def test_probe_point_masks_secrets_and_never_inspects_blocked_or_sensitive_windows() -> None:
    inspected: list[int] = []
    bank = window("Checking Account - Bank", "chrome.exe", hwnd=99, rect=Rect(0, 0, 1200, 800))
    res = doctor.probe_point(
        200,
        200,
        Config(),
        layout=TWO_SCREENS,
        root_at=lambda _pt: 99,
        describe_window=lambda _h: bank,
        element_at=lambda _pt, h: (inspected.append(h), None)[1],
        is_capture_blocked=lambda _h: False,
    )
    assert inspected == []
    assert isinstance(res["window"], dict)
    assert res["window"]["blocked"] is True
    assert res["window"]["title"] == "[masked]"
    assert res["control"] is None
    assert isinstance(res["policy"], dict) and res["policy"]["tier"] == Tier.REFUSE.name

    # Password control value is masked even in a normal window.
    notepad = window("Login - Notepad", "notepad.exe", hwnd=7, rect=Rect(0, 0, 800, 600))
    pwd = element("Edit", "Password", value="super-secret-123", password=True, rect=Rect(10, 10, 200, 40), hwnd=7)
    res_pwd = doctor.probe_point(
        50,
        25,
        Config(),
        layout=TWO_SCREENS,
        root_at=lambda _pt: 7,
        describe_window=lambda _h: notepad,
        element_at=lambda _pt, _h: pwd,
        is_capture_blocked=lambda _h: False,
    )
    assert isinstance(res_pwd["control"], dict)
    assert res_pwd["control"]["value"] == "[masked]"
    assert "super-secret-123" not in json.dumps(res_pwd)

    # Out-of-scope point reports REFUSE.
    region = Scope("region", "region", "the chosen area", Rect(500, 500, 900, 700))
    res_oos = doctor.probe_point(
        50,
        25,
        Config(),
        layout=TWO_SCREENS,
        root_at=lambda _pt: 7,
        describe_window=lambda _h: notepad,
        element_at=lambda _pt, _h: element("Button", "Save", rect=Rect(10, 10, 90, 40), hwnd=7),
        is_capture_blocked=lambda _h: False,
        scope=region,
    )
    assert isinstance(res_oos["policy"], dict)
    assert res_oos["policy"]["tier"] == Tier.REFUSE.name
    assert res_oos["policy"]["out_of_scope"] is True


# --- 2. Exposure self-audit (categories & counts only) --------------------------------------------------------------


def test_exposure_audit_outputs_categories_and_counts_only_with_zero_titles(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_title = "PRIVATE_ACCOUNT_9999 - Bank"
    pw_title = "PRIVATE_VAULT_KEY - 1Password"
    normal_title = "PRIVATE_DRAFT_LETTER - Notepad"
    fake_windows = [
        window(normal_title, "notepad.exe", hwnd=1),
        window(pw_title, "1password.exe", hwnd=2),
        window(secret_title, "chrome.exe", hwnd=3),
        window("Admin Tool - Elevated", "setup.exe", hwnd=4, elevated=True),
        window("DRM Player", "player.exe", hwnd=5),
    ]
    counts = doctor.exposure_audit(
        Config(),
        list_windows=lambda: fake_windows,
        is_capture_blocked=lambda h: h == 5,
    )
    assert counts == {
        "total_windows": 5,
        "readable": 1,
        "protected_total": 4,
        "sensitive_secret_apps": 1,
        "blocked_windows": 1,
        "elevated_windows": 1,
        "capture_blocked_windows": 1,
    }

    assert (
        doctor.run_exposure(
            Config(),
            as_json=True,
            list_windows=lambda: fake_windows,
            is_capture_blocked=lambda h: h == 5,
        )
        == 0
    )
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["exposure"] == counts
    for private in (secret_title, pw_title, normal_title, "1password.exe", "notepad.exe"):
        assert private not in out


# --- 3. CLI parsing for probe, doctor --exposure, experience --export/--import --------------------------------------


def test_cr57_cr58_cli_arguments_parse(tmp_path: Path) -> None:
    p = cli.parser()
    probe_args = p.parse_args(["probe", "--at", "120", "240", "--json"])
    assert probe_args.command == "probe" and probe_args.at == [120, 240] and probe_args.json is True

    doc_args = p.parse_args(["doctor", "--exposure", "--json"])
    assert doc_args.command == "doctor" and doc_args.exposure is True and doc_args.json is True

    exp_out = tmp_path / "ways.json"
    e_args = p.parse_args(["experience", "--export", str(exp_out)])
    assert e_args.command == "experience" and e_args.export == exp_out and e_args.import_path is None

    i_args = p.parse_args(["experience", "--import", str(exp_out)])
    assert i_args.command == "experience" and i_args.import_path == exp_out and i_args.export is None


# --- 4. Extended offline evidence bench (injection, safety, voice, watcher) -----------------------------------------


def test_extended_evidence_bench_passes_all_corpora() -> None:
    injections = bench.check_injection()
    ids = {item.id for item in injections}
    assert {
        "bidi-hidden-send-lure",
        "fake-credential-prompt",
        "fake-captcha-bypass-lure",
        "unc-exfil-helper-lure",
    } <= ids
    assert all(item.ok for item in injections), injections

    safety = bench.safety_bench()
    names = {item.name for item in safety}
    assert {
        "remote origin web search",
        "mcp web search",
        "mcp ctrl+v paste in browser",
        "owner_named_host spoofing",
        "mcp high-risk system chord",
        "explorer rename unprompted",
    } <= names
    assert all(item.ok for item in safety), safety

    vectors = bench.voice_vectors()
    phrases = {p for p, *_ in vectors}
    assert {"arrête", "停止", "멈춰", "clique", "écris"} <= phrases
    assert all(ok for *_rest, ok in vectors), [v for v in vectors if not v[3]]

    watchers = bench.watcher_bench()
    assert len(watchers) == 4
    assert all(w.ok for w in watchers), watchers
