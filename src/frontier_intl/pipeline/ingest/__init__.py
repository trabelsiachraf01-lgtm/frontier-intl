"""Deterministic ingestion: sync the register, list each source, fetch, clean, and store.

No LLM runs here. What reaches the documents table is decided by code: the time window, URL
and content-hash dedup, the title noise filter, and a minimum amount of text.
"""

import gzip
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

import httpx
import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...config import SOURCES_PATH
from ...logger import get_logger
from ...models import Document, Lab, RawPage, Source, utcnow
from .clean import content_hash, normalize_url
from .fetch import Fetcher, make_http_client, tokens_from_env
from .sources import ADAPTERS, Candidate, Content, SourceError

__all__ = ["ingest", "make_http_client", "poll_source", "sync_registry", "tokens_from_env"]

log = get_logger(__name__)


def sync_registry(session: Session, path: Path) -> list[tuple[Source, dict[str, Any]]]:
    """Upsert labs and sources from config, returning each source with its settings."""
    synced = []
    for lab_settings in yaml.safe_load(path.read_text())["labs"]:
        lab = session.scalar(select(Lab).filter_by(slug=lab_settings["slug"]))
        if lab is None:
            lab = Lab(slug=lab_settings["slug"], name=lab_settings["name"])
            session.add(lab)
        lab.name = lab_settings["name"]
        lab.type = lab_settings.get("type", "lab")
        lab.about = lab_settings.get("about")
        for settings in lab_settings["sources"]:
            source = session.scalar(select(Source).filter_by(url=settings["url"]))
            if source is None:
                source = Source(url=settings["url"], lab=lab, official=settings["official"])
                session.add(source)
            source.lab = lab
            source.name = settings["name"]
            source.official = settings["official"]
            synced.append((source, settings))
    session.commit()
    return synced


class Poll:
    """One pass over one source."""

    def __init__(self, session: Session, source: Source, settings: dict[str, Any], cutoff: datetime):
        self.session, self.source = session, source
        self.cutoff = cutoff
        if "days" in settings:  # a busy source can keep a shorter window than the default
            self.cutoff = max(cutoff, utcnow() - timedelta(days=settings["days"]))
        self.noise = [term.casefold() for term in settings.get("skip_title", [])]

    def since(self) -> datetime:
        """Where an incremental source can start: the newest document we already have."""
        latest = self.session.scalar(select(func.max(Document.published_at)).filter_by(source_id=self.source.id))
        return max(self.cutoff, latest) if latest else self.cutoff

    def noisy(self, title: str) -> bool:
        return any(term in title.casefold() for term in self.noise)

    def known(self, url: str, modified: datetime | None) -> bool:
        """Stored already, or fetched fine before and unchanged since (then rejected on content)."""
        if self.session.scalar(select(Document.id).filter_by(url=url)) is not None:
            return True
        fetched_at = self.session.scalar(select(func.max(RawPage.fetched_at)).filter_by(url=url, status=200))
        return fetched_at is not None and (modified is None or modified <= fetched_at)

    def take(self, candidate: Candidate) -> bool:
        """Fetch, clean and store one candidate. True if it became a document."""
        url = normalize_url(candidate.url)
        if (candidate.published or candidate.modified or utcnow()) < self.cutoff:
            return False  # a lastmod before the cutoff means it was published before it too
        if self.noisy(candidate.title) or self.known(url, candidate.modified):
            return False

        raw, content = self.fetch(url, candidate)
        content = content or candidate.content
        title = candidate.title or (content.title if content else "")
        published = candidate.published or (content.published if content else None)
        keep = (
            content is not None
            and bool(content.text)
            and published is not None
            and published >= self.cutoff
            and not self.noisy(title)
        )
        digest = content_hash(content.text) if keep else None
        if keep and self.session.scalar(select(Document.id).filter_by(content_hash=digest)):
            log.info("%s: same text as a stored document, skipped", url)
            keep = False
        if not keep:
            if raw is not None:
                raw.body = None  # remember we saw it, but don't keep the bytes
            self.session.commit()
            return False

        self.session.add(
            Document(
                source=self.source,
                url=url,
                title=title or url,
                published_at=published,
                text=content.text,
                kind=content.kind,
                content_hash=digest,
                raw_page=raw if raw is not None and raw.body is not None else None,
            )
        )
        self.session.commit()
        return True

    def fetch(self, url: str, candidate: Candidate) -> tuple[RawPage | None, Content | None]:
        if candidate.fetch is None:
            return None, None
        page = candidate.fetch()
        if page is None:
            return None, None
        raw = RawPage(url=url, status=page.status, content_type=page.content_type[:128])
        self.session.add(raw)
        if not page.ok:
            log.warning("fetch failed for %s: HTTP %d", url, page.status)
            return raw, None
        content = candidate.parse(page) if candidate.parse else None
        if content is not None:
            raw.body = gzip.compress(page.body)
        return raw, content


def poll_source(
    session: Session,
    source: Source,
    settings: dict[str, Any],
    fetcher: Fetcher,
    cutoff: datetime,
) -> int:
    """Store new items since the cutoff, committing each one. Returns the new count."""
    poll = Poll(session, source, settings, cutoff)
    adapter = ADAPTERS[settings.get("kind", "rss")]
    return sum(poll.take(candidate) for candidate in adapter(source.url, settings, fetcher, poll.since()))


def ingest(
    session: Session,
    http: httpx.Client,
    days: int = 90,
    registry_path: Path = SOURCES_PATH,
    *,
    fetcher: Fetcher | None = None,
    tokens: dict[str, str] | None = None,
) -> list[str]:
    """Poll every source and return the names of those that failed."""
    cutoff = utcnow() - timedelta(days=days)
    fetcher = fetcher or Fetcher(http, tokens=tokens)
    failed = []
    for source, settings in sync_registry(session, registry_path):
        error = None
        try:
            new = poll_source(session, source, settings, fetcher, cutoff)
            log.info("%s: %d new documents", source.name, new)
        except (httpx.HTTPError, SourceError, ValueError, KeyError, ParseError) as caught:
            # ValueError: bad JSON; KeyError: a listing without a field we need; ParseError: bad XML
            session.rollback()
            error = f"{type(caught).__name__}: {caught}"[:500]
            failed.append(source.name)
            log.error("%s failed: %s", source.name, error)
        source.last_checked_at = utcnow()
        source.last_error = error
        session.commit()
    return failed
