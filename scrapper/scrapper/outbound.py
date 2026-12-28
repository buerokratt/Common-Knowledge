"""Which addresses the scrapper may connect to.

URLs come from users and from scraped pages, so only public addresses are
allowed. Each way out has its own check:

- every Scrapy request: OutboundMiddleware, before anything is sent
- plain Scrapy downloads: GuardedResolver, on the address used to connect
- the browser: netguard.proxy, for every connection it makes
- the direct download fallback: netguard.http.GuardedSession

The only exception is the object storage that uploaded files are fetched from,
by exact host and port and only for spiders that set ``uses_object_storage``.

Error messages do not say why an address was refused: the source run page and
the scraping log are shown to users.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Sequence
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from scrapy import Request
from scrapy.exceptions import IgnoreRequest
from scrapy.resolver import CachingThreadedResolver
from scrapy.settings import BaseSettings

from netguard import (
    BlockedDestinationError,
    UnresolvableHostError,
    check_url,
    is_public_ip,
    normalize_host,
)
from netguard.proxy import GuardedProxy

if TYPE_CHECKING:
    from scrapy.crawler import Crawler
    from twisted.internet.base import ReactorBase
    from twisted.internet.defer import Deferred

RESOLVE_ATTEMPTS = 3
RESOLVE_RETRY_SECONDS = 2.0
# A connection may carry a page with its images and scripts, so it may receive
# more than the largest file, and never less than a heavy page needs.
CONNECTION_SIZE_FACTOR = 4
MIN_CONNECTION_BYTES = 200 * 1024 * 1024

_DEFAULT_PORTS = {"http": 80, "https": 443}


class DestinationRefusedError(IgnoreRequest):
    """The address may not be fetched. Not retried."""

    def __init__(self) -> None:
        super().__init__("Address cannot be reached or is not allowed")


def endpoint_of(url: str) -> tuple[str, int] | None:
    """Host and port of an http(s) URL, or None if it has none."""
    try:
        parts = urlsplit(url)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())
        host = normalize_host(parts.hostname or "")
    except ValueError:
        return None
    return (host, port) if host and port else None


def object_storage_endpoint(settings: BaseSettings) -> tuple[str, int] | None:
    return endpoint_of(settings.get("S3_ENDPOINT_URL") or "")


class OutboundMiddleware:
    """Refuses requests to non-public addresses.

    Runs before the robots.txt middleware, so a refused site is not asked for
    its robots.txt either.
    """

    def __init__(self, crawler: Crawler) -> None:
        self.crawler = crawler
        self.object_storage = object_storage_endpoint(crawler.settings)

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler)

    def _is_object_storage(self, url: str) -> bool:
        return (
            self.object_storage is not None
            and getattr(self.crawler.spider, "uses_object_storage", False)
            and endpoint_of(url) == self.object_storage
        )

    async def process_request(self, request: Request) -> None:
        if self._is_object_storage(request.url):
            return
        for attempt in range(1, RESOLVE_ATTEMPTS + 1):
            try:
                await asyncio.to_thread(check_url, request.url)
                return
            except UnresolvableHostError:
                # Possibly a passing DNS problem.
                if attempt == RESOLVE_ATTEMPTS:
                    raise DestinationRefusedError from None
                await asyncio.sleep(RESOLVE_RETRY_SECONDS)
            except ValueError:  # BlockedDestinationError or a malformed URL
                raise DestinationRefusedError from None


class GuardedResolver(CachingThreadedResolver):
    """Refuses names that resolve to a non-public address.

    Twisted connects to the address returned here, so a name that changes
    after OutboundMiddleware checked it is refused as well.
    """

    object_storage: tuple[str, int] | None = None

    @classmethod
    def from_crawler(cls, crawler: Crawler, reactor: ReactorBase) -> Self:
        resolver = super().from_crawler(crawler, reactor)
        resolver.object_storage = object_storage_endpoint(crawler.settings)
        return resolver

    def getHostByName(  # noqa: N802
        self, name: str, timeout: Sequence[int] = ()
    ) -> Deferred[str]:
        d = super().getHostByName(name, timeout)
        if self.object_storage and normalize_host(name) == self.object_storage[0]:
            return d
        return d.addCallback(self._require_public)

    @staticmethod
    def _require_public(address: str) -> str:
        if not is_public_ip(address):
            raise BlockedDestinationError("address not allowed")
        return address


@functools.cache
def _proxy(max_response_bytes: int) -> GuardedProxy:
    """One proxy per process, running until the process ends."""
    proxy = GuardedProxy(max_response_bytes)
    proxy.start()
    return proxy


def _browser_proxy(settings: BaseSettings) -> GuardedProxy:
    return _proxy(
        max(
            CONNECTION_SIZE_FACTOR * settings.getint("DOWNLOAD_MAXSIZE"),
            MIN_CONNECTION_BYTES,
        )
    )


def note_cut_offs(request: Request, settings: BaseSettings) -> None:
    """Call when the browser page for *request* is opened; see was_cut_off."""
    request.meta["cut_offs_before"] = _browser_proxy(settings).cut_offs


def was_cut_off(request: Request, settings: BaseSettings) -> bool:
    """Whether the proxy cut off a connection since the page was opened.

    The browser reports that like any other network error. Only one page is open
    at a time (PLAYWRIGHT_MAX_PAGES_PER_CONTEXT), so it belongs to *request*.
    """
    before = request.meta.get("cut_offs_before")
    return before is not None and _browser_proxy(settings).cut_offs > before


def guarded_launch_options(options: dict, settings: BaseSettings) -> dict:
    """Playwright launch options that send all browser traffic to the proxy.

    Playwright also routes loopback addresses through a configured proxy, which
    Chromium alone would not. WebRTC is told not to use UDP around it. The proxy
    cuts off a connection that receives too much, see was_cut_off.
    """
    return {
        **options,
        "proxy": {"server": _browser_proxy(settings).url},
        "args": [
            *options.get("args", []),
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ],
    }
