"""Cleaning pages and feeds into text."""

from frontier_intl.pipeline.ingest.clean import (
    content_hash,
    markup_to_text,
    normalize_url,
    parse_date,
    reader_to_article,
    tidy,
)
from tests.helpers import PARAGRAPH


def test_normalize_url_strips_tracking_and_fragment():
    assert normalize_url("https://Example.com/post/?utm_source=x&id=7#section") == "https://example.com/post?id=7"


def test_tidy_drops_boilerplate_and_extra_blank_lines():
    assert tidy("Title\n\n\n\nShare on X\n  Body   text \nSubscribe\nEnd") == "Title\n\nBody text\nEnd"


def test_markup_to_text_keeps_block_breaks():
    assert markup_to_text("<h2>Part</h2><p>One &amp; two</p><ul><li>a</li><li>b</li></ul>") == "Part\nOne & two\na\nb"


def test_inline_tags_are_stripped_from_page_text():
    from frontier_intl.pipeline.ingest.clean import html_to_article

    page = (
        "<html><body><article><p>It does great for <u>coding</u> and <sup>1</sup>more. "
        f"{PARAGRAPH}</p></article></body></html>"
    )
    assert "It does great for coding and 1more." in html_to_article(page).text


def test_reader_output_with_an_upstream_error_is_rejected():
    body = (
        "Title: \n\nURL Source: https://x\n\nWarning: Target URL returned error 403: Forbidden\n\n"
        f"Markdown Content:\n{PARAGRAPH}"
    )
    assert reader_to_article(body) is None


def test_parse_date_converts_to_naive_utc():
    assert parse_date("2026-11-05T10:00:00+02:00").isoformat() == "2026-11-05T08:00:00"
    assert parse_date("not a date") is None


def test_content_hash_ignores_case_and_spacing():
    assert content_hash("A  b\nC") == content_hash("a b c")
