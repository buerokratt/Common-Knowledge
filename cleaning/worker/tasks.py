import base64
import copy
import datetime
import json
import logging
import mimetypes
import re
import textwrap
import time
from dataclasses import dataclass, field
from html import escape as html_escape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from uuid import uuid4

import pymupdf4llm
import requests
import trafilatura
from bs4 import BeautifulSoup, Comment
from bs4.element import NavigableString, PreformattedString, Tag
from langdetect import detect, LangDetectException
from markdownify import markdownify
from openai import AzureOpenAI, APIError, RateLimitError

from unstructured.documents.elements import Title, ListItem, Table, CodeSnippet
from unstructured.partition.auto import partition
from unstructured.partition.html import partition_html

from netguard import BlockedDestinationError
from netguard.http import (
    GuardedSession,
    ResponseTooLargeError,
    ResponseTooSlowError,
)

from api.config import (
    VaultSecrets,
    get_vault_secrets,
    ruuter_internal_headers,
    settings,
)
from api.models import EntityToClean, SourceCleaningTask
from worker.utils import (
    ERROR_TYPE_CLEANING,
    ERROR_TYPE_CLEANING_RECOVERED,
    catch_error,
    cleanup_directory,
    send_error,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# elements_to_markdown helper
# ---------------------------------------------------------------------------
# unstructured.staging.base.elements_to_markdown was removed in 0.18.x.
# We implement the same logic directly using the element types we care about.


# Strips tags to test whether a fragment carries any actual text.
_TAG_RE = re.compile(r"<[^>]+>")


def _elements_to_markdown(elements: list) -> str:
    """
    Convert a list of Unstructured elements to a Markdown string.

    Mapping:
      Title       -> ## heading
      ListItem    -> - bullet
      Table       -> raw HTML from Unstructured's text_as_html metadata.
                     Markdown pipe tables cannot represent colspan/rowspan
                     or multi-line cells; keeping HTML preserves the source.
      CodeSnippet -> fenced code block
      Everything else -> plain paragraph
    """
    lines: list[str] = []
    for el in elements:
        text = str(el).strip()
        if isinstance(el, Table):
            # Checked before the empty-text guard: an element's text is
            # Unstructured's own flattening, which can come back blank for a
            # table we have perfectly good HTML for.
            table_html = getattr(el.metadata, "text_as_html", None)
            if table_html and _TAG_RE.sub("", table_html).strip():
                lines.append(table_html)
            elif text:
                lines.append(f"<pre>{html_escape(text)}</pre>")
            continue
        if not text:
            continue
        if isinstance(el, Title):
            lines.append(f"## {text}")
        elif isinstance(el, ListItem):
            lines.append(f"- {text}")
        elif isinstance(el, CodeSnippet):
            lines.append(f"```\n{text}\n```")
        else:
            lines.append(text)
    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# Azure OpenAI client -- created per task using fresh Vault secrets
# ---------------------------------------------------------------------------


def _make_openai_client(secrets: VaultSecrets) -> AzureOpenAI:
    return AzureOpenAI(
        api_key=secrets.azure_openai_api_key.get_secret_value(),
        api_version=secrets.azure_openai_api_version,
        azure_endpoint=secrets.azure_openai_endpoint,
    )


# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------


def normalize_newlines(text: str) -> str:
    """Collapse 3+ consecutive newlines down to 2."""
    return re.sub(r"\n{3,}", "\n\n", text)


# ---------------------------------------------------------------------------
# HTML table cleanup — strip presentational cruft while keeping structure
# ---------------------------------------------------------------------------

# Attributes preserved on table elements — everything else is removed.
_KEEP_TABLE_ATTRS: dict[str, set[str]] = {
    "table": {"summary"},
    "th": {"colspan", "rowspan", "scope"},
    "td": {"colspan", "rowspan"},
    "a": {"href", "title"},
    "img": {"src", "alt", "title"},
    "col": {"span"},
    "colgroup": {"span"},
}
# Tags unwrapped inside tables (pure styling wrappers) — content is kept.
_DROP_TAGS_IN_TABLE: set[str] = {"font", "span"}
# Tags removed inside tables along with their contents — never document text.
_DISCARD_TAGS_IN_TABLE: set[str] = {"script", "style", "noscript"}


def _clean_table_element(el: object) -> None:
    """Recursively strip presentational attrs from a table subtree, drop
    script/style, unwrap span/font, downgrade headings inside cells to
    <strong>, flatten nested <strong>.
    """
    if not isinstance(el, Tag):
        return

    for child in list(el.children):
        # Comments, CDATA and processing instructions are not document text.
        # They must be removed rather than left to the serialiser, which would
        # otherwise rewrite them into visible cell content.
        if isinstance(child, PreformattedString):
            child.extract()
            continue
        if not isinstance(child, Tag):
            continue
        if child.name in _DISCARD_TAGS_IN_TABLE:
            child.decompose()
            continue
        if child.name in _DROP_TAGS_IN_TABLE:
            _clean_table_element(child)
            child.unwrap()
            continue
        _clean_table_element(child)

    keep = _KEEP_TABLE_ATTRS.get(el.name, set())
    for attr in list(el.attrs.keys()):
        if attr not in keep:
            del el.attrs[attr]

    if el.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        el.name = "strong"

    if el.name == "strong":
        for inner in el.find_all("strong"):
            if isinstance(inner, Tag):
                inner.unwrap()


# Tags whose whitespace-only text children are pure indentation: HTML never
# renders whitespace that sits in a table outside a cell, so it can be dropped.
# Whitespace inside <td>/<th> (or inline elements) IS significant and is kept.
_TABLE_STRUCTURE_TAGS: set[str] = {
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "colgroup",
}

# Structural tags placed on their own line when serialising, for readability.
_TABLE_LINE_BREAK_RE = re.compile(r"(</?(?:thead|tbody|tfoot|tr)>)")

# Matches any <table ...> / </table> tag, used to find balanced table spans.
_TABLE_TAG_RE = re.compile(r"<(/?)table\b[^>]*>", re.IGNORECASE)

# Regions that look like markup but are not: HTML comments and fenced code
# blocks. They are blanked out (length-preserving, so offsets still line up
# with the original text) before scanning, so a <table> written inside a
# comment or a ```html example is neither rewritten nor allowed to unbalance
# the depth counter for the rest of the document.
_MASKED_REGION_RE = re.compile(
    # An HTML comment, or a fenced code block whose delimiters both start a
    # line. Anchoring to line starts keeps stray inline backticks from
    # masking everything up to the next backtick run.
    r"<!--.*?-->|^[ \t]*(```|~~~)[^\n]*$.*?^[ \t]*\1",
    re.DOTALL | re.MULTILINE,
)

# Malformed input safety valve: how many unclosed <table> tags to neutralise
# before giving up, so one broken table cannot disable cleaning document-wide.
_MAX_SPAN_RECOVERIES = 8

# A <div class="... table-responsive ..."> wrapper immediately before a table
# (and its matching </div> after) is Bootstrap scroll scaffolding, not content.
_RESPONSIVE_DIV_OPEN_RE = re.compile(
    r"<div\b[^>]*\bclass\s*=\s*(\"[^\"]*\"|\'[^\']*\'|[^\s>]+)[^>]*>\s*$",
    re.IGNORECASE,
)
_RESPONSIVE_DIV_CLOSE_RE = re.compile(r"\s*</div>", re.IGNORECASE)


def _mask_non_markup(text: str) -> str:
    """Blank out comments and fenced code blocks, preserving length and
    newlines so offsets into the result also index the original text."""
    return _MASKED_REGION_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _scan_table_spans(
    masked: str,
) -> tuple[list[tuple[int, int]], tuple[int, int] | None]:
    """
    Scan for balanced <table> spans, tracking nesting depth.

    Returns (spans, unclosed) where *unclosed* is the span of the outermost
    <table> tag that is never closed, or None when the markup is balanced.
    """
    spans: list[tuple[int, int]] = []
    open_tags: list[tuple[int, int]] = []
    start = 0
    for match in _TABLE_TAG_RE.finditer(masked):
        if match.group(1):  # closing tag
            if not open_tags:
                continue  # stray </table>, nothing open
            open_tags.pop()
            if not open_tags:
                spans.append((start, match.end()))
        else:
            if not open_tags:
                start = match.start()
            open_tags.append(match.span())
    return spans, open_tags[0] if open_tags else None


def _find_table_spans(text: str) -> list[tuple[int, int]]:
    """
    Return (start, end) offsets of every top-level <table>...</table> block.

    Nesting is tracked by depth so an outer table's span covers any tables
    nested inside it — a non-greedy regex would stop at the first </table>
    and cut the outer table in half. Nested tables are not returned
    separately; they are cleaned as part of their parent's subtree.

    An unclosed <table> is neutralised and the scan retried, so malformed
    markup costs only that one table rather than every table after it.
    """
    masked = _mask_non_markup(text)
    spans: list[tuple[int, int]] = []
    for _ in range(_MAX_SPAN_RECOVERIES):
        spans, unclosed = _scan_table_spans(masked)
        if unclosed is None:
            return spans
        open_start, open_end = unclosed
        logger.warning(
            f"[tables] unclosed <table> at offset {open_start}; "
            "leaving it as-is and continuing"
        )
        masked = masked[:open_start] + " " * (open_end - open_start) + masked[open_end:]
    return spans


def _expand_over_responsive_div(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen a table span to swallow a wrapping table-responsive <div>."""
    open_match = _RESPONSIVE_DIV_OPEN_RE.search(text, 0, start)
    if not open_match or "table-responsive" not in open_match.group(1).lower():
        return start, end
    close_match = _RESPONSIVE_DIV_CLOSE_RE.match(text, end)
    if not close_match:
        return start, end
    return open_match.start(), close_match.end()


def _serialise_table(table: Tag) -> str:
    """
    Render a cleaned table as HTML with structural tags on their own lines.

    Whitespace is normalised on the parse tree rather than on the serialised
    string: runs of whitespace inside each text node collapse to one space,
    and whitespace-only nodes are dropped only where they are indentation
    (directly inside table/thead/tbody/tfoot/tr). Collapsing on the serialised
    string instead would delete the single space in "</strong> <em>", silently
    welding adjacent words together.
    """
    for node in list(table.descendants):
        # Comment and friends subclass NavigableString; replacing one with a
        # plain NavigableString would strip its <!-- --> markers and leak the
        # comment into the document body.
        if isinstance(node, PreformattedString):
            node.extract()
            continue
        if not isinstance(node, NavigableString):
            continue
        parent = node.parent
        collapsed = re.sub(r"\s+", " ", str(node))
        if (
            not collapsed.strip()
            and parent is not None
            and parent.name in _TABLE_STRUCTURE_TAGS
        ):
            node.extract()
            continue
        if collapsed != str(node):
            node.replace_with(NavigableString(collapsed))

    return _TABLE_LINE_BREAK_RE.sub(r"\n\1", str(table)).strip()


def clean_html_tables(text: str) -> str:
    """
    Strip presentational cruft from every <table>...</table> block found
    inside a Markdown document, leaving colspan/rowspan/scope/href/title
    intact. Content outside <table> blocks is untouched.

    Also re-formats each table so <thead>, <tbody> and every <tr> start on
    their own line — same rendered output, easier to read in raw form.
    """
    spans = _find_table_spans(text)
    if not spans:
        return text

    out: list[str] = []
    cursor = 0
    for start, end in spans:
        start, end = _expand_over_responsive_div(text, start, end)
        if start < cursor:  # wrapper already consumed by the previous span
            continue
        fragment = BeautifulSoup(text[start:end], "lxml")
        table = fragment.find("table")
        out.append(text[cursor:start])
        if not isinstance(table, Tag):
            out.append(text[start:end])
        else:
            _clean_table_element(table)
            out.append(_serialise_table(table))
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


# GFM delimiter row: "| --- | :---: |". A pipe is required so a bare "---"
# (thematic break, setext heading underline) never starts a table.
_PIPE_DELIMITER_RE = re.compile(
    r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$"
)
_UNESCAPED_PIPE_RE = re.compile(r"(?<!\\)\|")
_ESCAPED_BR_RE = re.compile(r"&lt;br\s*/?&gt;", re.IGNORECASE)


def _split_pipe_row(line: str) -> list[str]:
    """Split one pipe-table row into cell texts, honouring escaped pipes."""
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _UNESCAPED_PIPE_RE.split(row)]


def _pipe_cell_html(cell: str) -> str:
    # pymupdf4llm writes in-cell line breaks as a literal <br>; keep those
    # and escape everything else.
    return _ESCAPED_BR_RE.sub("<br/>", html_escape(cell))


def _pipe_table_to_html(header: list[str], rows: list[list[str]]) -> str:
    width = len(header)
    out = ["<table>", "<thead>", "<tr>"]
    out.extend(f"<th>{_pipe_cell_html(cell)}</th>" for cell in header)
    out.extend(["</tr>", "</thead>", "<tbody>"])
    for row in rows:
        # GFM pads short rows and drops cells beyond the header's width.
        cells = (row + [""] * width)[:width]
        out.append("<tr>")
        out.extend(f"<td>{_pipe_cell_html(cell)}</td>" for cell in cells)
        out.append("</tr>")
    out.extend(["</tbody>", "</table>"])
    return "".join(out)


def markdown_tables_to_html(text: str) -> str:
    """
    Rewrite every Markdown pipe table in *text* as an HTML <table>.

    pymupdf4llm only knows pipe tables, and an LLM may still emit one; the
    knowledge base stores tables as HTML regardless of source. A table is a
    header row with pipes, a delimiter row with the same cell count, then
    every following non-blank line that contains a pipe. Fenced code blocks
    and HTML comments are left alone.
    """
    # Split on "\n" only: masking preserves exactly those, so line i of both
    # lists is the same line (splitlines would also break on   etc.).
    lines = text.split("\n")
    masked = _mask_non_markup(text).split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        header = masked[i]
        if (
            i + 1 < len(lines)
            and "|" in header
            and "|" in masked[i + 1]
            and _PIPE_DELIMITER_RE.match(masked[i + 1])
            and len(_split_pipe_row(header)) == len(_split_pipe_row(masked[i + 1]))
        ):
            end = i + 2
            while end < len(lines) and masked[end].strip() and "|" in masked[end]:
                end += 1
            out.append(
                _pipe_table_to_html(
                    _split_pipe_row(lines[i]),
                    [_split_pipe_row(line) for line in lines[i + 2 : end]],
                )
            )
            i = end
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


# ---------------------------------------------------------------------------
# HTML extraction helpers
# ---------------------------------------------------------------------------


# Elements that never sit inside a real site menu. Finding one inside <nav>
# means lxml has nested the page body into the menu (see _parse_page).
_NOT_IN_MENU_TAGS = ["main", "article", "table", "h1"]


def _parse_page(html: str) -> BeautifulSoup:
    """
    Parse a whole page with lxml, or with html5lib when lxml mis-nests it.

    lxml recovers from unclosed tags differently from a browser: on
    ilmateenistus.ee an unclosed <li> in the dropdown menu makes it nest the
    entire page body, tables included, inside <nav>, which every extractor
    then strips as boilerplate. html5lib parses like a browser, but on other
    sites (tooelu.ee, rara.ee, sais.ee) trafilatura kept a fraction of the
    text from its tree, so it is used only when lxml put content in a menu.
    """
    soup = BeautifulSoup(html, "lxml")
    for nav in soup.find_all("nav"):
        if isinstance(nav, Tag) and nav.find(_NOT_IN_MENU_TAGS) is not None:
            return BeautifulSoup(html, "html5lib")
    return soup

# Placeholder tokens are deliberately alphanumeric: Markdown writers escape
# punctuation (markdownify turns "@@CKB_TABLE_1@@" into "@@CKB\\_TABLE\\_1@@"),
# which would stop the marker matching and silently lose the table.
_TABLE_PLACEHOLDER_PREFIX = "CKBTABLEPLACEHOLDER"
_TABLE_PLACEHOLDER_SUFFIX = "ENDCKBTABLE"

# A placeholder sitting alone on a line may pick up Markdown decoration from
# the extractor (a list bullet, a heading marker, a blockquote arrow) because
# it looked like a short standalone paragraph. Strip that off when restoring
# so the table HTML does not end up glued to a "## " or "- ".
_MARKDOWN_LINE_PREFIX = r"(?:[ \t]*(?:#{1,6}[ \t]+|[-*+][ \t]+|\d+\.[ \t]+|>[ \t]*))*"


# URL schemes that are not navigable resources and are never rewritten.
_NON_RESOLVABLE_URL_PREFIXES = ("data:", "mailto:", "tel:", "javascript:", "#")

# Lazy-loading attributes CMSs put the real image URL in, while src holds a
# spinner GIF or a data: placeholder.
_LAZY_IMG_SRC_ATTRS = ("data-src", "data-lazy-src", "data-original")


def _resolve_page_urls(soup: BeautifulSoup, page_url: str | None) -> None:
    """
    Rewrite link and image URLs in *soup* to absolute URLs, in place.

    Cleaned text is read far from the page it came from, so a relative
    "/toetused/vorm.pdf" or "skeem.png" is a dead reference there. Relative
    URLs are resolved against the page's <base href> (itself resolved against
    *page_url*) or *page_url*. Lazy-loaded images get their real URL moved
    into src. javascript: links carry no destination and are unwrapped to
    their text. Without a usable base, relative URLs are left as they are:
    a relative link still says more than none.
    """
    base = page_url or ""
    base_tag = soup.find("base", href=True)
    if isinstance(base_tag, Tag) and isinstance(base_tag.get("href"), str):
        base = urljoin(base, base_tag["href"].strip())
    can_resolve = urlparse(base).scheme in ("http", "https")

    def resolve(value: str) -> str:
        value = value.strip()
        if not can_resolve or not value or value.lower().startswith(
            _NON_RESOLVABLE_URL_PREFIXES
        ):
            return value
        try:
            return urljoin(base, value)
        except ValueError:
            return value

    for img in soup.find_all("img"):
        if not isinstance(img, Tag):
            continue
        src = img.get("src")
        if not isinstance(src, str) or not src.strip() or src.startswith("data:"):
            for attr in _LAZY_IMG_SRC_ATTRS:
                lazy = img.get(attr)
                if isinstance(lazy, str) and lazy.strip():
                    img["src"] = lazy
                    break
        # trafilatura reads data-src ahead of src, so resolve those too.
        for attr in ("src", *_LAZY_IMG_SRC_ATTRS):
            if isinstance(img.get(attr), str):
                img[attr] = resolve(img[attr])

    for link in soup.find_all("a", href=True):
        if not isinstance(link, Tag):
            continue
        href = link["href"] if isinstance(link["href"], str) else ""
        if href.strip().lower().startswith("javascript:"):
            link.unwrap()
            continue
        link["href"] = resolve(href)


def _markdown_link_text(link: Tag) -> str:
    """Markdown for *link*, or just its text when it has nowhere to go."""
    text = " ".join(link.get_text(" ").split())
    href = link.get("href")
    href = href.strip() if isinstance(href, str) else ""
    if not href or href.startswith("#"):
        return text
    if not text:
        text = href
    return f"[{text}]({href.replace(' ', '%20')})"


def _inline_links_as_markdown(root: Tag) -> None:
    """
    Replace <img> and <a> in *root* with their Markdown spelled out as text.

    partition_html keeps element text only, so every link target and image
    would otherwise vanish from the BeautifulSoup fallback's output. Images
    go first so an image inside a link ends up as that link's text.
    """
    for img in root.find_all("img"):
        if not isinstance(img, Tag):
            continue
        src = img.get("src")
        src = src.strip() if isinstance(src, str) else ""
        if not src or src.startswith("data:"):
            continue
        alt = img.get("alt")
        alt = " ".join(alt.split()) if isinstance(alt, str) else ""
        img.replace_with(NavigableString(f"![{alt}]({src.replace(' ', '%20')})"))
    for link in root.find_all("a"):
        if isinstance(link, Tag):
            link.replace_with(NavigableString(_markdown_link_text(link)))


def _swap_tables_for_placeholders(soup: BeautifulSoup) -> tuple[list[str], list[str]]:
    """
    Replace every top-level <table> in *soup* with a paragraph placeholder.

    Returns (table_html, markers) as parallel lists. Nested tables are left
    alone — they travel inside their parent's captured HTML. Markers carry a
    per-call nonce so text that happens to look like a placeholder in the
    source page cannot collide with a real one.
    """
    nonce = uuid4().hex[:8]
    tables: list[str] = []
    markers: list[str] = []
    for table in soup.find_all("table"):
        if table.find_parent("table") is not None:
            continue
        marker = (
            f"{_TABLE_PLACEHOLDER_PREFIX}{nonce}X{len(tables)}"
            f"{_TABLE_PLACEHOLDER_SUFFIX}"
        )
        tables.append(str(table))
        markers.append(marker)
        marker_tag = soup.new_tag("p")
        marker_tag.string = marker
        table.replace_with(marker_tag)
    return tables, markers


def _restore_tables(
    text: str, tables: list[str], markers: list[str]
) -> tuple[str, list[str]]:
    """
    Substitute captured table HTML back in for its placeholder.

    Returns (text, missing) where *missing* holds the HTML of tables whose
    placeholder the extractor dropped — normally boilerplate tables pruned as
    out-of-scope, but worth logging so a broken round-trip is distinguishable
    from correct pruning, and see _dropped_main_content.
    """
    missing: list[str] = []
    for marker, table_html in zip(markers, tables, strict=True):
        # Tolerate a Markdown writer having backslash-escaped characters of
        # the marker on its way through the extractor.
        tolerant = r"\\?".join(map(re.escape, marker))
        patterns = (
            re.compile(rf"^{_MARKDOWN_LINE_PREFIX}{tolerant}[ \t]*$", re.MULTILINE),
            re.compile(tolerant),
        )
        replaced = 0
        for pattern in patterns:
            # A function replacement avoids re.sub treating backslashes and
            # \g<..> in the table HTML as escape sequences.
            text, count = pattern.subn(lambda _, repl=table_html: repl, text)
            replaced += count
        if not replaced:
            missing.append(table_html)
    return text, missing


# The "(url)" half of a Markdown link or image: not text a reader sees.
_MARKDOWN_LINK_TARGET_RE = re.compile(r"\]\([^)\s]*\)")


def _visible_text_len(markup: str) -> int:
    """
    Length of the text in *markup* once tags, Markdown link targets and
    whitespace runs go. Link targets are dropped so that a page full of
    long URLs does not look like it kept more content than it did.
    """
    text = _MARKDOWN_LINK_TARGET_RE.sub("]", _TAG_RE.sub(" ", markup))
    return len(" ".join(text.split()))


def _dropped_main_content(text: str, missing: list[str]) -> bool:
    """
    True when an extraction threw away tables carrying more text than it
    kept. That is not boilerplate pruning: the tables *were* the page's main
    content (a data page that is one big table plus a skip link), and the
    caller should try another extractor rather than return the leftovers.
    """
    dropped = sum(_visible_text_len(table) for table in missing)
    return dropped > _visible_text_len(text)


def _beautifulsoup_extract(html: str, url: str | None = None) -> str:
    """
    Multi-step fallback extractor that produces Markdown output.

    Steps:
      1. Strip noisy elements (header, footer, nav, script, style, aside, form)
         and resolve link/image URLs against *url* (see _resolve_page_urls).
      2. Swap tables out for placeholders so neither Unstructured's
         text_as_html (which drops colspan/rowspan and downgrades <th>) nor
         markdownify's pipe-table renderer can flatten them.
      3. Extract from <main>, else <body>, else the cleaned root (avoiding
         html/head wrapper noise), via partition_html with
         skip_headers_and_footers, falling back to markdownify when
         partition returns nothing or drops tables that outweigh what it
         kept. Move to the next candidate if a target yields no text.
         partition_html sees a copy with links and images already written
         out as Markdown, since it keeps element text only; markdownify
         renders them itself.
      4. Put the original table HTML back.
    """
    soup = _parse_page(html)
    _decode_cf_emails(soup)
    for tag in soup(["header", "footer", "nav", "script", "style", "aside", "form"]):
        tag.decompose()
    _resolve_page_urls(soup, url)

    tables, markers = _swap_tables_for_placeholders(soup)

    # Try <main>, then <body>, then the cleaned root. An empty <main> is
    # truthy in BeautifulSoup, so a page whose real content sits beside an
    # empty <main> would otherwise extract to nothing at all; falling through
    # on an empty result keeps that content instead of dropping the document.
    extracted, missing = "", tables
    for target in (soup.find("main"), soup.find("body"), soup):
        if target is None:
            continue
        linked = copy.copy(target)
        _inline_links_as_markdown(linked)
        partitioned = partition_html(
            text=str(linked),
            languages=settings.languages,
            skip_headers_and_footers=True,
        )
        extracted = ""
        if partitioned:
            extracted, missing = _restore_tables(
                _elements_to_markdown(partitioned), tables, markers
            )
            # partition_html can return a single stray element (a skip link)
            # for markup it fails to segment, losing the table placeholders
            # with everything else. markdownify keeps all text, so use it.
            if extracted.strip() and _dropped_main_content(extracted, missing):
                logger.info(
                    "[html] partition_html dropped the page's main table(s); "
                    "using markdownify instead"
                )
                extracted = ""
        if not extracted.strip():
            extracted, missing = _restore_tables(
                markdownify(str(target), heading_style="ATX"), tables, markers
            )
        if extracted.strip():
            break

    if missing:
        logger.info(
            f"[html] BeautifulSoup extraction dropped {len(missing)} of "
            f"{len(tables)} table(s) as out-of-scope content"
        )
    return extracted


# ---------------------------------------------------------------------------
# HTML pre-processing shared by the deterministic extractors
# ---------------------------------------------------------------------------

# Inline formatting tags unwrapped before trafilatura; their text is kept.
# Bold is not among them: sites such as politsei.ee and tervisekassa.ee use
# bold paragraphs as section headings.
_INLINE_FORMATTING_TAGS = ["em", "i", "u", "span", "font"]

# Inline tags kept through trafilatura. Inside list items it trims the
# whitespace around them ("<strong>Call:</strong> <a>14410</a> around" became
# "**Call:**[14410](...)around"), so the spaces at their edges are swapped for
# a private-use character it leaves alone, and turned back after markdownify.
# The same character after each <br> and block keeps them apart.
_KEPT_INLINE_TAGS = ["strong", "b", "a"]
_SPACE_MARK = "\ue000"
_BLOCK_TAGS = ["p", "li", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6"]

# Cloudflare "email protection" replaces addresses with /cdn-cgi/l/email-protection#<hex>
# links and data-cfemail spans whose visible text is "[email protected]".
_CF_EMAIL_HREF_RE = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]+)")

# A Markdown link directly followed by a word: the writer dropped the space.
_LINK_GLUED_TO_WORD_RE = re.compile(r"(\]\([^)\s]*\))(?=[^\W_])")


def _decode_cf_email(encoded: str) -> str | None:
    """Decode a Cloudflare-obfuscated address: first byte is the XOR key."""
    try:
        key = int(encoded[:2], 16)
        return "".join(
            chr(int(encoded[i : i + 2], 16) ^ key) for i in range(2, len(encoded), 2)
        )
    except ValueError:
        return None


def _decode_cf_emails(soup: BeautifulSoup) -> None:
    """Replace Cloudflare-obfuscated email links and spans with the real address."""
    for span in soup.select("[data-cfemail]"):
        email = _decode_cf_email(span.get("data-cfemail", ""))
        if email:
            span.replace_with(email)
    for a in soup.find_all("a", href=_CF_EMAIL_HREF_RE):
        email = _decode_cf_email(_CF_EMAIL_HREF_RE.search(a["href"]).group(1))
        if email:
            a["href"] = f"mailto:{email}"
            a.string = email


def _unwrap_layout_tables(soup: BeautifulSoup) -> None:
    """
    Turn single-column tables into plain blocks.

    CMS editors use a one-cell table as a framed box (e.g. a contact panel on
    tallinn.ee). Kept as a table, it is one unreadable row; its cells are
    really paragraphs.
    """
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows or any(len(r.find_all(["td", "th"], recursive=False)) > 1 for r in rows):
            continue
        box = soup.new_tag("div")
        for cell in table.find_all(["td", "th"]):
            if cell.find_parent("table") is not table:
                continue
            block = soup.new_tag("div")
            for child in list(cell.contents):
                block.append(child.extract())
            box.append(block)
        table.replace_with(box)


def _prepare_html(html: str, url: str | None = None) -> BeautifulSoup:
    """Parse *html* and apply the clean-ups both deterministic extractors need."""
    soup = _parse_page(html)
    _decode_cf_emails(soup)
    _resolve_page_urls(soup, url)
    _unwrap_layout_tables(soup)
    _move_edge_spaces_out(soup)
    # Bold adds nothing inside a heading, and trafilatura drops an <h4> whose
    # only content is <strong>, gluing the text onto the list before it.
    for tag in soup.select("h1 strong, h1 b, h2 strong, h2 b, h3 strong, h3 b, "
                           "h4 strong, h4 b, h5 strong, h5 b, h6 strong, h6 b"):
        tag.unwrap()
    return soup


def _page_title(soup: BeautifulSoup) -> str:
    h1 = soup.find("h1")
    return h1.get_text(" ", strip=True) if h1 else ""


_DATE_LINE_RE = re.compile(r"\b\d{1,2}\.\s?\d{1,2}\.\s?\d{4}\b")
_LEAD_MIN_CHARS = 60


def _page_header(soup: BeautifulSoup) -> tuple[str, str, str]:
    """
    The page's title, publication-date line and lead paragraph, as Markdown.

    Article templates put the date beside the <h1> and the lead in a
    separate block (Bootstrap ``.lead``); trafilatura drops both with the
    title, e.g. on the shared state Drupal template (pta.agri.ee, ria.ee,
    ttja.ee and nine other agencies) where 196 of 337 news pages lost
    their lead.
    """
    h1 = soup.find("h1")
    if h1 is None:
        return "", "", ""
    title = h1.get_text(" ", strip=True)
    date = ""
    for sib in h1.find_next_siblings(limit=3):
        text = sib.get_text(" ", strip=True)
        if text and len(text) <= 40 and _DATE_LINE_RE.search(text):
            date = text
            break
    lead = ""
    el = h1.find_next(class_="lead")
    if el is not None and el.find_parent(["nav", "footer", "aside"]) is None:
        text = _html_to_markdown(str(el))
        if len(text) >= _LEAD_MIN_CHARS:
            lead = text
    return title, date, lead


def _ensure_page_title(title: str, extracted: str) -> str:
    """
    Prepend the page's <h1> as a Markdown heading when the extract lacks it.

    trafilatura treats the <h1> as metadata and leaves it out of the body on
    most Drupal/WordPress templates (id.ee, emta.ee).
    """
    if not title or _normalize_for_match(title) in _normalize_for_match(extracted):
        return extracted
    return f"# {title}\n\n{extracted}"


def _ensure_page_header(header: tuple[str, str, str], extracted: str) -> str:
    """Add the title, date line and lead (see ``_page_header``) the extract lacks."""
    title, date, lead = header
    norm = _normalize_for_match(extracted)
    extra = [x for x in (date, lead) if x and _normalize_for_match(x)[:80] not in norm]
    out = _ensure_page_title(title, extracted)
    if not extra:
        return out
    block = "\n\n".join(extra)
    if title and out.startswith(f"# {title}\n\n"):
        head, _, rest = out.partition("\n\n")
        return f"{head}\n\n{block}\n\n{rest}"
    return f"{block}\n\n{out}"


_WORD_RE = re.compile(r"[\W_]+")


def _normalize_for_match(text: str) -> str:
    """Lower-case and collapse punctuation/whitespace so Markdown and HTML text compare."""
    return _WORD_RE.sub(" ", text).lower().strip()


def _move_edge_spaces_out(soup: BeautifulSoup) -> None:
    """Move whitespace just inside bold and links ("<strong>free&nbsp;</strong>x")
    outside the tag; markdownify would otherwise glue "**free**x"."""
    for tag in soup.find_all(_KEPT_INLINE_TAGS):
        texts = [t for t in tag.find_all(string=True) if type(t) is NavigableString]
        if texts and texts[0][:1].isspace():
            texts[0].replace_with(NavigableString(texts[0].lstrip()))
            tag.insert_before(NavigableString(" "))
        texts = [t for t in tag.find_all(string=True) if type(t) is NavigableString]
        if texts and texts[-1][-1:].isspace():
            texts[-1].replace_with(NavigableString(texts[-1].rstrip()))
            tag.insert_after(NavigableString(" "))


def _protect_inline_spaces(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(_KEPT_INLINE_TAGS):
        before, after = tag.previous_sibling, tag.next_sibling
        if type(before) is NavigableString and before[-1:].isspace():
            before.replace_with(NavigableString(before.rstrip() + _SPACE_MARK))
        if type(after) is NavigableString and after[:1].isspace():
            after.replace_with(NavigableString(_SPACE_MARK + after.lstrip()))
    # trafilatura drops a <br> between two inline tags ("</a><br><strong>"),
    # and flattens paragraphs inside accordion <dd>s and some lists, gluing
    # "16.00</p><p>Reception" into "16.00Reception".
    for br in soup.find_all("br"):
        br.insert_after(NavigableString(_SPACE_MARK))
    for block in soup.find_all(_BLOCK_TAGS):
        block.append(NavigableString(_SPACE_MARK))


def _restore_inline_spaces(md: str) -> str:
    md = re.sub(rf"^(\s*){_SPACE_MARK}+[ \t]*", r"\1", md, flags=re.MULTILINE)
    md = re.sub(rf"[ \t]*{_SPACE_MARK}+[ \t]*", " ", md)
    md = re.sub(r"[ \t]+\n", "\n", md)
    # A heading whose only text was a <button> (accordion titles) is empty.
    md = re.sub(r"^#{1,6}[ \t]*$", "", md, flags=re.MULTILINE)
    return normalize_newlines(md).strip()


_GRAPHIC_TAG_RE = re.compile(r"<graphic\b")

# Not <li>: moving a list item's icon out leaves a <p> inside the list,
# and trafilatura then drops the item text (Moodle file trees).
_TEXT_BLOCK_TAGS = ["p", "dd", "dt", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"]


def _hoist_inline_images(soup: BeautifulSoup) -> None:
    """
    Move each image that shares a text block with text into its own <p>
    just before that block.

    With include_images, trafilatura keeps such an image but drops the rest
    of the paragraph's text (integratsioon.ee: a partner logo at the start
    of a paragraph cost the whole paragraph). An image wrapped in a link
    with no text of its own moves together with the link.
    """
    for img in soup.find_all("img"):
        if not isinstance(img, Tag) or img.parent is None:
            continue
        block = img.find_parent(_TEXT_BLOCK_TAGS)
        if block is None or not block.get_text(strip=True):
            continue
        moved: Tag = img
        link = img.find_parent("a")
        if link is not None and block in link.parents and not link.get_text(strip=True):
            moved = link
        holder = soup.new_tag("p")
        block.insert_before(holder)
        holder.append(moved.extract())


def _html_to_markdown(html: str) -> str:
    md = markdownify(html, heading_style="ATX")
    md = _LINK_GLUED_TO_WORD_RE.sub(r"\1 ", md)
    md = re.sub(r"[ \t]+\n", "\n", md)
    # A heading whose only text was a <button> (accordion titles) is empty.
    md = re.sub(r"^#{1,6}[ \t]*$", "", md, flags=re.MULTILINE)
    return normalize_newlines(md).strip()


def _trafilatura_extract(html: str, url: str | None = None) -> str | None:
    """
    Extract main content as Markdown, preserving tables as raw HTML.

    Two-pass strategy: BeautifulSoup replaces each <table> with a plain-text
    placeholder before trafilatura runs; the original table HTML is then
    substituted back into the output. This avoids trafilatura's lossy
    Markdown table renderer (which cannot represent colspan/rowspan or
    multi-line cells) while keeping trafilatura's strong prose extraction.

    trafilatura returns HTML and markdownify writes the Markdown: trafilatura's
    own Markdown writer ran list items together and dropped spaces around
    links. Default precision, not favor_precision: on tallinn.ee
    favor_precision dropped whole tab/accordion bodies without removing more
    noise. Links and images are kept, with URLs made absolute beforehand
    (see _prepare_html): a cleaned document with a dead or missing reference
    is worse than one carrying an extra URL.
    """
    soup = _prepare_html(html, url)
    _drop_page_tools(soup)
    header = _page_header(soup)
    for tag in soup.find_all(_INLINE_FORMATTING_TAGS):
        tag.unwrap()
    tables, markers = _swap_tables_for_placeholders(soup)
    _hoist_inline_images(soup)
    _protect_inline_spaces(soup)

    result = trafilatura.extract(
        str(soup),
        url=url,
        output_format="html",
        include_comments=False,
        include_tables=False,
        include_links=True,
        include_images=True,
        include_formatting=True,
    )
    if not result:
        return None
    # trafilatura's HTML output writes images as <graphic>, which markdownify
    # does not know and would drop.
    result = _GRAPHIC_TAG_RE.sub("<img", result)
    result = _restore_inline_spaces(_html_to_markdown(result))

    result, missing = _restore_tables(result, tables, markers)
    if missing and _dropped_main_content(result, missing):
        # trafilatura judged the placeholder paragraph to be noise on a page
        # that is mostly table; returning the leftover (often just a skip
        # link) would hide the failure from clean_html's fallback.
        logger.warning(
            f"[html] trafilatura dropped {len(missing)} table(s) carrying more "
            "text than it kept; treating extraction as failed"
        )
        return None
    if missing:
        logger.info(
            f"[html] trafilatura dropped {len(missing)} of {len(tables)} table(s) "
            "as out-of-scope content"
        )
    return _ensure_page_header(header, result) if result else None


# ---------------------------------------------------------------------------
# <main>-region extraction for pages trafilatura gets wrong
# ---------------------------------------------------------------------------

# Elements inside <main> that are page furniture, not content.
_MAIN_DROP_TAGS = ["script", "style", "noscript", "template", "form", "nav",
                   "button", "svg", "iframe"]
_MAIN_DROP_CLASS_RE = re.compile(
    r"(^|[-_])(breadcrumbs?|share|social-share|feedback|visually-hidden|skip-to-content)([-_]|$)"
)
# Teaser lists of other articles appended below the page body (PRIA:
# "Viimased uudised" = Drupal view display "news_bottom").
_TEASER_CLASS_RE = re.compile(r"^view-display-id-\w*(bottom|related)$")
_PRINT_LINK_RE = re.compile(r"^(prindi|print|trüki)$", re.IGNORECASE)

# Gate thresholds, fitted on the 5-agency benchmark (id.ee, EMTA, PPA,
# Tervisekassa, tallinn.ee; 500 pages, gpt-5 usability labels).
_MAIN_MIN_BLOCK_CHARS = 60
_MAIN_COVERAGE_MIN = 0.8
_MAIN_OUTSIDE_MAX = 0.3
_MAIN_SIZE_RATIO_MIN = 0.36


def _main_region(soup: BeautifulSoup) -> Tag | None:
    main = soup.find("main")
    return main if isinstance(main, Tag) and main.get_text(strip=True) else None


def _strip_main_furniture(main: Tag) -> None:
    for tag in main.find_all(_MAIN_DROP_TAGS):
        tag.decompose()
    for tag in main.find_all(True):
        if tag.decomposed:
            continue
        if any(_MAIN_DROP_CLASS_RE.search(c) for c in tag.get("class") or []):
            tag.decompose()


def _drop_page_tools(root: Tag) -> None:
    """
    Drop page tools and teasers that some templates put inside the content
    area (PRIA): the accessibility-settings link, script-driven "Print" links
    (href="#") next to the dates, and the "latest news" teaser list below the
    article. Runs before _page_header so the tools do not end up in the date
    line, and on both extract paths.
    """
    for tag in root.find_all(True):
        if tag.decomposed:
            continue
        if any(_TEASER_CLASS_RE.match(c) for c in tag.get("class") or []):
            tag.decompose()
        elif tag.name == "a" and (
            "accessibility" in (tag.get("class") or [])
            or (tag.get("href") == "#" and _PRINT_LINK_RE.match(tag.get_text(strip=True)))
        ):
            parent = tag.parent
            tag.decompose()
            if parent is not None and parent.name == "li" and not parent.get_text(strip=True):
                parent.decompose()


def _drop_site_footer(main: Tag) -> None:
    """
    Drop a site footer that the template puts inside <main> (the shared state
    Drupal template: address, registry code, newsletter, cookie links). An
    article's own <footer> (author, source) stays. Only the <main> extract
    does this: the gate still counts footer text as missed content, which is
    what makes it pick <main> on event pages whose venue and times
    trafilatura drops.
    """
    for tag in main.find_all("footer"):
        if not tag.decomposed and tag.find_parent("article") is None:
            tag.decompose()


def _main_region_extract(html: str, url: str | None = None) -> str | None:
    """
    Convert the page's <main> element to Markdown, minus page furniture.

    Used when trafilatura's boilerplate heuristics misfire: link-hub pages,
    whose whole content is a link list, make it fall back to dumping the site
    menus; sections whose CSS class mentions "sidebar" are dropped outright.
    """
    soup = _prepare_html(html, url)
    main = _main_region(soup)
    if main is None:
        return None
    _drop_page_tools(main)
    header = _page_header(main)
    _strip_main_furniture(main)
    _drop_site_footer(main)
    for tag in main.find_all(["span", "font"]):
        tag.unwrap()
    # Swapped across the whole soup (new_tag lives there); only <main> is rendered.
    tables, markers = _swap_tables_for_placeholders(soup)
    result = _html_to_markdown(str(main))
    result, _ = _restore_tables(result, tables, markers)
    return _ensure_page_header(header, result) if result.strip() else None


def _main_text_blocks(main: Tag) -> list[str]:
    """Normalised text of the leaf blocks in *main* long enough to be content."""
    blocks = []
    for el in main.find_all(["p", "li", "td", "dd"]):
        if el.find(["p", "li", "table"]):
            continue
        text = el.get_text(" ", strip=True)
        if len(text) >= _MAIN_MIN_BLOCK_CHARS:
            blocks.append(_normalize_for_match(text))
    return blocks


def _prefer_main_region(html: str, extracted: str) -> bool:
    """
    Decide whether trafilatura's *extracted* text should be replaced by the
    <main>-region extract. True when any of these holds:

      - coverage: trafilatura kept under 80% (by length) of the content
        blocks inside <main> -- it dropped real sections;
      - outside: over 30% of its lines are not in <main> -- it dumped the
        site menus/footer instead of the page;
      - size: its text is under 36% of <main>'s -- typically a link hub
        reduced to its news teasers.
    """
    soup = _prepare_html(html)
    main = _main_region(soup)
    if main is None:
        return False
    _strip_main_furniture(main)
    main_norm = _normalize_for_match(main.get_text(" "))
    ext_text = re.sub(r"\]\([^)]*\)", "]", extracted)
    ext_norm = _normalize_for_match(ext_text)

    blocks = _main_text_blocks(main)
    total = sum(len(b) for b in blocks)
    if total:
        missing = sum(len(b) for b in blocks if b[:60] not in ext_norm)
        if 1 - missing / total < _MAIN_COVERAGE_MIN:
            return True

    lines = [_normalize_for_match(x) for x in ext_text.split("\n")]
    lines = [x for x in lines if len(x) > 30]
    if lines and sum(x[:50] not in main_norm for x in lines) / len(lines) > _MAIN_OUTSIDE_MAX:
        return True

    return len(ext_norm) < _MAIN_SIZE_RATIO_MIN * len(main_norm)


def _deterministic_extract(html: str, url: str | None = None) -> str | None:
    """trafilatura, swapped for the <main>-region extract when the gate says so."""
    extracted = _trafilatura_extract(html, url=url)
    if extracted and not _prefer_main_region(html, extracted):
        return extracted
    main_extract = _main_region_extract(html, url)
    if main_extract:
        logger.info(f"[html] using <main>-region extract for {url}")
        return main_extract
    return extracted


# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

# Elements that never carry document content -- safe to drop whole before
# handing HTML to the LLM. Trims 60-99% of tokens on typical Estonian public-
# sector CMS pages (mostly framework bundles, inline SVG icons, base64
# images) without touching real text.
_LLM_HTML_DROP_TAGS: set[str] = {
    "script", "style", "noscript", "template",
    "svg", "iframe", "canvas",
    "meta", "link", "base",
}

# Per-tag attribute allow-list. Everything not listed is removed.
# Landmark/nav tags (<header>, <footer>, <nav>, <aside>, <form>) are
# DELIBERATELY kept -- stripping them would collapse the LLM re-extract's
# advantage over the deterministic BS extractor, which does drop them.
_LLM_HTML_KEEP_ATTRS: dict[str, set[str]] = {
    "a":        {"href", "title"},
    "img":      {"src", "alt", "title"},
    "th":       {"colspan", "rowspan", "scope"},
    "td":       {"colspan", "rowspan"},
    "col":      {"span"},
    "colgroup": {"span"},
}
_LLM_HTML_ALWAYS_KEEP_ATTRS: set[str] = {"id"}

# data:image/png;base64,... blobs can be tens of KB each. Anything past this
# length is replaced with a stub token so the LLM still sees the reference
# without paying to tokenise the payload.
_LLM_DATA_URI_MAX_LEN = 128

_LLM_WHITESPACE_RUN_RE = re.compile(r"[ \t]+")
_LLM_TRIPLE_NEWLINE_RE = re.compile(r"\n{3,}")

# Approximate input-token ceiling for a single re-extract call. Post-strip
# pages this large are exceedingly rare; when they occur the caller falls
# back to BeautifulSoup, which is the same graceful path used for any other
# empty _llm_extract return. Ceiling sits well below gpt-5-mini's context
# window so there is headroom for the system prompt and TPM burst.
_LLM_INPUT_TOKEN_CEILING = 200_000

# Rough chars-to-tokens factor for size-gating. Fit against tiktoken on the
# benchmark corpus; within ~15% of the true count on typical HTML. Kept as
# a cheap heuristic so tiktoken is not added as a runtime dependency.
_LLM_TOKENS_PER_CHAR = 0.28


def _estimate_tokens(text: str) -> int:
    """Cheap token-count estimate for the input size-gate."""
    return int(len(text) * _LLM_TOKENS_PER_CHAR)


def _prestrip_html_for_llm(html: str) -> str:
    """
    Deterministic cleanup applied to raw HTML before it is sent to the LLM
    re-extractor. Strips non-content elements, framework-attribute noise and
    base64 blobs; preserves every element and text run that could plausibly
    hold document content -- including landmark tags a BS-style noise strip
    would drop, since letting the LLM see them is the whole point of the
    re-extract path.
    """
    soup = BeautifulSoup(html, "lxml")
    _decode_cf_emails(soup)

    for tag_name in _LLM_HTML_DROP_TAGS:
        for tag in soup.find_all(tag_name):
            tag.decompose()

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for tag in soup.find_all(True):
        for attr in ("src", "href", "srcset"):
            val = tag.get(attr)
            if (
                isinstance(val, str)
                and val.startswith("data:")
                and len(val) > _LLM_DATA_URI_MAX_LEN
            ):
                tag[attr] = "[data-uri]"
        keep = _LLM_HTML_KEEP_ATTRS.get(tag.name, set()) | _LLM_HTML_ALWAYS_KEEP_ATTRS
        for attr in list(tag.attrs.keys()):
            if attr not in keep:
                del tag.attrs[attr]

    out = str(soup)
    out = _LLM_WHITESPACE_RUN_RE.sub(" ", out)
    out = _LLM_TRIPLE_NEWLINE_RE.sub("\n\n", out)
    return out


# Rate-limit retry configuration. Applied to both _llm_evaluate and
# _llm_extract; a 429 on either aborts the quality-control path, so we would
# rather sleep and retry than silently degrade to BS on a transient burst.
_LLM_MAX_ATTEMPTS = 3
_LLM_RETRY_BASE_DELAY_S = 2.0


def _call_with_llm_retry(fn, *args, **kwargs):
    """
    Invoke *fn* with exponential-backoff retry on Azure/OpenAI 429 responses.

    RateLimitError is transient; other exceptions propagate to the caller,
    which already logs them and returns a safe empty value.
    """
    for attempt in range(_LLM_MAX_ATTEMPTS):
        try:
            return fn(*args, **kwargs)
        except RateLimitError as exc:
            if attempt == _LLM_MAX_ATTEMPTS - 1:
                logger.warning(
                    f"[llm] rate-limited after {_LLM_MAX_ATTEMPTS} attempts; "
                    f"giving up: {exc}"
                )
                raise
            delay = _LLM_RETRY_BASE_DELAY_S * (2 ** attempt)
            logger.info(
                f"[llm] rate-limited (attempt {attempt + 1}/{_LLM_MAX_ATTEMPTS}); "
                f"sleeping {delay:.1f}s before retry"
            )
            time.sleep(delay)


_EVAL_SYSTEM = textwrap.dedent("""
    You are a quality-evaluation assistant for web-page text extraction.
    You will receive a Markdown-formatted extraction of a web page's main body.
    Evaluate it on the following criteria:
      1. Readability  - is the text coherent and human-readable?
      2. Completeness - does it appear to contain the full main content
         without obvious truncation or missing sections?
      3. Cleanliness  - is it free from navigation menus, cookie banners,
         footer boilerplate, and other noise?
      4. Structure    - are headings, lists, and paragraphs logically preserved?

    Tables may appear as raw HTML (<table>, <tr>, <td>, colspan, rowspan).
    This is expected and should not count as "noise" or against cleanliness.

    Reply with ONLY a JSON object in this exact shape (no markdown fences):
    {"pass": true, "reason": "<one-sentence explanation>", "category": null}
    or
    {"pass": false, "reason": "<one-sentence explanation>", "category": "<category>"}
