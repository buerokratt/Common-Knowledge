"""Tests for netguard (outbound destination checks) and its use in cleaning.

Run without Docker. Local HTTP servers on 127.0.0.1 stand in for internal
services: a test passes only if a blocked request never reaches them.
"""

from __future__ import annotations

import gzip
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import netguard
from netguard import BlockedDestinationError, check_url, is_public_ip
from netguard.http import (
    GuardedSession,
    ResponseTooLargeError,
    ResponseTooSlowError,
)

PUBLIC_IP = "93.184.216.34"


# ---------------------------------------------------------------------------
# Local HTTP server
# ---------------------------------------------------------------------------


class _QuietServer(ThreadingHTTPServer):
    """Does not print the errors from clients that hang up on purpose."""

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class _Server:
    """Serves canned responses by path and counts the requests it got."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        # path -> seconds between single bytes of an endless image body
        self.drips: dict[str, float] = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.hits.append(self.path)
                if self.path in outer.drips:
                    self._drip(outer.drips[self.path])
                    return
                status, headers, body = outer.routes.get(
                    self.path, (200, {"Content-Type": "text/plain"}, b"internal")
                )
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if (
                    "Content-Length" not in headers
                    and "Transfer-Encoding" not in headers
                ):
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if headers.get("Transfer-Encoding") == "chunked":
                    for i in range(0, len(body), 1024):
                        part = body[i : i + 1024]
                        self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self.wfile.write(body)

            def _drip(self, interval: float) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                try:
                    for _ in range(1000):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(interval)
                except OSError:
                    pass  # client gave up, as it should

            def log_message(self, *args: object) -> None:
                pass

        self.httpd = _QuietServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self, path: str = "/", host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"


@pytest.fixture
def server() -> Iterator[_Server]:
    s = _Server()
    s.thread.start()
    yield s
    s.httpd.shutdown()
    s.httpd.server_close()


@pytest.fixture
def second_server() -> Iterator[_Server]:
    s = _Server()
    s.thread.start()
    yield s
    s.httpd.shutdown()
    s.httpd.server_close()


# ---------------------------------------------------------------------------
# is_public_ip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # shared address space (CGNAT)
        "0.0.0.0",
        "224.0.0.1",
        "239.1.2.3",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "::ffff:0:a00:1",  # SIIT of 10.0.0.1
        "::a00:1",  # IPv4-compatible 10.0.0.1
        "2002:a00:1::",  # 6to4 of 10.0.0.1
        "2002:808:808::",  # 6to4 is blocked as a whole
        "ff02::1",
        "192.88.99.1",  # 6to4 relay
        "168.63.129.16",  # Azure platform
        "::ffff:168.63.129.16",
        "64:ff9b::a83f:8110",  # NAT64 of 168.63.129.16
        "fec0::1",  # site-local
        "5f00::1",  # segment routing
    ],
)
def test_non_public_addresses(address: str) -> None:
    assert not is_public_ip(address)


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "168.63.129.17",
        PUBLIC_IP,
        "2001:4860:4860::8888",
        "::ffff:8.8.8.8",
        "64:ff9b::808:808",
    ],
)
def test_public_addresses(address: str) -> None:
    assert is_public_ip(address)


# ---------------------------------------------------------------------------
# check_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://example.com/",
        "javascript:alert(1)",
        "http:///path-only",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://127.1/",
        "http://2130706433/",  # 127.0.0.1 as a decimal number
        "http://0x7f.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://user:pw@127.0.0.1/",
        "http://example.com:99999/",
    ],
)
def test_check_url_blocks(url: str) -> None:
    with pytest.raises(BlockedDestinationError):
        check_url(url)


def test_check_url_allows_public_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(netguard, "resolve", lambda host, port: [PUBLIC_IP])
    check_url("https://www.example.ee/page")


def test_check_url_blocks_if_any_address_is_internal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(netguard, "resolve", lambda host, port: [PUBLIC_IP, "10.0.0.5"])
    with pytest.raises(BlockedDestinationError, match="10.0.0.5"):
        check_url("https://mixed.example/")


def test_check_url_blocks_on_resolution_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(host: str, port: int) -> list[str]:
        raise socket.gaierror("no such host")

    monkeypatch.setattr(netguard, "resolve", fail)
    with pytest.raises(BlockedDestinationError, match="cannot resolve"):
        check_url("https://does-not-exist.example/")


def test_check_url_allowed_hosts_skip_the_address_check() -> None:
    check_url("http://S3.internal:8333/bucket/key", allowed_hosts=["s3.internal"])
    check_url("http://127.0.0.1:8333/x", allowed_hosts=["127.0.0.1"])
    with pytest.raises(BlockedDestinationError):
        check_url("http://127.0.0.2/x", allowed_hosts=["127.0.0.1"])


def test_check_url_allowed_hosts_still_need_http() -> None:
    with pytest.raises(BlockedDestinationError):
        check_url("file://s3.internal/x", allowed_hosts=["s3.internal"])


# ---------------------------------------------------------------------------
# GuardedSession
# ---------------------------------------------------------------------------


def test_session_blocks_internal_url_without_connecting(server: _Server) -> None:
    with pytest.raises(BlockedDestinationError):
        GuardedSession().get(server.url("/secret"), timeout=5)
    assert server.hits == []


def test_session_blocks_redirect_to_internal(
    server: _Server, second_server: _Server
) -> None:
    # The first server is explicitly allowed; it redirects to an address that
    # is not, which must be refused before it is requested.
    server.routes["/start"] = (
        302,
        {"Location": second_server.url("/secret", host="localhost")},
        b"",
    )
    session = GuardedSession(allowed_hosts=["127.0.0.1"])
    with pytest.raises(BlockedDestinationError):
        session.get(server.url("/start"), timeout=5)
    assert server.hits == ["/start"]
    assert second_server.hits == []


def test_session_follows_allowed_redirect(server: _Server) -> None:
    server.routes["/start"] = (302, {"Location": "/final"}, b"")
    server.routes["/final"] = (200, {"Content-Type": "text/plain"}, b"ok")
    r = GuardedSession(allowed_hosts=["127.0.0.1"]).get(server.url("/start"), timeout=5)
    assert r.text == "ok"
    assert server.hits == ["/start", "/final"]


def test_session_ignores_environment_proxy(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A proxy would resolve names itself and defeat the checks, so the
    # session must connect directly even when one is configured.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    server.routes["/direct"] = (200, {"Content-Type": "text/plain"}, b"direct")
    session = GuardedSession(allowed_hosts=["127.0.0.1"])
    assert session.get(server.url("/direct"), timeout=5).text == "direct"


def test_session_does_not_read_redirect_body(server: _Server) -> None:
    server.routes["/start"] = (
        302,
        {"Location": "/final", "Transfer-Encoding": "chunked"},
        b"x" * 50_000,
    )
    server.routes["/final"] = (200, {"Content-Type": "text/plain"}, b"ok")
    session = GuardedSession(allowed_hosts=["127.0.0.1"])
    r = session.get(server.url("/start"), timeout=5)
    assert r.text == "ok"
    assert r.history[0].content == b""


def test_session_limits_redirects(server: _Server) -> None:
    import requests

    server.routes["/loop"] = (302, {"Location": "/loop"}, b"")
    session = GuardedSession(allowed_hosts=["127.0.0.1"], max_redirects=2)
    with pytest.raises(requests.TooManyRedirects):
        session.get(server.url("/loop"), timeout=5)
    assert len(server.hits) == 3


def test_session_blocks_dns_rebinding(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check sees a public address; the connection then resolves the
    # same name to loopback. The peer-address check must refuse it.
    monkeypatch.setattr(netguard, "resolve", lambda host, port: [PUBLIC_IP])
    real_getaddrinfo = socket.getaddrinfo

    def rebinding_getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        if host == "rebind.example":
            host = "127.0.0.1"
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)
    with pytest.raises(BlockedDestinationError, match="connected to non-public"):
        GuardedSession().get(server.url("/secret", host="rebind.example"), timeout=5)
    assert server.hits == []


# ---------------------------------------------------------------------------
# read_limited
# ---------------------------------------------------------------------------


def _download(url: str, max_bytes: int = 1000, max_seconds: float = 10) -> bytes:
    with GuardedSession(
        allowed_hosts=["127.0.0.1"], max_seconds=max_seconds
    ) as session:
        session.verify = False
        return session.read_limited(session.get(url, stream=True, timeout=5), max_bytes)


def test_read_limited_under_limit(server: _Server) -> None:
    server.routes["/small"] = (200, {"Content-Type": "image/png"}, b"x" * 100)
    assert _download(server.url("/small")) == b"x" * 100


def test_read_limited_decodes_compressed_body(server: _Server) -> None:
    server.routes["/small.svg"] = (
        200,
        {"Content-Type": "image/svg+xml", "Content-Encoding": "gzip"},
        gzip.compress(b"<svg/>"),
    )
    assert _download(server.url("/small.svg")) == b"<svg/>"


def test_read_limited_rejects_declared_size(server: _Server) -> None:
    server.routes["/big"] = (200, {"Content-Type": "image/png"}, b"x" * 5000)
    with pytest.raises(ResponseTooLargeError, match="Content-Length"):
        _download(server.url("/big"))


@pytest.mark.parametrize("encoding", ["", "gzip"])
def test_read_limited_rejects_undeclared_size(server: _Server, encoding: str) -> None:
    body = b"x" * 50_000
    headers = {"Content-Type": "image/png", "Transfer-Encoding": "chunked"}
    if encoding:
        headers["Content-Encoding"] = encoding
        body = gzip.compress(body)
    server.routes["/chunked"] = (200, headers, body)
    with pytest.raises(ResponseTooLargeError, match="body larger"):
        _download(server.url("/chunked"))


# ---------------------------------------------------------------------------
# Time limit
# ---------------------------------------------------------------------------

_OK = b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
_CHUNKED = _OK + b"Transfer-Encoding: chunked\r\n\r\n"


@pytest.fixture
def slow_server() -> Iterator[Callable[[bytes, bytes], int]]:
    """Starts servers that send *start*, then *piece* every 50 ms without end."""
    stop = threading.Event()
    listeners: list[socket.socket] = []

    def start_server(start: bytes, piece: bytes) -> int:
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def answer(conn: socket.socket) -> None:
            with conn:
                try:
                    conn.recv(65536)
                    conn.sendall(start)
                    while not stop.wait(0.05):
                        conn.sendall(piece)
                except OSError:
                    pass  # client gave up, as it should

        def accept() -> None:
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=answer, args=(conn,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    yield start_server
    stop.set()
    for listener in listeners:
        listener.close()


@pytest.mark.parametrize(
    ("scheme", "start", "piece"),
    [
        pytest.param("https", b"\x16\x03\x03\x40\x00\x02\x00\x3f\xfc", b"a", id="tls"),
        pytest.param("http", b"", b"HTTP/1.1 100 Continue\r\n\r\n", id="interim"),
        pytest.param("http", _OK + b"X-Long: ", b"a", id="headers"),
        pytest.param("http", _OK + b"\r\n", b"a", id="body"),
        pytest.param("http", _CHUNKED + b"5;x=", b"a", id="chunk-size"),
        pytest.param("http", _CHUNKED + b"1\r\na\r\n0\r\n", b"A: b\r\n", id="trailers"),
        pytest.param(
            "http",
            _OK
            + b"Content-Encoding: gzip\r\n\r\n"
            + b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03",
            b"a",
            id="gzip-header",
        ),
    ],
)
def test_time_limit_covers_every_part_of_a_response(
    slow_server: Callable[[bytes, bytes], int], scheme: str, start: bytes, piece: bytes
) -> None:
    port = slow_server(start, piece)
    started = time.monotonic()
    with pytest.raises(ResponseTooSlowError):
        _download(f"{scheme}://127.0.0.1:{port}/", max_bytes=10**6, max_seconds=0.5)
    assert time.monotonic() - started < 3


def test_slow_redirect_body_does_not_delay_the_redirect(
    server: _Server, slow_server: Callable[[bytes, bytes], int]
) -> None:
    server.routes["/final"] = (200, {"Content-Type": "image/png"}, b"ok")
    location = server.url("/final").encode()
    port = slow_server(
        b"HTTP/1.1 302 Found\r\nContent-Length: 60000\r\nLocation: "
        + location
        + b"\r\n\r\n",
        b"a",
    )
    started = time.monotonic()
    assert _download(f"http://127.0.0.1:{port}/") == b"ok"
    assert time.monotonic() - started < 3


def test_time_limit_counts_all_requests_of_a_session(server: _Server) -> None:
    server.routes["/a"] = (200, {"Content-Type": "image/png"}, b"ok")
    with GuardedSession(allowed_hosts=["127.0.0.1"], max_seconds=0.3) as session:
        assert session.get(server.url("/a"), timeout=5).content == b"ok"
        time.sleep(0.5)
        with pytest.raises(ResponseTooSlowError):
            session.get(server.url("/a"), timeout=5)


def test_time_limit_covers_connecting_to_every_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tried: list[str] = []

    def connect_without_answer(self: socket.socket, address: tuple[str, int]) -> None:
        tried.append(address[0])
        time.sleep(self.gettimeout() or 0)
        raise TimeoutError("timed out")

    def many_addresses(host: str, port: int, *args: object, **kw: object) -> object:
        if host != "many.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"10.0.0.{i}", port))
            for i in range(1, 101)
        ]

    monkeypatch.setattr(socket.socket, "connect", connect_without_answer)
    monkeypatch.setattr(socket, "getaddrinfo", many_addresses)
    started = time.monotonic()
    with (
        GuardedSession(allowed_hosts=["many.example"], max_seconds=0.5) as session,
        pytest.raises(ResponseTooSlowError),
    ):
        session.get("http://many.example/", timeout=0.2)
    assert time.monotonic() - started < 2
    assert tried == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


def test_time_limit_still_tries_the_next_address(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.routes["/a"] = (200, {"Content-Type": "image/png"}, b"ok")
    real = socket.getaddrinfo

    def two_addresses(host: str, port: int, *args: object, **kw: object) -> object:
        if host != "two.example":
            return real(host, port, *args, **kw)  # type: ignore[arg-type]
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in ("127.0.0.2", "127.0.0.1")  # nothing listens on .2
        ]

    monkeypatch.setattr(socket, "getaddrinfo", two_addresses)
    with GuardedSession(allowed_hosts=["two.example"], max_seconds=10) as session:
        url = server.url("/a", host="two.example")
        assert session.get(url, timeout=5).content == b"ok"


def test_no_connection_after_the_time_limit(server: _Server) -> None:
    with GuardedSession(allowed_hosts=["127.0.0.1"], max_seconds=0.2) as session:
        time.sleep(0.4)
        with pytest.raises(ResponseTooSlowError):
            session.get(server.url("/a"), timeout=5)
    assert server.hits == []


def test_closing_a_session_stops_its_timer(server: _Server) -> None:
    server.routes["/a"] = (200, {"Content-Type": "image/png"}, b"ok")
    before = threading.active_count()
    for _ in range(5):
        _download(server.url("/a"), max_seconds=60)
    deadline = time.monotonic() + 5
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert threading.active_count() <= before


# ---------------------------------------------------------------------------
# Cleaning: image download from HTML
# ---------------------------------------------------------------------------


def _html_entity(tmp_path: Path, html: str) -> MagicMock:
    source = tmp_path / "source.html"
    source.write_text(html, encoding="utf-8")
    entity = MagicMock()
    entity.file_path = source
    entity.directory_path = tmp_path
    entity.url = "https://www.example.ee/page"
    return entity


def _allow_local_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import worker.tasks as tasks

    def session(max_seconds: float) -> GuardedSession:
        return GuardedSession(allowed_hosts=["127.0.0.1"], max_seconds=max_seconds)

    monkeypatch.setattr(tasks, "_image_session", session)


def test_cleaning_skips_internal_image(tmp_path: Path, server: _Server) -> None:
    from worker.tasks import extract_images_from_html

    entity = _html_entity(tmp_path, f'<img src="{server.url("/img.png")}">')
    assert extract_images_from_html(entity) == []
    assert server.hits == []


def test_cleaning_image_type_and_size(
    tmp_path: Path, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worker.tasks as tasks

    # Allow the local server so the content checks themselves can be tested.
    _allow_local_server(monkeypatch)
    monkeypatch.setattr(tasks, "MAX_HTML_IMAGE_BYTES", 1000)
    server.routes["/ok.png"] = (
        200,
        {"Content-Type": "image/png"},
        b"\x89PNG" + b"0" * 10,
    )
    server.routes["/page.json"] = (
        200,
        {"Content-Type": "application/json"},
        b'{"secret": 1}',
    )
    server.routes["/huge.png"] = (200, {"Content-Type": "image/png"}, b"0" * 5000)
    html = "".join(
        f'<img src="{server.url(p)}">' for p in ("/ok.png", "/page.json", "/huge.png")
    )
    saved = tasks.extract_images_from_html(_html_entity(tmp_path, html))
    assert [p.name for p in saved] == ["image_000.png"]
    assert saved[0].read_bytes().startswith(b"\x89PNG")


def test_cleaning_sniffs_untyped_images(
    tmp_path: Path, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worker.tasks as tasks

    _allow_local_server(monkeypatch)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 10
    server.routes["/s3.png"] = (200, {"Content-Type": "binary/octet-stream"}, png)
    server.routes["/untyped"] = (200, {}, jpeg)
    server.routes["/blob"] = (
        200,
        {"Content-Type": "application/octet-stream"},
        b"<html>internal</html>",
    )
    html = "".join(
        f'<img src="{server.url(p)}">' for p in ("/s3.png", "/untyped", "/blob")
    )
    saved = tasks.extract_images_from_html(_html_entity(tmp_path, html))
    assert sorted(p.name for p in saved) == ["image_000.png", "image_001.jpg"]


def test_cleaning_keeps_data_uri_images(tmp_path: Path) -> None:
    from worker.tasks import extract_images_from_html

    entity = _html_entity(tmp_path, '<img src="data:image/png;base64,iVBORw0KGgo=">')
    saved = extract_images_from_html(entity)
    assert len(saved) == 1


def test_cleaning_skips_slow_image_and_keeps_the_next(
    tmp_path: Path, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worker.tasks as tasks

    _allow_local_server(monkeypatch)
    monkeypatch.setattr(tasks, "MAX_HTML_IMAGE_SECONDS", 0.5)
    server.drips["/slow.png"] = 0.05
    server.routes["/ok.png"] = (200, {"Content-Type": "image/png"}, b"\x89PNG")
    html = "".join(f'<img src="{server.url(p)}">' for p in ("/slow.png", "/ok.png"))
    saved = tasks.extract_images_from_html(_html_entity(tmp_path, html))
    assert [p.name for p in saved] == ["image_001.png"]


def test_cleaning_limits_download_time_per_page(
    tmp_path: Path, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worker.tasks as tasks

    _allow_local_server(monkeypatch)
    monkeypatch.setattr(tasks, "MAX_HTML_PAGE_IMAGES_SECONDS", 0.5)
    server.drips["/slow.png"] = 0.05
    server.routes["/late.png"] = (200, {"Content-Type": "image/png"}, b"\x89PNG")
    html = (
        "".join(f'<img src="{server.url(p)}">' for p in ("/slow.png", "/late.png"))
        + '<img src="data:image/png;base64,iVBORw0KGgo=">'
    )
    saved = tasks.extract_images_from_html(_html_entity(tmp_path, html))
    assert [p.name for p in saved] == ["image_002.png"]
    assert server.hits == ["/slow.png"]
