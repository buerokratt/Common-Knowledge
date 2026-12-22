"""A requests Session that only reaches public addresses.

``GuardedSession`` enforces ``netguard.check_url`` at three points:

1. before the first request,
2. on every redirect target, before it is followed,
3. on the address each new connection actually reached, so a name that
   resolves to a public address during the check and to an internal one
   when connecting (DNS rebinding) is still refused.

Proxy settings from the environment (HTTP(S)_PROXY, NO_PROXY) are ignored:
a proxy resolves names itself, so neither the address check nor point 3 would
protect a proxied request against DNS rebinding.

Redirect response bodies are read only up to MAX_REDIRECT_BODY_BYTES; requests
would otherwise read each one whole into memory before following it.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Iterable
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from netguard import BlockedDestinationError, check_url, is_public_ip, normalize_host

DEFAULT_MAX_REDIRECTS = 3
# A redirect body carries nothing we use; past this size the connection is
# dropped instead of read to the end.
MAX_REDIRECT_BODY_BYTES = 64 * 1024


class ResponseTooLargeError(ValueError):
    """The response body is larger than the caller allows."""


class ResponseTooSlowError(TimeoutError):
    """Reading the response body took longer than the caller allows."""


def _check_peer(sock: socket.socket, host: str, allowed_hosts: frozenset[str]) -> None:
    """Close *sock* and raise unless it is connected to a public address."""
    if normalize_host(host) in allowed_hosts:
        return
    try:
        peer = sock.getpeername()[0]
        public = is_public_ip(peer)
    except (OSError, ValueError):
        sock.close()
        raise
    if not public:
        sock.close()
        raise BlockedDestinationError(
            f"{host!r} connected to non-public address {peer}"
        )


def _pool_classes(allowed_hosts: frozenset[str]) -> dict[str, type]:
    class Conn(HTTPConnection):
        def _new_conn(self) -> socket.socket:
            sock = super()._new_conn()
            _check_peer(sock, self.host, allowed_hosts)
            return sock

    class TLSConn(HTTPSConnection):
        def _new_conn(self) -> socket.socket:
            sock = super()._new_conn()
            _check_peer(sock, self.host, allowed_hosts)
            return sock

    # pyright does not match these classes against urllib3's BaseHTTP(S)Connection
    # protocols, although they are plain subclasses of urllib3's own defaults.
    class Pool(HTTPConnectionPool):
        ConnectionCls = Conn  # pyright: ignore[reportAssignmentType]

    class TLSPool(HTTPSConnectionPool):
        ConnectionCls = TLSConn  # pyright: ignore[reportAssignmentType]

    return {"http": Pool, "https": TLSPool}


class GuardedAdapter(HTTPAdapter):
    """HTTPAdapter whose direct connections must reach a public address."""

    __attrs__ = [*HTTPAdapter.__attrs__, "allowed_hosts"]

    def __init__(self, allowed_hosts: Iterable[str] = ()) -> None:
        self.allowed_hosts = frozenset(normalize_host(h) for h in allowed_hosts)
        super().__init__()

    def init_poolmanager(
        self,
        connections: int,
        maxsize: int,
        block: bool = False,
        **pool_kwargs: object,
    ) -> None:
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = _pool_classes(self.allowed_hosts)


class GuardedSession(requests.Session):
    """requests.Session that raises BlockedDestinationError for non-public targets.

    Redirects are followed (at most ``max_redirects``) and every target is
    checked before it is requested. Note that requests also inspects the
    redirect target when ``allow_redirects=False``, so a redirect to a blocked
    address raises even then.

    Environment proxy settings are not used (``trust_env`` is False), and with
    them .netrc credentials and REQUESTS_CA_BUNDLE are not read either.
    """

    def __init__(
        self,
        allowed_hosts: Iterable[str] = (),
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
    ) -> None:
        super().__init__()
        self.trust_env = False
        self.allowed_hosts = frozenset(normalize_host(h) for h in allowed_hosts)
        self.max_redirects = max_redirects
        adapter = GuardedAdapter(self.allowed_hosts)
        self.mount("http://", adapter)
        self.mount("https://", adapter)

    def prepare_request(self, request: requests.Request) -> requests.PreparedRequest:
        prepared = super().prepare_request(request)
        check_url(prepared.url or "", self.allowed_hosts)
        return prepared

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        target = super().get_redirect_target(resp)
        if target:
            check_url(urljoin(resp.url, target), self.allowed_hosts)
            _drain_redirect_body(resp)
        return target


def _drain_redirect_body(resp: requests.Response) -> None:
    """Read a redirect body only up to MAX_REDIRECT_BODY_BYTES.

    requests reads ``resp.content`` of every redirect before following it.
    Filling ``_content`` here means that read finds the body already consumed.
    A body over the limit is discarded and its connection closed, not reused.
    """
    if resp._content_consumed:  # pyright: ignore[reportAttributeAccessIssue]
        return
    body = resp.raw.read(MAX_REDIRECT_BODY_BYTES + 1, decode_content=False)
    if len(body) > MAX_REDIRECT_BODY_BYTES:
        resp.raw.close()
        body = b""
    resp._content = body
    resp._content_consumed = True  # pyright: ignore[reportAttributeAccessIssue]


def read_limited(
    response: requests.Response,
    max_bytes: int,
    max_seconds: float | None = None,
) -> bytes:
    """Read the body of a ``stream=True`` response, at most *max_bytes*.

    Raises ResponseTooLargeError as soon as the declared or the received size
    goes over the limit, and ResponseTooSlowError once reading has taken more
    than *max_seconds* in total. The request's ``timeout`` only limits each
    single read, so without *max_seconds* a server sending a byte at a time
    could hold the caller indefinitely. A read already waiting when the time
    runs out can still take up to that per-read timeout. The response is
    closed in every case.
    """
    deadline = None if max_seconds is None else time.monotonic() + max_seconds
    with response:
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLargeError(f"Content-Length {declared} > {max_bytes}")
        body = bytearray()
        while True:
            if deadline is not None and time.monotonic() > deadline:
                raise ResponseTooSlowError(f"body not read within {max_seconds} s")
            # read1 returns what one network read delivers (b"" only at the
            # end), so the deadline is checked between small reads. iter_content
            # would block until a full chunk arrived.
            chunk = response.raw.read1(64 * 1024, decode_content=True)
            if not chunk:
                break
            body += chunk
            if len(body) > max_bytes:
                raise ResponseTooLargeError(f"body larger than {max_bytes} bytes")
        return bytes(body)