""").strip()

_EXTRACT_SYSTEM = textwrap.dedent("""
    You are an expert web-page content extractor.
    You will receive raw HTML of a web page.
    Extract ONLY the main body content (article text, tables, documentation),
    including the page title (<h1>), the lead/intro paragraph, the publication
    date if shown, and the content of tabs and accordions.
    Ignore navigation, sidebars, footers, cookie notices, ads, share/feedback
    widgets, and teasers or cards linking to other articles.

    Copy the text VERBATIM in the page's own language: never summarise,
    paraphrase, translate or shorten it, and never add labels, notes or text
    that is not on the page.

    Return clean Markdown for prose (headings, lists, bold/italic where the
    page has them). Do not add any commentary of your own.

    Links and images:
    - Keep every link in the main content as a Markdown link [text](url)
      and every image as ![alt](url).
    - Copy URLs exactly as they appear in the href/src attribute; never
      shorten, guess or invent one.

    Tables:
    - Every table in the page has been replaced by a placeholder token of
      the form CKBTABLEPLACEHOLDER...ENDCKBTABLE. The original table is put
      back in place of the token after you answer.
    - Copy each token that belongs to the main content exactly as it
      appears, on a line of its own, where the table sits in the content.
      Omit tokens that sit in navigation, footers or other boilerplate.
    - Never write a table yourself — no Markdown pipe tables and no HTML
      tables.
