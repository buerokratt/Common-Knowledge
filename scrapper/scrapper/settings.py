"""Scrapy settings for the scrapper project.

For all available options see:
https://docs.scrapy.org/en/latest/topics/settings.html
"""

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

_SERVICE_DIR = Path(__file__).resolve().parent.parent

# Service endpoints live in the shared constants.ini, never in code or env.
# docker-compose mounts it at /constants.ini (./scrapper is bind-mounted over
# /app), Helm at /app/constants.ini; locally it is read from the repo root.
CONSTANTS_FILES = (
    _SERVICE_DIR.parent / "constants.ini",
    _SERVICE_DIR / "constants.ini",
)


class _Constants(BaseSettings):
    model_config = SettingsConfigDict(env_file=CONSTANTS_FILES, extra="ignore")

    ckb_ruuter_internal: str = ""
    ckb_eesti_base_url: str = ""


_constants = _Constants()


def _limit(name: str, default: float, minimum: float = 0) -> float:
    """A number from the environment; not set or empty means *default*."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = -1
    if not minimum <= value < float("inf"):
        raise ValueError(f"{name} must be a number, at least {minimum}: {raw!r}")
    return value


BOT_NAME = "scrapper"

SPIDER_MODULES = ["scrapper.spiders"]
NEWSPIDER_MODULE = "scrapper.spiders"

ADDONS = {}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36"
)

# Applies to spiders that follow links to find pages. Spiders that fetch pages
# already chosen or stored turn it off, each with its reason.
ROBOTSTXT_OBEY = True

CONCURRENT_REQUESTS = 1
CONCURRENT_REQUESTS_PER_DOMAIN = 1

ITEM_PIPELINES = {
    "scrapper.pipelines.CreateSourceRunReportPipeline": 10,
    "scrapper.pipelines.InitLoggingPipeline": 20,
    "scrapper.pipelines.SetSourceStatusRunningPipeline": 30,
    "scrapper.pipelines.CreateSourceFile": 50,
    "scrapper.pipelines.CreateDirectoryPipeline": 100,
    "scrapper.pipelines.MetadataPipeline": 200,
    "scrapper.pipelines.FilePipeline": 300,
    "scrapper.pipelines.UpdateSourceFile": 400,
    "scrapper.pipelines.TriggerCleaningPipeline": 600,
    "scrapper.pipelines.ScrappingFinishedPipeline": 900,
    "scrapper.pipelines.UploadLogsPipeline": 910,
}

FEED_EXPORT_ENCODING = "utf-8"
ALLOWED_FILETYPES = [
    filetype.strip().lower()
    for filetype in os.environ.get(
        "SUPPORTED_TYPES", ".html,.docx,.doc,.pdf,.md,.txt,.pptx"
    ).split(",")
    if filetype.strip()
]
SCRAPED_DIRECTORY = os.environ.get("SCRAPED_DIRECTORY", "/scrapped-data")
CKB_RUUTER_INTERNAL = _constants.ckb_ruuter_internal
CKB_EESTI_BASE_URL = _constants.ckb_eesti_base_url
# The object storage file-processing signs download URLs for. The one address
# that may be non-public; see scrapper/outbound.py.
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "")
DOWNLOAD_DELAY = 0.2

# Limits for searching a site for pages (SitemapCollectSpider), so that a site
# with endless links does not keep a worker busy. 0 turns a limit off.
SCRAPPER_MAX_PAGES = int(_limit("SCRAPPER_MAX_PAGES", 5000))
SCRAPPER_MAX_CRAWL_HOURS = _limit("SCRAPPER_MAX_CRAWL_HOURS", 12)
SCRAPPER_MAX_DEPTH = int(_limit("SCRAPPER_MAX_DEPTH", 50))
# Largest page or file, for every spider. Uploads are at most 30 MB.
DOWNLOAD_MAXSIZE = int(_limit("SCRAPPER_MAX_FILE_MB", 50, minimum=1) * 1024 * 1024)

# Off by default: a site with an invalid certificate is not fetched. Turning it
# on accepts any certificate, in the browser and in plain downloads
# (but not for the eesti.ee API, which is a fixed address).
SCRAPPER_IGNORE_HTTPS_ERRORS = (
    os.environ.get("SCRAPPER_IGNORE_HTTPS_ERRORS", "").strip().lower() == "true"
)
# For requests that do not use the browser, which are uploaded files.
# SitemapCollectSpider turns it off for robots.txt.
DOWNLOAD_VERIFY_CERTIFICATES = not SCRAPPER_IGNORE_HTTPS_ERRORS

DOWNLOAD_HANDLERS = {
    "http": "scrapper.download_handler.DownloadHandler",
    "https": "scrapper.download_handler.DownloadHandler",
    # On by default in Scrapy, not used here.
    "data": None,
    "file": None,
    "ftp": None,
    "s3": None,
}
# Before RobotsTxtMiddleware (100), which sends a request of its own.
DOWNLOADER_MIDDLEWARES = {"scrapper.outbound.OutboundMiddleware": 40}
TWISTED_DNS_RESOLVER = "scrapper.outbound.GuardedResolver"
# A proxy from the environment would resolve names itself, past the resolver.
HTTPPROXY_ENABLED = False
PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT = 30_000
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
PLAYWRIGHT_MAX_CONTEXTS = 1
PLAYWRIGHT_MAX_PAGES_PER_CONTEXT = 1
# High on purpose. After this, a stored page that still answers with a server
# error is marked as not found, and a robots.txt that does is taken as "all allowed".
RETRY_TIMES = 10
