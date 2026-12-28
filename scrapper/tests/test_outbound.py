"""The scrapper only reaches public addresses, and a refused URL fails alone.

Real spiders, settings and Chromium against local servers; see crawl.py.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from scrapy import Request
from scrapy.settings import Settings

from scrapper import settings as project_settings
from scrapper.outbound import endpoint_of, object_storage_endpoint

HERE = Path(__file__).resolve().parent
SERVICE = HERE.parent


def crawl(spider: str, *urls: str, **options: object) -> dict:
    scenario = json.dumps({"spider": spider, "urls": urls, **options})
    result = subprocess.run(
        [sys.executable, str(HERE / "crawl.py"), scenario],
        cwd=SERVICE,
        env={**os.environ, "PYTHONPATH": f"{SERVICE}{os.pathsep}{SERVICE.parent}"},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    output = json.loads(result.stdout.splitlines()[-1])
    # Ruuter-internal refuses calls without the service key.
    assert output["calls_without_key"] == []
    return output


def bodies(result: dict) -> str:
    return "\n".join(item["body"] for item in result["items"])


def test_refused_urls_fail_alone() -> None:
    result = crawl(
        "pages",
        "http://internal.test:INTERNAL_PORT/named",
        "http://127.0.0.1:INTERNAL_PORT/ip",
        "http://SITE/redirect",
        "http://SITE/moves-later",
        "http://SITE/last",
    )
    assert result["internal"] == []
    assert len(result["items"]) == 1
    assert "page /last" in bodies(result)
    assert result["failed"] == 4
    # The reason would tell users what internal names resolve to.
    assert len(result["errors"]) == 4
    assert "127.0.0.1" not in result["errors"][0]


def test_page_cannot_reach_internal_addresses() -> None:
    result = crawl("pages", "http://SITE/subrequests")
    assert result["internal"] == []
    assert "subrequests" in bodies(result)
    assert "SECRET" not in bodies(result)


def test_normal_pages_and_files() -> None:
    result = crawl("pages", "http://SITE/a", "http://SITE/file.pdf", "http://SITE/gzip")
    assert [item["type"] for item in result["items"]] == [".html", ".pdf", ".html"]
    assert result["items"][1]["body"] == "%PDF-1.4 x"
    assert "unpacked" in result["items"][2]["body"]
    assert result["errors"] == []


def test_https() -> None:
    result = crawl(
        "pages",
        "https://TLS_SITE/redirect",
        "https://TLS_SITE/a",
        ignore_https_errors="true",
    )
    assert result["internal"] == []
    assert len(result["items"]) == 1
    assert "page /a" in bodies(result)


def test_invalid_certificate_fails_only_that_page() -> None:
    result = crawl("pages", "https://TLS_SITE/a", "http://SITE/b", hash="old")
    assert result["site"] == ["/b"]
    assert len(result["items"]) == 1
    # The stored content stays in use.
    assert result["statuses"] == [["0", "finished"]]
    assert len(result["errors"]) == 1
    assert "ERR_CERT_AUTHORITY_INVALID" in result["errors"][0]


def test_invalid_certificate_in_plain_download() -> None:
    result = crawl("uploaded", "https://TLS_SITE/a")
    assert result["site"] == []
    assert result["failed"] == 1
    assert "certificate verify failed" in result["errors"][0]

    result = crawl("uploaded", "https://TLS_SITE/a", ignore_https_errors="true")
    assert "page /a" in bodies(result)


def test_content_blocked_by_an_invalid_certificate_is_reported() -> None:
    page = "http://SITE/needs-script?TLS_SITE"
    result = crawl("pages", page)
    assert "shell" in bodies(result)
    assert len(result["errors"]) == 1  # one page
    assert "invalid certificate" in result["errors"][0]

    result = crawl("pages", page, ignore_https_errors="true")
    assert "from script" in bodies(result)
    assert result["errors"] == []


def test_incomplete_pages_do_not_replace_stored_content() -> None:
    incomplete = ["http://SITE/needs-script?TLS_SITE"] * 21
    result = crawl("entire", *incomplete, "http://SITE/last", hash="old")
    # Unlike pages that fail, they do not end the run.
    assert [item["id"] for item in result["items"]] == ["21"]
    assert result["statuses"] == [[str(i), "finished"] for i in range(21)]


def test_direct_download_fallback_follows_the_certificate_setting() -> None:
    # An empty 204 leads to the fallback.
    result = crawl("pages", "https://TLS_SITE/no-content", ignore_https_errors="true")
    assert result["errors"] == []
    assert result["site"] == ["/no-content", "/no-content"]


def test_robots_txt_is_read_whatever_the_certificate() -> None:
    result = crawl("sitemap", "https://TLS_SITE/start")
    assert result["site"] == ["/robots.txt"]
    assert len(result["errors"]) == 1


def test_robots_txt_limits_discovery_but_not_refreshes() -> None:
    robots = "User-agent: *\nDisallow: /start/child\n"
    result = crawl("sitemap", "http://SITE/start", robots=robots)
    assert result["site"] == ["/robots.txt", "/start"]

    result = crawl("entire", "http://SITE/start/child", robots=robots)
    assert result["site"] == ["/start/child"]


def test_page_that_navigates_and_html_attachment() -> None:
    result = crawl("pages", "http://SITE/moves-slowly", "http://SITE/attachment")
    assert result["errors"] == []
    assert "attached" in bodies(result)


def test_only_the_dead_site_of_a_list_is_skipped() -> None:
    down = [f"http://closed.test:CLOSED_PORT/{i}" for i in range(22)]
    # Stored as typed, requested as xn--is-bka.test.
    other = [f"http://õis.test:CLOSED_PORT/{i}" for i in range(22)]
    result = crawl("pages", *down, *other, "http://SITE/a", hash="cleaned")
    assert "page /a" in bodies(result)
    # 20 pages and one summary for each of the two sites.
    assert len(result["errors"]) == 42
    assert sum("remaining pages" in error for error in result["errors"]) == 2
    # Earlier content is kept, also for the skipped ones.
    assert result["statuses"] == [[str(i), "finished"] for i in range(44)]


def test_failures_with_successes_between_do_not_add_up() -> None:
    failing = [f"http://SITE/redirect?{i}" for i in range(22)]
    result = crawl("pages", *failing[:11], "http://SITE/a", *failing[11:])
    assert not any("remaining pages" in error for error in result["errors"])
    assert result["failed"] == 22


def test_run_goes_on_if_status_updates_fail() -> None:
    down = [f"http://closed.test:CLOSED_PORT/{i}" for i in range(22)]
    result = crawl(
        "pages",
        *down,
        "http://SITE/a",
        broken=["update-scrapped-file-stop-scrapping", "add"],
    )
    assert "page /a" in bodies(result)


def test_entire_source_run_ends_after_failures_at_all_hosts() -> None:
    old_host = [f"http://closed.test:CLOSED_PORT/{i}" for i in range(12)]
    result = crawl("entire", *old_host, "http://SITE/a", *old_host, hash="cleaned")
    assert "page /a" in bodies(result)
    assert (result["finish"], result["finished"]) == ("finished", 24)

    down = [*old_host, *(f"http://gone.test/{i}" for i in range(12))]
    result = crawl("entire", *down, hash="cleaned")
    assert result["finish"] == "too many failures in a row"
    assert (result["finished"], result["failed"], result["unclaimed"]) == (20, 0, 4)


@pytest.mark.parametrize("spider", ["pages", "entire"])
def test_results_belong_to_the_right_file(spider: str) -> None:
    # URLs that Request changes, and one that is listed twice.
    result = crawl(
        spider,
        "http://õis.test:SITE_PORT/a",
        "http://SITE/list?f[0]=x|y",
        "http://SITE/a",
        "http://SITE/a",
        "http://SITE/missing?f[0]=x",
        "http://SITE/redirect?f[0]=x",
    )
    assert [item["id"] for item in result["items"]] == ["0", "1", "2", "3"]
    assert result["statuses"] == [["4", "not_found"], ["5", "failed"]]


def test_slow_direct_download_is_not_retried() -> None:
    # The browser reports an empty 204 as aborted, which leads to the fallback.
    result = crawl("pages", "http://SITE/no-content", download_too_slow=True)
    assert "ResponseTooSlowError" in result["errors"][0]
    assert result["retries"] == 0


def test_hanging_page_is_not_retried_again_by_scrapy() -> None:
    result = crawl("pages", "http://SITE/hang", browser_timeout=True, retries=10)
    # Three attempts by the download handler; Chromium may repeat a request.
    assert result["site"].count("/hang") <= 6
    assert result["failed"] == 1


def test_repeated_url_does_not_end_the_run() -> None:
    # Not the first URL: start requests are not checked for duplicates anyway.
    result = crawl("pages", *(f"http://SITE/{path}" for path in "abbc"))
    assert "page /c" in bodies(result)


def test_passing_dns_failure_is_retried() -> None:
    result = crawl("pages", "http://flaky.test/a", "http://SITE/b")
    # Resolved at the second attempt; nothing listens on port 80, so the page
    # itself fails, but not because the address was refused.
    assert "not allowed" not in result["errors"][0]


def test_stop_flag_is_checked_after_a_refused_url() -> None:
    result = crawl(
        "pages",
        "http://internal.test:INTERNAL_PORT/x",
        "http://SITE/a",
        stopping=True,
    )
    assert result["finish"] == "source is stopping"
    assert result["site"] == []


def test_browser_restart_keeps_the_proxy() -> None:
    result = crawl(
        "pages", "http://SITE/slow-once", "http://SITE/redirect", browser_timeout=True
    )
    assert "page /slow-once" in bodies(result)
    assert result["internal"] == []


def test_sitemap_spider() -> None:
    result = crawl("sitemap", "http://SITE/start")
    assert result["internal"] == []
    assert "/start/child" in result["site"]

    result = crawl("sitemap", "http://internal.test:INTERNAL_PORT/")
    # Not even robots.txt is requested.
    assert result["internal"] == []
    assert len(result["errors"]) == 1


def test_uploaded_files_come_from_object_storage_only() -> None:
    storage = "http://storage.test:INTERNAL_PORT"
    result = crawl("uploaded", f"{storage}/bucket/file?X-Sig=1", s3=storage)
    assert result["internal"] == ["/bucket/file?X-Sig=1"]
    assert "SECRET" in bodies(result)

    # Another port on the same host, and the same address for another spider.
    result = crawl("uploaded", f"{storage}/other-port", s3="http://storage.test:9")
    assert result["internal"] == []
    result = crawl("pages", f"{storage}/other-spider", s3=storage)
    assert result["internal"] == []


def test_plain_download_refuses_dns_rebinding() -> None:
    result = crawl("uploaded", "http://rebind.test:INTERNAL_PORT/x")
    assert result["internal"] == []
    assert result["items"] == []


def test_unused_download_handlers_are_off() -> None:
    handlers = project_settings.DOWNLOAD_HANDLERS
    assert {name for name, handler in handlers.items() if handler} == {"http", "https"}


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://S3.example:8333/x", ("s3.example", 8333)),
        ("https://s3.example", ("s3.example", 443)),
        ("", None),
        ("s3.example:8333", None),
        ("http://s3.example:99999", None),
    ],
)
def test_endpoint_of(url: str, expected: tuple[str, int] | None) -> None:
    assert endpoint_of(url) == expected
    assert object_storage_endpoint(Settings({"S3_ENDPOINT_URL": url})) == expected


def test_direct_download_refuses_internal_address() -> None:
    from netguard import BlockedDestinationError
    from scrapper.download_handler import direct_download

    with pytest.raises(BlockedDestinationError):
        direct_download(Request("http://127.0.0.1:9/x"), 1000)


def test_direct_download_time_limit_covers_the_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import netguard.http
    from scrapper import download_handler

    def everything_is_public(address: str) -> bool:
        return True

    monkeypatch.setattr(netguard, "is_public_ip", everything_is_public)
    monkeypatch.setattr(netguard.http, "is_public_ip", everything_is_public)
    monkeypatch.setattr(download_handler, "DIRECT_DOWNLOAD_MAX_SECONDS", 0.5)

    def answer(listener: socket.socket) -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(b"HTTP/1.1 200 OK\r\nX-Long: ")
            try:
                for _ in range(200):
                    conn.sendall(b"a")
                    time.sleep(0.05)
            except OSError:
                pass  # client gave up, as it should

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=answer, args=(listener,), daemon=True).start()
        started = time.monotonic()
        with pytest.raises(netguard.http.ResponseTooSlowError):
            port = listener.getsockname()[1]
            download_handler.direct_download(Request(f"http://127.0.0.1:{port}/"), 1000)
    assert time.monotonic() - started < 3
