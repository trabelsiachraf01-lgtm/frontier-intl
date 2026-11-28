"""Ingestion per source kind, and the registry.

Sources are faked at the HTTP layer with httpx.MockTransport, one handler per test."""

import gzip
from datetime import timedelta

import httpx

from frontier_intl.models import Document, Lab, RawPage, Source, utcnow
from frontier_intl.pipeline.ingest import ingest, poll_source
from frontier_intl.pipeline.ingest.fetch import Fetcher
from tests.helpers import PARAGRAPH, fetcher_for

NOW = utcnow()


RFC822 = "%a, %d %b %Y %H:%M:%S GMT"


TODAY = NOW.strftime(RFC822)


CUTOFF = NOW - timedelta(days=90)


PAGE = f"""<html><head><title>Gemini Next</title>
<meta property="article:published_time" content="{NOW.date().isoformat()}"></head>
<body><article><h1>Gemini Next</h1><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p></article></body></html>"""


def rss(*items):
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link>{extra}<pubDate>{date}</pubDate></item>"
        for title, link, extra, date in items
    )
    return f"""<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
    <channel><title>t</title>{body}</channel></rss>"""


def poll(session, source, settings, handler):
    return poll_source(session, source, settings, fetcher_for(handler), CUTOFF)


def sitemap(*urls):
    body = "".join(
        f"<url><loc>{loc}</loc>{f'<lastmod>{lastmod}</lastmod>' if lastmod else ''}</url>" for loc, lastmod in urls
    )
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_rss_dedups_filters_noise_and_keeps_the_feed_text(session, source):
    old = (NOW - timedelta(days=200)).strftime(RFC822)
    feed = rss(
        (
            "Real",
            "https://example.com/a?utm_source=rss",
            "<description>&lt;p&gt;Summary&lt;/p&gt;</description>",
            TODAY,
        ),
        ("Same again", "https://example.com/a/", "<description>x</description>", TODAY),
        ("Slice Into GFN Thursday", "https://example.com/b", "<description>x</description>", TODAY),
        ("Too old", "https://example.com/c", "<description>x</description>", old),
        ("Empty", "https://example.com/d", "", TODAY),
    )
    settings = {"fetch_articles": False, "skip_title": ["GFN Thursday"]}

    def handler(_request):
        return httpx.Response(200, text=feed)

    assert poll(session, source, settings, handler) == 1
    assert poll(session, source, settings, handler) == 0  # idempotent

    stored = session.query(Document).one()
    assert (stored.url, stored.text, stored.kind) == ("https://example.com/a", "Summary", "feed")
    assert stored.raw_page is None  # nothing was fetched beyond the feed


def test_full_feed_content_beats_the_summary_and_keeps_its_paragraphs(session, source):
    feed = rss(
        (
            "Episode",
            "https://example.com/ep",
            "<description>Short</description><content:encoded>&lt;p&gt;First.&lt;/p&gt;&lt;p&gt;Second.&lt;/p&gt;</content:encoded>",
            TODAY,
        )
    )
    poll(session, source, {"fetch_articles": False}, lambda _: httpx.Response(200, text=feed))
    assert session.query(Document).one().text == "First.\nSecond."


def test_a_fetched_article_replaces_the_summary_and_its_page_is_kept_raw(session, source):
    feed = rss(("Post", "https://example.com/post", "<description>Summary</description>", TODAY))

    def handler(request):
        if request.url.path == "/feed":
            return httpx.Response(200, text=feed)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})

    poll(session, source, {}, handler)

    stored = session.query(Document).one()
    assert "TPU v9" in stored.text and stored.kind == "article"
    assert gzip.decompress(stored.raw_page.body).decode() == PAGE
    assert stored.raw_page.content_type == "text/html"


def test_the_reader_fetches_blocked_articles_and_its_header_is_stripped(session, source):
    feed = rss(("Introducing X", "https://lab.test/index/x", "<description>Teaser.</description>", TODAY))
    reader_output = (
        "Title: Introducing X\n\nURL Source: https://lab.test/index/x\n\nMarkdown Content:\n"
        f"{PARAGRAPH}\n\n[Read the paper](https://lab.test/x.pdf)"
    )
    asked = []

    def handler(request):
        asked.append(str(request.url))
        if request.url.host == "r.jina.ai":
            return httpx.Response(200, text=reader_output)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, text=feed)

    poll(session, source, {"reader": True}, handler)

    stored = session.query(Document).one()
    assert "https://r.jina.ai/https://lab.test/index/x" in asked
    assert stored.text.startswith("Gemini Next costs") and stored.text.endswith("Read the paper")
    assert stored.kind == "article"


def test_a_failed_article_fetch_falls_back_to_the_feed_text(session, source):
    feed = rss(("Post", "https://example.com/post", "<description>Teaser only.</description>", TODAY))

    def handler(request):
        if request.url.path == "/feed":
            return httpx.Response(200, text=feed)
        return httpx.Response(403)

    poll(session, source, {}, handler)

    stored = session.query(Document).one()
    assert (stored.text, stored.kind, stored.raw_page) == ("Teaser only.", "feed", None)
    assert session.query(RawPage).one().status == 403  # the failure is on record


