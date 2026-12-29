from collections import Counter
from collections.abc import AsyncIterator, Iterator
from typing import Any

import requests
from scrapy import Request
from scrapy.exceptions import DownloadCancelledError
from scrapy.http import Response

from api.models import ApiFileToScrape, LinkToScrape, SpecifiedLinksScrapeTask
from netguard import host_of
from netguard.http import ResponseTooLargeError
from scrapper.items import ScrappedItem
from scrapper.spiders.base_spider import BaseSpider
from scrapper.ruuter_internal import ruuter_internal_headers

# A site that is down would otherwise be tried page by page, for hours.
MAX_FAILURES_IN_A_ROW = 20
# From the browser and the direct download, and from Scrapy's own download.
TOO_LARGE_ERRORS = (ResponseTooLargeError, DownloadCancelledError)
STATUS_UPDATE_TIMEOUT_SECONDS = 30

SourceFile = LinkToScrape | ApiFileToScrape


class SpecifiedPagesSpider(BaseSpider):
    name = "specified_pages_spider"
    custom_settings = {  # pyright: ignore[reportIncompatibleVariableOverride]
        # The pages were picked by an administrator or are already stored, so
        # nothing is discovered here. Also applies to EntireSourceSpider, which
        # refreshes stored pages, and UploadedFileSpider. If this is ever turned
        # on, forbidden pages must not count towards MAX_FAILURES_IN_A_ROW.
        "ROBOTSTXT_OBEY": False,
    }

    def __init__(self, name: str | None = None, **kwargs: object) -> None:
        super().__init__(name, **kwargs)
        self.failures_in_a_row: Counter[str] = Counter()  # by failure_group()
        # What is left to scrape: URLs with the files they belong to.
        self.files: Iterator[tuple[str, SourceFile]] = iter(())
        task = kwargs.get("task")
        if isinstance(task, SpecifiedLinksScrapeTask):
            self.task = task
            self.files = ((link.url.unicode_string(), link) for link in task.urls)

    async def start(self) -> AsyncIterator[Any]:
        for request in self.next_request():
            yield request

    def next_request(self) -> Iterator[Request]:
        """The request for the next file of the run, if there is one."""
        for url, source_file in self.files:
            request = Request(
                url,
                callback=self.parse,
                errback=self.errback,
                # The file goes along because it cannot be found by URL later:
                # Request changes some URLs, and a list may contain one twice.
                meta={**self.get_meta(), "source_file": source_file},
                headers=self.get_headers(),
                # A URL listed twice must not end the run.
                dont_filter=True,
            )
            group = self.failure_group(request)
            if self.failures_in_a_row[group] >= MAX_FAILURES_IN_A_ROW:
                self.settle_failed_file(request)
                continue
            yield request
            return

    def failure_group(self, request: Request) -> str:
        """Requests that are skipped together after too many failures."""
        return host_of(request.url)

    def update_file_status(self, request: Request, status: str) -> None:
        """A failed update is only logged, the run goes on with other files."""
        base_id = request.meta["source_file"].id
        try:
            requests.post(
                f"{self.settings.get('CKB_RUUTER_INTERNAL')}/source-file/update-scrapped-file-stop-scrapping",
                headers=ruuter_internal_headers(),
                json={"base_id": base_id, "status": status},
                timeout=STATUS_UPDATE_TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            self.logger.error(f"Could not set file {base_id} to {status}: {e}")

    def settle_failed_file(self, request: Request) -> None:
        """Take the file out of the `scraping` status after a failure.

        With a hash there is cleaned content from an earlier run. It is still
        valid, so the file goes back to `finished`, the only status scheduled
        refreshes and the export pick up.
        """
        hashed = request.meta["source_file"].hash
        self.update_file_status(request, "finished" if hashed else "failed")

    def after_failure(
        self, request: Request, error: BaseException | None = None
    ) -> Iterator[Request]:
        self.settle_failed_file(request)
        self.check_source_is_stopping()
        group = self.failure_group(request)
        if isinstance(error, TOO_LARGE_ERRORS):
            # The site works, only this file is not wanted.
            self.failures_in_a_row[group] = 0
        else:
            self.failures_in_a_row[group] += 1
            if self.failures_in_a_row[group] == MAX_FAILURES_IN_A_ROW:
                self.give_up(request)
        yield from self.next_request()

    def give_up(self, request: Request) -> None:
        """Called once per failure group; next_request skips the rest of it."""
        self.log_error_to_source_run_page(
            request,
            "scrapper",
            f"{MAX_FAILURES_IN_A_ROW} pages in a row could not be loaded, "
            "the remaining pages of this site are skipped",
        )

    async def parse(
        self, response: Response, **kwargs: object
    ) -> AsyncIterator[ScrappedItem | Request]:
        assert response.request is not None
        request = response.request
        source_file = request.meta["source_file"]

        async for obj in super().parse(response, **kwargs):
            if not isinstance(obj, ScrappedItem):
                yield obj
                continue
            if (
                response.status is None
                or response.status >= 300
                or response.status < 200
            ):
                break

            obj.source_file_id = source_file.id

            if obj.hash == source_file.hash:
                self.logger.info(
                    f"Skipping {obj.metadata.source_url} because hash did not changed and it contains same data"
                )
                self.update_file_status(request, "finished")
                continue

            if obj.metadata.file_type not in self.settings.get("ALLOWED_FILETYPES"):
                self.logger.info(
                    f"Skipping {obj.metadata.source_url} because file type "
                    f"is {obj.metadata.file_type} and it is not allowed"
                )
                self.update_file_status(request, "failed")
                self.log_error_to_source_run_page(
                    request,
                    "content",
                    f"new content does not match allowed file type (got {obj.metadata.file_type})",
                )
                continue

            if response.meta.get("content_incomplete") and source_file.hash:
                # Not a failure in a row: the site works, a part of the page
                # does not, and other pages may be complete.
                self.logger.warning(f"Keeping the stored content of {request.url}")
                self.settle_failed_file(request)
                continue

            yield obj

        if response.meta.get("content_lost"):
            error = response.meta.get("content_error")
            for next_request in self.after_failure(request, error):
                yield next_request
            return
        self.failures_in_a_row[self.failure_group(request)] = 0

        if response.status is None or response.status >= 300 or response.status < 200:
            self.logger.info(
                f"{request.url} Not found with status code {response.status}"
            )
            self.update_file_status(request, "not_found")
            self.log_error_to_source_run_page(
                request, "http", f"invalid status code: {response.status}"
            )

        for next_request in self.next_request():
            yield next_request
