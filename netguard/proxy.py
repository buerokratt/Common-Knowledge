"""A local HTTP proxy that only connects to public addresses.

Meant for a browser. Request interception inside the browser does not see every
request (redirect targets, service workers, WebSockets), and the browser
resolves names itself. With this proxy it opens no connection of its own: for
each one the proxy resolves the name, checks every address and connects to an
address it checked, so DNS rebinding does not work either.

A refused destination and one that cannot be reached look the same to the
client: the connection is closed without a response. No reason is given or
logged, because the browser's errors may be shown to users.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import socket
import struct
import threading
from collections.abc import Coroutine
from urllib.parse import urlsplit

from netguard import BlockedDestinationError, normalize_host, resolve_public

CONNECT_TIMEOUT_SECONDS = 15
NEXT_ADDRESS_SECONDS = 0.25
# How long a server may still answer after the browser closed its side.
AFTER_CLIENT_CLOSED_SECONDS = 5
HEAD_TIMEOUT_SECONDS = 30
MAX_HEAD_BYTES = 256 * 1024
_CHUNK_BYTES = 64 * 1024

# Headers about a single connection, not to be forwarded (RFC 9110, 7.6.1).
_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authorization",
        b"proxy-connection",
        b"upgrade",
    }
)


class _BadRequestError(ValueError):
    """Not a request this proxy handles."""


class _TooMuchDataError(OSError):
    """The server sent more than the proxy lets through on one connection."""


class _SizeLimit:
    """How much one connection may receive, and how many went over it."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.exceeded = 0


def _split_authority(authority: str, default_port: int | None) -> tuple[str, int]:
    parts = urlsplit(f"//{authority}")
    host = normalize_host(parts.hostname or "")
    port = parts.port or default_port
    if not host or port is None:
        raise _BadRequestError("no host or port")
    return host, port


async def _read_head(reader: asyncio.StreamReader) -> list[bytes]:
    """The first line and the header lines, without their line ends.

    Lines may end with a bare LF, as browsers accept from old servers.
    """
    lines: list[bytes] = []
    size = 0
    while True:
        line = await reader.readline()
        size += len(line)
        if not line.endswith(b"\n") or size > MAX_HEAD_BYTES:
            raise _BadRequestError("incomplete or oversized head")
        line = line.rstrip(b"\r\n")
        if not line:
            break
        lines.append(line)
    if not lines:
        raise _BadRequestError("empty head")
    return lines


def _close_after(first_line: bytes, headers: list[bytes]) -> bytes:
    """A message head for a connection that is used only once.

    Without "Connection: close" the browser could send its next request, which
    may be for another host, over the same connection.
    """
    kept = [
        line
        for line in headers
        if line.split(b":", 1)[0].strip().lower() not in _HOP_BY_HOP
    ]
    return b"\r\n".join([first_line, *kept, b"Connection: close", b"", b""])


_Connection = tuple[asyncio.StreamReader, asyncio.StreamWriter]


async def _open(address: str, port: int) -> _Connection:
    # An address, not the name: nothing is resolved a second time.
    async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
        return await asyncio.open_connection(address, port, limit=MAX_HEAD_BYTES)


async def _connect(host: str, port: int) -> _Connection:
    """Connect to the checked address of *host* that answers first.

    The next address is tried after a short wait, as browsers do: one that
    drops packets (often IPv6 without a route) must not use up the page's time.
    """
    addresses = list(await asyncio.to_thread(resolve_public, host, port))
    attempts: set[asyncio.Task[_Connection]] = set()
    error: BaseException = OSError("no address")
    try:
        while addresses or attempts:
            if addresses:
                attempts.add(asyncio.create_task(_open(addresses.pop(0), port)))
            done, _ = await asyncio.wait(
                attempts,
                timeout=NEXT_ADDRESS_SECONDS if addresses else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for attempt in done:
                attempts.remove(attempt)
                failure = attempt.exception()
                if failure is None:
                    return attempt.result()
                error = failure
        raise error
    finally:
        for attempt in attempts:
            attempt.cancel()
        for result in await asyncio.gather(*attempts, return_exceptions=True):
            if not isinstance(result, BaseException):
                result[1].close()


def _reset(writer: asyncio.StreamWriter) -> None:
    """Close with a TCP reset, so that the peer does not see a regular end."""
    sock = writer.get_extra_info("socket")
    if sock is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.transport.abort()


async def _pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    limit: _SizeLimit | None = None,
) -> None:
    received = 0
    while chunk := await reader.read(_CHUNK_BYTES):
        received += len(chunk)
        if limit is not None and received > limit.max_bytes:
            # Before the client can notice: it may ask right away.
            limit.exceeded += 1
            raise _TooMuchDataError("too much data")
        writer.write(chunk)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def _upload(client: asyncio.StreamReader, server: asyncio.StreamWriter) -> None:
    """Forward what the browser sends. Ends only when the browser has left."""
    server_reads = True
    while True:
        try:
            chunk = await client.read(_CHUNK_BYTES)
        except OSError:
            break
        if not chunk:
            break
        if server_reads:
            try:
                server.write(chunk)
                await server.drain()
            except OSError:
                # It may still be sending its response.
                server_reads = False
    with contextlib.suppress(OSError):
        if server.can_write_eof():
            server.write_eof()


