"""Tests for netguard (outbound destination checks) and its use in cleaning.

Run without Docker. Local HTTP servers on 127.0.0.1 stand in for internal
services: a test passes only if a blocked request never reaches them.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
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
    read_limited,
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


def test_session_does_not_read_large_redirect_body(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import netguard.http

    monkeypatch.setattr(netguard.http, "MAX_REDIRECT_BODY_BYTES", 1000)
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


def test_session_keeps_small_redirect_body(server: _Server) -> None:
    server.routes["/start"] = (302, {"Location": "/final"}, b"moved")
    server.routes["/final"] = (200, {"Content-Type": "text/plain"}, b"ok")
    r = GuardedSession(allowed_hosts=["127.0.0.1"]).get(server.url("/start"), timeout=5)
    assert r.text == "ok"
    assert r.history[0].content == b"moved"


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


def test_read_limited_under_limit(server: _Server) -> None:
    server.routes["/small"] = (200, {"Content-Type": "image/png"}, b"x" * 100)
    r = GuardedSession(allowed_hosts=["127.0.0.1"]).get(
        server.url("/small"), stream=True, timeout=5
    )
    assert read_limited(r, 1000) == b"x" * 100


def test_read_limited_stops_slow_body(server: _Server) -> None:
    server.drips["/slow.png"] = 0.05
    session = GuardedSession(allowed_hosts=["127.0.0.1"])
    r = session.get(server.url("/slow.png"), stream=True, timeout=5)
    started = time.monotonic()
    with pytest.raises(ResponseTooSlowError):
        read_limited(r, 1_000_000, max_seconds=0.5)
    assert time.monotonic() - started < 3


def test_read_limited_rejects_declared_size(server: _Server) -> None:
    server.routes["/big"] = (200, {"Content-Type": "image/png"}, b"x" * 5000)
    r = GuardedSession(allowed_hosts=["127.0.0.1"]).get(
        server.url("/big"), stream=True, timeout=5
    )
    with pytest.raises(ResponseTooLargeError, match="Content-Length"):
        read_limited(r, 1000)


def test_read_limited_rejects_undeclared_size(server: _Server) -> None:
    server.routes["/chunked"] = (
        200,
        {"Content-Type": "image/png", "Transfer-Encoding": "chunked"},
        b"x" * 5000,
    )
    r = GuardedSession(allowed_hosts=["127.0.0.1"]).get(
        server.url("/chunked"), stream=True, timeout=5
    )
    with pytest.raises(ResponseTooLargeError, match="body larger"):
        read_limited(r, 1000)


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
    monkeypatch.setattr(
        tasks, "_HTML_IMAGE_SESSION", GuardedSession(allowed_hosts=["127.0.0.1"])
    )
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

    monkeypatch.setattr(
        tasks, "_HTML_IMAGE_SESSION", GuardedSession(allowed_hosts=["127.0.0.1"])
    )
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