""").strip()

_ISSUE_CATEGORIES = frozenset(
    {"nav", "cookie", "footer", "sidebar", "truncated", "structure", "other"}
)


@dataclass
class LLMEvaluation:
    """
    Outcome of _llm_evaluate. verdict is "pass", "fail", or "error" -- the
    latter when the API call or response parsing failed, so a real FAIL can be
    told apart from an outage. Callers treat "error" like "fail".
    """

    verdict: str
    reason: str
    category: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"


@dataclass
class LLMExtraction:
    """
    Outcome of _llm_extract. status is "success", "empty", or "error".

    error carries the message of a genuine failure (API error, truncated or
    table-dropping answer), so it can be reported. It stays None when the
    call was skipped on purpose (oversized input), which is not a failure.
    """

    status: str
    content: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None


@dataclass
class CleaningReport:
    """
    What happened while cleaning one file; persisted to
    monitoring.cleaning_report by _send_cleaning_report.
    """

    extraction_method: str
    quality_control: str | None = None
    evaluated_method: str | None = None
    llm_model: str | None = None
    evaluation: LLMEvaluation | None = None
    extraction: LLMExtraction | None = None
    # Deterministic text replaced by the LLM re-extraction (comprehensive mode);
    # uploaded alongside the report so both versions can be compared later.
    deterministic_text: str | None = None
    # Errors the cleaning recovered from (e.g. an LLM outage answered by a
    # BeautifulSoup fallback). The file is still cleaned, but each of these is
    # logged at ERROR and must also reach the run's error report.
    errors: list[str] = field(default_factory=list)


def _usage_tokens(response: object) -> tuple[int | None, int | None]:
    """Return (prompt_tokens, completion_tokens) from a completion, if reported."""
    usage = getattr(response, "usage", None)
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    return (
        prompt if isinstance(prompt, int) else None,
        completion if isinstance(completion, int) else None,
    )


def _llm_evaluate(
    client: AzureOpenAI, deployment: str, extracted_markdown: str
) -> LLMEvaluation:
    """
    Ask the LLM to evaluate the quality of an extraction.
    On any API or parse error returns verdict "error" so the caller can fall
    back gracefully without crashing.
    """
    try:
        response = _call_with_llm_retry(
            client.chat.completions.create,
            model=deployment,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": _EVAL_SYSTEM},
                {
                    "role": "user",
                    "content": f"# Extraction to evaluate\n\n{extracted_markdown}",
                },
            ],
        )
        raw = response.choices[0].message.content or "{}"
    except APIError as e:
        return LLMEvaluation("error", f"LLM API error during evaluation: {e}")
    except Exception as e:
        return LLMEvaluation("error", f"Unexpected error during LLM evaluation: {e}")

    prompt_tokens, completion_tokens = _usage_tokens(response)

    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        return LLMEvaluation(
            "error",
            f"LLM returned non-JSON: {raw[:120]}",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    if not isinstance(result, dict) or "pass" not in result:
        return LLMEvaluation(
            "error",
            f"LLM returned unexpected JSON: {raw[:120]}",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    passed = bool(result["pass"])
    category = None
    if not passed:
        # Unknown or missing categories are kept as "other" rather than
        # failing the evaluation -- the verdict is what drives cleaning.
        category = str(result.get("category") or "").strip().lower()
        if category not in _ISSUE_CATEGORIES:
            category = "other"
    return LLMEvaluation(
        "pass" if passed else "fail",
        str(result.get("reason") or "no reason given"),
        category=category,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


def _llm_extract(
    client: AzureOpenAI, deployment: str, html: str, url: str | None = None
) -> LLMExtraction:
    """
    Ask the LLM to re-extract the main content from raw HTML.

    Pre-strips the HTML deterministically (scripts, styles, base64 blobs,
    attribute noise) before the call -- typical CMS pages drop 60-99% of
    their token count without losing any content, which both cuts cost and
    keeps huge pages from tripping the model's context window. If the
    stripped HTML is still oversized, skips the LLM call and returns an
    "error" extraction so the caller falls back to BeautifulSoup.

    Link and image URLs are made absolute first (see _resolve_page_urls) so
    the model copies usable URLs rather than page-relative ones.

    Tables are swapped for placeholders before the HTML is stripped and sent,
    and the original HTML is restored afterwards, the same two-pass strategy
    as _trafilatura_extract: left to itself the model rewrites tables as
    Markdown pipe tables and garbles colspan/rowspan headers.

    Returns an LLMExtraction with the extracted Markdown, or with empty
    content on any error, truncation, oversized input or an answer that
    dropped the page's main table(s), so the caller can fall back gracefully.
    """
    soup = _parse_page(html)
    _resolve_page_urls(soup, url)
    tables, markers = _swap_tables_for_placeholders(soup)
    stripped = _prestrip_html_for_llm(str(soup))
    approx_tokens = _estimate_tokens(stripped)
    if approx_tokens > _LLM_INPUT_TOKEN_CEILING:
        logger.warning(
            f"[html] pre-stripped HTML ~{approx_tokens} tokens exceeds "
            f"ceiling {_LLM_INPUT_TOKEN_CEILING}; skipping LLM re-extract "
            "(caller will fall back to BeautifulSoup)"
        )
        return LLMExtraction("error")

    try:
        response = _call_with_llm_retry(
            client.chat.completions.create,
            model=deployment,
            messages=[
                {"role": "system", "content": _EXTRACT_SYSTEM},
                {"role": "user", "content": stripped},
            ],
        )
        choice = response.choices[0]
        # A response cut off at the output limit usually breaks mid-table,
        # leaving unbalanced HTML. Treat it as a failure so the caller falls
        # back rather than writing malformed markup to cleaned.txt.
        if choice.finish_reason == "length":
            message = "LLM re-extraction hit the output token limit and was truncated"
            logger.error(message)
            return LLMExtraction("error", error=message)
        content = (choice.message.content or "").strip()
    except APIError as e:
        message = f"LLM API error during re-extraction: {e}"
        logger.error(message)
        return LLMExtraction("error", error=message)
    except Exception as e:
        message = f"Unexpected error during LLM re-extraction: {e}"
        logger.error(message)
        return LLMExtraction("error", error=message)

    prompt_tokens, completion_tokens = _usage_tokens(response)
    if content:
        content, missing = _restore_tables(content, tables, markers)
        if missing and _dropped_main_content(content, missing):
            message = (
                f"LLM re-extraction dropped {len(missing)} table(s) carrying more "
                "text than it kept; treating it as failed"
            )
            logger.error(message)
            return LLMExtraction(
                "error",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                error=message,
            )
    return LLMExtraction(
        "success" if content else "empty",
        content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


# ---------------------------------------------------------------------------
# HTML cleaning
# ---------------------------------------------------------------------------


def clean_html(
    entity: EntityToClean, client: AzureOpenAI | None, deployment: str | None
) -> tuple[str, CleaningReport]:
    """
    Three modes controlled by entity.use_llm and entity.use_llm_correction:

    use_llm=False (default):
        trafilatura -> on empty/error fall back to BeautifulSoup.

    use_llm=True, use_llm_correction=False:
        trafilatura (or BeautifulSoup if trafilatura is empty) ->
        LLM evaluation -> if PASS return extraction, if FAIL fall back
        to BeautifulSoup.

    use_llm=True, use_llm_correction=True:
        trafilatura (or BeautifulSoup if trafilatura is empty) ->
        LLM evaluation -> if PASS return extraction, if FAIL send raw
        HTML to LLM for full re-extraction -> if LLM re-extraction is
        empty fall back to BeautifulSoup.

    Note: use_llm_correction=True has no effect when use_llm=False.

    Returns the cleaned text and a CleaningReport describing which path
    produced it.
    """
    with entity.file_path.open("r", encoding="utf-8", errors="replace") as f:
        html = f.read()

    # Guard: warn if correction is requested without evaluation being enabled.
    if entity.use_llm_correction and not entity.use_llm:
        logger.warning(
            f"[html] use_llm_correction=True but use_llm=False for {entity.url}; "
            "correction will be ignored -- set use_llm=True to enable it."
        )

    # No LLM path
    if not entity.use_llm:
        extracted = _deterministic_extract(html, url=entity.url)
        if extracted:
            logger.info(f"[html] deterministic extraction succeeded for {entity.url}")
            return extracted, CleaningReport(extraction_method="trafilatura")
        logger.warning(
            f"[html] trafilatura empty, falling back to BeautifulSoup for {entity.url}"
        )
        return _beautifulsoup_extract(html, url=entity.url), CleaningReport(
            extraction_method="beautifulsoup"
        )

    # LLM paths — entity.use_llm is True here, so the caller must have provided
    # an Azure OpenAI client + deployment; assert to narrow the optional types.
    assert client is not None and deployment is not None, (
        "use_llm=True requires Azure OpenAI client and deployment"
    )

    report = CleaningReport(
        extraction_method="trafilatura",
        quality_control="comprehensive" if entity.use_llm_correction else "basic",
        evaluated_method="trafilatura",
        llm_model=deployment,
    )

    extracted = _deterministic_extract(html, url=entity.url)
    if not extracted:
        logger.warning(
            f"[html] deterministic extraction empty for {entity.url}; using BeautifulSoup before LLM eval"
        )
        extracted = _beautifulsoup_extract(html, url=entity.url)
        report.evaluated_method = report.extraction_method = "beautifulsoup"

    logger.info(f"[html] running LLM evaluation for {entity.url}")
    evaluation = _llm_evaluate(client, deployment, extracted)
    report.evaluation = evaluation
    if evaluation.verdict == "error":
        # The evaluation itself failed (API outage, bad response) -- unlike a
        # FAIL verdict, this is an error to surface, not a quality judgement.
        logger.error(
            f"[html] LLM evaluation ERROR for {entity.url}: {evaluation.reason}"
        )
        report.errors.append(evaluation.reason)
    else:
        logger.info(
            f"[html] LLM evaluation {evaluation.verdict.upper()} for {entity.url}: "
            f"{evaluation.reason}"
        )

    if evaluation.passed:
        return extracted, report

    if not entity.use_llm_correction:
        logger.warning(
            f"[html] LLM eval failed, falling back to BeautifulSoup for {entity.url}"
        )
        report.extraction_method = "beautifulsoup"
        return _beautifulsoup_extract(html, url=entity.url), report

    logger.info(f"[html] LLM correction: re-extracting from raw HTML for {entity.url}")
    extraction = _llm_extract(client, deployment, html, url=entity.url)
    report.extraction = extraction
    if extraction.error:
        report.errors.append(extraction.error)
    if extraction.content:
        report.extraction_method = "llm"
        report.deterministic_text = extracted
        return extraction.content, report

    logger.warning(
        f"[html] LLM re-extraction empty; falling back to BeautifulSoup for {entity.url}"
    )
    report.extraction_method = "beautifulsoup"
    return _beautifulsoup_extract(html, url=entity.url), report


# ---------------------------------------------------------------------------
# Non-HTML cleaning
# ---------------------------------------------------------------------------


def clean_pdf(entity: EntityToClean) -> str:
    """
    Use pymupdf4llm for PDF-to-Markdown conversion.
    Handles multi-column layouts, tables, headings, and hyperlinks automatically.
    Images are intentionally skipped here — they are extracted separately by
    extract_images_from_pdf() and uploaded as individual files.
    """
    return pymupdf4llm.to_markdown(entity.file_path.as_posix(), show_progress=False)


def _docx_row_is_header(tr: Any) -> bool:
    """True when a row carries <w:tblHeader> (and is not explicitly off)."""
    from docx.oxml.ns import qn  # python-docx

    tr_props = tr.trPr
    if tr_props is None:
        return False
    flag = tr_props.find(qn("w:tblHeader"))
    if flag is None:
        return False
    return flag.get(qn("w:val")) not in ("0", "false", "off")


def _docx_cell_html(tc: Any, parent: Any) -> str:
    """
    Render one <w:tc>'s contents, keeping nested tables as nested HTML.

    A cell's children are paragraphs and, in Word, possibly whole tables.
    Reading only the cell's text would silently drop those nested tables,
    so children are walked in document order and tables recursed into.
    """
    from docx.oxml.ns import qn  # python-docx
    from docx.table import Table as DocxTable  # python-docx
    from docx.text.paragraph import Paragraph  # python-docx

    out = ""
    previous_was_text = False
    for child in tc.iterchildren():
        if child.tag == qn("w:p"):
            text = Paragraph(child, parent).text
            if not text.strip():
                continue
            if previous_was_text:
                out += "<br/>"
            out += html_escape(text)
            previous_was_text = True
        elif child.tag == qn("w:tbl"):
            out += _docx_table_to_html(DocxTable(child, parent))
            previous_was_text = False
    return out


def _docx_table_to_html(table: Any) -> str:
    """
    Render a python-docx table as HTML, preserving merged cells.

    Unstructured's text_as_html walks the logical cell grid, where Word
    reports a merged cell once per column it covers. That both loses the
    span and repeats the text ("Total" three times across a 3-column
    merge). Walking the underlying <w:tc> elements instead yields each
    cell exactly once, with w:gridSpan as colspan and w:vMerge marking
    the start ("restart") and continuation ("continue") of a rowspan.
    """
    rows: list[list[dict]] = []
    # Grid column -> the cell dict currently owning a vertical merge there.
    pending: dict[int, dict] = {}

    for tr in table._tbl.tr_lst:
        is_header = _docx_row_is_header(tr)
        column = 0
        cells: list[dict] = []
        for tc in tr.tc_lst:
            span = tc.grid_span or 1
            if tc.vMerge == "continue":
                owner = pending.get(column)
                if owner is not None:
                    owner["rowspan"] += 1
                column += span
                continue
            cell = {
                "html": _docx_cell_html(tc, table),
                "colspan": span,
                "rowspan": 1,
                "header": is_header,
            }
            if tc.vMerge == "restart":
                pending[column] = cell
            else:
                pending.pop(column, None)
            cells.append(cell)
            column += span
        rows.append(cells)

    out = ["<table>"]
    for cells in rows:
        out.append("<tr>")
        for cell in cells:
            tag = "th" if cell["header"] else "td"
            attrs = ""
            if cell["colspan"] > 1:
                attrs += f' colspan="{cell["colspan"]}"'
            if cell["rowspan"] > 1:
                attrs += f' rowspan="{cell["rowspan"]}"'
            out.append(f"<{tag}{attrs}>{cell['html']}</{tag}>")
        out.append("</tr>")
    out.append("</table>")
    return "".join(out)


def _docx_tables(file_path: Path) -> list:
    """Every top-level table in a .docx, in document order."""
    from docx import Document  # python-docx

    return list(Document(file_path.as_posix()).tables)


def _pptx_table_to_html(table: Any) -> str:
    """
    Render a python-pptx table as HTML, preserving merged cells.

    Unstructured emits one <td> per grid position, so a merge shows up as
    the text followed by empty cells and the span itself is lost. python-pptx
    marks the top-left cell of a merge as the origin (carrying span_width /
    span_height) and the covered positions as spanned.
    """
    out = ["<table>"]
    for row in table.rows:
        out.append("<tr>")
        for cell in row.cells:
            if cell.is_spanned:
                continue
            attrs = ""
            if cell.is_merge_origin:
                if cell.span_width > 1:
                    attrs += f' colspan="{cell.span_width}"'
                if cell.span_height > 1:
                    attrs += f' rowspan="{cell.span_height}"'
            body = "<br/>".join(html_escape(line) for line in cell.text.split("\n"))
            out.append(f"<td{attrs}>{body}</td>")
        out.append("</tr>")
    out.append("</table>")
    return "".join(out)


def _pptx_tables(file_path: Path) -> list:
    """Every non-empty table in a .pptx, in the order Unstructured emits them:
    per slide, group shapes flattened, sorted by (top, left).

    Ordering must mirror Unstructured 0.18.5's partition_pptx internals --
    `_order_shapes` sorts by (top, left) and `_iter_table_element` skips
    tables that carry no text -- otherwise the positional matching in
    `_apply_source_table_html` pairs the wrong table with the wrong
    element. That path also carries a per-pair text safety net so if
    Unstructured's ordering ever diverges again, the offending pair keeps
    Unstructured's rendering and a warning is logged instead of the wrong
    table being written.
    """
    from pptx import Presentation  # python-pptx
    from pptx.shapes.group import GroupShape

    def iter_shapes(shapes):
        for shape in shapes:
            if isinstance(shape, GroupShape):
                yield from iter_shapes(shape.shapes)
            else:
                yield shape

    tables = []
    for slide in Presentation(file_path.as_posix()).slides:
        ordered = sorted(
            iter_shapes(slide.shapes),
            key=lambda s: (s.top or 0, s.left or 0),
        )
        for shape in ordered:
            if not getattr(shape, "has_table", False):
                continue
            table = shape.table
            if any(cell.text.strip() for row in table.rows for cell in row.cells):
                tables.append(table)
    return tables


def _norm_table_text(text: str) -> str:
    """Collapse whitespace runs so texts from Unstructured and python-pptx
    can be compared directly regardless of internal spacing."""
    return " ".join((text or "").split())


def _pptx_source_table_text(table: Any) -> str:
    """Concatenated cell text of a python-pptx table, whitespace-normalised."""
    return _norm_table_text(
        " ".join(cell.text for row in table.rows for cell in row.cells)
    )


def _apply_source_table_html(file_path: Path, elements: list) -> None:
    """
    Overwrite Unstructured's text_as_html for each Table element with a
    merge-aware rendering read straight from the source document.

    Both sequences are in document order, so they are matched positionally;
    if the counts disagree (nested tables, a parse quirk) the substitution
    is skipped entirely rather than risk pairing the wrong table.

    For PPTX the ordering `_pptx_tables` produces is only guaranteed to
    line up with Unstructured under the version we develop against, so
    each pair is verified by text before its HTML is overwritten -- a
    mismatch on any pair keeps that element's Unstructured rendering and
    logs a warning.
    """
    suffix = file_path.suffix.lower()
    if suffix == ".docx":
        loader, renderer, label = _docx_tables, _docx_table_to_html, "docx"
    elif suffix == ".pptx":
        loader, renderer, label = _pptx_tables, _pptx_table_to_html, "pptx"
    else:
        return

    table_elements = [el for el in elements if isinstance(el, Table)]
    if not table_elements:
        return
    try:
        source_tables = loader(file_path)
    except Exception as e:
        logger.warning(f"[{label}] could not re-read tables from {file_path}: {e}")
        return

    if len(source_tables) != len(table_elements):
        logger.warning(
            f"[{label}] table count mismatch for {file_path} "
            f"({len(source_tables)} in document, {len(table_elements)} from "
            "Unstructured); keeping Unstructured's table rendering"
        )
        return

    for element, source_table in zip(table_elements, source_tables, strict=True):
        if label == "pptx":
            source_text = _pptx_source_table_text(source_table)
            element_text = _norm_table_text(getattr(element, "text", ""))
            if source_text != element_text:
                logger.warning(
                    f"[pptx] table text mismatch for {file_path}; "
                    "keeping Unstructured's rendering for this pair"
                )
                continue
        try:
            element.metadata.text_as_html = renderer(source_table)
        except Exception as e:
            logger.warning(f"[{label}] table rendering failed for {file_path}: {e}")


def clean_any_file(entity: EntityToClean) -> str:
    """
    Use Unstructured for all non-HTML, non-PDF formats (DOCX, DOC, etc.).
    Output is rendered as Markdown via _elements_to_markdown so headings,
    lists, tables, and emphasis are all preserved.

    DOCX and PPTX tables are re-rendered from the source file so merged
    cells keep their colspan/rowspan instead of being flattened (and, for
    DOCX, having their text duplicated across the merged columns).
    """
    partitioned = partition(
        filename=entity.file_path.as_posix(), languages=settings.languages
    )
    _apply_source_table_html(entity.file_path, partitioned)
    return _elements_to_markdown(partitioned)


# Sources that are already text: cleaned by passthrough, never rewritten.
_PLAIN_TEXT_TYPES: frozenset[str] = frozenset({".txt", ".md"})


def clean_plain_text(entity: EntityToClean) -> str:
    """
    Read a plain-text file (.txt / .md) as UTF-8 and return its contents.

    No extraction is performed — the file *is* the text. Whitespace
    normalisation is applied by the caller via normalize_newlines().
    Invalid bytes are replaced rather than raising so a single bad byte
    in a long file doesn't kill the whole job.
    """
    with entity.file_path.open("r", encoding="utf-8", errors="replace") as f:
        return f.read()


# ---------------------------------------------------------------------------
# Image extraction
# ---------------------------------------------------------------------------

# Images larger than this are skipped rather than read into memory.
MAX_HTML_IMAGE_BYTES = 10 * 1024 * 1024
# Total time allowed for downloading one image, redirects included; the request
# timeout only limits each single wait for data.
MAX_HTML_IMAGE_SECONDS = 30
# Total time allowed for downloading the images of one page. The images left
# when it runs out are skipped; the page's text is cleaned as usual.
MAX_HTML_PAGE_IMAGES_SECONDS = 300


def _image_session(max_seconds: float) -> GuardedSession:
    """HTTP session for downloading one image from HTML.

    <img src> values come from scraped pages, so the session only reaches
    public addresses: the start URL, every redirect hop and the address each
    connection actually reached are checked (see netguard.http).
    """
    session = GuardedSession(max_seconds=max_seconds)
    session.headers["User-Agent"] = "Mozilla/5.0 (compatible; CKB-Cleaner/1.0)"
    return session


# Content types that say nothing about the body. Object stores (S3, MinIO)
# serve files uploaded without a type as octet-stream, so for these the
# body's leading bytes decide whether it is an image.
_UNTYPED_CONTENT_TYPES = frozenset(
    {"", "application/octet-stream", "binary/octet-stream"}
)


def _sniff_image_type(data: bytes) -> str | None:
    """Image MIME type from the file signature, or None if not a known image.

    SVG is left out on purpose: it is XML text, and any XML or HTML response
    could pass a loose text check.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def _images_dir(entity: EntityToClean) -> Path:
    """Return (and create) the per-job images subdirectory."""
    d = entity.directory_path / "images"
    d.mkdir(exist_ok=True)
    return d


