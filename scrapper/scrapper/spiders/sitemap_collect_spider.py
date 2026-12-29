import time
from collections.abc import AsyncIterator, Iterable
from urllib.parse import urljoin, urlparse

import requests
from scrapy import Request
from scrapy.exceptions import CloseSpider, IgnoreRequest
from scrapy.http import Response

from api.models import SitemapCollectScrapperTask
from scrapper.items import ScrappedItem
from scrapper.spiders.base_spider import BaseSpider
from scrapper.utils import is_archive_url
from scrapper.ruuter_internal import ruuter_internal_headers


# Links queued in one run, for each page of the page limit. More than one, because
# robots.txt and failures use up links but not all of them pages.
QUEUED_LINKS_PER_PAGE = 10


class SitemapCollectSpider(BaseSpider):
    name = "sitemap_collect_spider"
    custom_settings = {  # pyright: ignore[reportIncompatibleVariableOverride]
        # Only robots.txt is fetched without the browser here. Scrapy takes a
        # failed fetch as "everything is allowed", and its certificate check is
        # stricter than the browser's, so a site that loads could lose its rules.
        "DOWNLOAD_VERIFY_CERTIFICATES": False,
        # Nearest pages first. Scrapy's default follows the newest link first:
        # it could spend the whole page limit in one endless calendar, and reach
        # normal pages by such a long way that the depth limit cuts them off.
        "DEPTH_PRIORITY": 1,
        "SCHEDULER_MEMORY_QUEUE": "scrapy.squeues.FifoMemoryQueue",
        # The default takes turns between hosts, such as www.site.ee and site.ee.
        "SCHEDULER_PRIORITY_QUEUE": "scrapy.pqueues.ScrapyPriorityQueue",
    }

    def __init__(self, name: str | None = None, **kwargs: object) -> None:
        super().__init__(name, **kwargs)
        self.visited_urls: set[str] = set()
        self.scraped_urls: set[str] = set()
        self.hashes: set[str] = set()
        self.started = time.monotonic()
        self.pages_seen = 0
        self.links_queued = 0
        self.reported_limits: set[str] = set()

        task = kwargs.get("task")
        if isinstance(task, SitemapCollectScrapperTask):
            self.task = task
            self.start_urls = [task.url.unicode_string()]

        self.pure_allowed_domains = [
            self.get_pure_domain(url) for url in self.start_urls
        ]
        self.scope_roots = [
            (self._normalize_host(url), self._normalize_path(url))
            for url in self.start_urls
        ]

    def get_pure_domain(self, url: str) -> str:
        parsed_url = urlparse(url)
        netloc = parsed_url.netloc
        if netloc is None:
            return ""

        return ".".join(netloc.split(".")[-2:])

    @staticmethod
    def _normalize_host(url: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            return host[4:]
        return host

    @staticmethod
    def _normalize_path(url: str) -> str:
        path = urlparse(url).path or "/"
        if path != "/":
            path = path.rstrip("/")
        return path or "/"

    @staticmethod
    def _is_path_in_scope(candidate_path: str, scope_path: str) -> bool:
        if scope_path == "/":
            return True
        return candidate_path == scope_path or candidate_path.startswith(
            f"{scope_path}/"
        )

    def is_in_scope(self, url: str) -> bool:
        candidate_host = self._normalize_host(url)
        candidate_path = self._normalize_path(url)

        for scope_host, scope_path in self.scope_roots:
            if candidate_host != scope_host:
                continue
            if self._is_path_in_scope(candidate_path, scope_path):
                return True
        return False

    def report_limit(self, request: Request, limit: str, message: str) -> None:
        """Tell the user once that the run did not cover the whole site."""
        if limit not in self.reported_limits:
            self.reported_limits.add(limit)
            self.log_error_to_source_run_page(request, "scrapper", message)

    def check_limits(self, request: Request, requested: bool = True) -> None:
        """Count one page, loaded or not, and end the run if it is one too many.

        Checked with the page after the last allowed one, so that a site with
        exactly that many pages is not reported as cut off.
        """
        self.pages_seen += requested
        max_pages = self.settings.getint("SCRAPPER_MAX_PAGES")
        max_hours = self.settings.getfloat("SCRAPPER_MAX_CRAWL_HOURS")
        if max_pages and self.pages_seen > max_pages:
            limit = f"{max_pages} pages"
        elif max_hours and time.monotonic() - self.started > max_hours * 3600:
            limit = f"{max_hours:g} hours"
        else:
            return
        self.report_limit(
            request,
            "run",
            f"The limit of {limit} for one run was reached, "
            "the site may have more pages",
        )
        raise CloseSpider("crawl limit reached")

    def after_failure(
        self, request: Request, error: BaseException | None = None
    ) -> Iterable[Request]:
        # Forbidden by robots.txt or by OutboundMiddleware: never requested, so
        # such links must not use up the page limit.
        self.check_limits(request, requested=not isinstance(error, IgnoreRequest))
        return ()

    async def parse(
        self, response: Response, **kwargs: object
    ) -> AsyncIterator[ScrappedItem | Request]:
        assert response.request is not None
        request = response.request
        try:
            self.check_limits(request)
        except CloseSpider:
            if "playwright_page" in response.meta:
                # An open page would hold up the request already under way.
                async with self.close_page(response):
                    pass
            raise
        async for item in super().parse(response, **kwargs):
            if not isinstance(item, ScrappedItem):
                yield item
                continue
            scrapped_item: ScrappedItem = item
            if (
                response.status is None
                or response.status >= 300
                or response.status < 200
            ):
                if response.meta.get("depth", 0) == 0:
                    # The start page: without it the run finds nothing.
                    self.log_error_to_source_run_page(
                        request, "http", f"invalid status code: {response.status}"
                    )
                continue

            if response.url in self.scraped_urls:
                continue

            self.visited_urls.add(request.url)
            self.visited_urls.add(response.url)

            self.scraped_urls.add(request.url)
            self.scraped_urls.add(response.url)

            if not self.is_in_scope(response.url):
                continue

            if scrapped_item.metadata.file_type not in self.settings.get(
                "ALLOWED_FILETYPES"
            ):
                self.logger.info(
                    f"Skipping {scrapped_item.metadata.source_url} because file type "
                    f"is {scrapped_item.metadata.file_type} and it is not allowed"
                )
                continue

            if scrapped_item.hash in self.hashes:
                self.logger.info(
                    f"Skipping {scrapped_item.metadata.source_url} because no new content was found "
                    f"and it was already scraped"
                )
            self.hashes.add(scrapped_item.hash)

            # Only register brand-new pages here. Updating already-known
            # pages' content is entire_source_spider's job (it does the
            # hash comparison against the stored version); creating a
            # source_file for it again here would duplicate it.
            # This check also counts explicitly deleted files as "existing"
            # (see get_source_file_exists_by_url.sql), so a URL a user
            # removed on purpose stays excluded on future refreshes instead
            # of silently reappearing as a new record.
            already_exists = requests.get(
                f"{self.settings.get('CKB_RUUTER_INTERNAL')}/source-file/get-source-file-exists-by-url",
                headers=ruuter_internal_headers(),
                params={"source_id": self.task.source_id, "url": response.url},
            ).json()["response"]

            if already_exists:
                self.logger.info(
                    f"Skipping {scrapped_item.metadata.source_url} because it already exists as a source_file"
                )
            else:
                yield scrapped_item

            if scrapped_item.metadata.file_type != ".html":
                continue

            # Use rendered HTML for link extraction if available (for SPAs)
            rendered_html = response.meta.get("rendered_html")
            if rendered_html:
                from bs4 import BeautifulSoup, Tag

                soup = BeautifulSoup(rendered_html, "lxml")
                links = [
                    a.get("href")
                    for a in soup.find_all("a", href=True)
                    if isinstance(a, Tag)
                ]
            else:
                links = response.css("a::attr(href)").getall()

            for href in links:
                if not isinstance(href, str):
                    continue
                next_url = urljoin(response.url, href)
                next_url = next_url.split("#")[0]

                # Only follow links within the crawl scope defined by is_in_scope (rooted at start_urls host/path)
                if not self.is_in_scope(next_url):
                    continue

                # Skip archive URLs
                if is_archive_url(next_url):
                    self.logger.info(f"Skipping archive URL: {next_url}")
                    continue

                if next_url not in self.visited_urls:
                    max_depth = self.settings.getint("SCRAPPER_MAX_DEPTH")
                    if max_depth and response.meta.get("depth", 0) >= max_depth:
                        self.report_limit(
                            request,
                            "depth",
                            f"Links more than {max_depth} steps from the start page "
                            "are not followed, the site may have more pages",
                        )
                        break
                    max_links = QUEUED_LINKS_PER_PAGE * self.settings.getint(
                        "SCRAPPER_MAX_PAGES"
                    )
                    if max_links and self.links_queued >= max_links:
                        self.report_limit(
                            request,
                            "links",
                            f"More than {max_links} links were found, the rest is "
                            "not followed, the site may have more pages",
                        )
                        break
                    self.links_queued += 1
                    self.visited_urls.add(next_url)
                    self.logger.info(f"Schedule scrape for url: {next_url}")
                    yield Request(
                        next_url,
                        callback=self.parse,
                        errback=self.errback,
                        meta=self.get_meta(),
                        headers=self.get_headers(),
                    )
