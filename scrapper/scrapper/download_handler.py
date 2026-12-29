import asyncio
from typing import cast

from scrapy import Request, Spider
from scrapy.crawler import Crawler
from scrapy.http import HtmlResponse, Response
from scrapy_playwright.handler import ScrapyPlaywrightDownloadHandler

from netguard import BlockedDestinationError
from netguard.http import (
    GuardedSession,
    ResponseTooLargeError,
    ResponseTooSlowError,
)
from scrapper.outbound import (
    DestinationRefusedError,
    guarded_launch_options,
    was_cut_off,
)


PLAYWRIGHT_TIMEOUT_MAX_RETRIES = 3
DIRECT_DOWNLOAD_MAX_REDIRECTS = 10
DIRECT_DOWNLOAD_MAX_SECONDS = 300


def direct_download(request: Request, max_bytes: int, verify: bool = True) -> Response:
    """Download *request* without a browser. Blocking."""
    with GuardedSession(
        max_redirects=DIRECT_DOWNLOAD_MAX_REDIRECTS,
        max_seconds=DIRECT_DOWNLOAD_MAX_SECONDS,
    ) as session:
        session.verify = verify
        response = session.get(
            request.url,
            headers=cast(dict[str, str], request.headers.to_unicode_dict()),
            timeout=30,
            stream=True,
        )
        with response:
            response.raise_for_status()
            body = session.read_limited(response, max_bytes)
    # The body is already decoded; Scrapy would try to decompress it again.
    headers = {
        name: value
        for name, value in response.headers.items()
        if name.lower() != "content-encoding"
    }
    return HtmlResponse(
        url=response.url,
        status=response.status_code,
        headers=headers,
        body=body,
        encoding="utf-8",
        request=request,
    )


class DownloadHandler(ScrapyPlaywrightDownloadHandler):
    def __init__(self, crawler: Crawler) -> None:
        self.crawler = crawler
        self._init_handler()

    def _init_handler(self) -> None:
        super().__init__(self.crawler)
        self.config.launch_options = guarded_launch_options(
            self.config.launch_options,
            self.crawler.settings,
        )

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> "DownloadHandler":
        return cls(crawler)

    def _spider(self) -> Spider:
        spider = self.crawler.spider
        assert spider is not None  # set before any request is scheduled
        return spider

    # scrapy-playwright defines download_request twice (old Deferred API and the
    # Scrapy >= 2.14 async API); pyright checks against the old one.
    async def download_request(self, request: Request) -> Response:  # pyright: ignore[reportIncompatibleMethodOverride]
        """
        Main entry point for downloading requests (Scrapy >= 2.14 async API).
        The parent handler routes by request.meta["playwright"]: Playwright
        for regular web pages, Scrapy's HTTP/1.1 handler otherwise.
        """
        spider = self._spider()
        if not request.meta.get("playwright"):
            # Use direct HTTP download for uploaded files
            spider.logger.info(f"Direct HTTP download (no Playwright): {request.url}")
        else:
            # Use Playwright for regular web pages
            spider.logger.info(f"Playwright download: {request.url}")
        return await super().download_request(request)  # pyright: ignore[reportCallIssue]

    def _check_cut_off(self, request: Request) -> None:
        if was_cut_off(request, self.crawler.settings):
            request.meta["dont_retry"] = True
            raise ResponseTooLargeError("too much data received")

    async def _download_request(
        self, request: Request, spider: Spider | None = None, _attempt: int = 1
    ) -> Response:
        """
        Internal async download method with fallback for download errors.
        This is called by the parent's download_request when using Playwright.
        Retries on Playwright timeout up to PLAYWRIGHT_TIMEOUT_MAX_RETRIES times
        before giving up, so a single unresponsive URL can never wedge the
        spider in an infinite retry loop and block it from ever reaching
        parse() again (where the source's stop flag is checked).
        """
        spider = spider or self._spider()
        # A retry has a copy of the meta. Until its own page is open, what the
        # proxy cuts off belongs to another request.
        request.meta.pop("cut_offs_before", None)
        try:
            spider.logger.info(f"Playwright request started: {request.url}")
            async with asyncio.timeout(30):
                r = await super()._download_request(request, spider)
                # scrapy-playwright does not apply DOWNLOAD_MAXSIZE.
                max_bytes = self.crawler.settings.getint("DOWNLOAD_MAXSIZE")
                if len(r.body) > max_bytes:
                    page = request.meta.get("playwright_page")
                    if page is not None:
                        await page.context.close()
                    raise ResponseTooLargeError(f"body larger than {max_bytes} bytes")
                spider.logger.info(f"Playwright request finished: {request.url}")
                return r
        except TimeoutError:
            # The browser goes on waiting for a page that was cut off.
            self._check_cut_off(request)
            if _attempt >= PLAYWRIGHT_TIMEOUT_MAX_RETRIES:
                spider.logger.error(
                    f"request timed out due to playwright: {request.url}. "
                    f"Giving up after {_attempt} attempts"
                )
                # Scrapy would start all attempts over, up to RETRY_TIMES.
                request.meta["dont_retry"] = True
                raise
            spider.logger.warning(
                f"request timed out due to playwright: {request.url}. "
                f"Try again ({_attempt}/{PLAYWRIGHT_TIMEOUT_MAX_RETRIES})"
            )
            await self._close()
            self._init_handler()
            await self._launch()
            return await self._download_request(request, spider, _attempt + 1)
        except Exception as e:
            self._check_cut_off(request)
            # Catch "Download is starting" and similar download errors as safety net
            if "Download is starting" in str(e) or "net::ERR_ABORTED" in str(e):
                spider.logger.info(
                    f"Download error detected for {request.url}, falling back to direct HTTP download"
                )
                # Fall back to direct HTTP download
                try:
                    response = await asyncio.to_thread(
                        direct_download,
                        request,
                        self.crawler.settings.getint("DOWNLOAD_MAXSIZE"),
                        not self.crawler.settings.getbool(
                            "SCRAPPER_IGNORE_HTTPS_ERRORS"
                        ),
                    )
                    spider.logger.info(
                        f"Direct HTTP download completed: {request.url} ({len(response.body)} bytes)"
                    )
                    return response
                except BlockedDestinationError:
                    # Without the reason, which names the address.
                    raise DestinationRefusedError from None
                except ResponseTooSlowError:
                    request.meta["dont_retry"] = True
                    raise
                except Exception as download_error:
                    spider.logger.error(
                        f"Direct HTTP download failed for {request.url}: {download_error}"
                    )
                    raise
            else:
                # Other Playwright errors - re-raise
                spider.logger.error(f"Playwright error for {request.url}: {str(e)}")
                raise
