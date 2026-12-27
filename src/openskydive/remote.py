"""Optional paired-phone HTTPS remote for CR25.

``RemoteService`` is the only production entry point. With ``remote = true`` it binds one private IPv4 address, serves
three packaged files, pairs a browser with a one-time secret, and accepts signed requests with replay/rate/body limits.
Only text, bar status, queue entries and results leave the app. Strict and lasting questions always need the physical
computer; no pictures, audio, secrets, device keys or request bodies are logged.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import qrcode
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from openskydive.desktop import Question
from openskydive.state import clean

log = logging.getLogger(__name__)

BODY_CAP = 16_384
TEXT_CAP = 4000
TIMESTAMP_WINDOW_S = 120
RATE_PER_MINUTE = 30
PAIRING_TTL_S = 300
_CERT_DAYS = 365
_DEVICE_ID = re.compile(r"[0-9a-f]{16}\Z")
_NONCE = re.compile(r"[A-Za-z0-9_-]{8,80}\Z")
_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class RemoteError(Exception):
    """A safe HTTP status and message; internal traces never reach the phone."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class PairingCode:
    """The QR bitmap and its URL; the one-time secret and certificate fingerprint stay in the fragment."""

    url: str
    fingerprint: str
    png: bytes


def _b64encode(data: bytes) -> str:
    """Encode bytes without padding for URLs and headers."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    """Decode URL-safe base64 and reject malformed keys."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def request_signature(key: str, timestamp: str, nonce: str, method: str, path: str, body: bytes) -> str:
    """Sign timestamp, nonce, method, path and exact body with one device's 256-bit key."""
    message = f"{timestamp}.{nonce}.{method.upper()}.{path}.{hashlib.sha256(body).hexdigest()}".encode()
    return _b64encode(hmac.new(_b64decode(key), message, hashlib.sha256).digest())


def validate_bind_address(host: str, *, allow_loopback: bool = False) -> str:
    """Return a valid private IPv4 listener, rejecting public, link-local, wildcard and production loopback binds."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise RemoteError(503, "remote needs a valid private IPv4 address") from exc
    if address.version != 4 or address.is_link_local or address.is_unspecified or address.is_multicast:
        raise RemoteError(503, "remote needs a private IPv4 address")
    if address.is_loopback:
        if allow_loopback:
            return str(address)
        raise RemoteError(503, "remote listens on the home network, not loopback")
    if not address.is_private:
        raise RemoteError(503, "remote refuses a public listening address")
    return str(address)


def private_lan_address() -> str:
    """Pick the first private IPv4 address of this computer without contacting another host."""
    candidates: list[str] = []
    for info in socket.getaddrinfo(socket.gethostname(), 0, socket.AF_INET, socket.SOCK_STREAM):
        candidate = str(info[4][0])
        try:
            candidates.append(validate_bind_address(candidate))
        except RemoteError:
            continue
    if not candidates:
        raise RemoteError(503, "no private IPv4 home-network address was found")
    return candidates[0]


def _restrict_windows_acl(path: Path) -> None:
    """Apply an owner-only NTFS DACL to ``path`` on Windows (best effort, alongside chmod 0600) (CR51)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        import ctypes.wintypes as wt

        from openskydive import pipes

        sid = pipes.current_user_sid()
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sddl = f"D:P(A;;FA;;;{sid})"
        sd = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            return
        try:
            dacl = ctypes.c_void_p()
            present = wt.BOOL()
            defaulted = wt.BOOL()
            if adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
                # SE_FILE_OBJECT=1, DACL_SECURITY_INFORMATION=4, PROTECTED_DACL_SECURITY_INFORMATION=0x80000000
                adv.SetNamedSecurityInfoW(str(path), 1, 0x80000004, None, None, dacl, None)
        finally:
            k32.LocalFree(sd)
    except Exception:  # noqa: BLE001 - best-effort NTFS hardening; chmod(0o600) still runs
        return