def extract_images_from_html(entity: EntityToClean) -> list[Path]:
    """
    Extract images referenced by <img src="..."> in the HTML file.

    - data-URI images are decoded and saved immediately.
    - http/https URLs are downloaded; relative URLs are resolved against
      entity.url before downloading.
    - Any individual download failure is logged and skipped so one bad
      image does not abort the whole job.
    - Downloads stop after MAX_HTML_PAGE_IMAGES_SECONDS; data-URI images are
      still saved.
    """
    with entity.file_path.open("r", encoding="utf-8", errors="replace") as f:
        html = f.read()

    soup = BeautifulSoup(html, "lxml")
    images_dir = _images_dir(entity)
    saved: list[Path] = []
    downloads_end = time.monotonic() + MAX_HTML_PAGE_IMAGES_SECONDS
    out_of_time = 0

    for idx, img_tag in enumerate(soup.find_all("img", src=True)):
        if not isinstance(img_tag, Tag):
            continue
        src_raw = img_tag.get("src")
        src = src_raw.strip() if isinstance(src_raw, str) else ""
        if not src:
            continue

        # --- data URI ---------------------------------------------------------
        data_match = re.match(r"data:(image/[\w+.-]+);base64,(.+)", src, re.DOTALL)
        if data_match:
            mime = data_match.group(1)
            ext = mimetypes.guess_extension(mime) or ".bin"
            ext = ".jpg" if ext == ".jpe" else ext
            try:
                image_bytes = base64.b64decode(data_match.group(2))
                out_path = images_dir / f"image_{idx:03d}{ext}"
                out_path.write_bytes(image_bytes)
                saved.append(out_path)
            except Exception as e:
                logger.warning(f"[images/html] data-URI decode failed (idx {idx}): {e}")
            continue

        # --- remote URL -------------------------------------------------------
        try:
            full_url = urljoin(entity.url, src) if not src.startswith("http") else src
        except Exception:
            continue
        if not full_url.startswith("http"):
            continue

        seconds_left = downloads_end - time.monotonic()
        if seconds_left <= 0:
            out_of_time += 1
            continue

        try:
            with (
                _image_session(min(MAX_HTML_IMAGE_SECONDS, seconds_left)) as session,
                session.get(full_url, timeout=15, stream=True) as r,
            ):
                r.raise_for_status()
                content_type = (
                    r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                )
                if (
                    not content_type.startswith("image/")
                    and content_type not in _UNTYPED_CONTENT_TYPES
                ):
                    logger.warning(
                        f"[images/html] skipping {full_url}: not an image "
                        f"(Content-Type {content_type!r})"
                    )
                    continue
                body = session.read_limited(r, MAX_HTML_IMAGE_BYTES)
            if not content_type.startswith("image/"):
                sniffed = _sniff_image_type(body)
                if sniffed is None:
                    logger.warning(
                        f"[images/html] skipping {full_url}: Content-Type "
                        f"{content_type or 'missing'!r} and not a known image format"
                    )
                    continue
                content_type = sniffed
            ext = mimetypes.guess_extension(content_type) or ".jpg"
            ext = ".jpg" if ext == ".jpe" else ext
            out_path = images_dir / f"image_{idx:03d}{ext}"
            out_path.write_bytes(body)
            saved.append(out_path)
        except BlockedDestinationError as e:
            logger.warning(f"[images/html] skipping non-public URL {full_url}: {e}")
        except (ResponseTooLargeError, ResponseTooSlowError) as e:
            logger.warning(f"[images/html] skipping {full_url}: {e}")
        except Exception as e:
            logger.warning(f"[images/html] download failed for {full_url}: {e}")

    if out_of_time:
        logger.warning(
            f"[images/html] skipped {out_of_time} image(s) in {entity.file_path}: "
            f"the page's {MAX_HTML_PAGE_IMAGES_SECONDS} s for downloads ran out"
        )
    logger.info(
        f"[images/html] extracted {len(saved)} image(s) from {entity.file_path}"
    )
    return saved


