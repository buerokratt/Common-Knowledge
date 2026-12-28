"""Tests for netguard.proxy. Run without Docker or a browser.

127.0.0.2 is declared public and plays a website; 127.0.0.1 plays an internal
service, which must never see a connection.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from collections.abc import Iterator

import pytest

import netguard
import netguard.proxy
from netguard.proxy import GuardedProxy

SITE_IP = "127.0.0.2"
RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nKeep-Alive: 5\r\n\r\nok"


class _Server:
    """Records what it receives and answers each connection with *response*."""

    def __init__(self, ip: str) -> None:
        self.received: list[bytes] = []
        self.response = RESPONSE
        self.reset = False  # end with a TCP reset
        self.hang = False  # never answer
        self.closed = threading.Event()  # the peer hung up while hanging
        self._socket = socket.create_server((ip, 0))
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            with conn:
                self.received.append(conn.recv(65536))
                if self.hang:
                    while conn.recv(65536):
                        pass
                    self.closed.set()
                    continue
                conn.sendall(self.response)
                if not self.reset:
                    conn.shutdown(socket.SHUT_WR)
                    while conn.recv(65536):
                        pass
                else:
                    time.sleep(0.2)
                    linger = struct.pack("ii", 1, 0)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)

    def close(self) -> None:
        self._socket.close()


@pytest.fixture
def site() -> Iterator[_Server]:
    server = _Server(SITE_IP)
    yield server
    server.close()


@pytest.fixture
def internal() -> Iterator[_Server]:
    server = _Server("127.0.0.1")
    yield server
    server.close()


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[GuardedProxy]:
    real = netguard.is_public_ip
    monkeypatch.setattr(netguard, "is_public_ip", lambda a: a == SITE_IP or real(a))
    names = {"site.test": [SITE_IP], "mixed.test": [SITE_IP, "127.0.0.1"]}
    real_resolve = netguard.resolve
    monkeypatch.setattr(
        netguard, "resolve", lambda h, p: names.get(h) or real_resolve(h, p)
    )
    proxy = GuardedProxy()
    proxy.start()
    yield proxy
    if not proxy._loop.is_closed():
        proxy.stop()


def send(proxy: GuardedProxy, *parts: bytes) -> bytes:
    """Send each part, waiting for data in between; return all that came back."""
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as conn:
        received = b""
        for i, part in enumerate(parts):
            if i:
                received += conn.recv(65536)
            conn.sendall(part)
        while chunk := conn.recv(65536):
            received += chunk
        return received


def test_forwards_plain_request(proxy: GuardedProxy, site: _Server) -> None:
    host = f"site.test:{site.port}".encode()
    answer = send(
        proxy,
        b"GET http://%b/a?b=http://c/ HTTP/1.1\r\nHost: %b\r\n"
        b"Proxy-Connection: keep-alive\r\n\r\n" % (host, host),
    )
    assert site.received == [
        b"GET /a?b=http://c/ HTTP/1.1\r\nHost: %b\r\nConnection: close\r\n\r\n" % host
    ]
    # Closed after one response, so the browser cannot reuse the connection for
    # a request to another host.
    assert answer == (
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    )


def test_query_without_path(proxy: GuardedProxy, site: _Server) -> None:
    send(proxy, b"GET http://site.test:%d?q HTTP/1.1\r\n\r\n" % site.port)
    assert site.received[0].startswith(b"GET /?q HTTP/1.1\r\n")


def test_forwards_request_body(proxy: GuardedProxy, site: _Server) -> None:
    send(
        proxy,
        b"POST http://site.test:%d/ HTTP/1.1\r\nContent-Length: 4\r\n\r\nbody"
        % site.port,
    )
    assert b"POST / HTTP/1.1" in site.received[0]


def test_skips_interim_response(proxy: GuardedProxy, site: _Server) -> None:
    site.response = b"HTTP/1.1 103 Early Hints\r\nLink: x\r\n\r\n" + RESPONSE
    answer = send(proxy, b"GET http://site.test:%d/ HTTP/1.1\r\n\r\n" % site.port)
    assert answer.endswith(b"Content-Length: 2\r\nConnection: close\r\n\r\nok")


def test_tunnels_connect(proxy: GuardedProxy, site: _Server) -> None:
    answer = send(
        proxy, b"CONNECT site.test:%d HTTP/1.1\r\n\r\n" % site.port, b"\x16\x03raw"
    )
    assert site.received == [b"\x16\x03raw"]
    assert answer == b"HTTP/1.1 200 Connection established\r\n\r\n" + RESPONSE


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "mixed.test", "127.1"])
def test_refuses_internal_destination(
    proxy: GuardedProxy, internal: _Server, host: str
) -> None:
    target = b"%b:%d" % (host.encode(), internal.port)
    assert send(proxy, b"GET http://%b/ HTTP/1.1\r\n\r\n" % target) == b""
    assert send(proxy, b"CONNECT %b HTTP/1.1\r\n\r\n" % target) == b""
    assert internal.received == []


def test_connects_to_the_checked_address(
    proxy: GuardedProxy,
    site: _Server,
    internal: _Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([[SITE_IP], ["127.0.0.1"]])
    monkeypatch.setattr(netguard, "resolve", lambda h, p: next(answers))
    request = b"GET http://rebind.test:%d/ HTTP/1.1\r\n\r\n"
    assert send(proxy, request % site.port).endswith(b"ok")
    assert send(proxy, request % internal.port) == b""
    assert internal.received == []


@pytest.mark.parametrize(
    "head",
    [
        b"GET / HTTP/1.1",
        b"GET ftp://site.test/ HTTP/1.1",
        b"CONNECT site.test HTTP/1.1",
        b"GET http://site.test:99999/ HTTP/1.1",
        b"GET http:/// HTTP/1.1",
        b"nonsense",
    ],
)
def test_drops_malformed_request(proxy: GuardedProxy, head: bytes) -> None:
    assert send(proxy, head + b"\r\n\r\n") == b""


def test_accepts_bare_line_feeds(proxy: GuardedProxy, site: _Server) -> None:
    site.response = b"HTTP/1.0 200 OK\nContent-Type: text/html\n\nold\n\nserver"
    answer = send(proxy, b"GET http://site.test:%d/ HTTP/1.1\r\n\r\n" % site.port)
    assert answer == (
        b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n"
        b"old\n\nserver"
    )


def test_passes_on_a_reset(proxy: GuardedProxy, site: _Server) -> None:
    site.response = b"HTTP/1.1 200 OK\r\n\r\n<p>half"
    site.reset = True
    with pytest.raises(ConnectionResetError):
        send(proxy, b"GET http://site.test:%d/ HTTP/1.1\r\n\r\n" % site.port)


def test_stop_with_an_open_tunnel(proxy: GuardedProxy, site: _Server) -> None:
    site.hang = True
    with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as conn:
        conn.sendall(b"CONNECT site.test:%d HTTP/1.1\r\n\r\n" % site.port)
        assert b"200" in conn.recv(100)
        proxy.stop()
        assert site.closed.wait(3)


@pytest.mark.parametrize("head", [b"GET http://%b/ HTTP/1.1", b"CONNECT %b HTTP/1.1"])
def test_closes_server_connection_after_the_client_left(
    proxy: GuardedProxy, site: _Server, monkeypatch: pytest.MonkeyPatch, head: bytes
) -> None:
    monkeypatch.setattr(netguard.proxy, "AFTER_CLIENT_CLOSED_SECONDS", 0.2)
    site.hang = True
    with socket.create_connection(("127.0.0.1", proxy.port)) as conn:
        conn.sendall(head % (b"site.test:%d" % site.port) + b"\r\n\r\n")
        time.sleep(0.3)
    assert site.closed.wait(3)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        tasks = [t for t in asyncio.all_tasks(proxy._loop) if "_handle" in repr(t)]
        if not tasks:
            return
        time.sleep(0.05)
    pytest.fail(f"still open: {tasks}")


def test_dead_address_does_not_hold_up_the_page(
    proxy: GuardedProxy, site: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = netguard.proxy._open

    async def open_(address: str, port: int) -> object:
        if address == "127.0.0.3":
            await asyncio.sleep(15)
        return await real_open(address, port)

    monkeypatch.setattr(netguard.proxy, "_open", open_)
    monkeypatch.setattr(
        netguard.proxy, "resolve_public", lambda *_: ["127.0.0.3", SITE_IP]
    )
    start = time.monotonic()
    answer = send(proxy, b"GET http://site.test:%d/ HTTP/1.1\r\n\r\n" % site.port)
    assert answer.endswith(b"ok")
    assert time.monotonic() - start < 3


@pytest.mark.parametrize("tunnel", [False, True])
def test_cuts_off_too_much_data(
    monkeypatch: pytest.MonkeyPatch, site: _Server, tunnel: bool
) -> None:
    monkeypatch.setattr(netguard.proxy, "resolve_public", lambda host, port: [SITE_IP])
    site.response = b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 500_000
    target = b"site.test:%d" % site.port
    head = (
        b"CONNECT " + target + b" HTTP/1.1\r\n\r\nhello"
        if tunnel
        else b"GET http://" + target + b"/ HTTP/1.1\r\n\r\n"
    )
    for limit, complete in ((600_000, True), (100_000, False)):
        proxy = GuardedProxy(max_response_bytes=limit)
        proxy.start()
        received = 0
        try:
            with socket.create_connection(("127.0.0.1", proxy.port), 5) as conn:
                conn.sendall(head)
                while chunk := conn.recv(65536):
                    received += len(chunk)
            assert complete
        except ConnectionResetError:
            assert not complete
        finally:
            proxy.stop()
        assert (received >= 500_000) == complete
        assert proxy.cut_offs == (0 if complete else 1)
