"""Database schema: labs -> sources -> documents -> insights -> scores, reports, llm_calls."""

from contextvars import ContextVar
from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, LargeBinary, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """All timestamps are naive UTC; SQLite has no timezone-aware type."""
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Lab(Base):
    """Who or what we track: a lab, a person or a podcast. All of one entity's sources (a
    person's blog, newsletter and papers) hang off its single row, which is how an author's
    different channels resolve to one identity."""

    __tablename__ = "labs"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(16), default="lab", server_default="lab")  # lab, person, podcast
    about: Mapped[str | None] = mapped_column(Text)  # who this is, shown to the extractor


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    lab_id: Mapped[int] = mapped_column(ForeignKey("labs.id"), index=True)
    name: Mapped[str] = mapped_column(String(256))
    url: Mapped[str] = mapped_column(String(1024), unique=True)
    official: Mapped[bool] = mapped_column(Boolean)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)

    lab: Mapped[Lab] = relationship()


class RawPage(Base):
    """Every page we fetched, as it came off the wire, so cleaning can be redone without re-crawling.

    It is also the crawler's memory: a URL fetched and rejected (too old, too short) has a row
    with no body, so the next run doesn't fetch it again unless the site says it changed.
    """

    __tablename__ = "raw_pages"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(String(1024), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[int]
    content_type: Mapped[str] = mapped_column(String(128))
    body: Mapped[bytes | None] = mapped_column(LargeBinary)  # gzip; kept only for stored documents


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), index=True)
    url: Mapped[str] = mapped_column(String(1024), unique=True)
    title: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    text: Mapped[str] = mapped_column(Text)  # cleaned, as markdown where the source had structure
    # How deep the evidence is: article, feed (only what the feed carried), paper (an abstract),
    # podcast (show notes or a transcript), model_card, or repo_activity. The extractor sees it.
    kind: Mapped[str] = mapped_column(String(32), default="article", server_default="article")
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)  # same text, other URL
    summary: Mapped[str | None] = mapped_column(Text)  # only for long documents
    raw_page_id: Mapped[int | None] = mapped_column(ForeignKey("raw_pages.id"))
    extracted_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)

    source: Mapped[Source] = relationship()
    raw_page: Mapped[RawPage | None] = relationship()


class Insight(Base):
    __tablename__ = "insights"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    quote: Mapped[str] = mapped_column(Text)
    quote_verified: Mapped[bool] = mapped_column(Boolean, index=True)

    document: Mapped[Document] = relationship()
    scores: Mapped[list["Score"]] = relationship()


class Score(Base):
    """How much one audience's LLM judge thinks an insight belongs in its digest, 1 to 5, with its
    reason, and Jev's independent answers (probabilities, no text) to point-blank questions."""

    __tablename__ = "scores"

    insight_id: Mapped[int] = mapped_column(ForeignKey("insights.id"), primary_key=True)
    metric: Mapped[str] = mapped_column(String(32), primary_key=True)  # the audience key
    value: Mapped[int]
    reason: Mapped[str] = mapped_column(Text)
    jev: Mapped[float | None] = mapped_column(Float)  # Jev's answer to this audience's deciding question
    jev_detail: Mapped[dict | None] = mapped_column(JSON)  # all its answers for this audience, by question key


class Alert(Base):
    """A message to one reader, of one of two kinds: a digest is ready with sources that arrived
    since their previous one (report_id), or a single insight is material enough not to wait for
    the next digest (insight_id)."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    audience: Mapped[str] = mapped_column(String(32), index=True)
    report_id: Mapped[int | None] = mapped_column(ForeignKey("reports.id"), index=True)
    insight_id: Mapped[int | None] = mapped_column(ForeignKey("insights.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    audience: Mapped[str] = mapped_column(String(16), index=True)
    markdown: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    citations: Mapped[list["ReportCitation"]] = relationship(order_by="ReportCitation.number")


class ReportCitation(Base):
    """Which document backs which citation number. Written by code, never by the model."""

    __tablename__ = "report_citations"

    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)


class Run(Base):
    """One execution of a job, scheduled or started by hand. No finish time means it is running or
    crashed; an error means it failed. The scheduler reads these to know what has already run."""

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job: Mapped[str] = mapped_column(String(16), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)


# The run being executed, so every LLM call made during it is stamped with its id without passing
# the id through the pipeline. Set by whoever opens the run (the scheduler, or the CLI).
current_run: ContextVar[int | None] = ContextVar("current_run", default=None)


class ToolCall(Base):
    """One tool call the extractor agent made, so how often and why it needed tools is a query."""

    __tablename__ = "tool_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id"), index=True)
    tool: Mapped[str] = mapped_column(String(64), index=True)
    arguments: Mapped[str] = mapped_column(Text)
    output_chars: Mapped[int]
    error: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LlmCall(Base):
    """One row per billed API call, so cost per prompt is a query."""

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    prompt: Mapped[str] = mapped_column(String(64), index=True)
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int]
    cached_tokens: Mapped[int] = mapped_column(default=0)  # the part of input_tokens served from cache
    output_tokens: Mapped[int]
    cost_usd: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"), index=True)  # None outside a run
