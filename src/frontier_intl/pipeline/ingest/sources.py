"""Source adapters. Each turns one kind of source into candidates; `poll_source` decides what
to keep, so dedup, freshness and the noise filter work the same for every kind.

    rss          a feed; optionally fetch each article (directly or through the reader)
    sitemap      a site without a feed: its sitemap, filtered by URL, each page fetched
    huggingface  an org's new models; the model card is the announcement
    github       a repo's releases and merged pull requests, one document per day
"""

import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import partial
from typing import Any
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import feedparser

from ...models import utcnow
from .clean import (
    html_to_article,
    markup_to_text,
    model_card_text,
    parse_date,
    reader_to_article,
)
from .fetch import Fetcher, Page

GITHUB_API = "https://api.github.com/repos/"
GITHUB_HEADERS = {"Accept": "application/vnd.github+json"}
MAX_PR_PAGES = 10  # 1,000 pull requests: a busy repo's two weeks
PR_BODY_CHARS = 400


class SourceError(Exception):
    """The source itself failed (unreachable, error status, empty listing)."""


@dataclass(frozen=True)
class Content:
    text: str
    kind: str  # see Document.kind
    title: str = ""
    published: datetime | None = None


@dataclass(frozen=True)
class Candidate:
    url: str
    title: str = ""
    published: datetime | None = None  # when it was published, if the listing says
    modified: datetime | None = None  # a sitemap's lastmod: only that the page changed
    content: Content | None = None  # what the listing itself carries, e.g. a feed summary
    fetch: Callable[[], Page | None] | None = None  # the full page; only called for new items
    parse: Callable[[Page], Content | None] | None = None


Adapter = Callable[[str, dict[str, Any], Fetcher, datetime], list[Candidate]]


def get_listing(fetcher: Fetcher, url: str, **kwargs: Any) -> Page:
    page = fetcher.get(url, robots=False, **kwargs)
    if page is None:
        raise SourceError("unreachable")
    if not page.ok:
        raise SourceError(f"HTTP {page.status}")
    return page


def parse_article(page: Page, *, reader: bool) -> Content | None:
    article = reader_to_article(page.text) if reader else html_to_article(page.text)
    if article is None:
        return None
    return Content(article.text, "article", article.title, article.published)


# rss


def entry_text(entry: Any) -> str:
    """The longer of the feed's full content and its summary (podcast feeds can carry transcripts)."""
    parts = [entry.get("summary", ""), *(part.get("value", "") for part in entry.get("content", []))]
    return max((markup_to_text(part) for part in parts), key=len)


