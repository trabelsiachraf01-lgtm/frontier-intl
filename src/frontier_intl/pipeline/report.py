"""Audience reports. The model picks insights and writes; code owns selection and citations.

The model returns insight ids, never citation text. Each id maps to its document here, so a
report can only cite a document that really backs the section, and a section with no valid
id is dropped.
"""

import collections
import json
import re
from datetime import datetime, time, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..audiences import AUDIENCES, Audience
from ..config import REPORTS_DIR, model_config
from ..llm import LLMClient
from ..logger import get_logger
from ..models import Alert, Document, Insight, Report, ReportCitation, utcnow
from ..prompts import load_prompt
from ..schemas import Briefing, MoveLine, QuickHit, Story, Watch
from .ranking import BARS, rank, relevance

log = get_logger(__name__)

TLDR_HEADING = "## TL;DR"
QUICK_HITS_HEADING = "## Quick hits"
MOVES_HEADING = "## People moves"
MOVES_FOR = {"ai_team"}  # who gets every move, whatever its score
MOVE_KIND = "talent_move"
WATCH_HEADING = "## What to watch"
NOT_STORIES = ("Sources", "TL;DR", "Quick hits", "People moves", "What to watch")
RECENT_DIGESTS = 3  # how many earlier notes the writer remembers
MAX_PER_LAB = 4  # in the 30-day pool OpenAI alone was 11 of the AI team's top 20


def select_insights(
    session: Session, audience: Audience, days: int, top: int, now: datetime | None = None
) -> list[Insight]:
    """Verified insights whose relevance to this audience clears the bar, ranked by relevance
    and freshness (see ranking.py), with at most MAX_PER_LAB from any one lab. `now` sets the
    window's end: nothing published after it is seen."""
    now = now or utcnow()
    insights = session.scalars(
        select(Insight)
        .join(Insight.document)
        .where(
            Insight.quote_verified.is_(True),
            Document.published_at >= now - timedelta(days=days),
            Document.published_at <= now,
        )
    ).all()
    scored = []
    for insight in insights:
        mine = next((score for score in insight.scores if score.metric == audience.key), None)
        if mine is None or relevance(mine.value, mine.jev) < BARS[audience.key]:
            continue
        age_days = (now - insight.document.published_at).total_seconds() / 86400
        scored.append((rank(mine.value, mine.jev, age_days), insight))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    picked, per_lab = [], collections.Counter()
    for _, insight in scored:  # best first, but no one lab may fill the digest
        lab = insight.document.source.lab_id
        if per_lab[lab] < MAX_PER_LAB:
            per_lab[lab] += 1
            picked.append(insight)
    return picked[:top]


def people_moves(session: Session, since: datetime, until: datetime) -> list[Insight]:
    """Verified insights about people moving (from the talent wire) reported in (since, until]."""
    return list(
        session.scalars(
            select(Insight)
            .join(Insight.document)
            .where(
                Insight.quote_verified.is_(True),
                Document.kind == MOVE_KIND,
                Document.published_at >= since,
                Document.published_at <= until,
            )
            .order_by(Document.published_at.desc())
        )
    )


def recent_digests(session: Session, audience_key: str, before: datetime) -> list[Report]:
    """The last few digests this reader got before `before`, newest first: the writer's memory."""
    return list(
        session.scalars(
            select(Report)
            .where(Report.audience == audience_key, Report.created_at < before)
            .order_by(Report.created_at.desc())
            .limit(RECENT_DIGESTS)
        )
    )


def story_titles(markdown: str) -> list[str]:
    return [t for t in re.findall(r"^## (.+)$", markdown, re.MULTILINE) if t not in NOT_STORIES]


