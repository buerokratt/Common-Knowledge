"""
test_tasks.py — Unit tests for worker/tasks.py extraction logic.

These tests run WITHOUT Docker containers. All external dependencies
(Vault, Ruuter, Azure OpenAI) are mocked. They verify:
  - HTML extraction strategy selection (trafilatura / BeautifulSoup paths)
  - LLM evaluate + correct branching
  - PDF and generic file routing
  - normalize_newlines
  - set_up_logging deduplication
  - Metadata mutation correctness
  - Error handling in LLM helpers
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from unstructured.documents.elements import Table

if TYPE_CHECKING:
    from api.models import SourceCleaningTask
    from worker.tasks import LLMEvaluation, LLMExtraction


# ---------------------------------------------------------------------------
# Helpers to build minimal EntityToClean objects without hitting the filesystem
# ---------------------------------------------------------------------------


def _make_entity(
    tmp_path: Path,
    file_type: str,
    content: str,
    use_llm: bool = False,
    use_llm_correction: bool = False,
) -> MagicMock:
    """
    Create a minimal EntityToClean-like namespace pointing at real temp files
    so we can call the worker functions directly without Pydantic validation.
    """
    source_file = tmp_path / f"source{file_type}"
    source_file.write_text(content, encoding="utf-8")

    meta_data = {
        "file_type": file_type,
        "url": "https://example.com",
        "metadata": {"cleaned": False},
    }
    meta_file = tmp_path / "source.meta.json"
    meta_file.write_text(json.dumps(meta_data))

    log_file = tmp_path / "test.log"
    log_file.touch()

    entity = MagicMock()
    entity.file_path = source_file
    entity.meta_data_path = meta_file
    entity.directory_path = tmp_path
    entity.logs_path = log_file
    entity.url = "https://example.com"
    entity.source_file_id = "test-id"
    entity.source_base_id = "source-id"
    entity.agency_base_id = "agency-id"
    entity.source_run_report_base_id = "report-id"
    entity.use_llm = use_llm
    entity.use_llm_correction = use_llm_correction
    return entity


def _eval(verdict: str, reason: str, category: str | None = None) -> LLMEvaluation:
    from worker.tasks import LLMEvaluation

    return LLMEvaluation(verdict, reason, category=category)


def _extraction(status: str, content: str = "") -> LLMExtraction:
    from worker.tasks import LLMExtraction

    return LLMExtraction(status, content)


# ---------------------------------------------------------------------------
# normalize_newlines
# ---------------------------------------------------------------------------


class TestNormalizeNewlines:
    def test_three_newlines_collapsed(self) -> None:
        from worker.tasks import normalize_newlines

        assert normalize_newlines("a\n\n\nb") == "a\n\nb"

    def test_five_newlines_collapsed(self) -> None:
        from worker.tasks import normalize_newlines

        assert normalize_newlines("a\n\n\n\n\nb") == "a\n\nb"

    def test_two_newlines_unchanged(self) -> None:
        from worker.tasks import normalize_newlines

        assert normalize_newlines("a\n\nb") == "a\n\nb"

    def test_single_newline_unchanged(self) -> None:
        from worker.tasks import normalize_newlines

        assert normalize_newlines("a\nb") == "a\nb"

    def test_empty_string(self) -> None:
        from worker.tasks import normalize_newlines

        assert normalize_newlines("") == ""


# ---------------------------------------------------------------------------
# _beautifulsoup_extract
# ---------------------------------------------------------------------------


class TestBeautifulSoupExtract:
    def test_extracts_main_element_content(self) -> None:
        from worker.tasks import _beautifulsoup_extract

        html = """<html><body>
          <header>Nav stuff</header>
          <main><h1>Title</h1><p>Body text.</p></main>
          <footer>Footer</footer>
        </body></html>"""
        result = _beautifulsoup_extract(html)
        assert "Title" in result
        assert "Body text" in result

    def test_removes_nav_script_style(self) -> None:
        from worker.tasks import _beautifulsoup_extract

        html = """<html><body>
          <nav>Home | About</nav>
          <script>alert('x')</script>
          <style>body{}</style>
          <main><p>Real content here.</p></main>
        </body></html>"""
        result = _beautifulsoup_extract(html)
        assert "Real content here" in result
        assert "alert" not in result
        assert "Home | About" not in result

    def test_fallback_to_body_when_no_main(self) -> None:
        from worker.tasks import _beautifulsoup_extract

        html = """<html><body>
          <div><h1>No Main Element</h1><p>Still extracted.</p></div>
        </body></html>"""
        result = _beautifulsoup_extract(html)
        assert "No Main Element" in result
        assert "Still extracted" in result

    def test_returns_string(self) -> None:
        from worker.tasks import _beautifulsoup_extract

        result = _beautifulsoup_extract("<html><body><p>hello</p></body></html>")
        assert isinstance(result, str)
        assert len(result) > 0


# ---------------------------------------------------------------------------
# _trafilatura_extract
# ---------------------------------------------------------------------------


class TestTrafilaturaExtract:
    def test_extracts_article_content(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = """<html><body>
          <article>
            <h1>Article Title</h1>
            <p>This is a full article with enough content to be extracted by trafilatura.</p>
            <p>Second paragraph with more substantial text to meet minimum length requirements.</p>
          </article>
        </body></html>"""
        result = _trafilatura_extract(html)
        # trafilatura may return None on very short content — just check type
        assert result is None or isinstance(result, str)

    def test_returns_none_on_empty_html(self) -> None:
        from worker.tasks import _trafilatura_extract

        result = _trafilatura_extract("<html><body></body></html>")
        assert result is None

    def test_returns_none_on_noise_only(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = "<html><body><nav>Home | About</nav><footer>Copyright 2024</footer></body></html>"
        result = _trafilatura_extract(html)
        assert result is None or isinstance(result, str)


# ---------------------------------------------------------------------------
# trafilatura output formatting, Cloudflare emails, layout tables
# ---------------------------------------------------------------------------

_LONG_PARA = (
    "This paragraph carries enough ordinary prose for trafilatura to treat the "
    "article as real content rather than boilerplate around it."
)


class TestTrafilaturaFormatting:
    def test_list_items_stay_separate_with_bold_and_links(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Snow</h1><p>{_LONG_PARA}</p>
          <ul>
            <li><strong>Call:</strong> <a href="tel:14410">14410</a> around the clock,
              the preferred channel when the pavement is icy or blocked.</li>
            <li><strong>Call</strong> <a href="tel:6619860">661 9860</a> free of charge
              during office hours to ask about snow clearing.</li>
          </ul><p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        lines = [l for l in result.splitlines() if "Call" in l]
        assert len(lines) == 2
        assert all(l.lstrip().startswith(("*", "-")) for l in lines)

    def test_space_kept_around_bold_and_links(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Admission</h1><p>{_LONG_PARA}</p>
          <p>Submit an <strong>admission application</strong> based on the
          <a href="/form">application form</a> must include it.</p>
          <p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "an **admission application** based" in result
        assert "the [application form](/form) must" in result

    def test_space_kept_around_bold_and_links_in_list_items(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Snow</h1><p>{_LONG_PARA}</p>
          <ul>
            <li><strong>Call:</strong> <a href="tel:14410">14410</a> around the clock,
              the preferred channel when the pavement is icy or blocked.</li>
            <li>Or <b>write</b> to the city at any time using the feedback form
              on the website, answered within five working days.</li>
          </ul><p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "**Call:** [14410](tel:14410) around" in result
        assert "Or **write** to the city" in result
        assert "\ue000" not in result

    def test_space_inside_bold_moves_outside(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Rent</h1><p>{_LONG_PARA}</p>
          <p>The committee settles <strong>housing&nbsp;</strong>lease disputes
          and parking is<strong> free</strong> on public holidays.</p>
          <p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "settles **housing** lease" in result
        assert "is **free** on" in result

    def test_line_break_between_link_and_bold_kept(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Contacts</h1><p>{_LONG_PARA}</p>
          <p>Architect: <a href="/people/karro">Martin Karro</a><br><br><strong>Communication</strong>:
          development department of the city planning office</p>
          <p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "[Martin Karro](/people/karro)**" not in result
        assert "**Communication**" in result
        assert "\ue000" not in result

    def test_bold_only_heading_stays_a_heading(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Plans</h1><p>{_LONG_PARA}</p>
          <h4>Culture</h4><ul><li><p>Philharmonic development plan for the city</p></li></ul>
          <h4><strong>Environment</strong></h4><ul><li><p>Environmental development plan</p></li></ul>
          <p>{_LONG_PARA}</p></article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "#### Environment" in result

    def test_heading_with_only_button_text_dropped(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Screening</h1><p>{_LONG_PARA}</p>
          <h3><button type="button">What is it?</button></h3><p>{_LONG_PARA}</p>
          </article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert not any(l.strip("# ") == "" and l.startswith("#") for l in result.splitlines())

    def test_bold_section_headings_kept(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><article><h1>Events</h1><p>{_LONG_PARA}</p>
          <p><strong>Northern prefecture</strong></p><p>{_LONG_PARA}</p>
          </article></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "**Northern prefecture**" in result

    def test_page_title_prepended_when_missing(self) -> None:
        from worker.tasks import _ensure_page_title

        assert _ensure_page_title("Page", "Body").startswith("# Page\n\nBody")
        assert _ensure_page_title("Page", "# Page\n\nBody") == "# Page\n\nBody"

    def test_news_date_and_lead_kept(self) -> None:
        from worker.tasks import _deterministic_extract

        lead = "The agency will be at the fair on all three days and focuses on plant protection this year."
        html = f"""<html><body><main><div class="card-body"><h1>Fair news</h1>
          <p class="card-text vp-date">22.04.2022 | 13:39</p></div>
          <div class="block-lead-text"><div class="lead">{lead}</div></div>
          <article><p>{_LONG_PARA}</p><p>{_LONG_PARA}</p></article></main></body></html>"""
        result = _deterministic_extract(html) or ""
        assert result.startswith(f"# Fair news\n\n22.04.2022 | 13:39\n\n{lead}")
        assert result.count(lead) == 1

    def test_header_not_duplicated(self) -> None:
        from worker.tasks import _ensure_page_header

        md = "# T\n\n01.02.2024\n\nLead"
        assert _ensure_page_header(("T", "01.02.2024", ""), md) == md


class TestCloudflareEmails:
    def test_decodes_protected_link(self) -> None:
        from bs4 import BeautifulSoup
        from worker.tasks import _decode_cf_emails

        key = 0x42
        encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "a@b.ee")
        soup = BeautifulSoup(
            f'<p><a href="/cdn-cgi/l/email-protection#{encoded}">[email&#160;protected]</a>'
            f'<span data-cfemail="{encoded}">[email&#160;protected]</span></p>',
            "lxml",
        )
        _decode_cf_emails(soup)
        assert soup.a["href"] == "mailto:a@b.ee"
        assert soup.get_text() == "a@b.eea@b.ee"

    def test_fallback_and_llm_input_see_real_address(self) -> None:
        from worker.tasks import _beautifulsoup_extract, _prestrip_html_for_llm

        key = 0x42
        encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in "a@b.ee")
        html = (
            f'<html><body><main><p>Mail <a href="/cdn-cgi/l/email-protection#{encoded}">'
            "[email&#160;protected]</a></p></main></body></html>"
        )
        assert "a@b.ee" in _beautifulsoup_extract(html)
        assert "a@b.ee" in _prestrip_html_for_llm(html)
        assert "protected" not in _prestrip_html_for_llm(html)

    def test_malformed_hex_left_alone(self) -> None:
        from bs4 import BeautifulSoup
        from worker.tasks import _decode_cf_emails

        soup = BeautifulSoup('<span data-cfemail="zz">x</span>', "lxml")
        _decode_cf_emails(soup)
        assert soup.span.get_text() == "x"


class TestLayoutTables:
    def test_single_column_table_becomes_blocks(self) -> None:
        from bs4 import BeautifulSoup
        from worker.tasks import _unwrap_layout_tables

        soup = BeautifulSoup(
            "<table><tr><td>Phone 116 006</td></tr><tr><td>Mail x@y.ee</td></tr></table>",
            "lxml",
        )
        _unwrap_layout_tables(soup)
        assert soup.find("table") is None
        assert "Phone 116 006" in soup.get_text() and "Mail x@y.ee" in soup.get_text()

    def test_data_table_kept(self) -> None:
        from bs4 import BeautifulSoup
        from worker.tasks import _unwrap_layout_tables

        soup = BeautifulSoup("<table><tr><td>a</td><td>b</td></tr></table>", "lxml")
        _unwrap_layout_tables(soup)
        assert soup.find("table") is not None


# ---------------------------------------------------------------------------
# <main>-region extraction and the gate that chooses it
# ---------------------------------------------------------------------------

_SITE_MENU = "".join(
    f'<li><a href="/section-{i}">Site section number {i} with a long menu label</a></li>'
    for i in range(40)
)


class TestMainRegionExtract:
    def test_link_hub_returns_link_list_not_menus(self) -> None:
        from worker.tasks import _deterministic_extract

        hub = "".join(f'<li><a href="/inst/{i}">Institution {i}</a></li>' for i in range(6))
        html = f"""<html><body><header><ul>{_SITE_MENU}</ul></header>
          <main><nav class="breadcrumb"><a href="/">Home</a></nav>
          <h1>Institutions</h1><ul>{hub}</ul>
          <div class="node__social-share-links">Share in social media</div></main>
          <footer><ul>{_SITE_MENU}</ul></footer></body></html>"""
        result = _deterministic_extract(html) or ""
        assert "[Institution 3](/inst/3)" in result
        assert "Site section number" not in result
        assert "Share in social media" not in result
        assert result.startswith("# Institutions")

    def test_sidebar_template_section_kept(self) -> None:
        from worker.tasks import _deterministic_extract

        section = (
            "Legal counselling for low-income residents is provided by phone "
            "on weekdays and the answer arrives within forty-eight hours."
        )
        html = f"""<html><body><main><h1>Legal counselling</h1><p>{_LONG_PARA}</p>
          <section><div class="template template--content-with-sidebar">
          <div class="template__content"><h2>Low income</h2><p>{section}</p></div>
          <div class="template__sidebar"></div></div></section>
          </main></body></html>"""
        assert section in (_deterministic_extract(html) or "")

    def test_site_footer_inside_main_dropped(self) -> None:
        from worker.tasks import _main_region_extract

        html = f"""<html><body><main><h1>T</h1><p>{_LONG_PARA}</p>
          <article><p>{_LONG_PARA}</p><footer>Author: Mari</footer></article>
          <footer class="site-footer-vp">Registry code 77001458</footer></main></body></html>"""
        result = _main_region_extract(html) or ""
        assert "Registry code" not in result
        assert "Author: Mari" in result

    def test_teasers_and_page_tools_inside_main_dropped(self) -> None:
        from worker.tasks import _main_region_extract

        html = f"""<html><body><main>
          <div class="content"><a class="accessibility" href="/juurdepaasetavus">Juurdepääsetavus</a></div>
          <h1>T</h1><ul><li>Lisatud: 28.04.2024</li><li><a href="#">Prindi</a></li></ul>
          <p>{_LONG_PARA}</p><p><a href="#osa2">Osa 2</a></p>
          <section class="news-section"><div class="view view-news view-display-id-news_bottom">
            <h2>Viimased uudised</h2><a href="/uudised/x">Other news</a></div></section>
          </main></body></html>"""
        result = _main_region_extract(html) or ""
        assert "Juurdepääsetavus" not in result
        assert "Prindi" not in result
        assert "Viimased uudised" not in result
        assert "Lisatud: 28.04.2024" in result
        assert "Osa 2" in result

    def test_news_teasers_dropped_on_trafilatura_path(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = f"""<html><body><main><article><h1>T</h1>
          <ul><li>Lisatud: 28.04.2024</li><li><a href="#">Prindi</a></li></ul>
          <p>{_LONG_PARA}</p><p>{_LONG_PARA}</p></article>
          <section class="news-section"><div class="view view-news view-display-id-news_bottom">
            <h2>Viimased uudised</h2><p><a href="/uudised/x">Other news headline</a></p></div></section>
          </main></body></html>"""
        result = _trafilatura_extract(html) or ""
        assert "Viimased uudised" not in result
        assert "Prindi" not in result
        assert "\n*\n" not in f"\n{result}\n"

    def test_good_trafilatura_extract_kept(self) -> None:
        from worker.tasks import _prefer_main_region

        html = f"<html><body><main><h1>T</h1><p>{_LONG_PARA}</p></main></body></html>"
        assert _prefer_main_region(html, f"# T\n\n{_LONG_PARA}") is False

    def test_no_main_element_never_switches(self) -> None:
        from worker.tasks import _prefer_main_region

        html = f"<html><body><div><p>{_LONG_PARA}</p></div></body></html>"
        assert _prefer_main_region(html, "x") is False


# ---------------------------------------------------------------------------
# HTML table preservation — trafilatura placeholder pass + cleanup
# ---------------------------------------------------------------------------


class TestTrafilaturaHtmlTables:
    """
    Every <table> in the source HTML must survive as raw HTML in the
    extracted Markdown — trafilatura's own Markdown table renderer cannot
    represent colspan/rowspan, so we replace tables with placeholders before
    extraction and inject the originals back.
    """

    def test_simple_table_survives_as_html(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = """
        <html><body>
          <article>
            <h1>Report</h1>
            <p>This is prose that must be extracted alongside the table.
               A few more sentences so trafilatura recognises the article.</p>
            <table>
              <tr><th>A</th><th>B</th></tr>
              <tr><td>1</td><td>2</td></tr>
            </table>
            <p>More prose after the table so trafilatura keeps it in scope.</p>
          </article>
        </body></html>
        """
        result = _trafilatura_extract(html)
        assert result is not None
        assert "<table>" in result
        assert "<td>1</td>" in result and "<td>2</td>" in result

    def test_colspan_table_preserved(self) -> None:
        from worker.tasks import _trafilatura_extract

        html = """
        <html><body>
          <article>
            <h1>Colspan table</h1>
            <p>Prose paragraph one — enough content that trafilatura keeps
               the article body when favor_precision is on.</p>
            <table>
              <tr><th>I</th><th>II</th><th>III</th></tr>
              <tr><td colspan="3">Applies to all three</td></tr>
              <tr><td>a</td><td>b</td><td>c</td></tr>
            </table>
            <p>Prose paragraph two after the table to anchor extraction.</p>
          </article>
        </body></html>
        """
        result = _trafilatura_extract(html)
        assert result is not None
        assert 'colspan="3"' in result
        assert "Applies to all three" in result

    def test_placeholder_removed_when_table_missing_from_output(self) -> None:
        """If trafilatura drops the placeholder region (favor_precision), we
        must not leave the raw @@CKB_TABLE_N@@ marker in the output."""
        from worker.tasks import _TABLE_PLACEHOLDER_PREFIX, _trafilatura_extract

        html = """
        <html><body>
          <article>
            <h1>Report</h1>
            <p>Body paragraph one.</p>
            <table><tr><td>x</td></tr></table>
            <p>Body paragraph two.</p>
          </article>
        </body></html>
        """
        result = _trafilatura_extract(html) or ""
        # Either the table was injected (contains <table>) or the placeholder
        # was dropped by trafilatura — never leave the raw marker text.
        assert _TABLE_PLACEHOLDER_PREFIX not in result


class TestCleanHtmlTables:
    """
    Post-processing step that strips presentational attributes from HTML
    tables and pretty-prints them.
    """

    def test_removes_style_and_class(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            "Before.\n\n"
            '<table class="foo" style="border:1px"><tr>'
            '<td style="padding:8px">x</td></tr></table>\n\n'
            "After."
        )
        result = clean_html_tables(text)
        assert 'class="foo"' not in result
        assert "style=" not in result
        assert "<td>x</td>" in result
        # Prose outside the table is untouched.
        assert "Before." in result and "After." in result

    def test_keeps_colspan_rowspan_scope(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            "<table><tr>"
            '<th scope="col" style="background:red">A</th>'
            "</tr><tr>"
            '<td colspan="2" rowspan="3" class="x">B</td>'
            "</tr></table>"
        )
        result = clean_html_tables(text)
        assert 'scope="col"' in result
        assert 'colspan="2"' in result
        assert 'rowspan="3"' in result
        assert "style=" not in result and "class=" not in result

    def test_unwraps_span_inside_cell(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<table><tr><td><span style="color:red">important</span></td></tr></table>'
        )
        result = clean_html_tables(text)
        assert "<span" not in result
        assert "important" in result

    def test_downgrades_headings_inside_cell(self) -> None:
        from worker.tasks import clean_html_tables

        text = "<table><tr><td><h5>Header</h5></td></tr></table>"
        result = clean_html_tables(text)
        assert "<h5>" not in result and "</h5>" not in result
        assert "<strong>Header</strong>" in result

    def test_strips_wrapping_responsive_div(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<div class="w-100 table-responsive">'
            "<table><tr><td>x</td></tr></table>"
            "</div>"
        )
        result = clean_html_tables(text)
        assert "table-responsive" not in result
        assert "<table>" in result and "<td>x</td>" in result

    def test_content_outside_tables_untouched(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '## Heading\n\nPara <a href="http://x">link</a> with style="foo".\n\n'
            "<table><tr><td>y</td></tr></table>"
        )
        result = clean_html_tables(text)
        # Outside the table, style="..." stays as-is (it is just prose).
        assert 'style="foo"' in result
        assert "<td>y</td>" in result

    def test_preserves_space_between_inline_elements(self) -> None:
        """Whitespace separating inline tags inside a cell is content, not
        indentation — collapsing it welds adjacent words together."""
        from worker.tasks import clean_html_tables

        text = (
            "<table><tr><td>"
            "<strong>Riigi</strong> <em>pension</em> ja "
            '<a href="/x">link</a> <strong>siin</strong>'
            "</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert "<strong>Riigi</strong> <em>pension</em>" in result
        assert "</a> <strong>siin</strong>" in result

    def test_collapses_indentation_between_structural_tags(self) -> None:
        """Whitespace between <tr>/<td> is indentation and is dropped."""
        from worker.tasks import clean_html_tables

        text = "<table>\n  <tr>\n    <td>a</td>\n    <td>b</td>\n  </tr>\n</table>"
        result = clean_html_tables(text)
        assert "<td>a</td><td>b</td>" in result

    def test_nested_table_stays_balanced(self) -> None:
        """A nested table must not be cut at the first </table>, which would
        strand the outer table's remaining cells as stray markup."""
        from worker.tasks import clean_html_tables

        text = (
            "<table><tr><td>outer"
            "<table><tr><td>inner</td></tr></table>"
            "</td><td>sibling</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert result.count("<table>") == 2
        assert result.count("</table>") == 2
        assert "inner" in result and "sibling" in result

    def test_nested_table_attrs_cleaned(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<table class="o"><tr><td>'
            '<table class="i"><tr><td style="x">deep</td></tr></table>'
            "</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert "class=" not in result and "style=" not in result
        assert "<td>deep</td>" in result

    def test_multiple_tables_and_surrounding_prose(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            "Alpha\n\n<table><tr><td>t1</td></tr></table>\n\n"
            "Beta\n\n<table><tr><td>t2</td></tr></table>\n\nGamma"
        )
        result = clean_html_tables(text)
        for token in ("Alpha", "t1", "Beta", "t2", "Gamma"):
            assert token in result
        assert (
            result.index("Alpha")
            < result.index("t1")
            < result.index("Beta")
            < result.index("t2")
            < result.index("Gamma")
        )

    def test_unbalanced_markup_left_untouched(self) -> None:
        """Never truncate on malformed input — return it unchanged."""
        from worker.tasks import clean_html_tables

        unclosed = "before <table><tr><td>x</td></tr> after"
        assert clean_html_tables(unclosed) == unclosed
        stray = "prose </table> more"
        assert clean_html_tables(stray) == stray

    def test_content_after_responsive_div_survives(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<div class="table-responsive">'
            "<table><tr><td>x</td></tr></table>"
            "</div>\n\nTrailing prose."
        )
        result = clean_html_tables(text)
        assert "Trailing prose." in result
        assert "table-responsive" not in result

    def test_non_wrapper_div_is_not_swallowed(self) -> None:
        from worker.tasks import clean_html_tables

        text = '<div class="content"><table><tr><td>z</td></tr></table></div>'
        result = clean_html_tables(text)
        assert "<div" in result and "</div>" in result

    def test_table_inside_comment_does_not_disable_cleaning(self) -> None:
        """An unbalanced <table> in a comment must not stop the real tables
        in the rest of the document from being cleaned."""
        from worker.tasks import clean_html_tables

        text = (
            "<!-- example: <table> -->\n\n"
            '<table class="x"><tr><td>real</td></tr></table>'
        )
        result = clean_html_tables(text)
        assert 'class="x"' not in result
        assert "<td>real</td>" in result
        assert "<!-- example: <table> -->" in result

    def test_unclosed_table_does_not_block_later_tables(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<table class="a"><tr><td>1</td></tr>\n\n'
            '<table class="b"><tr><td>2</td></tr></table>'
        )
        result = clean_html_tables(text)
        assert 'class="b"' not in result
        assert "<td>2</td>" in result

    def test_fenced_code_block_left_verbatim(self) -> None:
        """HTML inside a Markdown fence is documentation, not markup."""
        from worker.tasks import clean_html_tables

        text = (
            'Doc:\n\n```html\n<table class="demo">\n'
            "<tr><td>ex</td></tr>\n</table>\n```\n\n"
            '<table class="y"><tr><td>r</td></tr></table>'
        )
        result = clean_html_tables(text)
        assert '<table class="demo">' in result
        assert 'class="y"' not in result and "<td>r</td>" in result

    def test_discards_script_and_style_in_cells(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            "<table><tr><td><script>x()</script>"
            "<style>.a{color:red}</style>ok</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert "<script" not in result and "<style" not in result
        assert "x()" not in result and ".a{color:red}" not in result
        assert "ok" in result

    def test_keeps_col_span_drops_col_style(self) -> None:
        from worker.tasks import clean_html_tables

        text = (
            '<table><colgroup><col span="2" style="w"></colgroup>'
            "<tr><td>x</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert 'span="2"' in result and "style=" not in result

    def test_comment_in_cell_does_not_become_visible_text(self) -> None:
        """Comment subclasses NavigableString; rewriting one would strip its
        <!-- --> markers and leak internal notes into the indexed body."""
        from worker.tasks import clean_html_tables

        text = (
            "<table><tr><td>visible"
            "<!-- TODO: remove\n   internal pricing note -->"
            "text</td></tr></table>"
        )
        result = clean_html_tables(text)
        assert "TODO" not in result and "pricing" not in result
        assert "visible" in result and "text" in result

    def test_comment_between_rows_is_dropped(self) -> None:
        from worker.tasks import clean_html_tables

        result = clean_html_tables("<table><!-- note --><tr><td>x</td></tr></table>")
        assert "note" not in result
        assert "<td>x</td>" in result

    def test_inline_backticks_do_not_mask_tables(self) -> None:
        """Only line-anchored fences are code blocks; stray inline backticks
        must not blank out everything up to the next backtick run."""
        from worker.tasks import clean_html_tables

        text = (
            "Intro ``` stray\n\n"
            '<table class="a"><tr><td>1</td></tr></table>\n\n'
            "more ``` end\n\n"
            '<table class="b"><tr><td>2</td></tr></table>'
        )
        result = clean_html_tables(text)
        assert 'class="a"' not in result and "<td>1</td>" in result
        assert 'class="b"' not in result and "<td>2</td>" in result

    def test_tilde_fence_is_masked(self) -> None:
        from worker.tasks import clean_html_tables

        text = 'Doc:\n\n~~~\n<table class="t">\n</table>\n~~~\n'
        assert 'class="t"' in clean_html_tables(text)


class TestBeautifulSoupExtractTables:
    """The BeautifulSoup fallback must preserve tables as faithfully as the
    trafilatura path — Unstructured's text_as_html drops colspan/rowspan and
    downgrades <th>, and markdownify flattens tables to pipe tables."""

    _HTML = (
        "<html><body><main><h1>T</h1><p>Some prose here.</p>"
        '<table><tr><th scope="col">H</th></tr>'
        '<tr><td colspan="2" rowspan="3">c</td></tr></table>'
        "<p>After.</p></main></body></html>"
    )

    def test_partition_path_preserves_table(self) -> None:
        from worker.tasks import _TABLE_PLACEHOLDER_PREFIX, _beautifulsoup_extract

        result = _beautifulsoup_extract(self._HTML)
        assert 'colspan="2"' in result
        assert 'rowspan="3"' in result
        assert "<th" in result
        assert "Some prose here." in result and "After." in result
        assert _TABLE_PLACEHOLDER_PREFIX not in result

    def test_markdownify_path_preserves_table(self) -> None:
        """When partition_html yields nothing we fall back to markdownify,
        which escapes punctuation — the placeholder must survive that."""
        from unittest.mock import patch

        from worker.tasks import _TABLE_PLACEHOLDER_PREFIX, _beautifulsoup_extract

        with patch("worker.tasks.partition_html", return_value=[]):
            result = _beautifulsoup_extract(self._HTML)
        assert 'colspan="2"' in result
        assert "<th" in result
        assert _TABLE_PLACEHOLDER_PREFIX not in result

    def test_empty_main_falls_through_to_body(self) -> None:
        """An empty <main> is truthy in BeautifulSoup — extracting from it
        would return nothing and silently drop the whole document."""
        from worker.tasks import _beautifulsoup_extract

        html = (
            "<html><body><main></main><div><p>Prose here.</p>"
            '<table><tr><td colspan="2">v</td></tr></table>'
            "</div></body></html>"
        )
        result = _beautifulsoup_extract(html)
        assert "Prose here." in result
        assert 'colspan="2"' in result

    def test_populated_main_is_still_preferred(self) -> None:
        from worker.tasks import _beautifulsoup_extract

        html = (
            "<html><body><main><h1>M</h1><p>Main prose.</p></main>"
            "<div><p>Sidebar.</p></div></body></html>"
        )
        result = _beautifulsoup_extract(html)
        assert "Main prose." in result
        assert "Sidebar." not in result


class TestElementsToMarkdownTables:
    def test_table_html_emitted_even_when_element_text_is_blank(self) -> None:
        """An element's text is Unstructured's own flattening and can be
        blank for a table we have good HTML for."""
        from worker.tasks import _elements_to_markdown

        element = Table(text="   ")
        element.metadata.text_as_html = "<table><tr><td>Real data</td></tr></table>"
        assert "Real data" in _elements_to_markdown([element])

    def test_table_with_no_text_content_is_dropped(self) -> None:
        from worker.tasks import _elements_to_markdown

        element = Table(text="")
        element.metadata.text_as_html = "<table><tr><td></td><td></td></tr></table>"
        assert _elements_to_markdown([element]) == ""

    def test_table_without_html_falls_back_to_escaped_pre(self) -> None:
        from worker.tasks import _elements_to_markdown

        element = Table(text="a < b & c")
        element.metadata.text_as_html = None
        result = _elements_to_markdown([element])
        assert "&lt;" in result and "&amp;" in result


class TestRestoreTables:
    def test_strips_markdown_decoration_from_placeholder_line(self) -> None:
        from worker.tasks import _restore_tables

        table = "<table><tr><td>T</td></tr></table>"
        for decoration in ("## ", "- ", "> ", "1. "):
            result, missing = _restore_tables(f"{decoration}@@M@@", [table], ["@@M@@"])
            assert missing == []
            assert result.strip() == table

    def test_table_html_with_backslashes_is_not_mangled(self) -> None:
        """re.sub would treat \\g<1> in the replacement as a group reference."""
        from worker.tasks import _restore_tables

        table = r"<table><tr><td>C:\path \g<1> \1</td></tr></table>"
        result, missing = _restore_tables("@@M@@", [table], ["@@M@@"])
        assert missing == []
        assert result == table

    def test_counts_dropped_placeholders(self) -> None:
        from worker.tasks import _restore_tables

        result, missing = _restore_tables("no marker here", ["<table/>"], ["@@M@@"])
        assert missing == ["<table/>"]
        assert result == "no marker here"

    def test_replaces_decorated_and_bare_occurrences(self) -> None:
        """A marker that survives both on its own line and inline must be
        fully substituted — no raw marker may reach the output."""
        from worker.tasks import _restore_tables

        result, missing = _restore_tables(
            "## @@M@@\n\nprose @@M@@ inline\n", ["<T/>"], ["@@M@@"]
        )
        assert "@@M@@" not in result
        assert result.count("<T/>") == 2
        assert missing == []


# ---------------------------------------------------------------------------
# Pages that are mostly one table
# ---------------------------------------------------------------------------

# A data page whose only real content is a table, wrapped in a nav menu with
# an unclosed <div> inside an <li> (the ilmateenistus.ee "andmed tabelis"
# pages). lxml nests everything after that menu inside <nav>; html5lib, like
# a browser, does not.
_TABLE_PAGE = (
    "<html><body>"
    '<a class="skip-link" href="#main">Skip to content</a>'
    "<nav><ul><li><div>Menu</li></ul></nav>"
    "<section><h2>Coast</h2><table>"
    '<thead><tr><th rowspan="2">Station</th><th colspan="2">10 min mean</th></tr>'
    "<tr><th>Direction</th><th>Speed</th></tr></thead>"
    "<tbody><tr><td>Kihnu</td><td>279</td><td>2,2</td></tr>"
    "<tr><td>Vilsandi</td><td>335</td><td>6,7</td></tr>"
    "<tr><td>Dirhami</td><td>324</td><td>7,6</td></tr></tbody>"
    "</table></section></body></html>"
)


class TestTableOnlyPages:
    def test_malformed_menu_does_not_swallow_the_table(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", _TABLE_PAGE, use_llm=False)
        result, _ = clean_html(entity, None, None)
        assert 'colspan="2"' in result and 'rowspan="2"' in result
        assert "Vilsandi" in result
        assert "|" not in result

    def test_bs_does_not_strip_table_nested_into_nav_by_parser(self) -> None:
        """Under lxml the table lands inside <nav>, which the fallback
        decomposes as boilerplate along with the table."""
        from worker.tasks import _beautifulsoup_extract

        assert "Vilsandi" in _beautifulsoup_extract(_TABLE_PAGE)

    def test_trafilatura_dropping_the_main_table_counts_as_failure(self) -> None:
        """Leftovers smaller than the dropped table (a lone skip link) must
        return None so clean_html falls back instead of saving them."""
        from worker.tasks import _trafilatura_extract

        with patch("worker.tasks.trafilatura.extract", return_value="Skip to content"):
            assert _trafilatura_extract(_TABLE_PAGE) is None

    def test_trafilatura_pruning_a_small_table_is_still_accepted(self) -> None:
        from worker.tasks import _trafilatura_extract

        prose = "A long article paragraph about the coast. " * 20
        with patch("worker.tasks.trafilatura.extract", return_value=prose):
            # markdownify (which writes the Markdown) trims the trailing space.
            assert _trafilatura_extract(_TABLE_PAGE) == prose.strip()

    def test_bs_falls_back_to_markdownify_when_partition_drops_table(self) -> None:
        from unstructured.documents.elements import Text

        from worker.tasks import _beautifulsoup_extract

        with patch(
            "worker.tasks.partition_html", return_value=[Text("Skip to content")]
        ):
            result = _beautifulsoup_extract(_TABLE_PAGE)
        assert 'colspan="2"' in result
        assert "Dirhami" in result


_PAGE_URL = "https://www.example.ee/et/pere/toetused"
_LINK_PAGE = (
    "<html><body><nav><a href='/'>Avaleht</a></nav><main>"
    "<h1>Peretoetused</h1>"
    "<p>Peretoetuste kohta loe lähemalt <a href='/toetused/lapsetoetus'>"
    "lapsetoetuse lehelt</a> ja vaata ka <a href='https://www.ska.ee/pere'>"
    "SKA kodulehte</a>. See lõik on piisavalt pikk, et seda peetaks "
    "põhisisuks, sest siin on mitu lauset teksti.</p>"
    "<p><img src='/files/skeem.png' alt='Toetuste skeem'></p>"
    "<p><img src='data:image/gif;base64,R0lGOD' data-src='lazy.jpg' alt='Laisk'></p>"
    "<p>Teine lõik selgitab taotlemise korda pikemalt ja sisaldab samuti "
    "olulist infot inimestele, kes soovivad toetust taotleda.</p>"
    "<table><tr><th>Toetus</th><th>Summa</th></tr>"
    "<tr><td><a href='vorm.pdf'>Lapsetoetus</a></td><td>80 €</td></tr></table>"
    "</main></body></html>"
)


class TestLinksAndImages:
    """Cleaned text is read away from its page: link and image targets must
    survive extraction, as absolute URLs."""

    def test_inline_image_does_not_cost_its_paragraph(self) -> None:
        """trafilatura drops a paragraph's text when an image sits inside it."""
        from worker.tasks import _trafilatura_extract

        html = (
            f"<html><body><main><h1>T</h1><p>{_LONG_PARA}</p>"
            "<p><img src='/logo.png' alt='Kokkuleppe logo'> Liitusime "
            f"<strong>mitmekesisuse kokkuleppega</strong>. {_LONG_PARA}</p>"
            f"<p>{_LONG_PARA}</p></main></body></html>"
        )
        result = _trafilatura_extract(html, _PAGE_URL) or ""
        assert "Liitusime" in result
        assert "![Kokkuleppe logo](https://www.example.ee/logo.png)" in result

    def test_resolve_page_urls(self) -> None:
        from bs4 import BeautifulSoup

        from worker.tasks import _resolve_page_urls

        soup = BeautifulSoup(
            "<a href='a/b'>x</a><a href='#top'>t</a><a href='mailto:x@y.ee'>m</a>"
            "<a href='javascript:void(0)'>js</a>"
            "<img src='i.png'><img data-lazy-src='/l.png'>",
            "html.parser",
        )
        _resolve_page_urls(soup, _PAGE_URL)
        hrefs = [a["href"] for a in soup.find_all("a")]
        assert hrefs == [
            "https://www.example.ee/et/pere/a/b",
            "#top",
            "mailto:x@y.ee",
        ]
        assert "js" in soup.get_text()
        assert [i["src"] for i in soup.find_all("img")] == [
            "https://www.example.ee/et/pere/i.png",
            "https://www.example.ee/l.png",
        ]

    def test_base_href_wins_over_page_url(self) -> None:
        from bs4 import BeautifulSoup

        from worker.tasks import _resolve_page_urls

        soup = BeautifulSoup(
            "<head><base href='/sisu/'></head><a href='x.pdf'>x</a>", "html.parser"
        )
        _resolve_page_urls(soup, _PAGE_URL)
        assert soup.a["href"] == "https://www.example.ee/sisu/x.pdf"

    def test_relative_urls_kept_without_page_url(self) -> None:
        from bs4 import BeautifulSoup

        from worker.tasks import _resolve_page_urls

        soup = BeautifulSoup("<a href='/x'>x</a>", "html.parser")
        _resolve_page_urls(soup, None)
        assert soup.a["href"] == "/x"

    @pytest.mark.parametrize("extractor", ["trafilatura", "beautifulsoup"])
    def test_extractors_keep_links_and_images(self, extractor: str) -> None:
        from worker.tasks import _beautifulsoup_extract, _trafilatura_extract

        fn = _trafilatura_extract if extractor == "trafilatura" else _beautifulsoup_extract
        result = fn(_LINK_PAGE, url=_PAGE_URL) or ""
        assert "[lapsetoetuse lehelt](https://www.example.ee/toetused/lapsetoetus)" in result
        assert "[SKA kodulehte](https://www.ska.ee/pere)" in result
        assert "![Toetuste skeem](https://www.example.ee/files/skeem.png)" in result
        assert "https://www.example.ee/et/pere/lazy.jpg" in result
        assert 'href="https://www.example.ee/et/pere/vorm.pdf"' in result
        assert "Avaleht" not in result

    def test_bs_partition_path_keeps_links(self) -> None:
        """partition_html keeps text only; links must reach it pre-rendered."""
        from unstructured.documents.elements import NarrativeText

        from worker.tasks import _beautifulsoup_extract

        seen: list[str] = []

        def fake_partition(*, text: str, **_: object) -> list:
            seen.append(text)
            return [NarrativeText("x " * 400)]

        with patch("worker.tasks.partition_html", side_effect=fake_partition):
            _beautifulsoup_extract(_LINK_PAGE, url=_PAGE_URL)
        assert "[SKA kodulehte](https://www.ska.ee/pere)" in seen[0]
        assert "<table" not in seen[0]

    def test_link_urls_do_not_count_as_kept_text(self) -> None:
        from worker.tasks import _visible_text_len

        assert _visible_text_len("[abc](https://example.ee/very/long/path)") == len(
            "[abc]"
        )

    def test_llm_receives_absolute_urls_and_is_told_to_keep_them(self) -> None:
        from worker.tasks import _EXTRACT_SYSTEM, _llm_extract

        client = MagicMock()
        client.chat.completions.create.return_value.choices[0].finish_reason = "stop"
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = "x " * 400
        _llm_extract(client, "dep", _LINK_PAGE, url=_PAGE_URL)
        sent = client.chat.completions.create.call_args.kwargs["messages"][-1]
        assert 'href="https://www.example.ee/toetused/lapsetoetus"' in sent["content"]
        assert 'src="https://www.example.ee/files/skeem.png"' in sent["content"]
        assert "[text](url)" in _EXTRACT_SYSTEM

    def test_clean_html_passes_page_url(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", _LINK_PAGE, use_llm=False)
        entity.url = _PAGE_URL
        result, _ = clean_html(entity, None, None)
        assert "https://www.example.ee/files/skeem.png" in result


class TestLLMExtractTables:
    """The LLM never sees or writes table markup: tables go out as
    placeholders and the original HTML is restored into its answer."""

    @staticmethod
    def _client_echoing_placeholders(answer_template: str) -> MagicMock:
        client = MagicMock()

        def reply(*, model: str, messages: list[dict]) -> MagicMock:
            from worker.tasks import _TABLE_PLACEHOLDER_PREFIX

            sent = messages[-1]["content"]
            marker = next(
                word
                for word in sent.replace("<", " ").replace(">", " ").split()
                if word.startswith(_TABLE_PLACEHOLDER_PREFIX)
            )
            response = MagicMock()
            response.choices[0].finish_reason = "stop"
            response.choices[0].message.content = answer_template.format(marker)
            return response

        client.chat.completions.create.side_effect = reply
        return client

    def test_tables_are_sent_as_placeholders_and_restored(self) -> None:
        from worker.tasks import _llm_extract

        client = self._client_echoing_placeholders("## Coast\n\n{}\n")
        result = _llm_extract(client, "dep", _TABLE_PAGE)

        sent = client.chat.completions.create.call_args.kwargs["messages"][-1]
        assert "<table" not in sent["content"]
        assert 'colspan="2"' in result.content and "Kihnu" in result.content

    def test_answer_that_drops_the_main_table_is_rejected(self) -> None:
        from worker.tasks import _llm_extract

        client = self._client_echoing_placeholders("Skip to content")
        result = _llm_extract(client, "dep", _TABLE_PAGE)
        assert result.status == "error"
        assert result.content == ""

    def test_prompt_forbids_pipe_tables(self) -> None:
        from worker.tasks import _EXTRACT_SYSTEM

        assert "Never write a table yourself" in _EXTRACT_SYSTEM
        assert "may you use a Markdown pipe table" not in _EXTRACT_SYSTEM


# ---------------------------------------------------------------------------
# Markdown pipe tables -> HTML (PDF via pymupdf4llm, stray LLM output)
# ---------------------------------------------------------------------------


class TestMarkdownTablesToHtml:
    def test_pymupdf4llm_table_becomes_html(self) -> None:
        from worker.tasks import markdown_tables_to_html

        text = (
            "Intro.\n\n"
            "|Name|Rate|Due|\n|---|---|---|\n"
            "|Income tax|22%|15 Mar|\n|Social tax|33%|10th|\n\n"
            "After."
        )
        result = markdown_tables_to_html(text)
        assert "|" not in result
        assert "<th>Name</th>" in result
        assert "<td>Social tax</td><td>33%</td><td>10th</td>" in result
        assert result.startswith("Intro.\n\n<table>")
        assert result.endswith("</table>\n\nAfter.")

    def test_cells_are_escaped_but_br_survives(self) -> None:
        from worker.tasks import markdown_tables_to_html

        text = "| A | B |\n| :-- | --: |\n| x<br>y | a \\| b & <c> |\n"
        result = markdown_tables_to_html(text)
        assert "<td>x<br/>y</td>" in result
        assert "<td>a | b &amp; &lt;c&gt;</td>" in result

    def test_short_rows_are_padded_long_rows_truncated(self) -> None:
        from worker.tasks import markdown_tables_to_html

        text = "| A | B |\n|---|---|\n| 1 |\n| 1 | 2 | 3 |\n"
        result = markdown_tables_to_html(text)
        assert "<tr><td>1</td><td></td></tr>" in result
        assert "<td>3</td>" not in result

    @pytest.mark.parametrize(
        "text",
        [
            "Heading\n---\n\nprose | with a pipe\n",  # setext heading
            "a | b\n\n---\n",  # thematic break, blank line between
            "| A | B |\n|---|---|---|\n| 1 | 2 |\n",  # delimiter width mismatch
            "```\n| A | B |\n|---|---|\n```\n",  # fenced code
        ],
    )
    def test_non_tables_are_left_alone(self, text: str) -> None:
        from worker.tasks import markdown_tables_to_html

        assert markdown_tables_to_html(text) == text

    def test_pdf_route_writes_html_tables(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        entity = _make_entity(tmp_path, ".pdf", "unused", use_llm=False)
        pipe_table = "# Report\n\n| A | B |\n|---|---|\n| 1 | 2 |\n"

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.clean_pdf", return_value=pipe_table),
            patch("worker.tasks.extract_images", return_value=[]),
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        cleaned = (tmp_path / "cleaned.txt").read_text(encoding="utf-8")
        assert "<table>" in cleaned and "<td>2</td>" in cleaned
        assert "|---|" not in cleaned


# ---------------------------------------------------------------------------
# DOCX / PPTX merged-cell fidelity
# ---------------------------------------------------------------------------


class TestOfficeTableMerges:
    """
    Unstructured's text_as_html walks the logical cell grid, so a merged cell
    loses its span — and in DOCX its text is repeated once per covered column.
    We re-render those tables from the source file instead.
    """

    @staticmethod
    def _docx_with_merges(path: Path) -> Path:
        from docx import Document

        doc = Document()
        table = doc.add_table(rows=3, cols=3)
        for i, head in enumerate(("Aasta", "Summa", "Markus")):
            table.rows[0].cells[i].text = head
        table.rows[1].cells[0].merge(table.rows[1].cells[2]).text = "Kehtib koigile"
        for i, val in enumerate(("2024", "700", "ok")):
            table.rows[2].cells[i].text = val
        doc.save(path.as_posix())
        return path

    def test_docx_colspan_preserved_and_text_not_duplicated(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_any_file

        entity = MagicMock()
        entity.file_path = self._docx_with_merges(tmp_path / "merged.docx")
        result = clean_any_file(entity)

        assert 'colspan="3"' in result
        assert result.count("Kehtib koigile") == 1

    def test_docx_rowspan_preserved(self, tmp_path: Path) -> None:
        from docx import Document

        from worker.tasks import clean_any_file

        path = tmp_path / "vmerge.docx"
        doc = Document()
        table = doc.add_table(rows=3, cols=2)
        table.rows[0].cells[0].text = "H1"
        table.rows[0].cells[1].text = "H2"
        table.cell(1, 0).merge(table.cell(2, 0)).text = "Spans two rows"
        table.cell(1, 1).text = "b1"
        table.cell(2, 1).text = "b2"
        doc.save(path.as_posix())

        entity = MagicMock()
        entity.file_path = path
        result = clean_any_file(entity)

        assert 'rowspan="2"' in result
        assert result.count("Spans two rows") == 1

    def test_pptx_colspan_preserved(self, tmp_path: Path) -> None:
        from pptx import Presentation
        from pptx.util import Inches

        from worker.tasks import clean_any_file

        path = tmp_path / "merged.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        table = slide.shapes.add_table(
            2, 3, Inches(0.5), Inches(0.5), Inches(8), Inches(2)
        ).table
        for i, head in enumerate(("A", "B", "C")):
            table.cell(0, i).text = head
        table.cell(1, 0).merge(table.cell(1, 2))
        table.cell(1, 0).text = "Merged across"
        prs.save(path.as_posix())

        entity = MagicMock()
        entity.file_path = path
        result = clean_any_file(entity)

        assert 'colspan="3"' in result
        assert result.count("Merged across") == 1

    def test_pptx_tables_paired_by_position_not_z_order(self, tmp_path: Path) -> None:
        """When two tables are added in a z-order that differs from their
        visual (top, left) order, the source-side loader must sort by
        position so it lines up with Unstructured. Otherwise the count
        check passes (both sides see 2 tables) but the pairing swaps
        them, and each Table element gets the OTHER table's HTML."""
        from pptx import Presentation
        from pptx.util import Inches
        from unstructured.documents.elements import Table as UTable
        from unstructured.partition.auto import partition

        from worker.tasks import _apply_source_table_html

        path = tmp_path / "z_order.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        # LOWER table added first (higher `top`, so later in position order).
        lower = slide.shapes.add_table(
            1, 2, Inches(1), Inches(4), Inches(4), Inches(1)
        ).table
        lower.cell(0, 0).text = "LOWER"
        lower.cell(0, 1).text = "2"
        # UPPER table added second (smaller `top`, so first in position order).
        upper = slide.shapes.add_table(
            1, 2, Inches(1), Inches(1), Inches(4), Inches(1)
        ).table
        upper.cell(0, 0).text = "UPPER"
        upper.cell(0, 1).text = "1"
        prs.save(path.as_posix())

        elements = partition(filename=path.as_posix())
        _apply_source_table_html(path, elements)

        tables = [el for el in elements if isinstance(el, UTable)]
        assert len(tables) == 2
        # Each Table element must carry its OWN table's HTML.
        for el in tables:
            html = el.metadata.text_as_html
            assert html is not None
            if "UPPER" in el.text:
                assert "UPPER" in html and "LOWER" not in html, (
                    f"UPPER element paired with wrong HTML: {html!r}"
                )
            elif "LOWER" in el.text:
                assert "LOWER" in html and "UPPER" not in html, (
                    f"LOWER element paired with wrong HTML: {html!r}"
                )

    def test_pptx_empty_table_and_grouped_table_pair_correctly(
        self, tmp_path: Path
    ) -> None:
        """Unstructured drops empty tables and flattens group shapes. If
        `_pptx_tables` keeps empty tables and doesn't descend into groups,
        the two sequences count differently AND, worse, when they happen
        to have the same count the empty table's HTML gets bound to a
        content table's element. Sort-by-position + flatten-groups +
        skip-empty-tables fixes this; the per-pair text safety net keeps
        it fixed if Unstructured's internals ever drift."""
        from pptx import Presentation
        from pptx.util import Inches
        from unstructured.documents.elements import Table as UTable
        from unstructured.partition.auto import partition

        from worker.tasks import _apply_source_table_html

        path = tmp_path / "empty_and_grouped.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        # An empty table (Unstructured drops it because it carries no text).
        slide.shapes.add_table(1, 1, Inches(1), Inches(1), Inches(2), Inches(0.5))
        # A content-bearing table.
        frame = slide.shapes.add_table(
            1, 1, Inches(1), Inches(3), Inches(2), Inches(0.5)
        )
        frame.table.cell(0, 0).text = "GROUPED"
        # Move the content table into a fresh group shape. Unstructured
        # flattens groups; the loader must too, or the content table will
        # never be seen.
        group = slide.shapes.add_group_shape()
        group._element.append(frame._element)
        prs.save(path.as_posix())

        elements = partition(filename=path.as_posix())
        _apply_source_table_html(path, elements)

        tables = [el for el in elements if isinstance(el, UTable)]
        assert len(tables) >= 1, "Unstructured should surface the content table"
        for el in tables:
            if "GROUPED" in el.text:
                html = el.metadata.text_as_html
                assert html is not None
                assert "GROUPED" in html, (
                    f"GROUPED element paired with wrong HTML: {html!r}"
                )
                break
        else:
            raise AssertionError("no GROUPED Table element surfaced")

    def test_table_count_mismatch_keeps_unstructured_rendering(
        self, tmp_path: Path
    ) -> None:
        """Positional matching is only safe when both sides agree on how many
        tables there are; otherwise leave Unstructured's version alone."""
        from worker.tasks import _apply_source_table_html

        path = self._docx_with_merges(tmp_path / "merged.docx")
        element = Table(text="original")
        element.metadata.text_as_html = "<table>original</table>"
        # Two Table elements vs one table in the document.
        _apply_source_table_html(path, [element, element])
        assert element.metadata.text_as_html == "<table>original</table>"

    def test_unreadable_source_leaves_elements_untouched(self, tmp_path: Path) -> None:
        from worker.tasks import _apply_source_table_html

        broken = tmp_path / "broken.docx"
        broken.write_text("not a real docx", encoding="utf-8")
        element = Table(text="original")
        element.metadata.text_as_html = "<table>original</table>"
        _apply_source_table_html(broken, [element])
        assert element.metadata.text_as_html == "<table>original</table>"

    def test_nested_table_content_is_preserved(self, tmp_path: Path) -> None:
        """A table inside a cell must be rendered as a nested table, not
        dropped — reading only the cell's text loses it entirely."""
        from docx import Document

        from worker.tasks import clean_any_file

        path = tmp_path / "nested.docx"
        doc = Document()
        outer = doc.add_table(rows=1, cols=1)
        inner = outer.cell(0, 0).add_table(rows=1, cols=2)
        inner.cell(0, 0).text = "Inner A"
        inner.cell(0, 1).text = "Inner B"
        outer.cell(0, 0).paragraphs[0].text = "Outer"
        doc.save(path.as_posix())

        entity = MagicMock()
        entity.file_path = path
        result = clean_any_file(entity)

        assert "Inner A" in result and "Inner B" in result
        assert "Outer" in result
        assert result.count("<table>") == 2

    def test_tbl_header_false_is_not_a_header_row(self, tmp_path: Path) -> None:
        from docx import Document
        from docx.oxml.ns import qn

        from worker.tasks import _docx_table_to_html

        doc = Document()
        table = doc.add_table(rows=1, cols=1)
        table.rows[0].cells[0].text = "not a header"
        tr_props = table.rows[0]._tr.get_or_add_trPr()
        tr_props.append(tr_props.makeelement(qn("w:tblHeader"), {qn("w:val"): "false"}))
        assert "<th" not in _docx_table_to_html(table)

    def test_multi_paragraph_cell_uses_line_breaks(self, tmp_path: Path) -> None:
        from docx import Document

        from worker.tasks import _docx_table_to_html

        doc = Document()
        table = doc.add_table(rows=1, cols=1)
        cell = table.cell(0, 0)
        cell.text = "line one"
        cell.add_paragraph("line two")
        assert "line one<br/>line two" in _docx_table_to_html(table)

    def test_cell_text_is_html_escaped(self, tmp_path: Path) -> None:
        from docx import Document

        from worker.tasks import clean_any_file

        path = tmp_path / "escape.docx"
        doc = Document()
        table = doc.add_table(rows=1, cols=1)
        table.rows[0].cells[0].text = "a < b & c"
        doc.save(path.as_posix())

        entity = MagicMock()
        entity.file_path = path
        result = clean_any_file(entity)
        assert "&lt;" in result and "&amp;" in result


# ---------------------------------------------------------------------------
# clean_html — routing logic (no real LLM)
# ---------------------------------------------------------------------------


class TestCleanHtmlRouting:
    def test_no_llm_uses_trafilatura_when_successful(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        html = """<html><body><main>
          <h1>Retirement Reform</h1>
          <p>The retirement age will increase to 65 starting in 2026 for all workers
          born after 1970. This change affects approximately 2 million citizens.</p>
          <p>Early retirement remains available at 60 with a 10% benefit reduction.</p>
        </main></body></html>"""
        entity = _make_entity(tmp_path, ".html", html, use_llm=False)

        with patch(
            "worker.tasks._deterministic_extract",
            return_value="# Extracted\n\nGood content.",
        ) as mock_extract:
            result, report = clean_html(entity, client=None, deployment=None)

        mock_extract.assert_called_once()
        assert result == "# Extracted\n\nGood content."

    def test_no_llm_falls_back_to_beautifulsoup_when_trafilatura_empty(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path, ".html", "<html><body><main><p>Hello</p></main></body></html>"
        )

        with (
            patch("worker.tasks._deterministic_extract", return_value=None),
            patch(
                "worker.tasks._beautifulsoup_extract", return_value="BS result"
            ) as mock_bs,
        ):
            result, report = clean_html(entity, client=None, deployment=None)

        mock_bs.assert_called_once()
        assert result == "BS result"

    def test_use_llm_passes_when_eval_passes(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><p>text</p></body></html>",
            use_llm=True,
            use_llm_correction=False,
        )
        client = MagicMock()

        with (
            patch("worker.tasks._deterministic_extract", return_value="Good extraction"),
            patch(
                "worker.tasks._llm_evaluate", return_value=_eval("pass", "looks good")
            ),
        ):
            result, report = clean_html(entity, client=client, deployment="dep")

        assert result == "Good extraction"

    def test_use_llm_falls_back_to_bs_when_eval_fails_no_correction(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><p>text</p></body></html>",
            use_llm=True,
            use_llm_correction=False,
        )
        client = MagicMock()

        with (
            patch("worker.tasks._deterministic_extract", return_value="Bad extraction"),
            patch(
                "worker.tasks._llm_evaluate",
                return_value=_eval("fail", "too noisy", "nav"),
            ),
            patch(
                "worker.tasks._beautifulsoup_extract", return_value="BS fallback"
            ) as mock_bs,
        ):
            result, report = clean_html(entity, client=client, deployment="dep")

        mock_bs.assert_called_once()
        assert result == "BS fallback"

    def test_use_llm_correction_uses_llm_extract_when_eval_fails(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><p>text</p></body></html>",
            use_llm=True,
            use_llm_correction=True,
        )
        client = MagicMock()

        with (
            patch("worker.tasks._deterministic_extract", return_value="Bad extraction"),
            patch(
                "worker.tasks._llm_evaluate",
                return_value=_eval("fail", "too noisy", "nav"),
            ),
            patch(
                "worker.tasks._llm_extract",
                return_value=_extraction("success", "LLM corrected content"),
            ) as mock_llm_ext,
        ):
            result, report = clean_html(entity, client=client, deployment="dep")

        mock_llm_ext.assert_called_once()
        assert result == "LLM corrected content"

    def test_use_llm_correction_falls_back_to_bs_when_llm_extract_empty(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><p>text</p></body></html>",
            use_llm=True,
            use_llm_correction=True,
        )
        client = MagicMock()

        with (
            patch("worker.tasks._deterministic_extract", return_value="Bad extraction"),
            patch(
                "worker.tasks._llm_evaluate",
                return_value=_eval("fail", "too noisy", "nav"),
            ),
            patch("worker.tasks._llm_extract", return_value=_extraction("empty")),
            patch(
                "worker.tasks._beautifulsoup_extract", return_value="BS last resort"
            ) as mock_bs,
        ):
            result, report = clean_html(entity, client=client, deployment="dep")

        mock_bs.assert_called_once()
        assert result == "BS last resort"

    def test_correction_without_use_llm_logs_warning_and_ignores_correction(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><p>text</p></body></html>",
            use_llm=False,
            use_llm_correction=True,
        )

        with (
            patch("worker.tasks._deterministic_extract", return_value="Traf result"),
            caplog.at_level(logging.WARNING, logger="worker.tasks"),
        ):
            result, report = clean_html(entity, client=None, deployment=None)

        assert result == "Traf result"
        assert any("use_llm_correction=True" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# LLM helpers — error handling
# ---------------------------------------------------------------------------


class TestLLMHelpers:
    def test_llm_evaluate_returns_false_on_api_error(self) -> None:
        from worker.tasks import _llm_evaluate
        from openai import APIError

        client = MagicMock()
        client.chat.completions.create.side_effect = APIError(
            message="rate limit", request=MagicMock(), body=None
        )
        evaluation = _llm_evaluate(client, "dep", "some markdown")
        assert evaluation.passed is False
        assert evaluation.verdict == "error"
        assert "LLM API error" in evaluation.reason

    def test_llm_evaluate_returns_false_on_json_decode_error(self) -> None:
        from worker.tasks import _llm_evaluate

        client = MagicMock()
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = "not json"
        evaluation = _llm_evaluate(client, "dep", "some markdown")
        assert evaluation.passed is False
        assert evaluation.verdict == "error"
        assert "non-JSON" in evaluation.reason

    def test_llm_evaluate_parses_pass_true(self) -> None:
        from worker.tasks import _llm_evaluate

        client = MagicMock()
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = '{"pass": true, "reason": "looks great"}'
        evaluation = _llm_evaluate(client, "dep", "some markdown")
        assert evaluation.passed is True
        assert evaluation.verdict == "pass"
        assert evaluation.reason == "looks great"
        assert evaluation.category is None

    def test_llm_evaluate_parses_pass_false(self) -> None:
        from worker.tasks import _llm_evaluate

        client = MagicMock()
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = (
            '{"pass": false, "reason": "too noisy", "category": "cookie"}'
        )
        evaluation = _llm_evaluate(client, "dep", "some markdown")
        assert evaluation.passed is False
        assert evaluation.verdict == "fail"
        assert evaluation.reason == "too noisy"
        assert evaluation.category == "cookie"

    def test_llm_extract_returns_empty_string_on_api_error(self) -> None:
        from worker.tasks import _llm_extract
        from openai import APIError

        client = MagicMock()
        client.chat.completions.create.side_effect = APIError(
            message="timeout", request=MagicMock(), body=None
        )
        result = _llm_extract(client, "dep", "<html></html>")
        assert result.status == "error"
        assert result.content == ""
        assert result.error is not None
        assert "LLM API error during re-extraction" in result.error

    def test_llm_extract_oversized_input_is_not_an_error(self) -> None:
        """Skipping an oversized page is deliberate, not a failure to report."""
        from worker.tasks import _llm_extract

        client = MagicMock()
        with patch("worker.tasks._LLM_INPUT_TOKEN_CEILING", 0):
            result = _llm_extract(client, "dep", "<html><body><p>x</p></body></html>")
        client.chat.completions.create.assert_not_called()
        assert result.status == "error"
        assert result.error is None

    def test_llm_extract_returns_content(self) -> None:
        from worker.tasks import _llm_extract

        client = MagicMock()
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = "# Extracted\n\nContent here."
        result = _llm_extract(client, "dep", "<html><body><p>x</p></body></html>")
        assert result.status == "success"
        assert result.content == "# Extracted\n\nContent here."


class TestLLMEvaluateParsing:
    @staticmethod
    def _client(content: str) -> MagicMock:
        client = MagicMock()
        response = client.chat.completions.create.return_value
        response.choices[0].message.content = content
        response.usage.prompt_tokens = 1200
        response.usage.completion_tokens = 35
        return client

    def test_unknown_category_becomes_other(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"pass": false, "reason": "x", "category": "Ads"}')
        assert _llm_evaluate(client, "dep", "md").category == "other"

    def test_missing_category_on_fail_becomes_other(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"pass": false, "reason": "x"}')
        evaluation = _llm_evaluate(client, "dep", "md")
        assert evaluation.verdict == "fail"
        assert evaluation.category == "other"

    def test_category_is_normalised(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"pass": false, "reason": "x", "category": " NAV "}')
        assert _llm_evaluate(client, "dep", "md").category == "nav"

    def test_category_ignored_on_pass(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"pass": true, "reason": "ok", "category": "nav"}')
        assert _llm_evaluate(client, "dep", "md").category is None

    def test_json_without_pass_key_is_error(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"reason": "x"}')
        assert _llm_evaluate(client, "dep", "md").verdict == "error"

    def test_non_object_json_is_error(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client("[1, 2]")
        assert _llm_evaluate(client, "dep", "md").verdict == "error"

    def test_token_usage_captured(self) -> None:
        from worker.tasks import _llm_evaluate

        client = self._client('{"pass": true, "reason": "ok"}')
        evaluation = _llm_evaluate(client, "dep", "md")
        assert evaluation.prompt_tokens == 1200
        assert evaluation.completion_tokens == 35

    def test_extract_token_usage_and_empty_status(self) -> None:
        from worker.tasks import _llm_extract

        client = self._client("   ")
        extraction = _llm_extract(client, "dep", "<html></html>")
        assert extraction.status == "empty"
        assert extraction.prompt_tokens == 1200


class TestCleanHtmlReport:
    """clean_html must describe the path it took in the returned CleaningReport."""

    HTML = "<html><body><p>text</p></body></html>"

    def test_no_llm_trafilatura(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML)
        with patch("worker.tasks._trafilatura_extract", return_value="Traf"):
            _, report = clean_html(entity, client=None, deployment=None)

        assert report.extraction_method == "trafilatura"
        assert report.quality_control is None
        assert report.evaluation is None

    def test_no_llm_beautifulsoup(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML)
        with (
            patch("worker.tasks._trafilatura_extract", return_value=None),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
        ):
            _, report = clean_html(entity, client=None, deployment=None)

        assert report.extraction_method == "beautifulsoup"

    def test_basic_pass(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML, use_llm=True)
        evaluation = _eval("pass", "ok")
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=evaluation),
        ):
            _, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert report.quality_control == "basic"
        assert report.evaluated_method == "trafilatura"
        assert report.extraction_method == "trafilatura"
        assert report.llm_model == "dep"
        assert report.evaluation is evaluation
        assert report.extraction is None
        assert report.deterministic_text is None

    def test_basic_fail_falls_back_to_beautifulsoup(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML, use_llm=True)
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("fail", "x", "nav")),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
        ):
            _, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert report.evaluated_method == "trafilatura"
        assert report.extraction_method == "beautifulsoup"
        assert report.evaluation.category == "nav"
        assert report.deterministic_text is None

    def test_evaluated_method_is_beautifulsoup_when_trafilatura_empty(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML, use_llm=True)
        with (
            patch("worker.tasks._trafilatura_extract", return_value=None),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("pass", "ok")),
        ):
            _, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert report.evaluated_method == "beautifulsoup"
        assert report.extraction_method == "beautifulsoup"

    def test_comprehensive_fail_keeps_deterministic_text(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path, ".html", self.HTML, use_llm=True, use_llm_correction=True
        )
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("fail", "x", "nav")),
            patch(
                "worker.tasks._llm_extract",
                return_value=_extraction("success", "LLM text"),
            ),
        ):
            text, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert text == "LLM text"
        assert report.quality_control == "comprehensive"
        assert report.extraction_method == "llm"
        assert report.extraction.status == "success"
        assert report.deterministic_text == "Traf"

    def test_comprehensive_error_verdict_still_reextracts(self, tmp_path: Path) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path, ".html", self.HTML, use_llm=True, use_llm_correction=True
        )
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("error", "api")),
            patch(
                "worker.tasks._llm_extract",
                return_value=_extraction("success", "LLM text"),
            ) as mock_extract,
        ):
            text, report = clean_html(entity, client=MagicMock(), deployment="dep")

        mock_extract.assert_called_once()
        assert text == "LLM text"
        assert report.evaluation.verdict == "error"

    def test_comprehensive_empty_extract_has_no_deterministic_text(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_html

        entity = _make_entity(
            tmp_path, ".html", self.HTML, use_llm=True, use_llm_correction=True
        )
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("fail", "x")),
            patch("worker.tasks._llm_extract", return_value=_extraction("empty")),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
        ):
            _, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert report.extraction_method == "beautifulsoup"
        assert report.extraction.status == "empty"
        assert report.deterministic_text is None
        assert report.errors == []

    def test_fail_verdict_is_not_an_error(self, tmp_path: Path) -> None:
        """A FAIL verdict is a quality judgement, not something that went wrong."""
        from worker.tasks import clean_html

        entity = _make_entity(tmp_path, ".html", self.HTML, use_llm=True)
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("fail", "x", "nav")),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
        ):
            _, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert report.errors == []

    def test_llm_errors_are_collected(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from worker.tasks import LLMExtraction, clean_html

        entity = _make_entity(
            tmp_path, ".html", self.HTML, use_llm=True, use_llm_correction=True
        )
        extraction = LLMExtraction(
            "error", error="LLM API error during re-extraction: 404"
        )
        with (
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch(
                "worker.tasks._llm_evaluate",
                return_value=_eval("error", "LLM API error during evaluation: 404"),
            ),
            patch("worker.tasks._llm_extract", return_value=extraction),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS"),
            caplog.at_level(logging.ERROR, logger="worker.tasks"),
        ):
            text, report = clean_html(entity, client=MagicMock(), deployment="dep")

        assert text == "BS"
        assert report.errors == [
            "LLM API error during evaluation: 404",
            "LLM API error during re-extraction: 404",
        ]
        # The evaluation error is logged at ERROR, not INFO, so the log and
        # the report agree on what counts as an error.
        assert any(
            r.levelno == logging.ERROR and "LLM evaluation ERROR" in r.message
            for r in caplog.records
        )


class TestCleaningReportPersistence:
    @staticmethod
    def _ok_response() -> MagicMock:
        resp = MagicMock()
        resp.json.return_value = {"response": "http://mock/file"}
        resp.raise_for_status.return_value = None
        return resp

    @staticmethod
    def _report_calls(mock_post: MagicMock) -> list:
        return [
            c for c in mock_post.call_args_list if "add-cleaning-report" in c.args[0]
        ]

    def test_report_sent_after_cleaning(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        entity = _make_entity(tmp_path, ".txt", "Some text.\n")
        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
        ):
            mock_post.return_value = self._ok_response()
            clean_file_task(entity)

        calls = self._report_calls(mock_post)
        assert len(calls) == 1
        payload = calls[0].kwargs["json"]
        assert payload["source_file_base_id"] == "test-id"
        assert payload["extraction_method"] == "plain_text"
        assert payload["file_type"] == ".txt"
        assert payload["cleaned_data_url"] == "http://mock/file"
        # No LLM -> LLM fields empty (Resql turns "" into NULL)
        assert payload["llm_verdict"] == ""
        assert payload["eval_prompt_tokens"] == ""
        assert payload["quality_control"] == ""
        assert all(isinstance(v, str) for v in payload.values())
        # Report is sent after the source file has been updated
        paths = [c.args[0] for c in mock_post.call_args_list]
        assert any(
            "update-cleaned-file" in p for p in paths[: paths.index(calls[0].args[0])]
        )

    def test_llm_fields_in_payload(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task, LLMEvaluation

        entity = _make_entity(tmp_path, ".html", "<html></html>", use_llm=True)
        evaluation = LLMEvaluation(
            "fail", "menu in text", "nav", prompt_tokens=900, completion_tokens=20
        )
        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.get_vault_secrets"),
            patch("worker.tasks._make_openai_client"),
            patch("worker.tasks._trafilatura_extract", return_value="Traf"),
            patch("worker.tasks._beautifulsoup_extract", return_value="BS text"),
            patch("worker.tasks._llm_evaluate", return_value=evaluation),
        ):
            mock_post.return_value = self._ok_response()
            clean_file_task(entity)

        payload = self._report_calls(mock_post)[0].kwargs["json"]
        assert payload["quality_control"] == "basic"
        assert payload["evaluated_method"] == "trafilatura"
        assert payload["extraction_method"] == "beautifulsoup"
        assert payload["llm_verdict"] == "fail"
        assert payload["llm_reason"] == "menu in text"
        assert payload["llm_issue_category"] == "nav"
        assert payload["eval_prompt_tokens"] == "900"
        assert payload["eval_completion_tokens"] == "20"
        assert payload["llm_extract_status"] == ""
        assert payload["deterministic_data_url"] == ""

    def test_comprehensive_uploads_deterministic_text(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html></html>",
            use_llm=True,
            use_llm_correction=True,
        )
        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.get_vault_secrets"),
            patch("worker.tasks._make_openai_client"),
            patch("worker.tasks._trafilatura_extract", return_value="Traf text"),
            patch("worker.tasks._llm_evaluate", return_value=_eval("fail", "x")),
            patch(
                "worker.tasks._llm_extract",
                return_value=_extraction("success", "LLM text"),
            ),
        ):
            mock_post.return_value = self._ok_response()
            clean_file_task(entity)

        assert (tmp_path / "cleaned.txt").read_text() == "LLM text"
        assert (tmp_path / "deterministic.txt").read_text() == "Traf text"
        uploaded = [
            c.kwargs["json"]["source_file_path"]
            for c in mock_post.call_args_list
            if "upload-file-sync" in c.args[0]
        ]
        assert any(p.endswith("deterministic.txt") for p in uploaded)
        payload = self._report_calls(mock_post)[0].kwargs["json"]
        assert payload["extraction_method"] == "llm"
        assert payload["llm_extract_status"] == "success"
        assert payload["deterministic_data_url"] == "http://mock/file"

    def test_report_failure_does_not_fail_cleaning(self, tmp_path: Path) -> None:
        import requests as _requests
        from worker.tasks import clean_file_task

        entity = _make_entity(tmp_path, ".txt", "Some text.\n")
        ok = self._ok_response()

        def _post(url: str, *args: object, **kwargs: object) -> MagicMock:
            if "add-cleaning-report" in url:
                raise _requests.ConnectionError("ruuter down")
            return ok

        with (
            patch("worker.tasks.requests.post", side_effect=_post),
            patch("worker.tasks.cleanup_directory") as mock_cleanup,
            patch("worker.tasks.send_error") as mock_send_error,
        ):
            clean_file_task(entity)

        # Cleaning still completes, but the failure reaches the error report.
        mock_cleanup.assert_called_once()
        mock_send_error.assert_called_once()
        assert "failed to save cleaning report" in mock_send_error.call_args.args[2]

    # -----------------------------------------------------------------
    # HTML pre-strip before LLM re-extract
    # -----------------------------------------------------------------

    def test_prestrip_drops_non_content_tags(self) -> None:
        from worker.tasks import _prestrip_html_for_llm

        html = (
            "<html><head><script>var x=1</script><style>b{}</style>"
            "<meta charset='utf-8'><link rel='stylesheet' href='/a.css'>"
            "</head><body><!-- c --><p>real content</p>"
            "<svg><path d='m0 0'/></svg><noscript>x</noscript>"
            "<iframe src='x'></iframe></body></html>"
        )
        out = _prestrip_html_for_llm(html)
        for gone in ("<script", "<style", "<meta", "<link", "<svg",
                     "<noscript", "<iframe"):
            assert gone not in out
        assert "<!-- c -->" not in out and "<!--" not in out
        assert "real content" in out

    def test_prestrip_keeps_landmark_tags(self) -> None:
        """The whole reason comprehensive-mode beats basic on hard pages is
        that the LLM sees content BS drops. Pre-strip must NOT strip the
        landmark tags BS strips -- otherwise comprehensive collapses onto
        basic."""
        from worker.tasks import _prestrip_html_for_llm

        html = (
            "<html><body>"
            "<header>H</header><nav>N</nav><aside>A</aside>"
            "<main>M</main><footer>F</footer><form>FM</form>"
            "</body></html>"
        )
        out = _prestrip_html_for_llm(html)
        for kept in ("<header", "<nav", "<aside", "<main", "<footer", "<form"):
            assert kept in out
        for text in ("H", "N", "A", "M", "F", "FM"):
            assert text in out

    def test_prestrip_prunes_attributes_but_keeps_semantics(self) -> None:
        from worker.tasks import _prestrip_html_for_llm

        html = (
            '<html><body>'
            '<a href="/x" title="t" class="c" data-foo="d" '
            'onclick="f()" style="color:red" id="anchor">link</a>'
            '<img src="/i.png" alt="a" title="t" class="c" width="100">'
            '<table><th colspan="2" scope="col" class="c">H</th>'
            '<td rowspan="3" class="c" data-x="1">C</td></table>'
            '</body></html>'
        )
        out = _prestrip_html_for_llm(html)
        # Semantic attrs kept
        assert 'href="/x"' in out and 'title="t"' in out and 'id="anchor"' in out
        assert 'src="/i.png"' in out and 'alt="a"' in out
        assert 'colspan="2"' in out and 'rowspan="3"' in out and 'scope="col"' in out
        # Noise attrs gone
        for gone in ("class=", "data-", "onclick=", "style=", "width="):
            assert gone not in out

    def test_prestrip_replaces_long_base64_data_uri(self) -> None:
        from worker.tasks import _prestrip_html_for_llm

        big = "data:image/png;base64," + "A" * 400
        html = f'<html><body><img src="{big}" alt="x"></body></html>'
        out = _prestrip_html_for_llm(html)
        assert "[data-uri]" in out
        assert "AAAA" not in out  # payload gone
        assert 'alt="x"' in out   # alt preserved

    def test_prestrip_leaves_short_data_uri_alone(self) -> None:
        """Short data URIs (favicons, tiny SVGs) are cheap to keep."""
        from worker.tasks import _prestrip_html_for_llm

        # A short base64 URI stays character-identical (no HTML-entity
        # escaping the serialiser might introduce for URI text).
        small = "data:image/png;base64,iVBORw0KGgoA"
        html = f'<html><body><img src="{small}"></body></html>'
        out = _prestrip_html_for_llm(html)
        assert small in out
        assert "[data-uri]" not in out

    def test_prestrip_collapses_whitespace(self) -> None:
        from worker.tasks import _prestrip_html_for_llm

        html = "<html><body><p>a\n\n\n\n\n\nb</p>   \t  <p>c</p></body></html>"
        out = _prestrip_html_for_llm(html)
        assert "\n\n\n" not in out
        assert "   " not in out

    # -----------------------------------------------------------------
    # _llm_extract input-size gate + pre-strip integration
    # -----------------------------------------------------------------

    def test_llm_extract_uses_prestripped_html(self) -> None:
        """The user content sent to the API must be the pre-stripped HTML,
        not the raw input -- scripts/styles must never reach the model."""
        from worker.tasks import _llm_extract

        client = MagicMock()
        client.chat.completions.create.return_value.choices[
            0
        ].message.content = "# ok"
        raw = "<html><body><script>secret</script><p>keep</p></body></html>"
        _llm_extract(client, "dep", raw)

        sent = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "<script" not in sent
        assert "secret" not in sent
        assert "keep" in sent

    def test_llm_extract_size_gate_skips_api_call(self, monkeypatch) -> None:
        """When even the pre-stripped HTML would exceed the ceiling, skip
        the API call entirely and return an "error" extraction so the caller
        falls back to BS."""
        import worker.tasks as tasks_mod

        # Lower the ceiling so the test doesn't need a truly huge fixture.
        monkeypatch.setattr(tasks_mod, "_LLM_INPUT_TOKEN_CEILING", 100)

        client = MagicMock()
        # 5000 chars of text -> ~1400 tokens by the estimator, well above 100
        big = "<html><body><p>" + ("word " * 1000) + "</p></body></html>"
        result = tasks_mod._llm_extract(client, "dep", big)

        assert result.status == "error"
        assert result.content == ""
        client.chat.completions.create.assert_not_called()

    # -----------------------------------------------------------------
    # 429 retry wrapper
    # -----------------------------------------------------------------

    def test_call_with_llm_retry_succeeds_after_transient_429(
        self, monkeypatch
    ) -> None:
        from openai import RateLimitError
        import worker.tasks as tasks_mod

        monkeypatch.setattr(tasks_mod.time, "sleep", lambda _s: None)

        attempts = iter([
            RateLimitError("r1", response=MagicMock(), body=None),
            RateLimitError("r2", response=MagicMock(), body=None),
            "success",
        ])

        def flaky() -> str:
            nxt = next(attempts)
            if isinstance(nxt, RateLimitError):
                raise nxt
            return nxt

        assert tasks_mod._call_with_llm_retry(flaky) == "success"

    def test_call_with_llm_retry_reraises_after_max_attempts(
        self, monkeypatch
    ) -> None:
        from openai import RateLimitError
        import worker.tasks as tasks_mod

        monkeypatch.setattr(tasks_mod.time, "sleep", lambda _s: None)

        def always_429() -> None:
            raise RateLimitError("still 429", response=MagicMock(), body=None)

        with pytest.raises(RateLimitError):
            tasks_mod._call_with_llm_retry(always_429)

    def test_llm_extract_returns_empty_after_persistent_429(
        self, monkeypatch
    ) -> None:
        """After retries are exhausted the RateLimitError propagates up and
        _llm_extract's APIError handler catches it (RateLimitError is an
        APIError subclass), returning an "error" extraction so the caller
        falls back to BS."""
        from openai import RateLimitError
        import worker.tasks as tasks_mod

        monkeypatch.setattr(tasks_mod.time, "sleep", lambda _s: None)

        client = MagicMock()
        client.chat.completions.create.side_effect = RateLimitError(
            "429", response=MagicMock(), body=None
        )
        result = tasks_mod._llm_extract(
            client, "dep", "<html><body><p>x</p></body></html>"
        )
        assert result.status == "error"
        assert result.content == ""
        # Retried exactly _LLM_MAX_ATTEMPTS times before giving up
        assert (
            client.chat.completions.create.call_count
            == tasks_mod._LLM_MAX_ATTEMPTS
        )

    def test_llm_evaluate_returns_empty_after_persistent_429(
        self, monkeypatch
    ) -> None:
        from openai import RateLimitError
        import worker.tasks as tasks_mod

        monkeypatch.setattr(tasks_mod.time, "sleep", lambda _s: None)

        client = MagicMock()
        client.chat.completions.create.side_effect = RateLimitError(
            "429", response=MagicMock(), body=None
        )
        evaluation = tasks_mod._llm_evaluate(client, "dep", "markdown")
        assert evaluation.verdict == "error"
        assert "LLM API error" in evaluation.reason

    def test_llm_extract_rejects_truncated_response(self) -> None:
        """finish_reason == "length" means the answer was cut off, usually
        mid-table; returning it would write unbalanced HTML to cleaned.txt."""
        from worker.tasks import _llm_extract

        client = MagicMock()
        choice = client.chat.completions.create.return_value.choices[0]
        choice.finish_reason = "length"
        choice.message.content = "<table><tr><td>half a tab"
        result = _llm_extract(client, "dep", "<html></html>")
        assert result.status == "error"
        assert result.content == ""
        assert result.error is not None
        assert "truncated" in result.error