def extract_images_from_pdf(entity: EntityToClean) -> list[Path]:
    """
    Extract embedded images from a PDF using PyMuPDF (fitz).
    Each unique xref is saved once; duplicates (same image referenced on
    multiple pages) are skipped to avoid inflating the image set.
    """
    import fitz  # PyMuPDF — already a transitive dep via pymupdf4llm

    images_dir = _images_dir(entity)
    saved: list[Path] = []
    seen_xrefs: set[int] = set()

    doc = fitz.open(entity.file_path.as_posix())
    try:
        for page_num in range(len(doc)):
            for img_info in doc.get_page_images(page_num, full=True):
                xref = img_info[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                try:
                    img_data = doc.extract_image(xref)
                    ext = f".{img_data['ext']}"
                    out_path = images_dir / f"image_{len(saved):03d}{ext}"
                    out_path.write_bytes(img_data["image"])
                    saved.append(out_path)
                except Exception as e:
                    logger.warning(f"[images/pdf] xref {xref} extraction failed: {e}")
    finally:
        doc.close()

    logger.info(f"[images/pdf] extracted {len(saved)} image(s) from {entity.file_path}")
    return saved


def extract_images_from_docx(entity: EntityToClean) -> list[Path]:
    """
    Extract embedded images from a DOCX file via python-docx relationship
    parts.  Only image relationships are processed; other media (audio, video)
    are skipped.
    """
    from docx import Document  # python-docx

    images_dir = _images_dir(entity)
    saved: list[Path] = []

    doc = Document(entity.file_path.as_posix())
    for idx, rel in enumerate(doc.part.rels.values()):
        if "image" not in rel.reltype:
            continue
        try:
            image_part = rel.target_part
            ext = Path(image_part.partname).suffix or ".png"
            out_path = images_dir / f"image_{idx:03d}{ext}"
            out_path.write_bytes(image_part.blob)
            saved.append(out_path)
        except Exception as e:
            logger.warning(f"[images/docx] rel {idx} extraction failed: {e}")

    logger.info(
        f"[images/docx] extracted {len(saved)} image(s) from {entity.file_path}"
    )
    return saved


def extract_images_from_pptx(entity: EntityToClean) -> list[Path]:
    """
    Extract embedded images from a PPTX file via python-pptx.
    Iterates every slide and picks out picture shapes (shape_type == 13,
    i.e. MSO_SHAPE_TYPE.PICTURE).
    """
    from pptx import Presentation  # python-pptx
    from pptx.enum.shapes import MSO_SHAPE_TYPE
    from pptx.shapes.picture import Picture

    images_dir = _images_dir(entity)
    saved: list[Path] = []

    prs = Presentation(entity.file_path.as_posix())
    for slide in prs.slides:
        for shape in slide.shapes:
            if shape.shape_type != MSO_SHAPE_TYPE.PICTURE:
                continue
            if not isinstance(shape, Picture):
                continue
            try:
                image = shape.image
                ext = f".{image.ext}"
                out_path = images_dir / f"image_{len(saved):03d}{ext}"
                out_path.write_bytes(image.blob)
                saved.append(out_path)
            except Exception as e:
                logger.warning(f"[images/pptx] shape extraction failed: {e}")

    logger.info(
        f"[images/pptx] extracted {len(saved)} image(s) from {entity.file_path}"
    )
    return saved


def extract_images(
    entity: EntityToClean, file_type: str, errors: list[str] | None = None
) -> list[Path]:
    """
    Dispatcher: call the right extractor for the given file type.
    Returns an empty list for formats with no image content (e.g. .txt).
    Any unexpected top-level failure is caught, logged, and treated as
    zero images so the rest of the pipeline is never blocked; its message is
    appended to *errors* (when given) so it can be reported.
    """
    extractors = {
        ".html": extract_images_from_html,
        ".pdf": extract_images_from_pdf,
        ".docx": extract_images_from_docx,
        ".pptx": extract_images_from_pptx,
    }
    extractor = extractors.get(file_type)
    if extractor is None:
        return []
    try:
        return extractor(entity)
    except Exception as e:
        message = f"[images] top-level extraction error for {entity.file_path} ({file_type}): {e}"
        logger.error(message)
        if errors is not None:
            errors.append(message)
        return []


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def set_up_logging(entity: EntityToClean) -> None:
    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)s [%(name)s.%(funcName)s:%(lineno)d] %(message)s"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # Attach stdout handler once only (root logger persists across processes).
    if not root.handlers:
        stdout_handler = logging.StreamHandler()
        stdout_handler.setFormatter(fmt)
        root.addHandler(stdout_handler)

    # Attach a per-job file handler, avoiding duplicates.
    # Resolve both paths to absolute strings before comparing so that relative
    # vs absolute differences do not create spurious duplicates.
    job_logger = logging.getLogger(__name__)
    log_path = entity.logs_path.resolve().as_posix()
    for handler in job_logger.handlers:
        if (
            isinstance(handler, logging.FileHandler)
            and Path(handler.baseFilename).resolve().as_posix() == log_path
        ):
            break
    else:
        file_handler = logging.FileHandler(log_path)
        file_handler.setFormatter(fmt)
        job_logger.addHandler(file_handler)


