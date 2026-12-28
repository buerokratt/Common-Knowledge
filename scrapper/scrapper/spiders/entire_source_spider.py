import datetime
from collections.abc import Iterator

import requests
from scrapy import Request
from scrapy.exceptions import CloseSpider

from api.models import EntireSourceScrapperTask, LinkToScrape
from scrapper.ruuter_internal import ruuter_internal_headers
from scrapper.spiders.specified_pages_spider import (
    MAX_FAILURES_IN_A_ROW,
    SourceFile,
    SpecifiedPagesSpider,
)


class EntireSourceSpider(SpecifiedPagesSpider):
    name = "entire_source_spider"

    def __init__(self, name: str | None = None, **kwargs: object) -> None:
        super().__init__(name, **kwargs)
        task = kwargs.get("task")
        if isinstance(task, EntireSourceScrapperTask):
            self.task = task
            self.files = self.claim_files()

    def failure_group(self, request: Request) -> str:
        """One for the whole run: only failures at all its hosts end it."""
        return ""

    def give_up(self, request: Request) -> None:
        """End the run; files that are not claimed yet stay `finished`."""
        self.log_error_to_source_run_page(
            request,
            "scrapper",
            f"{MAX_FAILURES_IN_A_ROW} pages in a row could not be loaded, "
            "the run is ended",
        )
        raise CloseSpider("too many failures in a row")

    def claim_files(self) -> Iterator[tuple[str, SourceFile]]:
        scrapped_before = datetime.datetime.now(datetime.UTC).isoformat()
        # get-one-source-file-to-scrape claims any file currently `finished`
        # and last scraped before `scrapped_before`. This guard is a
        # defense-in-depth backstop against re-processing the same file
        # twice within one run (e.g. if the claim query's timing window
        # ever overlaps) -- it does not address the root cause of a file
        # being reported as eligible again, which was a naive (non-UTC)
        # timestamp bug in item construction, fixed separately in items.py.
        already_claimed_ids: set[str] = set()

        while True:
            result = requests.get(
                f"{self.settings.get('CKB_RUUTER_INTERNAL')}/source-file/get-one-source-file-to-scrape",
                headers=ruuter_internal_headers(),
                params={
                    "source_id": self.task.source_id,
                    "reference_time": scrapped_before,
                },
            )
            if len(result.json()["response"]) == 0:
                return

            link = LinkToScrape(**result.json()["response"][0])

            if link.id in already_claimed_ids:
                return
            already_claimed_ids.add(link.id)

            yield link.url.unicode_string(), link