async def _forward_response(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    limit: _SizeLimit | None,
) -> None:
    while True:
        status_line, *headers = await _read_head(reader)
        parts = status_line.split(None, 2)
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
            raise _BadRequestError("not an HTTP response")
        writer.write(_close_after(status_line, headers))
        # 1xx responses come before the actual one.
        if not parts[1].startswith(b"1"):
            break
    await _pump(reader, writer, limit)


async def _relay(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    limit: _SizeLimit | None,
) -> None:
    async with asyncio.timeout(HEAD_TIMEOUT_SECONDS):
        first_line, *headers = await _read_head(client_reader)
    request_line = first_line.decode("latin-1").split(" ")
    if len(request_line) != 3:
        raise _BadRequestError("malformed request line")
    method, target, version = request_line

    tunnel = method == "CONNECT"
    if tunnel:
        host, port = _split_authority(target, None)
        path = ""
    else:
        scheme, _, rest = target.partition("://")
        if scheme.lower() != "http":
            raise _BadRequestError("not an absolute http URL")
        authority = rest.split("/", 1)[0].split("?", 1)[0]
        host, port = _split_authority(authority, 80)
        path = rest[len(authority) :]
        if not path.startswith("/"):
            path = f"/{path}"

    server_reader, server_writer = await _connect(host, port)
    response: Coroutine[None, None, None]
    try:
        if tunnel:
            client_writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            response = _pump(server_reader, client_writer, limit)
        else:
            # Origin form: many servers do not accept an absolute URL here.
            line = f"{method} {path} {version}".encode("latin-1")
            server_writer.write(_close_after(line, headers))
            response = _forward_response(server_reader, client_writer, limit)
        download = asyncio.create_task(response)
        upload = asyncio.create_task(_upload(client_reader, server_writer))
        try:
            await asyncio.wait({download, upload}, return_when=asyncio.FIRST_COMPLETED)
            # Only a limit if the browser is gone: a server that never answers
            # would otherwise hold its connection until the process ends.
            seconds = None if download.done() else AFTER_CLIENT_CLOSED_SECONDS
            async with asyncio.timeout(seconds):
                await download
        except OSError:
            # The response was cut off. A regular close could make the browser
            # take the part it got for the whole page.
            _reset(client_writer)
            raise
        finally:
            for task in (download, upload):
                task.cancel()
            await asyncio.gather(download, upload, return_exceptions=True)
    finally:
        server_writer.close()


async def _handle(
    limit: _SizeLimit | None,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    with contextlib.suppress(
        BlockedDestinationError,
        ValueError,
        OSError,  # includes TimeoutError
    ):
        await _relay(reader, writer, limit)
    writer.close()


class GuardedProxy:
    """The proxy on a free 127.0.0.1 port, in a thread of its own.

    The own thread keeps it answering while the caller's event loop is busy.

    A connection that receives more than *max_response_bytes* is cut off. For
    https the proxy cannot tell responses apart: all that use the same
    connection count together.
    """

    def __init__(self, max_response_bytes: int | None = None) -> None:
        self.port = 0
        self._limit = (
            None if max_response_bytes is None else _SizeLimit(max_response_bytes)
        )
        self._handle = functools.partial(_handle, self._limit)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="guarded-proxy", daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def cut_offs(self) -> int:
        """How many connections were cut off so far for receiving too much."""
        return self._limit.exceeded if self._limit else 0

    def start(self) -> None:
        self._thread.start()
        server = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(self._handle, "127.0.0.1", 0, limit=MAX_HEAD_BYTES),
            self._loop,
        ).result()
        self.port = server.sockets[0].getsockname()[1]

    def stop(self) -> None:
        async def cancel_all() -> None:
            current = asyncio.current_task()
            tasks = [t for t in asyncio.all_tasks() if t is not current]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run_coroutine_threadsafe(cancel_all(), self._loop).result()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()
