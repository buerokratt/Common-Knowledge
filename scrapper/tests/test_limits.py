"""Limits on the pages, time, depth and size of a run. See crawl.py."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from scrapper import settings as project_settings
from tests.test_outbound import SERVICE, bodies, crawl


def pages(result: dict) -> list[str]:
    return [path for path in result["site"] if path != "/robots.txt"]


def test_page_limit_ends_the_run_and_is_reported_once() -> None:
    result = crawl("sitemap", "http://SITE/", env={"SCRAPPER_MAX_PAGES": "3"})
    assert result["finish"] == "crawl limit reached"
    assert len(result["errors"]) == 1
    assert "limit of 3 pages" in result["errors"][0]


def test_site_with_exactly_as_many_pages_is_not_cut_off() -> None:
    result = crawl("sitemap", "http://SITE/start", env={"SCRAPPER_MAX_PAGES": "2"})
    assert pages(result) == ["/start", "/start/child"]
    assert (result["finish"], result["errors"]) == ("finished", [])


def test_pages_that_fail_count_too() -> None:
    result = crawl(
        "sitemap",
        "http://closed.test:CLOSED_PORT/",
        env={"SCRAPPER_MAX_CRAWL_HOURS": "0.0000001"},
    )
    assert result["finish"] == "crawl limit reached"


def test_links_forbidden_by_robots_txt_do_not_count() -> None:
    robots = "User-agent: *\nDisallow: /hub/no/\n"
    env = {"SCRAPPER_MAX_PAGES": "2"}
    result = crawl("sitemap", "http://SITE/hub", robots=robots, env=env)
    assert pages(result) == ["/hub", "/hub/yes"]
    assert result["finish"] == "finished"


def test_start_page_with_an_error_status_is_reported() -> None:
    result = crawl("sitemap", "http://SITE/busy")
    assert result["errors"] == ["invalid status code: 503"]


def test_time_limit() -> None:
    result = crawl(
        "sitemap",
        "http://SITE/",
        env={"SCRAPPER_MAX_CRAWL_HOURS": "0.001", "SCRAPPER_MAX_PAGES": "0"},
    )
    assert result["finish"] == "crawl limit reached"
    assert "limit of 0.001 hours" in result["errors"][0]


def test_depth_limit_skips_only_what_is_further_away() -> None:
    result = crawl("sitemap", "http://SITE/", env={"SCRAPPER_MAX_DEPTH": "2"})
    # By distance from the start page.
    expected = ["/", "/near", "/chain/1", "/near-child", "/chain/2"]
    assert pages(result) == expected
    assert result["finish"] == "finished"
    assert len(result["errors"]) == 1
    assert "more than 2 steps" in result["errors"][0]


def test_listed_pages_have_no_page_limit() -> None:
    urls = [f"http://SITE/{name}" for name in "abcd"]
    result = crawl("pages", *urls, env={"SCRAPPER_MAX_PAGES": "1"})
    assert len(result["items"]) == 4


def test_file_over_the_limit_fails_alone() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl("pages", "http://SITE/big.pdf", "http://SITE/a", env=env)
    assert result["statuses"] == [["0", "failed"]]
    assert "larger than 1048576 bytes" in result["errors"][0]
    assert "page /a" in bodies(result)
    assert (len(result["items"]), result["retries"]) == (1, 0)

    result = crawl("pages", "http://SITE/big.pdf", env={"SCRAPPER_MAX_FILE_MB": "2"})
    assert result["items"][0]["type"] == ".pdf"


@pytest.mark.parametrize("spider", ["pages", "uploaded"])
def test_large_files_do_not_stop_the_rest_of_the_site(spider: str) -> None:
    large = [f"http://SITE/big.pdf?{i}" for i in range(20)]
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl(spider, *large, "http://SITE/a", env=env)
    assert result["failed"] == 20
    assert "page /a" in bodies(result)


def test_page_that_grows_over_the_limit_after_loading() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl("pages", "http://SITE/grows", "http://SITE/a", env=env, hash="old")
    # The stored content stays in use.
    assert result["statuses"] == [["0", "finished"]]
    assert "larger than 1048576 bytes" in result["errors"][0]
    assert len(result["items"]) == 1


def test_uploaded_file_over_the_limit() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl("uploaded", "http://SITE/big.pdf", env=env)
    assert (result["items"], result["failed"]) == ([], 1)


def test_endless_page_is_cut_off() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl(
        "pages",
        "http://SITE/endless",
        "http://SITE/a",
        env=env,
        connection_mb=4,
        browser_timeout=True,
    )
    assert "page /a" in bodies(result)
    assert result["failed"] == 1
    assert "too much data received" in result["errors"][0]
    # Without a limit this is hundreds of MB; Chromium may ask more than once.
    assert result["sent"]["/endless"] < 100 * 1024 * 1024


@pytest.mark.parametrize("spider", ["pages", "entire"])
def test_files_cut_off_by_the_proxy_do_not_stop_the_rest(spider: str) -> None:
    huge = [f"https://TLS_SITE/huge.pdf?{i}" for i in range(20)]
    result = crawl(
        spider,
        *huge,
        "https://TLS_SITE/a",
        env={"SCRAPPER_MAX_FILE_MB": "1"},
        connection_mb=4,
        ignore_https_errors="true",
    )
    assert result["failed"] == 20
    assert "too much data received" in result["errors"][0]
    assert "page /a" in bodies(result)


def test_page_that_loses_content_to_the_cut_off() -> None:
    options = {
        "env": {"SCRAPPER_MAX_FILE_MB": "1"},
        "connection_mb": 4,
        "ignore_https_errors": "true",
        "protocol": "HTTP/1.1",
    }
    urls = ["https://TLS_SITE/heavy", "https://TLS_SITE/a"]
    result = crawl("pages", *urls, hash="old", **options)
    # The stored content stays in use, and only this page is affected.
    assert result["statuses"] == [["0", "finished"]]
    assert [item["id"] for item in result["items"]] == ["1"]
    assert len(result["errors"]) == 1
    assert "because of the size limit" in result["errors"][0]


def test_page_that_loses_only_media_is_complete() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    result = crawl("pages", "http://SITE/video", env=env, connection_mb=4, hash="old")
    assert result["sent"]["/stream"] > 4 * 1024 * 1024  # so it was cut off
    assert "all text" in bodies(result)
    assert result["errors"] == []


def test_retry_is_not_blamed_for_the_cut_off_of_another_page() -> None:
    result = crawl(
        "sitemap",
        "https://TLS_SITE/pair",
        env={"SCRAPPER_MAX_FILE_MB": "1"},
        connection_mb=4,
        browser_timeout=True,
        ignore_https_errors="true",
        protocol="HTTP/1.1",
    )
    assert not any("too much data" in error for error in result["errors"])
    assert result["site"].count("/pair/busy") == 2


def test_nearest_pages_come_first_on_all_hosts_of_a_site() -> None:
    result = crawl(
        "sitemap",
        "http://www.site.test:SITE_PORT/",
        two_hosts=True,
        env={"SCRAPPER_MAX_PAGES": "6"},
    )
    near = ["/", "/leaf/0", "/leaf/1", "/leaf/2", "/leaf/3", "/chain/1"]
    assert pages(result)[:6] == near


def test_queued_links_are_limited() -> None:
    robots = "User-agent: *\nDisallow: /many/\n"
    env = {"SCRAPPER_MAX_PAGES": "1"}
    result = crawl("sitemap", "http://SITE/many", robots=robots, env=env)
    assert sum("Forbidden" in error for error in result["errors"]) == 10
    assert sum("More than 10 links" in error for error in result["errors"]) == 1
    assert result["finish"] == "finished"


def test_low_file_limit_leaves_room_for_heavy_pages() -> None:
    env = {"SCRAPPER_MAX_FILE_MB": "1"}
    page = "https://TLS_SITE/heavy"
    # HTTP/1.1, so that everything arrives over the same connection.
    result = crawl(
        "pages", page, env=env, ignore_https_errors="true", protocol="HTTP/1.1"
    )
    assert "from script" in bodies(result)
    assert result["errors"] == []


def test_size_limit_does_not_add_up_over_pages() -> None:
    # 9 pages of 0.6 MB on one site; a connection may receive 4 MB.
    result = crawl(
        "pages",
        *(f"https://TLS_SITE/600kb/{i}" for i in range(9)),
        env={"SCRAPPER_MAX_FILE_MB": "1"},
        connection_mb=4,
        ignore_https_errors="true",
        protocol="HTTP/1.1",
    )
    assert len(result["items"]) == 9
    assert result["errors"] == []


def test_defaults() -> None:
    assert project_settings.SCRAPPER_MAX_PAGES == 5000
    assert project_settings.SCRAPPER_MAX_CRAWL_HOURS == 12
    assert project_settings.SCRAPPER_MAX_DEPTH == 50
    assert project_settings.DOWNLOAD_MAXSIZE == 50 * 1024 * 1024
    assert project_settings.RETRY_TIMES == 10


@pytest.mark.parametrize(
    ("name", "value", "valid"),
    [
        ("SCRAPPER_MAX_PAGES", "", True),
        ("SCRAPPER_MAX_PAGES", "0", True),
        ("SCRAPPER_MAX_PAGES", "-1", False),
        ("SCRAPPER_MAX_PAGES", "many", False),
        ("SCRAPPER_MAX_CRAWL_HOURS", "nan", False),
        ("SCRAPPER_MAX_FILE_MB", "0", False),
    ],
)
def test_worker_starts_only_with_valid_values(
    name: str, value: str, valid: bool
) -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import worker.tasks"],
        cwd=SERVICE,
        env={
            **os.environ,
            "PYTHONPATH": f"{SERVICE}{os.pathsep}{SERVICE.parent}",
            "BROKER_URL": "pyamqp://broker/",
            name: value,
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == valid
    assert valid or name in result.stderr