def test_the_same_text_under_another_url_is_stored_once(session, source):
    feed = rss(
        ("Post", "https://mirror.test/post", "<description>Identical text.</description>", TODAY),
        ("Post", "https://lab.test/post", "<description>Identical  text.</description>", TODAY),
    )
    poll(session, source, {"fetch_articles": False}, lambda _: httpx.Response(200, text=feed))
    assert session.query(Document).count() == 1


def test_sitemap_crawls_matching_pages_and_dates_them_from_the_page(session, source):
    source.url = "https://lab.test/sitemap.xml"
    old_lastmod = (NOW - timedelta(days=200)).date().isoformat()
    listing = sitemap(
        ("https://lab.test/news/gemini-next", NOW.date().isoformat()),
        ("https://lab.test/careers/engineer", NOW.date().isoformat()),
        ("https://lab.test/news/product", NOW.date().isoformat()),
        ("https://lab.test/news/ancient", old_lastmod),
    )
    fetched = []

    def handler(request):
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=listing)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        fetched.append(request.url.path)
        return httpx.Response(200, text=PAGE)

    settings = {"kind": "sitemap", "include": ["/news/"], "exclude": ["/news/product/"]}
    assert poll(session, source, settings, handler) == 1
    assert fetched == ["/news/gemini-next"]  # careers and the product index by URL, ancient by lastmod

    stored = session.query(Document).one()
    assert (stored.title, stored.published_at.date()) == ("Gemini Next", NOW.date())


def test_sitemap_remembers_a_page_it_rejected_until_the_page_changes(session, source):
    source.url = "https://lab.test/sitemap.xml"
    old_page = PAGE.replace(NOW.date().isoformat(), (NOW - timedelta(days=300)).date().isoformat())
    lastmod = {"value": (NOW - timedelta(days=1)).isoformat()}  # touched by a redeploy, not new
    fetched = []

    def handler(request):
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=sitemap(("https://lab.test/news/old-post", lastmod["value"])))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        fetched.append(request.url.path)
        return httpx.Response(200, text=old_page)

    settings = {"kind": "sitemap", "include": ["/news/"]}
    assert poll(session, source, settings, handler) == 0  # published 300 days ago: rejected
    assert poll(session, source, settings, handler) == 0
    assert len(fetched) == 1  # the second run didn't fetch it again
    assert session.query(RawPage).one().body is None  # remembered without keeping the bytes

    lastmod["value"] = (NOW + timedelta(minutes=5)).isoformat()  # the site says it changed
    poll(session, source, settings, handler)
    assert len(fetched) == 2


def test_sitemap_index_is_followed(session, source):
    source.url = "https://lab.test/sitemap.xml"
    index = '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>https://lab.test/news.xml</loc></sitemap></sitemapindex>'

    def handler(request):
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=index)
        if request.url.path == "/news.xml":
            return httpx.Response(200, text=sitemap(("https://lab.test/news/gemini-next", None)))
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=PAGE)

    assert poll(session, source, {"kind": "sitemap", "include": ["/news/"]}, handler) == 1


def test_huggingface_models_become_documents_from_their_model_cards(session, source):
    source.url = "https://huggingface.co/api/models?author=lab"
    created = NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    models = [
        {"id": "lab/Model-2", "createdAt": created},
        {"id": "lab/Model-2-FP8", "createdAt": created},
        {"id": "lab/Old", "createdAt": "2020-01-01T00:00:00.000Z"},
    ]

    def handler(request):
        if request.url.path == "/api/models":
            return httpx.Response(200, json=models)
        assert request.url.path == "/lab/Model-2/raw/main/README.md"  # the FP8 copy is never fetched
        return httpx.Response(200, text="---\nlicense: mit\n---\n# Model-2\n\nTwice as fast. ![chart](c.png)")

    assert poll(session, source, {"kind": "huggingface", "skip_title": ["FP8"]}, handler) == 1

    stored = session.query(Document).one()
    assert (stored.url, stored.title, stored.kind) == (
        "https://huggingface.co/lab/Model-2",
        "lab/Model-2",
        "model_card",
    )
    assert stored.text == "# Model-2\n\nTwice as fast."


