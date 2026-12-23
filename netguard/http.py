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

Redirect response bodies are never read; requests would otherwise read each one
whole into memory before following it.

With ``max_seconds`` the session has one time limit for everything it does. The
``timeout`` of a request only limits each single wait for data, so on its own it
does not bound how long a response takes.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterable
from typing import Any
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import (
    ConnectTimeoutError,
    NameResolutionError,
    NewConnectionError,
)
from urllib3.util.connection import allowed_gai_family, create_connection

from netguard import BlockedDestinationError, check_url, is_public_ip, normalize_host

DEFAULT_MAX_REDIRECTS = 3


class ResponseTooLargeError(ValueError):
    """The response body is larger than the caller allows."""


class ResponseTooSlowError(TimeoutError):
    """The session's time limit ran out before the response was complete."""


class _Deadline:
    """Shuts down every watched connection once *seconds* have passed.

    A shutdown ends a read that is already waiting, wherever it is: TLS
    handshake, response headers, chunk sizes or body. Checking the clock
    between reads cannot do that.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._end = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._handles: list[socket.socket] = []
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def seconds_left(self) -> float:
        return self._end - time.monotonic()

    @property
    def expired(self) -> bool:
        return self.seconds_left() <= 0

    def watch(self, sock: socket.socket) -> None:
        # A duplicate, because wrapping a socket in TLS detaches the original.
        # Shutting the duplicate down shuts down the connection itself.
        handle = sock.dup()
        with self._lock:
            self._handles.append(handle)
            if self.expired:
                _shutdown(handle)

    def _expire(self) -> None:
        # A reader sees a shutdown as the end of the body and checks ``expired``
        # to tell that it was cut off, so never shut down before the end.
        while (left := self.seconds_left()) > 0:
            time.sleep(left)
        with self._lock:
            for handle in self._handles:
                _shutdown(handle)

    def close(self) -> None:
        self._timer.cancel()
        with self._lock:
            for handle in self._handles:
                handle.close()
            self._handles.clear()


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already closed by the other side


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


def _connect(
    conn: HTTPConnection, timeout: float | None, deadline: _Deadline
) -> socket.socket:
    """Connect *conn* to its host within the time left.

    urllib3 gives each address of a host the full connect timeout, so a host
    with many addresses that do not answer could take any amount of time.
    """
    host = conn._dns_host  # pyright: ignore[reportAttributeAccessIssue]
    try:
        found = socket.getaddrinfo(
            host, conn.port, allowed_gai_family(), socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise NameResolutionError(conn.host, conn, e) from e
    error: OSError | None = None
    for *_, address in found:
        left = deadline.seconds_left()
        if left <= 0:
            break
        try:
            sock = create_connection(
                (str(address[0]), conn.port),
                left if timeout is None else min(timeout, left),
                source_address=conn.source_address,
                socket_options=conn.socket_options,
            )
        except OSError as e:
            error = e
            continue
        sock.settimeout(timeout)
        return sock
    if error is None or isinstance(error, TimeoutError):
        raise ConnectTimeoutError(conn, f"connecting to {conn.host} timed out")
    raise NewConnectionError(conn, f"cannot connect to {conn.host}: {error}") from error


def _pool_classes(
    allowed_hosts: frozenset[str], deadline: _Deadline | None
) -> dict[str, type]:
    class Conn(HTTPConnection):
        def _new_conn(self) -> socket.socket:
            if deadline is None:
                sock = super()._new_conn()
            else:
                sock = _connect(self, self.timeout, deadline)
            _check_peer(sock, self.host, allowed_hosts)
            if deadline is not None:
                deadline.watch(sock)
            return sock

    class TLSConn(HTTPSConnection):
        def _new_conn(self) -> socket.socket:
            if deadline is None:
                sock = super()._new_conn()
            else:
                sock = _connect(self, self.timeout, deadline)
            _check_peer(sock, self.host, allowed_hosts)
            if deadline is not None:
                deadline.watch(sock)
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

    # Not in __attrs__: a running time limit cannot be copied to another process.
    _deadline: _Deadline | None = None

    def __init__(
        self, allowed_hosts: Iterable[str] = (), deadline: _Deadline | None = None
    ) -> None:
        self.allowed_hosts = frozenset(normalize_host(h) for h in allowed_hosts)
        self._deadline = deadline
        super().__init__()

    def init_poolmanager(
        self,
        connections: int,
        maxsize: int,
        block: bool = False,
        **pool_kwargs: object,
    ) -> None:
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = _pool_classes(
            self.allowed_hosts, self._deadline
        )


class GuardedSession(requests.Session):
    """requests.Session that raises BlockedDestinationError for non-public targets.

    Redirects are followed (at most ``max_redirects``) and every target is
    checked before it is requested. Note that requests also inspects the
    redirect target when ``allow_redirects=False``, so a redirect to a blocked
    address raises even then.

    Environment proxy settings are not used (``trust_env`` is False), and with
    them .netrc credentials and REQUESTS_CA_BUNDLE are not read either.

    *max_seconds* counts from the creation of the session and covers all its
    requests, redirects and body reads together, so use a new session for each
    download and close it afterwards. When the time is up, ResponseTooSlowError
    is raised. Only a name lookup is not cut short; the system's resolver has
    its own timeout.
    """

    def __init__(
        self,
        allowed_hosts: Iterable[str] = (),
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        max_seconds: float | None = None,
    ) -> None:
        super().__init__()
        self.trust_env = False
        self.allowed_hosts = frozenset(normalize_host(h) for h in allowed_hosts)
        self.max_redirects = max_redirects
        self._deadline = None if max_seconds is None else _Deadline(max_seconds)
        adapter = GuardedAdapter(self.allowed_hosts, self._deadline)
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
            _discard_body(resp)
        return target

    def request(
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> requests.Response:
        try:
            response = super().request(*args, **kwargs)
        except BlockedDestinationError:
            raise
        except Exception as e:
            self._check_time(e)
            raise
        self._check_time()
        return response

    def read_limited(self, response: requests.Response, max_bytes: int) -> bytes:
        """Read the body of a ``stream=True`` response, at most *max_bytes*.

        Raises ResponseTooLargeError as soon as the declared or the received
        size goes over the limit, and ResponseTooSlowError if the session's
        time ran out. The response is closed in every case.
        """
        with response:
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ResponseTooLargeError(f"Content-Length {declared} > {max_bytes}")
            body = bytearray()
            try:
                # read1 returns b"" only at the end of the body.
                while chunk := response.raw.read1(64 * 1024, decode_content=True):
                    body += chunk
                    if len(body) > max_bytes:
                        raise ResponseTooLargeError(
                            f"body larger than {max_bytes} bytes"
                        )
            except ResponseTooLargeError:
                raise
            except Exception as e:
                self._check_time(e)
                raise
            self._check_time()
            return bytes(body)

    def close(self) -> None:
        super().close()
        if self._deadline is not None:
            self._deadline.close()

    def _check_time(self, cause: Exception | None = None) -> None:
        if self._deadline is not None and self._deadline.expired:
            raise ResponseTooSlowError(
                f"not finished within {self._deadline.seconds:g} s"
            ) from cause


def _discard_body(resp: requests.Response) -> None:
    """Close *resp* without reading its body.

    requests reads ``resp.content`` of every redirect before following it.
    Filling ``_content`` here means that read finds the body already consumed.
    """
    if resp._content_consumed:  # pyright: ignore[reportAttributeAccessIssue]
        return
    resp.raw.close()
    resp._content = b""
    resp._content_consumed = True  # pyright: ignore[reportAttributeAccessIssue]