def render_evidence(insights: list[Insight], recent: list[Report] = ()) -> str:
    """What the writer reads: its recent notes to this reader, and the insights, each marked with
    whether its source was already cited in one of those notes."""
    covered = {citation.document_id for report in recent for citation in report.citations}
    notes = []
    for report in recent:
        _, headline, _, rest = split_digest(report.markdown)
        notes.append(
            {"date": report.created_at.date().isoformat(), "headline": headline, "stories": story_titles(rest)}
        )
    return json.dumps(
        {
            "recent_notes": notes,
            "insights": [
                {
                    "id": number,
                    "lab": insight.document.source.lab.name,
                    "published": insight.document.published_at.date().isoformat(),
                    "already_covered": insight.document_id in covered,
                    "people_move": insight.document.kind == MOVE_KIND,
                    "insight": insight.text,
                }
                for number, insight in enumerate(insights, start=1)
            ],
        },
        indent=1,
        ensure_ascii=False,
    )


Item = Story | QuickHit | MoveLine | Watch


def resolve_citations(
    items: list[Item], insights: list[Insight]
) -> tuple[list[tuple[Item, list[int]]], list[Document]]:
    """Map each item's insight ids to documents, numbering documents by first use. An item that
    cites nothing valid is dropped: nothing reaches the reader without a source."""
    documents: list[Document] = []
    numbers: dict[int, int] = {}  # document id -> citation number
    cited = []
    for item in items:
        item_numbers: list[int] = []
        for insight_id in item.insight_ids:
            if not 1 <= insight_id <= len(insights):
                log.warning("invalid insight id %d in: %s", insight_id, getattr(item, "title", item.text)[:80])
                continue
            document = insights[insight_id - 1].document
            if document.id not in numbers:
                documents.append(document)
                numbers[document.id] = len(documents)
            if numbers[document.id] not in item_numbers:
                item_numbers.append(numbers[document.id])
        if item_numbers:
            cited.append((item, item_numbers))
        else:
            log.warning("dropped uncited item: %s", getattr(item, "title", item.text)[:80])
    return cited, documents


def render_markdown(heading: str, briefing: Briefing | None, cited, documents: list[Document]) -> str:
    """The digest as markdown: title, headline, TL;DR, the stories, quick hits, what to watch,
    sources. `cited` is resolve_citations' output for every item; only cited items are shown."""
    if briefing is None or not cited:
        return f"{heading}\n\nNothing cleared the materiality bar in this period.\n"

    def links(numbers: list[int]) -> str:
        return ", ".join(f"[{number}]({documents[number - 1].url})" for number in numbers)

    lines = [heading, "", f"**{briefing.headline.strip().rstrip('.')}**", ""]
    if briefing.tldr:
        lines += [TLDR_HEADING, "", *(f"- {bullet}" for bullet in briefing.tldr), ""]
    hits = [(item, numbers) for item, numbers in cited if isinstance(item, QuickHit)]
    moves = [(item, numbers) for item, numbers in cited if isinstance(item, MoveLine)]
    watch = [(item, numbers) for item, numbers in cited if isinstance(item, Watch)]
    for story, numbers in cited:
        if isinstance(story, Story):
            lines += [f"## {story.title}", "", story.text.strip(), "", f"Sources: {links(numbers)}", ""]
    if hits:
        lines += [QUICK_HITS_HEADING, "", *(f"- {hit.text.strip()} {links(numbers)}" for hit, numbers in hits), ""]
    if moves:
        lines += [MOVES_HEADING, "", *(f"- {move.text.strip()} {links(numbers)}" for move, numbers in moves), ""]
    if watch:
        lines += [WATCH_HEADING, "", *(f"- {item.text.strip()} {links(numbers)}" for item, numbers in watch), ""]
    lines += ["## Sources", ""]
    for number, document in enumerate(documents, start=1):
        lines.append(
            f"{number}. {document.source.lab.name}, [{document.title}]({document.url}), "
            f"{document.published_at.date().isoformat()}"
        )
    return "\n".join(lines) + "\n"


