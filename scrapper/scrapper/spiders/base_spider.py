import mimetypes
import hashlib
import contextlib

from collections.abc import Iterable
from typing import Any, AsyncIterator
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary, WeakSet

import requests
from bs4 import BeautifulSoup
from playwright.async_api import (
    Error as PlaywrightError,
    Page,
    Request as PlaywrightRequest,
)

from fake_useragent import UserAgent
from scrapy import Spider, Request
from scrapy.exceptions import CloseSpider
from scrapy.http import Response
from twisted.python.failure import Failure

from api.models import BaseObject
from netguard.http import ResponseTooLargeError
from scrapper.items import FileItem, MetadataItem, Metadata, ScrappedItem
from scrapper.outbound import DestinationRefusedError, note_cut_offs, was_cut_off
from scrapper.utils import send_error, is_archive_url
from scrapper.ruuter_internal import ruuter_internal_headers


READ_PAGE_ATTEMPTS = 3
# What the text of a page can depend on, unlike images, styles and fonts.
CONTENT_RESOURCES = {"document", "script", "xhr", "fetch"}
# How the browser reports a connection that the proxy cut off. Addresses the
# proxy refuses give other errors.
CUT_OFF_ERRORS = ("ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_HTTP2_")


class BaseSpider(Spider):
    task: BaseObject
    report_id: str | None = None
    handle_httpstatus_list = [*range(600)]
    # Whether requests may go to the object storage; see scrapper/outbound.py.
    uses_object_storage = False

    def __init__(self, name: str | None = None, **kwargs: object) -> None:
        super().__init__(name, **kwargs)

        self.ua = UserAgent(platforms="desktop")
        self.report_id = None
        self.incomplete_pages: WeakSet[Page] = WeakSet()
        self.page_requests: WeakKeyDictionary[Page, Request] = WeakKeyDictionary()

        task = kwargs.get("task")
        if isinstance(task, BaseObject):
            self.task = task

    def check_source_is_stopping(self) -> None:
        # Skip check if this is a manual file refresh (ignore_stopping flag set)
        if hasattr(self.task, "ignore_stopping") and self.task.ignore_stopping:
            return

        try:
            is_stopping = requests.get(
                f"{self.settings.get('CKB_RUUTER_INTERNAL')}/source/get",
                headers=ruuter_internal_headers(),
                params={"baseId": self.task.source_id},
            ).json()["response"][0]["isStopping"]
        except Exception as e:
            raise CloseSpider("source not found") from e
        if is_stopping:
            raise CloseSpider("source is stopping")

    def get_meta(self) -> dict:
        return {
            "playwright": True,
            "playwright_include_page": True,
            "playwright_page_init_callback": self.on_page_opened,
            "playwright_page_event_handlers": {
                "requestfailed": "report_lost_content",
            },
            "playwright_page_goto_kwargs": {
                "timeout": 30_000,
                "wait_until": "load",
            },
            "playwright_context_kwargs": {
                "ignore_https_errors": self.settings.getbool(
                    "SCRAPPER_IGNORE_HTTPS_ERRORS"
                ),
            },
        }

    async def on_page_opened(self, page: Page, request: Request) -> None:
        self.page_requests[page] = request
        note_cut_offs(request, self.settings)

    def report_lost_content(self, request: PlaywrightRequest) -> None:
        """Note, once per page, content lost to an invalid certificate or the size limit.

        The page itself still loads, so nothing else shows that it is incomplete.
        """
        error = request.failure or ""
        bad_certificate = "ERR_CERT_" in error
        if request.resource_type not in CONTENT_RESOURCES or not (
            bad_certificate or any(name in error for name in CUT_OFF_ERRORS)
        ):
            return
        try:
            frame = request.frame
            page = frame.page
        except PlaywrightError:
            return  # the page itself, before it has a frame
        if request.is_navigation_request() and frame.parent_frame is None:
            return  # the page itself, which fails and is reported as such
        if page in self.incomplete_pages:
            return
        if bad_certificate:
            reason = "an invalid certificate"
        else:
            page_request = self.page_requests.get(page)
            if page_request is None or not was_cut_off(page_request, self.settings):
                return  # the site itself closed the connection
            reason = "the size limit"
        self.incomplete_pages.add(page)
        self.log_error_to_source_run_page(
            page.url,
            "scrapper",
            f"Content from {urlsplit(request.url).netloc} was not loaded because of "
            f"{reason}, the page may be incomplete",
        )

    def get_headers(self) -> dict:
        return {
            "User-Agent": self.ua.random,
        }

    async def start(self) -> AsyncIterator[Any]:
        for url in self.start_urls:
            yield Request(
                url,
                dont_filter=True,
                meta=self.get_meta(),
                headers=self.get_headers(),
                errback=self.errback,
            )

    def guess_file_extension(self, content_type: str) -> str:
        pure_content_type = content_type.split(";")[0]
        guessed_extension = mimetypes.guess_extension(pure_content_type)
        return guessed_extension or ".bin"

    @contextlib.asynccontextmanager
    async def close_page(self, response: Response) -> AsyncIterator[Page]:
        page: Page = response.meta["playwright_page"]
        try:
            self.logger.info(f"Page returned {response.url}")
            yield page
        finally:
            await page.close()
            await page.context.close()
            self.logger.info(f"Page closed {response.url}")

    async def read_page(self, page: Page) -> tuple[str, str]:
        """Title and rendered HTML, waiting if the page is navigating."""
        for _ in range(READ_PAGE_ATTEMPTS - 1):
            try:
                return await page.title(), await page.content()
            except PlaywrightError:
                await page.wait_for_load_state("load")
        return await page.title(), await page.content()

    def log_error_to_source_run_page(
        self, request: str | Request, error_type: str, error_message: str
    ) -> None:
        url = request if isinstance(request, str) else request.url

        # Log to file as well as database
        self.logger.error(f"[{error_type}] {url}: {error_message}")

        try:
            send_error(
                self.settings.get("CKB_RUUTER_INTERNAL"),
                url,
                error_type,
                error_message,
                self.task.source_id,
                self.task.agency_id,
                self.report_id or "",
            )
        except requests.RequestException as e:
            self.logger.error(f"Could not report the error for {url}: {e}")

    async def errback(self, failure: Failure) -> AsyncIterator[Request]:
        request = getattr(failure, "request", None)
        if request is None:
            return

        self.log_error_to_source_run_page(
            request,
            error_type="scrapper",
            error_message=str(
                failure.value if failure.check(DestinationRefusedError) else failure
            ),
        )
        page = request.meta.get("playwright_page")
        if page is not None:
            # The browser may already be gone after a timeout.
            with contextlib.suppress(PlaywrightError):
                await page.close()

        for next_request in self.after_failure(request, failure.value):
            yield next_request

    def after_failure(
        self, request: Request, error: BaseException | None = None
    ) -> Iterable[Request]:
        """Called when *request* got no usable response; returns what to do next."""
        return ()

    async def parse(
        self, response: Response, **kwargs: object
    ) -> AsyncIterator[ScrappedItem | Request]:
        self.check_source_is_stopping()

        # Check if URL is an archive page and skip if it is
        if is_archive_url(response.url):
            self.logger.info(f"Skipping archive URL: {response.url}")
            return

        content_type_raw = response.headers.get(b"Content-Type", b"text/html")
        content_type = (
            content_type_raw.decode("utf-8")
            if isinstance(content_type_raw, bytes)
            else "text/html"
        )
        file_extension = self.guess_file_extension(content_type)

        # Check if Playwright page is available (might not be if direct HTTP download was used)
        playwright_page = response.meta.get("playwright_page")
        rendered_html = None

        if playwright_page:
            # Use Playwright page for title extraction and get rendered HTML
            async with self.close_page(response) as page:
                page: Page

                # Check if this is a sitemap or XML file - don't wait or render, use raw content
                is_sitemap = (
                    "sitemap" in response.url.lower() or file_extension == ".xml"
                )

                if file_extension == ".html" and not is_sitemap:
                    # Wait for content to actually render (check if body has meaningful content)
                    try:
                        self.logger.info("Waiting for dynamic content to render...")
                        await page.wait_for_load_state("networkidle")
                        self.logger.info("Content detected, proceeding...")
                    except Exception as e:
                        # If timeout or error, proceed anyway
                        self.logger.warning(
                            f"Timeout waiting for content, proceeding anyway: {e}"
                        )

                    title, rendered_html = await self.read_page(page)
                    if urlsplit(page.url).scheme == "chrome-error":
                        # The page navigated by itself to an address that could
                        # not be loaded. What is left is the browser's error
                        # page, which must not replace the stored content.
                        response.meta["content_lost"] = True
                        self.log_error_to_source_run_page(
                            response.request or response.url,
                            "scrapper",
                            "The page moved to an address that cannot be loaded",
                        )
                        return
                    if page in self.incomplete_pages:
                        response.meta["content_incomplete"] = True
                    if page.url == "about:blank":
                        # A download: the content is in the response only.
                        title, rendered_html = response.url, None
                else:
                    title = response.url
        else:
            # Direct HTTP download (no Playwright page available)
            if file_extension == ".html":
                # Extract title from HTML using BeautifulSoup
                soup = BeautifulSoup(response.body, "lxml")
                title_tag = soup.find("title")
                title = title_tag.get_text() if title_tag else response.url
            else:
                title = response.url

        # Use rendered HTML if available, otherwise use response.body
        body_to_save = rendered_html.encode("utf-8") if rendered_html else response.body

        # The download handler checked the page as it was when it had loaded;
        # scripts may have added to it since.
        max_bytes = self.settings.getint("DOWNLOAD_MAXSIZE")
        if len(body_to_save) > max_bytes:
            error = ResponseTooLargeError(f"body larger than {max_bytes} bytes")
            response.meta["content_lost"] = True
            response.meta["content_error"] = error
            self.log_error_to_source_run_page(
                response.request or response.url, "scrapper", str(error)
            )
            return

        if file_extension == ".html":
            soup = BeautifulSoup(body_to_save, "lxml")
            text = soup.get_text()
            hashed = hashlib.sha1(text.encode()).hexdigest()
        else:
            hashed = hashlib.sha1(body_to_save).hexdigest()

        file_item = FileItem(
            body=body_to_save, source_url=response.url, extension=file_extension
        )

        metadata_item = MetadataItem(
            file_type=file_extension,
            metadata=Metadata(),
            source_url=response.url,
            page_title=title,
        )

        scrapped_item = ScrappedItem(
            file=file_item, metadata=metadata_item, hash=hashed
        )

        # Store rendered HTML in response meta for link extraction by subclasses
        if rendered_html:
            response.meta["rendered_html"] = rendered_html

        yield scrapped_item