def _atomic_write(path: Path, data: bytes) -> None:
    """Write a private file atomically and restrict its permissions (owner-only DACL on Windows + chmod 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        temporary_path = Path(temporary)
        temporary_path.chmod(0o600)
        _restrict_windows_acl(temporary_path)
        temporary_path.replace(path)
        _restrict_windows_acl(path)
    finally:
        temporary_path = Path(temporary)
        if temporary_path.exists():
            temporary_path.unlink()


class DeviceStore:
    """Persistent paired-device keys plus in-memory pairing, nonce and rate-limit state."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock
        self._lock = threading.RLock()
        self._devices = self._load()
        self._nonces: dict[str, dict[str, float]] = {}
        self._rates: dict[str, deque[float]] = {}
        self._pair_secret = ""
        self._pair_until = 0.0

    def _load(self) -> dict[str, str]:
        """Load only a valid version-1 store; malformed data fails closed."""
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("devices"), dict):
            raise ValueError("paired-phone data is invalid")
        devices: dict[str, str] = {}
        for device, record in raw["devices"].items():
            if (
                not _DEVICE_ID.fullmatch(device)
                or not isinstance(record, dict)
                or not isinstance(record.get("key"), str)
            ):
                raise ValueError("paired-phone data is invalid")
            if len(_b64decode(record["key"])) != 32:
                raise ValueError("paired-phone data is invalid")
            devices[device] = record["key"]
        return devices

    def _save(self) -> None:
        """Persist device keys without copying them into logs or exceptions."""
        payload = {"version": 1, "devices": {device: {"key": key} for device, key in self._devices.items()}}
        _atomic_write(self.path, json.dumps(payload, separators=(",", ":")).encode())

    def new_pairing_secret(self) -> str:
        """Replace any earlier pairing secret with a fresh one valid for five minutes."""
        with self._lock:
            self._pair_secret = secrets.token_urlsafe(32)
            self._pair_until = self._clock() + PAIRING_TTL_S
            return self._pair_secret

    def pair(self, secret: str) -> dict[str, str]:
        """Consume the one-time secret once and return a new device id and key."""
        with self._lock:
            valid = (
                self._pair_secret
                and self._clock() <= self._pair_until
                and hmac.compare_digest(secret, self._pair_secret)
            )
            if not valid:
                raise RemoteError(401, "pairing secret is invalid or expired")
            device = secrets.token_hex(8)
            while device in self._devices:
                device = secrets.token_hex(8)
            key = secrets.token_urlsafe(32)
            self._devices[device] = key
            self._save()
            self._pair_secret = ""
            self._pair_until = 0.0
            return {"device_id": device, "device_key": key}

    def authenticate(
        self, device: str, timestamp: str, nonce: str, signature: str, method: str, path: str, body: bytes
    ) -> None:
        """Verify HMAC, fresh timestamp, unused nonce and the 30/minute budget before any action."""
        with self._lock:
            key = self._devices.get(device)
            if key is None:
                raise RemoteError(401, "unknown or unpaired device")
            try:
                stamp = int(timestamp)
            except ValueError as exc:
                raise RemoteError(401, "invalid timestamp") from exc
            now = self._clock()
            if abs(now - stamp) > TIMESTAMP_WINDOW_S or not _NONCE.fullmatch(nonce):
                raise RemoteError(401, "stale timestamp or invalid nonce")
            expected = request_signature(key, timestamp, nonce, method, path, body)
            if not hmac.compare_digest(signature, expected):
                raise RemoteError(401, "invalid request signature")
            used = self._nonces.setdefault(device, {})
            for old_nonce, expires_at in list(used.items()):
                if now > expires_at:
                    del used[old_nonce]
            if nonce in used:
                raise RemoteError(401, "replayed request nonce")
            recent = self._rates.setdefault(device, deque())
            while recent and now - recent[0] > 60:
                recent.popleft()
            if len(recent) >= RATE_PER_MINUTE:
                raise RemoteError(429, "device request rate limit reached")
            recent.append(now)
            # Keep every nonce until its signed timestamp would itself fail the freshness window (CR51).
            used[nonce] = max(float(stamp), now) + TIMESTAMP_WINDOW_S

    def unpair_all(self) -> int:
        """Revoke every device and clear all replay/rate state; return the number removed."""
        with self._lock:
            count = len(self._devices)
            self._devices.clear()
            self._nonces.clear()
            self._rates.clear()
            self._pair_secret = ""
            self._pair_until = 0.0
            self._save()
            return count

    @property
    def count(self) -> int:
        """Return how many phones are paired."""
        with self._lock:
            return len(self._devices)