def entry_published(entry: Any) -> datetime | None:
    """feedparser normalizes dates to a UTC struct_time."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    return datetime(*parsed[:6]) if parsed else None


def rss_candidates(url: str, settings: dict[str, Any], fetcher: Fetcher, since: datetime) -> list[Candidate]:
    feed = feedparser.parse(get_listing(fetcher, url).body)
    if not feed.entries:
        raise SourceError(f"feed has no entries (bozo={feed.bozo})")
    fetch_articles = settings.get("fetch_articles", True)
    reader = settings.get("reader", False)
    kind = settings.get("doc_kind", "feed")
    return [
        Candidate(
            url=entry.link,
            title=markup_to_text(entry.get("title", "")),
            published=entry_published(entry),
            content=Content(entry_text(entry), kind),
            fetch=partial(fetcher.get, entry.link, reader=reader) if fetch_articles else None,
            parse=partial(parse_article, reader=reader),
        )
        for entry in feed.entries
        if entry.get("link")
    ]


# sitemap


def sitemap_entries(fetcher: Fetcher, url: str, depth: int = 0) -> list[tuple[str, datetime | None]]:
    """(loc, lastmod) pairs, following a sitemap index one level down."""
    root = ElementTree.fromstring(get_listing(fetcher, url).body)
    if root.tag.endswith("sitemapindex") and depth == 0:
        return [
            entry
            for child in root.iterfind("{*}sitemap/{*}loc")
            for entry in sitemap_entries(fetcher, child.text.strip(), depth + 1)
        ]
    return [
        (node.findtext("{*}loc").strip(), parse_date(node.findtext("{*}lastmod")))
        for node in root.iterfind("{*}url")
        if node.findtext("{*}loc")
    ]


def sitemap_candidates(url: str, settings: dict[str, Any], fetcher: Fetcher, since: datetime) -> list[Candidate]:
    include = settings["include"]  # URL substrings, e.g. "/news/"; a whole sitemap is never wanted
    exclude = {path.rstrip("/") for path in settings.get("exclude", [])}  # exact paths: index pages
    return [
        Candidate(
            url=loc,
            modified=lastmod,
            fetch=partial(fetcher.get, loc),
            parse=partial(parse_article, reader=False),
        )
        for loc, lastmod in sitemap_entries(fetcher, url)
        if any(part in loc for part in include) and urlsplit(loc).path.rstrip("/") not in exclude
    ]


# huggingface


def parse_model_card(page: Page) -> Content | None:
    text = model_card_text(page.text)
    return Content(text, "model_card") if text else None


def huggingface_candidates(url: str, settings: dict[str, Any], fetcher: Fetcher, since: datetime) -> list[Candidate]:
    models = json.loads(get_listing(fetcher, url).body)
    if not models:
        raise SourceError("no models listed")
    return [
        Candidate(
            url=f"https://huggingface.co/{model['id']}",
            title=model["id"],
            published=parse_date(model["createdAt"]),
            fetch=partial(fetcher.get, f"https://huggingface.co/{model['id']}/raw/main/README.md", robots=False),
            parse=parse_model_card,
        )
        for model in models
    ]


# github


def merged_pull_requests(fetcher: Fetcher, repo: str, since: datetime) -> list[dict[str, Any]]:
    """Merged PRs, newest update first, until updates fall before `since`."""
    merged = []
    for number in range(1, MAX_PR_PAGES + 1):
        query = f"state=closed&sort=updated&direction=desc&per_page=100&page={number}"
        batch = json.loads(get_listing(fetcher, f"{GITHUB_API}{repo}/pulls?{query}", headers=GITHUB_HEADERS).body)
        merged += [pr for pr in batch if pr.get("merged_at")]
        if len(batch) < 100 or parse_date(batch[-1]["updated_at"]) < since:
            break
    return merged


def render_release(release: dict[str, Any]) -> str:
    name = release.get("name") or release["tag_name"]
    return f"### Release {name} ({release['html_url']})\n\n{(release.get('body') or '').strip()}"


def render_pull_request(pr: dict[str, Any]) -> str:
    labels = ", ".join(label["name"] for label in pr.get("labels", []))
    line = f"- #{pr['number']} {pr['title']} (by {pr['user']['login']}"
    line += f"; labels: {labels})" if labels else ")"
    body = " ".join((pr.get("body") or "").split())
    return f"{line}\n  {body[:PR_BODY_CHARS]}" if body else line


def github_candidates(url: str, settings: dict[str, Any], fetcher: Fetcher, since: datetime) -> list[Candidate]:
    """One document per repo per finished UTC day: that day's releases and merged PRs.

    A day is the unit because a busy repo merges dozens of small PRs a day; one PR alone is
    rarely news, a day of them read together sometimes is. Today is left for tomorrow's run,
    so a stored day is complete.
    """
    repo = urlsplit(url).path.strip("/")
    releases = json.loads(get_listing(fetcher, f"{GITHUB_API}{repo}/releases?per_page=30", headers=GITHUB_HEADERS).body)
    if not settings.get("prereleases", False):
        releases = [release for release in releases if not release.get("prerelease")]

    by_day: dict[date, dict[str, list]] = defaultdict(lambda: {"releases": [], "prs": []})
    for release in releases:
        if not release.get("draft") and release.get("published_at"):
            by_day[parse_date(release["published_at"]).date()]["releases"].append(release)
    for pr in merged_pull_requests(fetcher, repo, since):
        by_day[parse_date(pr["merged_at"]).date()]["prs"].append(pr)

    today = utcnow().date()
    candidates = []
    for day, items in sorted(by_day.items()):
        if not since.date() <= day < today:
            continue
        sections = [f"Repository: {repo}\nDate: {day.isoformat()}"]
        if items["releases"]:
            sections.append("## Releases\n\n" + "\n\n".join(map(render_release, items["releases"])))
        if items["prs"]:
            prs = sorted(items["prs"], key=lambda pr: pr["number"])
            sections.append("## Merged pull requests\n\n" + "\n".join(map(render_pull_request, prs)))
        counts = f"{len(items['releases'])} releases, {len(items['prs'])} merged PRs"
        query = quote(f"is:pr is:merged merged:{day.isoformat()}")
        candidates.append(
            Candidate(
                url=f"https://github.com/{repo}/pulls?q={query}",
                title=f"{repo} on {day.isoformat()}: {counts}",
                published=datetime.combine(day, time()),
                content=Content("\n\n".join(sections), "repo_activity"),
            )
        )
    return candidates


# openalex: a lab's papers, by the affiliation of their authors


OPENALEX_FIELDS = "id,doi,title,publication_date,type,primary_location,authorships,abstract_inverted_index"
OPENALEX_PAGES = 1  # the 50 newest per poll; NVIDIA alone has ~155 computer-science papers in 90 days
OPENALEX_FIELD = "primary_topic.field.id:17"  # computer science: drops a lab's physics and biology papers
JUNK_REPOSITORIES = ("zenodo",)  # anyone can deposit there and tag a company as their affiliation


def openalex_abstract(inverted: dict[str, list[int]] | None) -> str:
    """OpenAlex stores abstracts as {word: [positions]}; put the words back in order."""
    if not inverted:
        return ""
    positions = {position: word for word, at in inverted.items() for position in at}
    return " ".join(positions[i] for i in sorted(positions))


def render_paper(work: dict[str, Any], abstract: str) -> str:
    authors = []
    for authorship in work.get("authorships", []):
        places = ", ".join(i["display_name"] for i in authorship.get("institutions", []) if i.get("display_name"))
        authors.append(f"{authorship['author']['display_name']}" + (f" ({places})" if places else ""))
    venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "unknown venue"
    return f"Authors: {'; '.join(authors)}\nVenue: {venue}\n\n{abstract}"


def openalex_candidates(url: str, settings: dict[str, Any], fetcher: Fetcher, since: datetime) -> list[Candidate]:
    """Papers and preprints with an author at the institution in `url`'s filter, newest first. The
    listing carries title, authors, venue and abstract, so nothing more is fetched."""
    candidates = []
    for page in range(1, OPENALEX_PAGES + 1):
        query = (
            f"{url},from_publication_date:{since.date().isoformat()},type:article|preprint,{OPENALEX_FIELD}"
            f"&sort=publication_date:desc&per-page=50&page={page}&select={OPENALEX_FIELDS}"
        )
        works = json.loads(get_listing(fetcher, query).body).get("results", [])
        for work in works:
            venue = ((work.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
            abstract = openalex_abstract(work.get("abstract_inverted_index"))
            if not abstract or any(junk in venue.lower() for junk in JUNK_REPOSITORIES):
                continue
            candidates.append(
                Candidate(
                    url=work.get("doi") or (work.get("primary_location") or {}).get("landing_page_url") or work["id"],
                    title=work["title"],
                    published=parse_date(work["publication_date"]),
                    content=Content(text=render_paper(work, abstract), kind="paper", title=work["title"]),
                )
            )
        if len(works) < 50:
            break
    return candidates


ADAPTERS: dict[str, Adapter] = {
    "rss": rss_candidates,
    "sitemap": sitemap_candidates,
    "huggingface": huggingface_candidates,
    "github": github_candidates,
    "openalex": openalex_candidates,
}
