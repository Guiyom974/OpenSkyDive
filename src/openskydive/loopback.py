"""HTTP client that can only talk to this machine.

Every model call goes through :func:`local_client`. The transport rejects any address that is not loopback, so a
wrong setting or a redirect cannot send screen content elsewhere.
"""

from __future__ import annotations

import functools
import ipaddress
import ssl

import httpx


@functools.cache
def default_ssl_context() -> ssl.SSLContext:
    """Cache one verified default SSL context per process to avoid reloading Windows certs (~450 ms, CR54)."""
    return ssl.create_default_context()


class NonLocalAddressError(RuntimeError):
    """Raised when something tries to contact an address that is not loopback."""


def is_loopback(host: str) -> bool:
    """Return whether ``host`` is a literal loopback IP address.

    Names such as ``localhost`` are refused on purpose: the hosts file or DNS decides where they point.
    """
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class LoopbackTransport(httpx.HTTPTransport):
    """HTTP transport that refuses every non-loopback destination before opening a socket."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Send ``request`` only if its host is loopback.

        Raises:
            NonLocalAddressError: if the destination is not a loopback IP address.
        """
        if not is_loopback(request.url.host):
            raise NonLocalAddressError(f"refused non-local address {request.url.host!r}")
        return super().handle_request(request)


def local_client(base_url: str, api_key: str = "", timeout: float = 30.0) -> httpx.Client:
    """Create a reusable client for one local model server.

    Reuses the cached verified SSL context so creating clients takes sub-millisecond instead of ~450 ms on Windows
    (CR54). Environment proxies are ignored: a proxy would be a way out of the machine.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return httpx.Client(
        base_url=base_url,
        headers=headers,
        timeout=timeout,
        transport=LoopbackTransport(verify=default_ssl_context()),
        trust_env=False,
        follow_redirects=False,
    )


def brain_base_url(brain_url: str) -> str:
    """Return the OpenAI-compatible API root of the bigger local model (Magnitude serves it under ``/inference``).

    The chat layer keeps its ``/v1/models`` and ``/v1/chat/completions`` paths against this base, so every brain call
    still goes through :func:`local_client` and its loopback-only transport.
    """
    return brain_url.rstrip("/") + "/inference"