class RemoteService:
    """Own the HTTPS listener, pairing code, phone state and computer-only question boundary."""

    def __init__(self, data_dir: Path, submit: Callable[[str, str, str], dict[str, object]], *, enabled: bool) -> None:
        self.data_dir = data_dir
        self.submit = submit
        self.enabled = enabled
        self.devices = DeviceStore(data_dir / "remote-devices.json")
        self.certificate_path = data_dir / "remote-cert.pem"
        self.private_key_path = data_dir / "remote-key.pem"
        self.address: tuple[str, int] | None = None
        self._fingerprint = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._state_lock = threading.RLock()
        self._status = {"mode": "ready", "title": "Ready", "detail": ""}
        self._queue: list[str] = []
        self._results: list[dict[str, object]] = []
        self._question: dict[str, object] | None = None

    def _certificate_valid_for(self, host: str) -> bool:
        """Return whether the existing certificate is valid for ``host`` with >14 days left before expiry (CR51)."""
        if not self.certificate_path.exists() or not self.private_key_path.exists():
            return False
        try:
            cert = x509.load_pem_x509_certificate(self.certificate_path.read_bytes())
            now = dt.datetime.now(dt.UTC)
            not_after = cert.not_valid_after_utc
            if not_after - now < dt.timedelta(days=14):
                return False
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            ips = san.get_values_for_type(x509.IPAddress)
            return ipaddress.ip_address(host) in ips
        except Exception:  # noqa: BLE001 - corrupt or mismatched cert triggers clean regeneration
            return False

    def _certificate(self, host: str) -> None:
        """Create or reuse a self-signed certificate and private key with the listener in its SAN."""
        if not self._certificate_valid_for(host):
            # P-384: current minimum for certificate keys; P-256 is rejected by the project's crypto policy.
            key = ec.generate_private_key(ec.SECP384R1())
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OpenSkyDive Remote")])
            now = dt.datetime.now(dt.UTC)
            certificate = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(subject)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(minutes=5))
                .not_valid_after(now + dt.timedelta(days=_CERT_DAYS))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(
                    x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), critical=False
                )
                .sign(key, hashes.SHA256())
            )
            _atomic_write(
                self.private_key_path,
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                ),
            )
            _atomic_write(self.certificate_path, certificate.public_bytes(serialization.Encoding.PEM))
        cert_bytes = self.certificate_path.read_bytes()
        certificate = x509.load_pem_x509_certificate(cert_bytes)
        self._fingerprint = certificate.fingerprint(hashes.SHA256()).hex()

    @property
    def fingerprint(self) -> str:
        """Return the lowercase SHA-256 certificate fingerprint encoded in every pairing QR."""
        return self._fingerprint

    def start(
        self, host: str | None = None, *, port: int = 8765, allow_loopback: bool = False
    ) -> tuple[str, int] | None:
        """Start only when enabled, on one private interface; tests may explicitly use certificate-verified loopback."""
        if not self.enabled:
            return None
        if self._server is not None:
            return self.address
        chosen = validate_bind_address(host or private_lan_address(), allow_loopback=allow_loopback)
        if not 0 <= port <= 65535:
            raise RemoteError(503, "remote port is invalid")
        self._certificate(chosen)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.certificate_path, self.private_key_path)
        service = self

        class Handler(_PhoneHandler):
            """Bind this request handler to its service without global state."""

        Handler.service = service
        server = ThreadingHTTPServer((chosen, port), Handler)
        server.daemon_threads = True
        server.block_on_close = False
        try:
            # Defer TLS handshake into each worker thread with a bounded timeout so a stalled TCP peer cannot hang
            # accept() or server.shutdown() (CR51).
            server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
            thread = threading.Thread(target=server.serve_forever, name="phone-remote", daemon=True)
            thread.start()
        except Exception:
            server.server_close()
            raise
        self._server, self._thread = server, thread
        self.address = (chosen, int(server.server_address[1]))
        log.info("phone remote listening on %s:%s", *self.address)
        return self.address

    def stop(self) -> None:
        """Close the listener and wait for its serving thread; in-flight daemon handlers finish independently."""
        server, thread = self._server, self._thread
        self._server = self._thread = None
        self.address = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2)
        log.info("phone remote stopped")

    def pairing_code(self) -> PairingCode:
        """Return a QR whose URL fragment carries a fresh one-time secret and the certificate fingerprint."""
        if self.address is None:
            raise RemoteError(503, "turn on Remote and save before pairing")
        secret = self.devices.new_pairing_secret()
        host, port = self.address
        fragment = urlencode({"pair": secret, "fingerprint": self.fingerprint})
        url = f"https://{host}:{port}/#{fragment}"
        qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
        qr.add_data(url)
        qr.make(fit=True)
        image = qr.make_image(fill_color="#102a43", back_color="#ffffff")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return PairingCode(url, self.fingerprint, buffer.getvalue())

    def unpair_all(self) -> int:
        """Revoke all paired devices from the physical Settings page."""
        with self._state_lock:
            self._question = None
        return self.devices.unpair_all()

    def update_status(self, title: str, detail: str, mode: str) -> None:
        """Mirror only bar text, never its picture."""
        with self._state_lock:
            self._status = {"mode": clean(mode, 30), "title": clean(title, 300), "detail": clean(detail, TEXT_CAP)}

    def update_queue(self, items: list[str]) -> None:
        """Mirror at most the three existing queued requests."""
        with self._state_lock:
            self._queue = [clean(item, TEXT_CAP) for item in items[:3]]

    def add_result(self, goal: str, message: str, end: str) -> None:
        """Keep the last ten text results in memory for the phone."""
        with self._state_lock:
            self._results.append(
                {
                    "goal": clean(goal, TEXT_CAP),
                    "message": clean(message, TEXT_CAP),
                    "end": clean(end, 30),
                    "time": int(time.time()),
                }
            )
            self._results = self._results[-10:]

    def snapshot(self) -> dict[str, object]:
        """Return a deep copy of public phone state without callbacks, origins or device keys."""
        with self._state_lock:
            question = None
            if self._question is not None:
                question = {key: value for key, value in self._question.items() if not key.startswith("_")}
            return {
                "status": dict(self._status),
                "queue": list(self._queue),
                "results": copy.deepcopy(self._results),
                "question": question,
            }

    def offer_question(self, question: Question, *, origin: str, settle: Callable[[bool], None]) -> str:
        """Mirror one question; the paired device that asked may only decline it, never approve it.

        ``settle`` is only ever called with ``False``: text or taps from the phone are never the owner's approval, so a
        "yes" must be given at the computer (owner decision, 2026-12-20).
        """
        question_id = secrets.token_urlsafe(12)
        with self._state_lock:
            self._question = {
                "id": question_id,
                "text": clean(question.text, TEXT_CAP),
                "why": clean(question.why, TEXT_CAP),
                "strict": question.strict,
                "lasting": question.lasting,
                # The page shows that a yes is only possible at the computer; it may still say no.
                "computer_only": True,
                "_origin": origin,
                "_settle": settle,
            }
        return question_id

    def clear_question(self, question_id: str) -> None:
        """Remove the mirrored question after the computer or phone answers it."""
        with self._state_lock:
            if self._question is not None and self._question.get("id") == question_id:
                self._question = None

    def answer_question(self, device: str, payload: dict[str, object]) -> dict[str, object]:
        """Let the device that started the task decline its question; any "yes" from a phone returns 403."""
        question_id, answer = payload.get("id"), payload.get("answer")
        if not isinstance(question_id, str) or not isinstance(answer, bool):
            raise RemoteError(400, "question answer needs an id and a boolean answer")
        with self._state_lock:
            question = self._question
            if question is None or question.get("id") != question_id:
                raise RemoteError(404, "question is no longer open")
            if question.get("_origin") != f"remote:{device}":
                raise RemoteError(403, "this question belongs to another device")
            if answer:
                # The phone is never the owner's approval, whatever the question (owner decision, 2026-12-20).
                raise RemoteError(403, "answer yes at the computer; the phone cannot approve")
            settle = question.get("_settle")
            self._question = None
        if callable(settle):
            settle(answer)
        return {"answered": answer}

    def phone_request(self, device: str, payload: dict[str, object]) -> dict[str, object]:
        """Validate and submit one typed phone request with a non-user origin."""
        if set(payload) - {"text", "language"}:
            raise RemoteError(400, "unknown request fields")
        text, language = payload.get("text"), payload.get("language", "")
        if not isinstance(text, str) or not 1 <= len(text) <= TEXT_CAP or not text.strip():
            raise RemoteError(400, "request text must contain 1 to 4000 characters")
        if language not in {"", "en", "fr"}:
            raise RemoteError(400, "unsupported language")
        try:
            return self.submit(text, language, f"remote:{device}")
        except RemoteError:
            raise
        except Exception as exc:
            log.exception("phone request submission failed for device %s", device)
            raise RemoteError(503, "OpenSkyDive could not accept the request") from exc