def split_digest(markdown: str) -> tuple[str, str, list[str], str]:
    """The title, the headline, the TL;DR bullets and the rest of a digest from render_markdown.
    Older digests have no headline: it comes back empty."""
    lines = markdown.strip().split("\n")
    title = lines[0].lstrip("# ").strip()
    headline, index = "", 1
    while index < len(lines) and not lines[index].startswith("## "):
        if lines[index].startswith("**") and lines[index].endswith("**"):
            headline = lines[index].strip("*").strip()
        index += 1
    bullets = []
    if index < len(lines) and lines[index] == TLDR_HEADING:
        index += 1
        while index < len(lines) and not lines[index].startswith("## "):
            if lines[index].startswith("- "):
                bullets.append(lines[index][2:].strip())
            index += 1
    return title, headline, bullets, "\n".join(lines[index:]).strip() + "\n"


async def generate_report(
    session: Session,
    llm: LLMClient | None,
    audience_key: str,
    days: int = 30,
    top: int = 20,
    force: bool = False,
    as_of: datetime | None = None,
) -> Report:
    """Today's digest for an audience: one a day, made once.

    If today's already exists it is returned untouched, with no model call and so no new alert.
    `force` deletes it, and its alert, and writes a new one (for testing). `as_of` makes a past
    day's digest instead, from what had been published by then (a backfill).
    """
    audience = AUDIENCES[audience_key]
    now = as_of or utcnow()
    today = now.date()
    start = datetime.combine(today, time.min)
    existing = session.scalar(
        select(Report)
        .where(
            Report.audience == audience.key,
            Report.created_at >= start,
            Report.created_at < start + timedelta(days=1),
        )
        .order_by(Report.created_at.desc())
        .limit(1)
    )
    if existing is not None and not force:
        log.info("%s digest for %s already exists; nothing to do", audience.key, today)
        return existing

    insights = select_insights(session, audience, days, top, now)
    recent = recent_digests(session, audience.key, start)
    if audience.key in MOVES_FOR:  # every move since the last digest, whatever its score
        # Moves carry a date, not a time, so count from the start of the last digest's day and
        # skip what a recent digest already cited.
        since = datetime.combine(recent[0].created_at.date(), time.min) if recent else now - timedelta(days=7)
        cited = {citation.document_id for report in recent for citation in report.citations}
        insights += [
            move for move in people_moves(session, since, now) if move not in insights and move.document_id not in cited
        ]
    briefing = None
    if insights:
        prompt = load_prompt("report", audience=load_prompt(audience.context_prompt).text)
        briefing = await llm.parse(
            model_config("report"),
            prompt=prompt,
            input=render_evidence(insights, recent),
            schema=Briefing,
        )
    items = (
        [briefing.lead, *briefing.stories, *briefing.quick_hits, *briefing.people_moves, *briefing.watch]
        if briefing
        else []
    )
    cited, documents = resolve_citations(items, insights)
    markdown = render_markdown(f"# {audience.title}: {today}", briefing, cited, documents)
    citations = [
        ReportCitation(number=number, document_id=document.id) for number, document in enumerate(documents, start=1)
    ]
    report = Report(audience=audience.key, markdown=markdown, citations=citations, created_at=now)
    session.commit()  # keep the writer's cost row whatever happens to the replace below
    try:  # the replace is all or nothing: a refused delete must not strip the old digest's citations
        if existing is not None:
            session.execute(delete(Alert).where(Alert.report_id == existing.id))
            session.execute(delete(ReportCitation).where(ReportCitation.report_id == existing.id))
            session.execute(delete(Report).where(Report.id == existing.id))
            session.expire_all()  # the ORM still holds the rows just deleted in bulk
        session.add(report)
        session.commit()
    except Exception:
        session.rollback()
        raise

    REPORTS_DIR.mkdir(exist_ok=True)
    (REPORTS_DIR / f"{today}-{audience.key}.md").write_text(report.markdown)
    log.info("%s report: %d items, %d sources", audience.key, len(cited), len(documents))
    return report