# ---------------------------------------------------------------------------
# Error reporting — what reaches the run's error report (reports/logs/add)
# ---------------------------------------------------------------------------


def _ok_post_response() -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = {"response": "http://mock/file"}
    resp.raise_for_status.return_value = None
    return resp


def _error_report_calls(mock_post: MagicMock) -> list:
    return [c for c in mock_post.call_args_list if "reports/logs/add" in c.args[0]]


class TestCleaningErrorReporting:
    def test_llm_404_is_reported_while_file_still_cleans(self, tmp_path: Path) -> None:
        """
        The bug: a missing Azure deployment (404 DeploymentNotFound) fails
        the LLM calls, the page falls back to BeautifulSoup and is cleaned
        "successfully" -- and the run's error report showed 0 errors.
        """
        from openai import NotFoundError
        from worker.tasks import clean_file_task

        entity = _make_entity(
            tmp_path,
            ".html",
            "<html><body><main><p>Some page text.</p></main></body></html>",
            use_llm=True,
            use_llm_correction=True,
        )
        entity.extract_images = False
        client = MagicMock()
        client.chat.completions.create.side_effect = NotFoundError(
            "Error code: 404 - DeploymentNotFound",
            response=MagicMock(status_code=404),
            body=None,
        )
        fallback = "The page text recovered by the BeautifulSoup fallback."

        with (
            patch("worker.tasks.requests.post", return_value=_ok_post_response()),
            patch("worker.tasks.cleanup_directory") as mock_cleanup,
            patch("worker.tasks.get_vault_secrets"),
            patch("worker.tasks._make_openai_client", return_value=client),
            patch("worker.tasks._deterministic_extract", return_value="Traf text"),
            patch("worker.tasks._beautifulsoup_extract", return_value=fallback),
            patch("worker.tasks.send_error") as mock_send_error,
        ):
            clean_file_task(entity)

        # The file is still cleaned through the fallback...
        assert fallback in (tmp_path / "cleaned.txt").read_text()
        mock_cleanup.assert_called_once()
        # ...and both LLM failures reach the report as ONE entry for the page,
        # typed so the cleaned page is not mistaken for a missing one.
        mock_send_error.assert_called_once()
        url, error_type, message, *ids = mock_send_error.call_args.args
        assert (url, error_type) == ("https://example.com", "cleaning_recovered")
        assert ids == ["source-id", "agency-id", "report-id"]
        assert "LLM API error during evaluation" in message
        assert "LLM API error during re-extraction" in message
        assert "DeploymentNotFound" in message

    def test_clean_run_reports_no_errors(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        entity = _make_entity(tmp_path, ".txt", "Some plain text to clean.\n")
        with (
            patch("worker.tasks.requests.post", return_value=_ok_post_response()),
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.send_error") as mock_send_error,
        ):
            clean_file_task(entity)

        mock_send_error.assert_not_called()

    @staticmethod
    def _source_task(tmp_path: Path) -> SourceCleaningTask:
        from api.models import SourceCleaningTask

        # logs_path must sit under /scrapped-data; point that root at tmp_path.
        with patch("api.models._ALLOWED_ROOT", tmp_path):
            return SourceCleaningTask.model_validate(
                {
                    "source_base_id": "source-id",
                    "agency_base_id": "agency-id",
                    "source_run_report_base_id": "report-id",
                    "logs_path": str(tmp_path / "cleaning.log"),
                    "files": [
                        {
                            "baseId": "file-id",
                            "sourceBaseId": "source-id",
                            "url": "https://example.com",
                        }
                    ],
                }
            )

    def test_hard_failure_is_reported_once(self, tmp_path: Path) -> None:
        """
        catch_error in clean_file_task already reports a failed file;
        clean_source_task used to report it a second time, so one failed
        page added 2 to the run's error count.
        """
        import requests as _requests
        from worker.tasks import clean_source_task

        entity = _make_entity(tmp_path, ".txt", "Some text.\n")
        ok = _ok_post_response()

        def _post(url: str, *args: object, **kwargs: object) -> MagicMock:
            if "update-cleaned-file" in url:
                raise _requests.ConnectionError("ruuter down")
            return ok

        with (
            patch("worker.tasks.requests.post", side_effect=_post) as mock_post,
            patch("worker.tasks.requests.get"),
            patch("worker.tasks.EntityToClean", return_value=entity),
        ):
            clean_source_task(self._source_task(tmp_path))

        calls = _error_report_calls(mock_post)
        assert len(calls) == 1
        body = calls[0].kwargs["json"]
        assert "ruuter down" in body["error_message"]
        # A file that was not cleaned keeps the plain "cleaning" type.
        assert body["error_type"] == "cleaning"

    def test_setup_failure_is_reported_once(self, tmp_path: Path) -> None:
        """A file that cannot even be set up never reaches catch_error, so
        clean_source_task must still report it -- exactly once."""
        from worker.tasks import clean_source_task

        with (
            patch(
                "worker.tasks.requests.post", return_value=_ok_post_response()
            ) as mock_post,
            patch("worker.tasks.requests.get"),
            patch("worker.tasks.EntityToClean", side_effect=ValueError("bad path")),
        ):
            clean_source_task(self._source_task(tmp_path))

        calls = _error_report_calls(mock_post)
        assert len(calls) == 1
        body = calls[0].kwargs["json"]
        assert "bad path" in body["error_message"]
        assert body["error_type"] == "cleaning"

    def test_identical_recovered_errors_are_sent_once(self) -> None:
        from worker.tasks import _report_recovered_errors

        entity = MagicMock(url="https://example.com")
        with patch("worker.tasks.send_error") as mock_send_error:
            _report_recovered_errors(entity, ["same failure", "other", "same failure"])

        message = mock_send_error.call_args.args[2]
        assert message == "same failure; other"


class TestSendError:
    """send_error must get every message into the report's index-bound column."""

    @staticmethod
    def _sent_message(message: str) -> str:
        from worker.utils import send_error

        with patch("worker.utils.requests.post") as mock_post:
            send_error("https://example.com", "cleaning", message, "s", "a", "r")
        return mock_post.call_args.kwargs["json"]["error_message"]

    def test_short_message_is_unchanged(self) -> None:
        assert self._sent_message("LLM API error") == "LLM API error"

    def test_oversized_message_is_capped_and_marked(self) -> None:
        """An index row over 2704 bytes is rejected and the report row lost;
        incompressible text of ~2.6 KB already triggers it."""
        import secrets
        from worker.utils import MAX_ERROR_MESSAGE_BYTES

        sent = self._sent_message(secrets.token_hex(3000))  # 6 KB, random
        assert len(sent.encode("utf-8")) <= MAX_ERROR_MESSAGE_BYTES
        assert sent.endswith("[truncated]")

    def test_cap_counts_bytes_and_never_splits_a_character(self) -> None:
        from worker.utils import MAX_ERROR_MESSAGE_BYTES

        sent = self._sent_message("õ" * MAX_ERROR_MESSAGE_BYTES)  # 2 bytes each
        assert len(sent.encode("utf-8")) <= MAX_ERROR_MESSAGE_BYTES
        body = sent.removesuffix(" ... [truncated]")
        assert body and set(body) == {"õ"}

    def test_redaction_still_applies(self) -> None:
        sent = self._sent_message("failed GET https://x.ee/a?token=SECRET123")
        assert "SECRET123" not in sent


# ---------------------------------------------------------------------------
# set_up_logging — deduplication
# ---------------------------------------------------------------------------


class TestSetUpLogging:
    def test_no_duplicate_file_handlers(self, tmp_path: Path) -> None:
        from worker.tasks import set_up_logging
        import logging as _logging

        log_file = tmp_path / "test.log"
        log_file.touch()

        entity = MagicMock()
        entity.logs_path = log_file

        # Call twice — should only attach one FileHandler
        set_up_logging(entity)
        set_up_logging(entity)

        job_logger = _logging.getLogger("worker.tasks")
        file_handlers = [
            h for h in job_logger.handlers if isinstance(h, _logging.FileHandler)
        ]
        paths = [Path(h.baseFilename).resolve() for h in file_handlers]
        # All file handlers for this path should be deduplicated
        assert paths.count(log_file.resolve()) <= 1


# ---------------------------------------------------------------------------
# Plain-text routing (.txt, .md)
# ---------------------------------------------------------------------------


class TestPlainTextRouting:
    """
    .txt and .md files must bypass unstructured.partition() and read the
    file verbatim. Previously they fell through to clean_any_file(), which
    treats each line as a Title element and produces useless output —
    especially for files where the content happens to be HTML markup.
    """

    def test_clean_plain_text_returns_file_contents_verbatim(
        self, tmp_path: Path
    ) -> None:
        from worker.tasks import clean_plain_text

        body = "First line.\nSecond line.\n\nThird paragraph after blank line.\n"
        entity = _make_entity(tmp_path, ".txt", body)

        assert clean_plain_text(entity) == body

    def test_clean_plain_text_replaces_invalid_utf8(self, tmp_path: Path) -> None:
        from worker.tasks import clean_plain_text

        source = tmp_path / "source.txt"
        source.write_bytes(b"good bytes \xff\xfe bad bytes ok\n")
        meta = tmp_path / "source.meta.json"
        meta.write_text(
            json.dumps({"file_type": ".txt", "metadata": {}}), encoding="utf-8"
        )

        entity = MagicMock()
        entity.file_path = source
        entity.meta_data_path = meta
        entity.directory_path = tmp_path
        entity.use_llm = False

        out = clean_plain_text(entity)
        assert "good bytes" in out
        assert "bad bytes ok" in out

    def test_txt_routes_to_plain_text_not_unstructured(self, tmp_path: Path) -> None:
        """
        clean_file_task with file_type=".txt" must call clean_plain_text
        and must NOT call clean_any_file (which would invoke unstructured).
        """
        from worker.tasks import clean_file_task

        body = "Some real text content for a .txt source.\n"
        entity = _make_entity(tmp_path, ".txt", body, use_llm=False)

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.clean_any_file") as mock_any,
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        assert mock_any.call_count == 0, (
            ".txt must not be routed through clean_any_file()"
        )
        cleaned = (tmp_path / "cleaned.txt").read_text(encoding="utf-8")
        assert "Some real text content" in cleaned

    def test_md_source_html_is_not_rewritten(self, tmp_path: Path) -> None:
        """A .md source is passed through verbatim — clean_html_tables must
        not rewrite HTML the author wrote by hand."""
        from worker.tasks import clean_file_task

        body = '# Doc\n\n<table class="demo" style="border:1">\n<tr><td>x</td></tr>\n</table>\n'
        entity = _make_entity(tmp_path, ".md", body, use_llm=False)

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        cleaned = (tmp_path / "cleaned.txt").read_text(encoding="utf-8")
        assert 'class="demo"' in cleaned
        assert 'style="border:1"' in cleaned

    def test_md_routes_to_plain_text(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        body = "# Heading\n\nParagraph with **bold** text.\n"
        entity = _make_entity(tmp_path, ".md", body, use_llm=False)

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
            patch("worker.tasks.clean_any_file") as mock_any,
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        assert mock_any.call_count == 0
        cleaned = (tmp_path / "cleaned.txt").read_text(encoding="utf-8")
        assert "# Heading" in cleaned
        assert "**bold**" in cleaned


# ---------------------------------------------------------------------------
# Metadata mutation
# ---------------------------------------------------------------------------


class TestMetadataMutation:
    def test_language_written_inside_metadata_key(self, tmp_path: Path) -> None:
        """
        After clean_file_task runs, metadata["metadata"]["language"] must be set
        and any stale top-level "language" key (as written by the scrapper) must
        have been removed.
        """
        from worker.tasks import clean_file_task

        html = "<html><body><main><p>Test content for language detection.</p></main></body></html>"
        entity = _make_entity(tmp_path, ".html", html, use_llm=False)

        original_meta = json.loads(entity.meta_data_path.read_text())
        original_meta["language"] = "et"
        entity.meta_data_path.write_text(json.dumps(original_meta))

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        meta_file = tmp_path / "cleaned.meta.json"
        assert meta_file.exists()
        metadata = json.loads(meta_file.read_text())
        assert "cleaned" in metadata["metadata"]
        assert metadata["metadata"]["cleaned"] is True
        assert "language" in metadata["metadata"]
        assert metadata["metadata"]["language"] is not None
        assert "language" not in metadata

    def test_cleaned_txt_written(self, tmp_path: Path) -> None:
        from worker.tasks import clean_file_task

        html = (
            "<html><body><main><h1>Hello</h1><p>World content.</p></main></body></html>"
        )
        entity = _make_entity(tmp_path, ".html", html, use_llm=False)

        with (
            patch("worker.tasks.requests.post") as mock_post,
            patch("worker.tasks.cleanup_directory"),
        ):
            mock_resp = MagicMock()
            mock_resp.json.return_value = {"response": "http://mock/file"}
            mock_resp.raise_for_status.return_value = None
            mock_post.return_value = mock_resp

            clean_file_task(entity)

        cleaned = tmp_path / "cleaned.txt"
        assert cleaned.exists()
        content = cleaned.read_text()
        assert len(content) > 0