# ---------------------------------------------------------------------------
# Main single-file task
# ---------------------------------------------------------------------------


def clean_file_task(entity: EntityToClean) -> None:
    with catch_error(entity):
        set_up_logging(entity)
        logger.info(f"Cleaning file {entity.file_path.as_posix()}")

        ruuter_timeout = 30  # seconds

        with entity.meta_data_path.open("r") as f:
            metadata = json.load(f)

        file_type = metadata.get("file_type", "")

        # Only fetch Vault secrets when LLM is actually requested.
        # The service must start and process non-LLM jobs even when Vault
        # is not configured.
        client = None
        deployment_name = None
        if entity.use_llm:
            secrets = get_vault_secrets()
            client = _make_openai_client(secrets)
            deployment_name = secrets.azure_openai_deployment

        if file_type == ".html":
            cleaned_text, report = clean_html(entity, client, deployment_name)
            logger.info(f"Cleaned as HTML for {entity.file_path.as_posix()}")
        elif file_type == ".pdf":
            cleaned_text = clean_pdf(entity)
            report = CleaningReport(extraction_method="pymupdf4llm")
            logger.info(
                f"Cleaned as PDF (pymupdf4llm) for {entity.file_path.as_posix()}"
            )
        elif file_type in (".pptx", ".ppt"):
            cleaned_text = clean_any_file(entity)
            report = CleaningReport(extraction_method="unstructured")
            logger.info(
                f"Cleaned as PPTX (unstructured) for {entity.file_path.as_posix()}"
            )
        elif file_type in _PLAIN_TEXT_TYPES:
            cleaned_text = clean_plain_text(entity)
            report = CleaningReport(extraction_method="plain_text")
            logger.info(f"Cleaned as plain text for {entity.file_path.as_posix()}")
        else:
            cleaned_text = clean_any_file(entity)
            report = CleaningReport(extraction_method="unstructured")
            logger.info(
                f"Cleaned as unstructured file for {entity.file_path.as_posix()}"
            )

        # Normalise excessive whitespace, turn any Markdown pipe tables
        # (pymupdf4llm, a stray LLM answer) into HTML, and strip presentational
        # cruft from embedded HTML tables produced by
        # trafilatura/BS/LLM/Unstructured. Plain-text sources are passed
        # through verbatim: the file *is* the text, so rewriting what the
        # author wrote by hand is not ours to do.
        cleaned_text = normalize_newlines(cleaned_text)
        if file_type not in _PLAIN_TEXT_TYPES:
            cleaned_text = clean_html_tables(markdown_tables_to_html(cleaned_text))

        # Detect language
        detected_language = None
        if cleaned_text.strip():
            try:
                detected_language = detect(cleaned_text)
                logger.info(
                    f"Detected language: {detected_language} for {entity.file_path.as_posix()}"
                )
            except LangDetectException as e:
                message = (
                    f"Language detection failed for {entity.file_path.as_posix()}: {e}"
                )
                logger.error(message)
                report.errors.append(message)

        # Write and upload cleaned text
        cleaned_text_filename = entity.directory_path / "cleaned.txt"
        with cleaned_text_filename.open("w") as f:
            f.write(cleaned_text)

        r = requests.post(
            f"{settings.ckb_ruuter_internal}/pipeline/upload-file-sync",
            headers=ruuter_internal_headers(),
            json={"source_file_path": cleaned_text_filename.as_posix()},
            timeout=ruuter_timeout,
        )
        r.raise_for_status()
        try:
            response_json = r.json()
        except ValueError as exc:
            raise RuntimeError(
                "Invalid JSON response from Ruuter for cleaned text upload"
            ) from exc
        if not isinstance(response_json, dict) or "response" not in response_json:
            raise RuntimeError(
                "Missing 'response' key in Ruuter response for cleaned text upload"
            )
        uploaded_cleaned_text_url = response_json["response"]
        logger.info(f"Saved cleaned text for {entity.file_path.as_posix()}")

        # Write and upload cleaned metadata.
        # Both mutations happen before the write so the file is always consistent.
        # Remove any stale top-level "language" key the scrapper may have placed there;
        # the canonical location is metadata["metadata"]["language"].
        metadata.pop("language", None)
        metadata["metadata"]["cleaned"] = True
        metadata["metadata"]["language"] = detected_language
        cleaned_metadata_filename = entity.directory_path / "cleaned.meta.json"
        with cleaned_metadata_filename.open("w") as f:
            json.dump(metadata, f)

        r = requests.post(
            f"{settings.ckb_ruuter_internal}/pipeline/upload-file-sync",
            headers=ruuter_internal_headers(),
            json={"source_file_path": cleaned_metadata_filename.as_posix()},
            timeout=ruuter_timeout,
        )
        r.raise_for_status()
        try:
            response_json = r.json()
        except ValueError as exc:
            raise RuntimeError(
                "Invalid JSON response from Ruuter for cleaned metadata upload"
            ) from exc
        if not isinstance(response_json, dict) or "response" not in response_json:
            raise RuntimeError(
                "Missing 'response' key in Ruuter response for cleaned metadata upload"
            )
        uploaded_cleaned_metadata_url = response_json["response"]
        logger.info(f"Saved cleaned metadata for {entity.file_path.as_posix()}")

        # Extract and upload images (only when explicitly requested)
        # Failures on individual images are logged but never raise — a missing
        # image must not abort an otherwise-successful cleaning job.
        uploaded_image_urls: list[str] = []
        extracted_images = (
            extract_images(entity, file_type, report.errors)
            if entity.extract_images
            else []
        )
        for img_path in extracted_images:
            try:
                r = requests.post(
                    f"{settings.ckb_ruuter_internal}/pipeline/upload-file-sync",
                    headers=ruuter_internal_headers(),
                    json={"source_file_path": img_path.as_posix()},
                    timeout=ruuter_timeout,
                )
                r.raise_for_status()
                img_url = r.json().get("response", "")
                if img_url:
                    uploaded_image_urls.append(img_url)
                    logger.info(f"Uploaded image {img_path.name} -> {img_url}")
                else:
                    logger.warning(
                        f"[images] Ruuter returned empty URL for {img_path.name}"
                    )
            except Exception as e:
                logger.warning(f"[images] failed to upload {img_path.name}: {e}")

        if uploaded_image_urls:
            logger.info(
                f"Uploaded {len(uploaded_image_urls)}/{len(extracted_images)} image(s) "
                f"for {entity.file_path.as_posix()}"
            )

        # Update the database record
        # NOTE: Ruuter's update-cleaned-file endpoint must be extended to
        # accept the image_urls field so images are persisted in the DB.
        r = requests.post(
            f"{settings.ckb_ruuter_internal}/source-file/update-cleaned-file",
            headers=ruuter_internal_headers(),
            json={
                "base_id": entity.source_file_id,
                "cleaned_data_url": uploaded_cleaned_text_url,
                "cleaned_metadata_url": uploaded_cleaned_metadata_url,
                "image_urls": uploaded_image_urls,
            },
            timeout=ruuter_timeout,
        )
        r.raise_for_status()

        _send_cleaning_report(
            entity, report, file_type, uploaded_cleaned_text_url, ruuter_timeout
        )

        # The file is cleaned, but anything that went wrong on the way (and
        # was recovered from) must still show up in the run's error report.
        _report_recovered_errors(entity, report.errors)

        # All uploads confirmed -- safe to delete the working directory
        cleanup_directory(entity)


