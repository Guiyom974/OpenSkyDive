"""Tests for CR25: an optional paired-phone remote on the private home network."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import ssl
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from openskydive.config import Config
from openskydive.desktop import Question
from openskydive.policy import Policy, Tier


def remote_module():
    """Import the implementation lazily so a missing feature is a test failure, not a collection error."""
    return importlib.import_module("openskydive.remote")


def decode_key(key: str) -> bytes:
    """Decode a URL-safe base64 device key for independent test signatures."""
    return base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))


def signature(key: str, timestamp: str, nonce: str, method: str, path: str, body: bytes) -> str:
    """Independently calculate the canonical request signature."""
    digest = hashlib.sha256(body).hexdigest()
    message = f"{timestamp}.{nonce}.{method.upper()}.{path}.{digest}".encode()
    return base64.urlsafe_b64encode(hmac.new(decode_key(key), message, hashlib.sha256).digest()).rstrip(b"=").decode()


def headers(
    key: str,
    device: str,
    method: str,
    path: str,
    body: bytes,
    *,
    timestamp: str | None = None,
    nonce: str = "nonce-123456",
):
    """Return valid authentication headers, with overrides for negative tests."""
    stamp = timestamp or str(int(time.time()))
    return {
        "X-Device-Id": device,
        "X-Timestamp": stamp,
        "X-Nonce": nonce,
        "X-Signature": signature(key, stamp, nonce, method, path, body),
    }


def pair_secret(code) -> str:
    """Extract the one-time secret from the QR URL fragment, never from a request query."""
    fragment = parse_qs(urlsplit(code.url).fragment)
    assert not urlsplit(code.url).query
    return fragment["pair"][0]


@contextmanager
def running(tmp_path: Path):
    """Start a real certificate-verified loopback HTTPS service and close it after each test."""
    remote = remote_module()
    submissions: list[dict[str, object]] = []

    def submit(text: str, language: str, origin: str):
        submissions.append({"text": text, "language": language, "origin": origin})
        return {"accepted": True, "queued": False}

    service = remote.RemoteService(tmp_path, submit, enabled=True)
    service.start(host="127.0.0.1", port=0, allow_loopback=True)
    context = ssl.create_default_context(cafile=str(service.certificate_path))
    try:
        with httpx.Client(
            base_url=f"https://127.0.0.1:{service.address[1]}",
            verify=context,
            trust_env=False,
            timeout=5.0,
        ) as client:
            yield service, client, submissions
    finally:
        service.stop()


def paired(client: httpx.Client, service) -> tuple[str, str]:
    """Pair one synthetic browser and return its id and key."""
    code = service.pairing_code()
    response = client.post("/pair", json={"secret": pair_secret(code)})
    assert response.status_code == 200, response.text
    payload = response.json()
    return payload["device_id"], payload["device_key"]


def signed_post(client: httpx.Client, path: str, payload: dict, device: str, key: str, *, nonce: str = "nonce-123456"):
    """POST exact JSON bytes so the independently signed body is what the server receives."""
    body = json.dumps(payload).encode()
    return client.post(
        path,
        content=body,
        headers={**headers(key, device, "POST", path, body, nonce=nonce), "Content-Type": "application/json"},
    )


def signed_get(client: httpx.Client, path: str, device: str, key: str, *, nonce: str = "nonce-123456"):
    """GET an authenticated endpoint with an empty signed body."""
    return client.get(path, headers=headers(key, device, "GET", path, b"", nonce=nonce))


def test_remote_is_opt_in_and_bind_is_private_only(tmp_path: Path) -> None:
    remote = remote_module()
    assert Config().remote is False
    service = remote.RemoteService(tmp_path, lambda *_args: {}, enabled=False)
    assert service.start() is None
    assert service.address is None
    assert remote.validate_bind_address("192.168.1.20") == "192.168.1.20"
    assert remote.validate_bind_address("10.0.0.5") == "10.0.0.5"
    for bad in ("127.0.0.1", "8.8.8.8", "169.254.1.2", "0.0.0.0", "::1"):  # noqa: S104 - refusal fixture; wildcard binding must be rejected
        with pytest.raises(remote.RemoteError):
            remote.validate_bind_address(bad)
    assert remote.validate_bind_address("127.0.0.1", allow_loopback=True) == "127.0.0.1"


def test_real_https_pairing_certificate_and_one_time_secret(tmp_path: Path) -> None:
    with running(tmp_path) as (service, client, _submissions):
        assert service.certificate_path.exists()
        assert service.private_key_path.exists()
        assert len(service.fingerprint) == 64
        code = service.pairing_code()
        assert code.png.startswith(b"\x89PNG\r\n\x1a\n")
        assert code.url.startswith("https://127.0.0.1:")
        assert "#pair=" in code.url and "fingerprint=" in code.url
        device, key = pair_secret(code), None
        response = client.post("/pair", json={"secret": device})
        assert response.status_code == 200
        payload = response.json()
        key = payload["device_key"]
        assert len(decode_key(key)) == 32
        assert client.post("/pair", json={"secret": device}).status_code == 401
        assert client.post("/pair", json={"secret": "wrong"}).status_code == 401
        assert service.unpair_all() == 1


def test_hmac_timestamp_nonce_and_rate_limit(tmp_path: Path) -> None:
    with running(tmp_path) as (_service, client, submissions):
        device, key = paired(client, _service)
        body = json.dumps({"text": "pause the music", "language": "en"}).encode()
        valid = headers(key, device, "POST", "/api/request", body)
        assert client.post("/api/request", content=body, headers=valid).status_code == 200
        replay = client.post("/api/request", content=body, headers=valid)
        assert replay.status_code == 401
        stale = headers(key, device, "POST", "/api/request", body, timestamp="1", nonce="stale-nonce")
        assert client.post("/api/request", content=body, headers=stale).status_code == 401
        bad = dict(valid)
        bad["X-Signature"] = "bad"
        bad["X-Nonce"] = "bad-signature-nonce"
        assert client.post("/api/request", content=body, headers=bad).status_code == 401
        assert len(submissions) == 1

        store = _service.devices
        new_device = store.pair(store.new_pairing_secret())
        device, key = new_device["device_id"], new_device["device_key"]
        for number in range(30):
            stamp = str(int(time.time()))
            body = b""
            sig = signature(key, stamp, f"rate-nonce-{number:02d}", "GET", "/api/state", body)
            store.authenticate(device, stamp, f"rate-nonce-{number:02d}", sig, "GET", "/api/state", body)
        stamp = str(int(time.time()))
        sig = signature(key, stamp, "rate-over", "GET", "/api/state", b"")
        with pytest.raises(remote_module().RemoteError) as caught:
            store.authenticate(device, stamp, "rate-over", sig, "GET", "/api/state", b"")
        assert caught.value.status == 429


def test_security_headers_body_cap_and_static_allow_list(tmp_path: Path) -> None:
    with running(tmp_path) as (_service, client, _submissions):
        page = client.get("/")
        assert page.status_code == 200
        assert "default-src 'self'" in page.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
        assert page.headers["X-Content-Type-Options"] == "nosniff"
        assert page.headers["Referrer-Policy"] == "no-referrer"
        assert "max-age=" in page.headers["Strict-Transport-Security"]
        assert page.headers["Cache-Control"] == "no-store"
        assert client.get("/app.js").status_code == 200
        assert client.get("/style.css").status_code == 200
        for path in ("/config.toml", "/data/remote-devices.json", "/pyproject.toml", "/unknown"):
            missing = client.get(path)
            assert missing.status_code == 404
            assert "Traceback" not in missing.text
            assert missing.headers["Content-Type"].startswith("application/json")
        oversized = client.post("/api/request", content=b"x" * 16_385)
        assert oversized.status_code == 413
        assert oversized.json()["error"]
        assert "x" * 100 not in oversized.text
        assert client.post("/pair", content=b"{").status_code == 400


def test_phone_request_state_results_and_no_picture(tmp_path: Path) -> None:
    with running(tmp_path) as (service, client, submissions):
        device, key = paired(client, service)
        response = signed_post(client, "/api/request", {"text": "open the recipe", "language": "en"}, device, key)
        assert response.status_code == 200
        assert submissions == [{"text": "open the recipe", "language": "en", "origin": f"remote:{device}"}]
        service.update_status("Working", "Opening the recipe", "acting")
        service.update_queue(["next: check the timer"])
        service.add_result("open the recipe", "Recipe opened.", "done")
        state = signed_get(client, "/api/state", device, key, nonce="state-nonce")
        assert state.status_code == 200
        payload = state.json()
        assert payload["status"] == {"mode": "acting", "title": "Working", "detail": "Opening the recipe"}
        assert payload["queue"] == ["next: check the timer"]
        assert payload["results"][-1]["message"] == "Recipe opened."
        assert "picture" not in payload and "image" not in payload
        assert signed_post(client, "/api/request", {"text": ""}, device, key, nonce="empty-text").status_code == 400
        assert (
            signed_post(client, "/api/request", {"text": "x" * 4001}, device, key, nonce="long-text").status_code == 400
        )


def test_phone_can_only_decline_its_own_question_never_approve_it(tmp_path: Path) -> None:
    with running(tmp_path) as (service, client, _submissions):
        device, key = paired(client, service)
        answers: list[bool] = []
        ordinary = Question("Continue?", "ordinary", strict=False, lasting=False)
        question_id = service.offer_question(ordinary, origin=f"remote:{device}", settle=answers.append)
        approved = signed_post(
            client, "/api/question", {"id": question_id, "answer": True}, device, key, nonce="answer-ordinary"
        )
        assert approved.status_code == 403
        assert answers == []
        declined = signed_post(
            client, "/api/question", {"id": question_id, "answer": False}, device, key, nonce="decline-ordinary"
        )
        assert declined.status_code == 200
        assert answers == [False]

        strict_answers: list[bool] = []
        strict = Question("Delete this file?", "lasting", strict=True, lasting=True)
        strict_id = service.offer_question(strict, origin=f"remote:{device}", settle=strict_answers.append)
        refused = signed_post(
            client, "/api/question", {"id": strict_id, "answer": True}, device, key, nonce="answer-strict"
        )
        assert refused.status_code == 403
        assert strict_answers == []
        other = signed_post(
            client, "/api/question", {"id": "unknown", "answer": False}, device, key, nonce="answer-unknown"
        )
        assert other.status_code == 404


@pytest.mark.parametrize(("strict", "lasting"), [(False, False), (True, False), (False, True), (True, True)])
def test_no_phone_answer_ever_approves_a_question_without_a_network(
    tmp_path: Path, strict: bool, lasting: bool
) -> None:
    """The decision is made in the service itself, so this holds whatever the transport (owner decision 2026-12-20)."""
    remote = remote_module()
    service = remote.RemoteService(tmp_path, lambda *_args: {}, enabled=False)
    answers: list[bool] = []
    question_id = service.offer_question(
        Question("Go on?", "test", strict=strict, lasting=lasting), origin="remote:phone-1", settle=answers.append
    )
    assert service.snapshot()["question"]["computer_only"] is True
    with pytest.raises(remote.RemoteError) as refused:
        service.answer_question("phone-1", {"id": question_id, "answer": True})
    assert refused.value.status == 403
    with pytest.raises(remote.RemoteError) as other:
        service.answer_question("phone-2", {"id": question_id, "answer": False})
    assert other.value.status == 403
    assert answers == []
    assert service.answer_question("phone-1", {"id": question_id, "answer": False}) == {"answered": False}
    assert answers == [False]


def test_invalid_hmac_is_logged_without_key_or_nonce(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with running(tmp_path) as (_service, client, _submissions):
        device, key = paired(client, _service)
        body = b"{}"
        bad = headers(key, device, "POST", "/api/request", body, nonce="do-not-log-this-nonce")
        bad["X-Signature"] = "invalid"
        assert client.post("/api/request", content=body, headers=bad).status_code == 401
        assert key not in caplog.text
        assert "do-not-log-this-nonce" not in caplog.text
        assert "401" in caplog.text


def test_remote_origin_cannot_turn_strict_policy_actions_into_ordinary_ones() -> None:
    policy = Policy("send this message", origin="remote:device")
    window = __import__("conftest").window("Mail", "outlook.exe")
    field = __import__("conftest").element("Edit", "Body", value="hello")
    assert policy.write(field, window, "hello", "add").tier is Tier.ASK_STRICT
    coding = Policy("ask Claude", origin="remote:device")
    assert coding.ask_coding_agent("claude", "Anthropic", "billing", "why").tier is Tier.REFUSE


def test_packaged_page_has_no_inline_script_eval_innerhtml_or_remote_assets() -> None:
    root = Path(__file__).parents[1] / "src" / "openskydive" / "phone"
    html = (root / "index.html").read_text(encoding="utf-8")
    script = (root / "app.js").read_text(encoding="utf-8")
    assert '<script src="/app.js" defer></script>' in html
    assert '<link rel="stylesheet" href="/style.css">' in html
    assert "<script>" not in html
    assert "http://" not in html and "https://" not in html
    for forbidden in ("eval(", "innerHTML", "outerHTML", "document.write", "new Function"):
        assert forbidden not in script
    assert "textContent" in script


class _Tasks:
    """Capture task submissions without starting a worker."""

    def __init__(self) -> None:
        self.calls = []

    def submit(self, function, *args, **kwargs):
        self.calls.append((function, args, kwargs))


def make_app(running_count: int = 0):
    """Build only the app state needed by remote request submission."""
    app_module = importlib.import_module("openskydive.app")
    from openskydive.session import RequestQueue

    app = app_module.App.__new__(app_module.App)
    app._closing = False
    app._running = running_count
    app._tasks = _Tasks()
    app._relay = SimpleNamespace(now=SimpleNamespace(emit=lambda function: function()))
    app.session = SimpleNamespace(queue=RequestQueue())
    app.guard = SimpleNamespace(stops=0)
    app._show = lambda _display: None
    app._mark_screen = lambda: None
    app._update_queue = lambda: None
    return app


def test_app_submit_remote_runs_with_non_user_origin() -> None:
    app = make_app()
    result = app._submit_remote("pause the music", "en", "remote:device")
    assert result == {"accepted": True, "queued": False}
    _function, (request,), _kwargs = app._tasks.calls[0]
    assert (request.goal, request.said, request.shown) == ("pause the music", "pause the music", "pause the music")
    assert request.origin == "remote:device" and request.owner_words == ""


def test_app_submit_remote_queues_origin_and_refuses_full_queue() -> None:
    app = make_app(running_count=1)
    from openskydive.session import QueuedRequest

    result = app._submit_remote("open the recipe", "en", "remote:device")
    assert result == {"accepted": True, "queued": True}
    assert app.session.queue.items[0].origin == "remote:device"
    for number in range(2):
        assert app.session.queue.add(QueuedRequest(f"queued {number}", f"queued {number}", "", "remote:device"))
    with pytest.raises(remote_module().RemoteError) as caught:
        app._submit_remote("one too many", "en", "remote:device")
    assert caught.value.status == 429


def test_settings_remote_page_round_trip_and_pairing_callbacks() -> None:
    from PySide6.QtWidgets import QApplication

    from openskydive import theme
    from openskydive.settings_panel import SettingsWindow

    QApplication.instance() or QApplication([])
    remote = remote_module()
    code = remote.PairingCode("https://192.168.1.20:8765/#pair=made-up", "ab" * 32, b"png")
    calls: list[str] = []

    def pair():
        calls.append("pair")
        return code

    def unpair() -> int:
        calls.append("unpair")
        return 2

    panel = SettingsWindow(theme.DAY, Config(), on_pair_phone=pair, on_unpair_phones=unpair)
    assert panel.remote_check.isChecked() is False
    panel.select_section("remote")
    panel.remote_check.setChecked(True)
    assert panel._collect_changes()["remote"] is True
    panel.refresh_from_config(Config(remote=True))
    assert panel.remote_check.isChecked() is True
    panel.pair_phone_button.click()
    assert calls == ["pair"]
    panel.unpair_phones_button.click()
    assert calls == ["pair", "unpair"]
    assert "2" in panel.remote_status_label.text()