def test_github_makes_one_document_per_finished_day(session, source):
    source.url = "https://github.com/acme/agent"
    yesterday, today = NOW - timedelta(days=1), NOW
    releases = [
        {
            "tag_name": "v2.0",
            "name": "v2.0",
            "html_url": "https://github.com/acme/agent/releases/tag/v2.0",
            "body": "Adds MCP OAuth.",
            "published_at": iso(yesterday),
            "prerelease": False,
            "draft": False,
        },
        {
            "tag_name": "v2.1-alpha",
            "name": None,
            "html_url": "u",
            "body": "wip",
            "published_at": iso(yesterday),
            "prerelease": True,
            "draft": False,
        },
    ]
    pulls = [
        {
            "number": 7,
            "title": "Merged today",
            "merged_at": iso(today),
            "updated_at": iso(today),
            "user": {"login": "a"},
            "labels": [],
            "body": None,
        },
        {
            "number": 5,
            "title": "Add subagents",
            "merged_at": iso(yesterday),
            "updated_at": iso(yesterday),
            "user": {"login": "dev"},
            "labels": [{"name": "feature"}],
            "body": "Lets the agent\nspawn helpers.",
        },
        {
            "number": 6,
            "title": "Closed unmerged",
            "merged_at": None,
            "updated_at": iso(yesterday),
            "user": {"login": "b"},
            "labels": [],
            "body": None,
        },
    ]

    def handler(request):
        assert request.url.host == "api.github.com"
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=releases)
        return httpx.Response(200, json=pulls)

    assert poll(session, source, {"kind": "github"}, handler) == 1

    stored = session.query(Document).one()
    day = yesterday.date().isoformat()
    assert stored.kind == "repo_activity"
    assert stored.title == f"acme/agent on {day}: 1 releases, 1 merged PRs"
    assert "merged%3A" + day in stored.url
    assert "Adds MCP OAuth." in stored.text and "wip" not in stored.text  # prereleases skipped
    assert "- #5 Add subagents (by dev; labels: feature)\n  Lets the agent spawn helpers." in stored.text
    assert "Merged today" not in stored.text  # today isn't finished; tomorrow's run takes it


def test_failing_source_does_not_stop_the_others(session, tmp_path):
    registry = tmp_path / "sources.yaml"
    registry.write_text(
        """
labs:
  - {slug: a, name: A, sources: [{name: Dead, url: "https://a.test/feed", official: true}]}
  - {slug: b, name: B, sources: [{name: Live, url: "https://b.test/feed", official: true, fetch_articles: false}]}
"""
    )
    feed = rss(("News", "https://b.test/news", "<description>Summary</description>", TODAY))

    def handler(request):
        return httpx.Response(500) if request.url.host == "a.test" else httpx.Response(200, text=feed)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    fetcher = Fetcher(http, delay_seconds=0, sleep=lambda _: None)
    assert ingest(session, http, registry_path=registry, fetcher=fetcher) == ["Dead"]
    assert session.query(Document).count() == 1
    assert "HTTP 500" in session.query(Source).filter_by(name="Dead").one().last_error


def test_the_registry_stores_what_an_entity_is_and_one_row_holds_all_its_sources(session, tmp_path):
    registry = tmp_path / "sources.yaml"
    registry.write_text(
        """
labs:
  - slug: ada
    name: Ada Example
    type: person
    about: Researcher at Example Labs.
    sources:
      - {name: Blog, url: "https://ada.test/feed", official: true}
      - {name: Papers, url: "https://arxiv.test/ada", official: true}
  - {slug: lab, name: A Lab, sources: [{name: News, url: "https://lab.test/feed", official: true}]}
"""
    )
    from frontier_intl.pipeline.ingest import sync_registry

    sync_registry(session, registry)

    ada, lab = session.query(Lab).order_by(Lab.slug).all()
    assert (ada.type, ada.about) == ("person", "Researcher at Example Labs.")
    assert [source.name for source in session.query(Source).filter_by(lab=ada)] == ["Blog", "Papers"]
    assert (lab.type, lab.about) == ("lab", None)


def test_openalex_papers_come_with_authors_venue_and_abstract_and_junk_repositories_are_skipped(session, source):
    def work(n, venue, abstract=True):
        return {
            "id": f"https://openalex.org/W{n}",
            "doi": f"https://doi.org/10.1/{n}",
            "title": f"Paper {n}",
            "publication_date": NOW.date().isoformat(),
            "type": "preprint",
            "primary_location": {"source": {"display_name": venue}, "landing_page_url": f"https://arxiv.test/{n}"},
            "authorships": [
                {"author": {"display_name": "Ada Lovelace"}, "institutions": [{"display_name": "Google DeepMind"}]}
            ],
            "abstract_inverted_index": {"Agents": [0], "forget": [1], "things.": [2]} if abstract else None,
        }

    asked = []

    def handler(request):
        asked.append(str(request.url))
        works = [work(1, "arXiv"), work(2, "Zenodo (CERN)"), work(3, "arXiv", abstract=False)]
        return httpx.Response(200, json={"results": works})

    settings = {"kind": "openalex", "fetch_articles": False}
    assert poll(session, source, settings, handler) == 1
    (document,) = session.query(Document).all()
    assert (document.url, document.title, document.kind) == ("https://doi.org/10.1/1", "Paper 1", "paper")
    assert document.text == "Authors: Ada Lovelace (Google DeepMind)\nVenue: arXiv\n\nAgents forget things."
    assert "from_publication_date:" in asked[0] and "type:article|preprint" in asked[0]
    assert "primary_topic.field.id:17" in asked[0]  # computer science only
    assert len(asked) == 1  # a short page is the last one
