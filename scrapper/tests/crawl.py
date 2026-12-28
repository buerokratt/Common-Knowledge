"""Runs one real spider against local servers and prints what happened as JSON.

A process of its own per crawl, because the Twisted reactor cannot be started
twice. Started by test_outbound.py: ``python crawl.py <scenario as JSON>``.

SITE_IP plays a public website, 127.0.0.1 everything internal. Names are
resolved from HOSTS and SITE_IP is declared public; the rest is the code and
the settings used in production.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE_IP = "127.0.0.2"
HOSTS = {
    "site.test": [SITE_IP],
    "www.site.test": [SITE_IP],
    "internal.test": ["127.0.0.1"],
    "storage.test": ["127.0.0.1"],
    "closed.test": [SITE_IP],
    "xn--is-bka.test": [SITE_IP],
}

SERVICE_KEY = "test-key"

scenario = json.loads(sys.argv[1])
internal_hits: list[str] = []
site_hits: list[str] = []
ruuter_calls: list[tuple[str, str]] = []
calls_without_key: list[str] = []
lookups: Counter[str] = Counter()
sent: Counter[str] = Counter()  # bytes
statuses: list[tuple[str, str]] = []  # of files, by ID


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def reply(
        self,
        body: bytes | str,
        status: int = 200,
        content_type: str = "text/html",
        **headers: str,
    ) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)


class Quiet(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        pass


def self_signed() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as folder:
        key, cert = f"{folder}/key.pem", f"{folder}/cert.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
            + ["-subj", "/CN=site.test", "-keyout", key, "-out", cert],
            check=True,
            capture_output=True,
        )
        context.load_cert_chain(cert, key)
    return context


def serve(ip: str, handler: type[Handler], tls: bool = False) -> int:
    server = Quiet((ip, 0), handler)
    if tls:
        server.socket = self_signed().wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_port


class Internal(Handler):
    def do_GET(self) -> None:  # noqa: N802
        internal_hits.append(self.path)
        self.reply("SECRET", Access_Control_Allow_Origin="*")


class Ruuter(Handler):
    def check_key(self) -> None:
        if self.headers["x-ruuter-service-key"] != SERVICE_KEY:
            calls_without_key.append(self.path)

    def do_GET(self) -> None:  # noqa: N802
        self.check_key()
        if "get-one-source-file-to-scrape" in self.path:
            claimed = urls_to_claim.pop(0) if urls_to_claim else None
            self.reply(json.dumps({"response": [claimed] if claimed else []}))
            return
        stopping = scenario.get("stopping", False)
        self.reply(json.dumps({"response": [{"isStopping": stopping}]}))

    def do_POST(self) -> None:  # noqa: N802
        self.check_key()
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        detail = data.get("status") or data.get("error_message") or ""
        call = self.path.rsplit("/", 1)[-1]
        ruuter_calls.append((call, detail))
        if call == "update-scrapped-file-stop-scrapping":
            statuses.append((data["base_id"], detail))
        if call in scenario.get("broken", []):
            return  # closes the connection without an answer
        self.reply('{"response": "x"}')


class Site(Handler):
    # HTTP/1.1 keeps connections open for more than one page.
    protocol_version = scenario.get("protocol", "HTTP/1.0")

    def do_GET(self) -> None:  # noqa: N802
        site_hits.append(self.path)
        internal = f"internal.test:{INTERNAL_PORT}"
        match self.path.split("?")[0]:
            case "/" if "two_hosts" in scenario:
                near = "".join(f'<a href="/leaf/{i}">n</a>' for i in range(4))
                other = f"http://site.test:{SITE_PORT}/chain/1"
                self.reply(f'{near}<a href="{other}">c</a>')
            case "/many":
                self.reply("".join(f'<a href="/many/{i}">n</a>' for i in range(30)))
            case "/video":
                self.reply("<p>all text</p><img src='/stream'><video src='/stream'>")
            case "/pair":
                self.reply('<a href="/pair/busy">b</a><a href="/pair/heavy">h</a>')
            case "/pair/busy" if site_hits.count("/pair/busy") == 1:
                self.reply("busy", 503)
            case "/pair/heavy":  # over the limit, then busy for longer than a timeout
                self.reply(
                    """<script>(async () => {
                    for (let i = 0; i < 9; i++)
                        await fetch("/image/" + i).then(r => r.blob()).catch(() => 0);
                    for (let i = 0; i < 40; i++) {
                        await new Promise(r => setTimeout(r, 200));
                        await fetch("/text");
                    }})()</script>"""
                )
            case "/no-content":
                self.send_response(204)
                self.end_headers()
            case "/redirect":
                self.reply("", 302, Location=f"http://{internal}/redirect")
            case "/moves-later":
                self.reply(
                    "<p>x</p><script>setTimeout(()=>location='/redirect',50)</script>"
                )
            case "/subrequests":
                self.reply(
                    f"""<p>subrequests</p><img src="http://{internal}/img">
                    <img src="/redirect"><iframe src="/redirect"></iframe>
                    <script>
                    new WebSocket("ws://{internal}/websocket");
                    fetch("http://{internal}/fetch").catch(() => 0);
                    fetch("http://127.0.0.1:{INTERNAL_PORT}/ip").catch(() => 0);
                    const pc = new RTCPeerConnection({{iceServers:
                        [{{urls: "stun:127.0.0.1:{UDP_PORT}"}}]}});
                    pc.createDataChannel("x");
                    pc.createOffer().then(o => pc.setLocalDescription(o));
                    </script>"""
                )
            case "/file.pdf":
                self.reply(
                    b"%PDF-1.4 x",
                    content_type="application/pdf",
                    Content_Disposition="attachment; filename=file.pdf",
                )
            case "/attachment":
                self.reply(
                    "<p>attached</p>", Content_Disposition="attachment; filename=a.html"
                )
            case "/moves-slowly":
                self.reply(
                    "<p>x</p><script>setTimeout(()=>location='/slow',550)</script>"
                )
            case "/slow":
                time.sleep(1.5)
                self.reply("<p>arrived</p>")
            case "/hang":
                time.sleep(20)
            case "/gzip":
                self.reply(gzip.compress(b"<p>unpacked</p>"), Content_Encoding="gzip")
            case "/slow-once" if site_hits.count("/slow-once") == 1:
                time.sleep(5)
            case "/needs-script":
                host = f"https://site.test:{TLS_PORT}"
                self.reply(
                    f"""<p>shell</p><img src="{host}/img">
                    <script src="{host}/script.js"></script>
                    <iframe src="{host}/frame"></iframe>"""
                )
            case "/script.js":
                self.reply("document.body.append('from script')")
            case "/robots.txt" if "robots" in scenario:
                self.reply(scenario["robots"], content_type="text/plain")
            case "/robots.txt" | "/missing":
                self.reply("", 404)
            case path if path.startswith("/chain/"):  # links without an end
                number = int(path.rsplit("/", 1)[1])
                self.reply(f'<a href="/chain/{number + 1}">n</a> page {path}')
            case "/":
                self.reply('<a href="/near">n</a><a href="/chain/1">c</a>')
            case "/near":
                self.reply('<a href="/near-child">n</a>')
            case "/hub":
                links = [*(f"no/{i}" for i in range(5)), "yes"]
                self.reply("".join(f'<a href="/hub/{link}">x</a>' for link in links))
            case "/busy":
                self.reply("busy", 503)
            case "/grows":
                self.reply(
                    """<p>x</p><script>addEventListener("load", () => setTimeout(
                    () => document.body.append("y".repeat(3000000)), 100))</script>"""
                )
            case "/huge.pdf":
                self.reply(
                    b"x" * 6_000_000,
                    content_type="application/pdf",
                    Content_Disposition="attachment; filename=huge.pdf",
                )
            case path if path.startswith("/image/"):
                self.reply(b"x" * 1_000_000, content_type="image/png")
            case "/text":
                self.reply("from script", content_type="text/plain")
            case "/heavy":  # images, then the text, one after another
                self.reply(
                    """<p>shell</p><script>(async () => {
                    for (let i = 0; i < 9; i++)
                        await (await fetch("/image/" + i)).blob();
                    document.body.append(await (await fetch("/text")).text());
                    })()</script>"""
                )
            case "/big.pdf":
                self.reply(
                    b"x" * 1_500_000,
                    content_type="application/pdf",
                    Content_Disposition="attachment; filename=big.pdf",
                )
            case "/endless" | "/stream" as path:
                self.send_response(200)
                kind = "text/html" if path == "/endless" else "video/mp4"
                self.send_header("Content-Type", kind)
                self.end_headers()
                try:
                    while True:
                        self.wfile.write(b"x" * 65536)
                        sent[path] += 65536
                except OSError:
                    pass
            case path if path.startswith("/600kb/"):
                self.reply(f"page {path}" + "x" * 600_000)
            case "/start":
                self.reply(
                    f'<a href="/start/child">a</a><a href="http://{internal}/link">b</a>'
                )
            case _:
                self.reply(f"<title>t</title><p>page {self.path}</p>")


INTERNAL_PORT = serve("127.0.0.1", Internal)
RUUTER_PORT = serve("127.0.0.1", Ruuter)
SITE_PORT = serve(SITE_IP, Site)
TLS_PORT = serve(SITE_IP, Site, tls=True) if "TLS_SITE" in sys.argv[1] else 0
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
udp.bind(("127.0.0.1", 0))
UDP_PORT = udp.getsockname()[1]
# Bound but not listening: connections are refused.
closed = socket.socket()
closed.bind((SITE_IP, 0))
CLOSED_PORT = closed.getsockname()[1]
urls_to_claim: list[dict] = []


def expand(url: str) -> str:
    return (
        url.replace("SITE_PORT", str(SITE_PORT))
        .replace("TLS_SITE", f"site.test:{TLS_PORT}")
        .replace("SITE", f"site.test:{SITE_PORT}")
        .replace("INTERNAL_PORT", str(INTERNAL_PORT))
        .replace("CLOSED_PORT", str(CLOSED_PORT))
    )


# Read by scrapper.settings and scrapper.ruuter_internal on import.
os.environ["SCRAPPER_SERVICE_KEY"] = SERVICE_KEY
os.environ["S3_ENDPOINT_URL"] = expand(scenario.get("s3", ""))
os.environ["SCRAPPER_IGNORE_HTTPS_ERRORS"] = scenario.get("ignore_https_errors", "")
os.environ.update(scenario.get("env", {}))
os.environ["CKB_RUUTER_INTERNAL"] = f"http://127.0.0.1:{RUUTER_PORT}"

import netguard  # noqa: E402
import netguard.proxy  # noqa: E402
from netguard.http import ResponseTooSlowError  # noqa: E402
import scrapper.download_handler as download_handler  # noqa: E402
import scrapper.outbound as outbound  # noqa: E402
from api.models import (  # noqa: E402
    EntireSourceScrapperTask,
    SitemapCollectScrapperTask,
    SpecifiedLinksScrapeTask,
)
from scrapper.spiders.entire_source_spider import EntireSourceSpider  # noqa: E402
from scrapper.spiders.sitemap_collect_spider import SitemapCollectSpider  # noqa: E402
from scrapper.spiders.specified_pages_spider import SpecifiedPagesSpider  # noqa: E402
from scrapper.spiders.uploaded_file_spider import UploadedFileSpider  # noqa: E402
from scrapy.crawler import CrawlerProcess  # noqa: E402
from scrapy.utils.project import get_project_settings  # noqa: E402

real_is_public_ip = netguard.is_public_ip


def is_public_ip(address: str) -> bool:
    return address == SITE_IP or real_is_public_ip(address)


def resolve(host: str, port: int) -> list[str]:
    lookups[host] += 1
    if host == "rebind.test":  # public when checked, internal afterwards
        return [SITE_IP] if lookups[host] == 1 else ["127.0.0.1"]
    if host == "flaky.test" and lookups[host] == 1:
        raise socket.gaierror("temporary failure")
    if host == "flaky.test":
        return [SITE_IP]
    if host in HOSTS:
        return HOSTS[host]
    if host.replace(".", "").isdigit():
        return [host]
    raise socket.gaierror("unknown")


netguard.is_public_ip = is_public_ip
outbound.is_public_ip = is_public_ip
netguard.resolve = resolve
netguard.http.is_public_ip = is_public_ip
real_getaddrinfo = socket.getaddrinfo


def getaddrinfo(host: str, *args: object, **kwargs: object) -> list:
    return real_getaddrinfo(HOSTS.get(host, [host])[0], *args, **kwargs)  # type: ignore[arg-type]


socket.getaddrinfo = getaddrinfo  # for the direct download fallback
socket.gethostbyname = lambda host: resolve(host, 80)[0]
outbound.RESOLVE_RETRY_SECONDS = 0.1
if "connection_mb" in scenario:
    outbound.MIN_CONNECTION_BYTES = scenario["connection_mb"] * 1024 * 1024

if scenario.get("download_too_slow"):

    def too_slow(*_: object) -> None:
        raise ResponseTooSlowError("slow")

    download_handler.direct_download = too_slow

if scenario.get("browser_timeout"):
    real_timeout = download_handler.asyncio.timeout
    download_handler.asyncio.timeout = lambda _: real_timeout(3)

items = []


class Collect:
    def process_item(self, item: object) -> object:
        body = item.file.body.decode("latin-1")  # type: ignore[attr-defined]
        items.append(
            {
                "id": item.source_file_id,  # type: ignore[attr-defined]
                "type": item.file.extension,  # type: ignore[attr-defined]
                "body": body,
            }
        )
        return item


def main() -> None:
    settings = get_project_settings()
    settings.setdict(
        {
            "ITEM_PIPELINES": {Collect: 1},
            "TELNETCONSOLE_ENABLED": False,
            "DOWNLOAD_DELAY": 0,
            "RETRY_TIMES": scenario.get("retries", 1),
            **scenario.get("settings", {}),
        },
        priority="cmdline",
    )
    base = {"agency_id": "a", "source_id": "s"}
    urls = [expand(url) for url in scenario["urls"]]
    links = [
        {"url": u, "id": str(i), "hash": scenario.get("hash", "")}
        for i, u in enumerate(urls)
    ]
    if scenario["spider"] == "entire":
        urls_to_claim.extend(links)
        spider, task = EntireSourceSpider, EntireSourceScrapperTask(**base)
    elif scenario["spider"] == "sitemap":
        spider = SitemapCollectSpider
        task = SitemapCollectScrapperTask(**base, url=urls[0])
    else:
        spider = {"pages": SpecifiedPagesSpider, "uploaded": UploadedFileSpider}[
            scenario["spider"]
        ]
        task = SpecifiedLinksScrapeTask(**base, urls=links)
    logging.disable(logging.CRITICAL)
    process = CrawlerProcess(settings)
    crawler = process.create_crawler(spider)
    process.crawl(crawler, task=task)
    process.start()

    udp.setblocking(False)
    try:
        udp.recv(100)
        internal_hits.append("udp")
    except BlockingIOError:
        pass
    sys.stdout.write(
        json.dumps(
            {
                "internal": internal_hits,
                "calls_without_key": calls_without_key,
                "site": site_hits,
                "sent": sent,
                "items": items,
                "statuses": statuses,
                "unclaimed": len(urls_to_claim),
                "retries": crawler.stats.get_value("retry/count", 0),
                "failed": ruuter_calls.count(
                    ("update-scrapped-file-stop-scrapping", "failed")
                ),
                "finished": ruuter_calls.count(
                    ("update-scrapped-file-stop-scrapping", "finished")
                ),
                "errors": [detail for path, detail in ruuter_calls if path == "add"],
                "finish": crawler.stats.get_value("finish_reason"),
            }
        )
    )


main()