def _report_recovered_errors(entity: EntityToClean, errors: list[str]) -> None:
    """
    Send the errors a successful cleaning recovered from to the run's error
    report, as a single entry for the file: a broken LLM deployment fails both
    the evaluation and the re-extraction of every page, and counting each of
    those separately would inflate the report's error count. Identical
    messages are sent once, and the entry is typed ERROR_TYPE_CLEANING_RECOVERED
    so a cleaned page is not mistaken for a missing one. send_error never
    raises, so this cannot fail the already-finished cleaning.
    """
    if not errors:
        return
    send_error(
        entity.url,
        ERROR_TYPE_CLEANING_RECOVERED,
        "; ".join(dict.fromkeys(errors)),
        entity.source_base_id,
        entity.agency_base_id,
        entity.source_run_report_base_id,
    )


def _send_cleaning_report(
    entity: EntityToClean,
    report: CleaningReport,
    file_type: str,
    cleaned_data_url: str,
    timeout: int,
) -> None:
    """
    Persist the cleaning report via Ruuter. Best-effort: the file is already
    cleaned and stored, so any failure here is logged and recorded in
    report.errors, never raised.

    All values are sent as strings with "" for missing ones -- Resql maps ""
    back to NULL (NULLIF), matching how other optional fields are passed.
    """
    try:
        deterministic_data_url = ""
        if report.deterministic_text is not None:
            deterministic_filename = entity.directory_path / "deterministic.txt"
            with deterministic_filename.open("w") as f:
                f.write(normalize_newlines(report.deterministic_text))
            r = requests.post(
                f"{settings.ckb_ruuter_internal}/pipeline/upload-file-sync",
                headers=ruuter_internal_headers(),
                json={"source_file_path": deterministic_filename.as_posix()},
                timeout=timeout,
            )
            r.raise_for_status()
            deterministic_data_url = r.json().get("response", "") or ""

        evaluation = report.evaluation
        extraction = report.extraction

        def _s(value: object) -> str:
            return "" if value is None else str(value)

        payload = {
            "source_file_base_id": entity.source_file_id,
            "source_base_id": entity.source_base_id,
            "agency_base_id": entity.agency_base_id,
            "source_run_report_base_id": entity.source_run_report_base_id,
            "url": entity.url,
            "file_type": file_type,
            "quality_control": _s(report.quality_control),
            "evaluated_method": _s(report.evaluated_method),
            "extraction_method": report.extraction_method,
            "llm_model": _s(report.llm_model),
            "llm_verdict": _s(evaluation and evaluation.verdict),
            "llm_reason": _s(evaluation and evaluation.reason),
            "llm_issue_category": _s(evaluation and evaluation.category),
            "llm_extract_status": _s(extraction and extraction.status),
            "eval_prompt_tokens": _s(evaluation and evaluation.prompt_tokens),
            "eval_completion_tokens": _s(evaluation and evaluation.completion_tokens),
            "extract_prompt_tokens": _s(extraction and extraction.prompt_tokens),
            "extract_completion_tokens": _s(
                extraction and extraction.completion_tokens
            ),
            "cleaned_data_url": cleaned_data_url,
            "deterministic_data_url": deterministic_data_url,
        }
        r = requests.post(
            f"{settings.ckb_ruuter_internal}/source-file/add-cleaning-report",
            headers=ruuter_internal_headers(),
            json=payload,
            timeout=timeout,
        )
        r.raise_for_status()
        logger.info(f"Saved cleaning report for {entity.file_path.as_posix()}")
    except Exception as e:
        message = f"[cleaning] failed to save cleaning report for {entity.url}: {e}"
        logger.error(message)
        report.errors.append(message)