class _PhoneHandler(BaseHTTPRequestHandler):
    """Small allow-listed HTTPS handler; the service is attached by ``RemoteService.start``."""

    service: RemoteService
    server_version = "OpenSkyDive"
    sys_version = ""

    def setup(self) -> None:
        """Perform the deferred TLS handshake with a bounded timeout before reading the request (CR51)."""
        self._handshake_failed = False
        self.request.settimeout(5.0)
        if isinstance(self.request, ssl.SSLSocket):
            try:
                self.request.do_handshake()
            except (ssl.SSLError, TimeoutError, OSError):
                self._handshake_failed = True
                return
        super().setup()

    def handle(self) -> None:
        """Ignore half-open or aborted TLS handshakes cleanly without noisy tracebacks."""
        if getattr(self, "_handshake_failed", False):
            return
        try:
            super().handle()
        except (ssl.SSLError, TimeoutError, OSError):
            return

    def finish(self) -> None:
        """Skip rfile/wfile teardown when setup exited early on a failed TLS handshake."""
        if getattr(self, "_handshake_failed", False):
            return
        super().finish()

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        """Serve a packaged file or authenticated state."""
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        """Pair a browser, submit a request, or answer an ordinary question."""
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802 - stdlib name
        """Reject unsupported methods."""
        self._handle("PUT")

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib name
        """Reject unsupported methods."""
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        """Route without exposing request bodies, query strings, keys, nonces or internal traces."""
        path = urlsplit(self.path).path
        try:
            status, content_type, payload = self._route(method, path)
            self._send(status, content_type, payload)
        except RemoteError as exc:
            log.warning(
                "remote %s %s -> %s device=%s",
                method,
                path,
                exc.status,
                self.headers.get("X-Device-Id", "-"),
            )
            self._send(exc.status, "application/json; charset=utf-8", json.dumps({"error": exc.message}).encode())
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            log.exception("remote %s %s failed", method, path)
            self._send(500, "application/json; charset=utf-8", b'{"error":"internal error"}')

    def _route(self, method: str, path: str) -> tuple[int, str, bytes]:
        """Resolve one allow-listed route to status, content type and response bytes."""
        if len(path) > 256 or urlsplit(self.path).query:
            raise RemoteError(404, "not found")
        if method == "GET" and path in _STATIC:
            filename, content_type = _STATIC[path]
            return 200, content_type, (Path(__file__).resolve().parent / "phone" / filename).read_bytes()
        if method == "POST" and path == "/pair":
            payload = self._json_object()
            secret = payload.get("secret")
            if not isinstance(secret, str) or set(payload) != {"secret"}:
                raise RemoteError(400, "pairing needs only the one-time secret")
            return self._json(200, self.service.devices.pair(secret))
        if path == "/api/state" and method == "GET":
            device = self._device(method, path, b"")
            assert device  # noqa: S101 - authenticated above
            return self._json(200, self.service.snapshot())
        if method != "POST" or path not in {"/api/request", "/api/question"}:
            raise RemoteError(404, "not found")
        body = self._body()
        device = self._device(method, path, body)
        payload = self._json_object(body)
        if path == "/api/request":
            return self._json(200, self.service.phone_request(device, payload))
        return self._json(200, self.service.answer_question(device, payload))

    def _body(self) -> bytes:
        """Read at most 16 KB after checking Content-Length and before any JSON parsing."""
        if self.headers.get("Transfer-Encoding"):
            raise RemoteError(400, "transfer encoding is not supported")
        raw = self.headers.get("Content-Length", "0")
        try:
            length = int(raw)
        except ValueError as exc:
            raise RemoteError(400, "invalid Content-Length") from exc
        if length < 0:
            raise RemoteError(400, "invalid Content-Length")
        if length > BODY_CAP:
            raise RemoteError(413, "request body exceeds 16 KB")
        self.connection.settimeout(5)
        body = self.rfile.read(length)
        if len(body) != length:
            raise RemoteError(400, "incomplete request body")
        return body

    def _json_object(self, body: bytes | None = None) -> dict[str, object]:
        """Parse one bounded JSON object, rejecting arrays, scalars and wrong explicit content types."""
        content_type = self.headers.get("Content-Type", "")
        if content_type and content_type.split(";", 1)[0].strip().casefold() != "application/json":
            raise RemoteError(415, "JSON content type required")
        raw = self._body() if body is None else body
        try:
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RemoteError(400, "invalid JSON") from exc
        if not isinstance(payload, dict):
            raise RemoteError(400, "JSON object required")
        return payload

    def _device(self, method: str, path: str, body: bytes) -> str:
        """Authenticate the exact raw body and return its device id."""
        device = self.headers.get("X-Device-Id", "")
        self.service.devices.authenticate(
            device,
            self.headers.get("X-Timestamp", ""),
            self.headers.get("X-Nonce", ""),
            self.headers.get("X-Signature", ""),
            method,
            path,
            body,
        )
        return device

    def _json(self, status: int, payload: Mapping[str, object]) -> tuple[int, str, bytes]:
        """Serialize a safe JSON response."""
        return status, "application/json; charset=utf-8", json.dumps(payload, separators=(",", ":")).encode()

    def _send(self, status: int, content_type: str, payload: bytes) -> None:
        """Send one response with every required security header."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in _SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        """Disable stdlib request-line logging, which could otherwise leak URLs or data to stderr."""
        return