# ---------------------------------------------------------------------------
# Batch source task
# ---------------------------------------------------------------------------


def _to_local_path(path_or_url: str | None) -> Path | None:
    if not path_or_url:
        return None
    return Path("/" + path_or_url.replace("uploads/", "").lstrip("/"))


def clean_source_task(task: SourceCleaningTask) -> None:
    logs_path = Path(task.logs_path)
    logs_path.parent.mkdir(parents=True, exist_ok=True)
    logs_path.touch(exist_ok=True)

    for file in task.files:
        try:
            requests.post(
                f"{settings.ckb_ruuter_internal}/source-file/update-scrapped-file-stop-scrapping",
                headers=ruuter_internal_headers(),
                json={"base_id": file.base_id, "status": "cleaning"},
                timeout=30,
            )

            fallback_directory = (
                Path("/scrapped-data")
                / task.agency_base_id
                / file.source_base_id
                / file.base_id
            )
            file_path = (
                _to_local_path(file.original_data_url)
                or fallback_directory / "source.html"
            )
            meta_data_path = (
                _to_local_path(file.original_metadata_url)
                or fallback_directory / "source.meta.json"
            )

            entity = EntityToClean(
                file_path=file_path,
                meta_data_path=meta_data_path,
                directory_path=fallback_directory,
                source_file_id=file.base_id,
                url=file.url,
                logs_path=logs_path,
                source_base_id=file.source_base_id,
                agency_base_id=task.agency_base_id,
                source_run_report_base_id=task.source_run_report_base_id,
                use_llm=task.use_llm,
                use_llm_correction=task.use_llm_correction,
                extract_images=task.extract_images,
            )
        except Exception as e:
            # Setting the file up failed (ValidationError, Ruuter unreachable)
            # before clean_file_task could run -- report it here, and move on
            # so it does not stop the remaining files.
            send_error(
                file.url,
                ERROR_TYPE_CLEANING,
                str(e),
                file.source_base_id,
                task.agency_base_id,
                task.source_run_report_base_id,
            )
            continue

        try:
            clean_file_task(entity)
        except Exception:
            # catch_error inside clean_file_task has already logged and
            # reported this failure; reporting it again here would count one
            # failed file as two errors. Just carry on with the next file.
            pass

    # Upload the cleaning log
    cleaning_log_url = ""
    if logs_path.exists():
        try:
            upload_result = requests.post(
                f"{settings.ckb_ruuter_internal}/pipeline/upload-file-sync",
                headers=ruuter_internal_headers(),
                json={"source_file_path": logs_path.as_posix()},
                timeout=30,
            )
            upload_result.raise_for_status()
            cleaning_log_url = upload_result.json().get("response", "")
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to upload cleaning log file: {e}")

    # Update the run report
    try:
        response = requests.post(
            f"{settings.ckb_ruuter_internal}/reports/update",
            headers=ruuter_internal_headers(),
            json={
                "baseId": task.source_run_report_base_id,
                "scrapingFinishedAt": datetime.datetime.now(datetime.UTC).isoformat(),
                "scrapingLogUrl": task.scraping_log_url,
                "cleaningLogUrl": cleaning_log_url,
            },
            timeout=30,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to update report with cleaning log URL: {e}")

    # These two final status updates are best-effort -- wrap each independently
    # so a failure on the first does not prevent the second from running.
    try:
        requests.post(
            f"{settings.ckb_ruuter_internal}/source/update-status",
            headers=ruuter_internal_headers(),
            json={"source_id": task.source_base_id, "status": "finished"},
            timeout=30,
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to update source status: {e}")

    try:
        requests.post(
            f"{settings.ckb_ruuter_internal}/agency/update-zip-dirty",
            headers=ruuter_internal_headers(),
            json={"sourceId": task.source_base_id, "agencyId": task.agency_base_id},
            timeout=30,
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to update agency zip-dirty: {e}")

    try:
        requests.get(
            f"{settings.ckb_ruuter_internal}/pipeline/zip",
            headers=ruuter_internal_headers(),
            timeout=300,
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to trigger immediate zip after first-time cleaning: {e}")
