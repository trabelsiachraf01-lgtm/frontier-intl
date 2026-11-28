"""The product's two jobs, and when they run.

`collect` adds data: ingest, then summarize, extract and score whatever is missing. `digest` makes
the day's digest per audience and sends its alert. The scheduler and the CLI both call these
plain functions; neither goes through the other.
"""

import asyncio
import os
from datetime import date, datetime, time, timedelta
from functools import partial

from sqlalchemy.orm import Session

from .audiences import AUDIENCES
from .llm import CostTracker, LLMClient
from .logger import get_logger
from .models import utcnow
from .notify import Message, deliver, load_channels
from .pipeline.alert import alert_material, send_alert
from .pipeline.extract import extract_insights
from .pipeline.ingest import ingest, make_http_client, tokens_from_env
from .pipeline.ingest.fetch import Fetcher
from .pipeline.report import generate_report
from .pipeline.score import score_insights
from .pipeline.summarize import summarize_documents
from .pipeline.talent import track_moves
from .scheduler import CHECK_SECONDS, RETRY_AFTER, Job, digests_exist

log = get_logger(__name__)

INGEST_DAYS = 90  # how far back a collect looks; what is already stored is skipped
REPORT_DAYS = 30  # the pool a digest picks from
TOP = 20  # most insights in one digest
COLLECT_AT = (time(6, 0), time(18, 0))
DIGEST_AT = (time(9, 0),)
DEMO_CHECK_SECONDS = 5
RETRY_MINUTES = int(RETRY_AFTER.total_seconds() // 60)
BACKFILL_AT = time(8, 0)  # UTC: the 09:00 Berlin digest in winter


def collect(session: Session, days: int = INGEST_DAYS, limit: int | None = None) -> bool:
    """Ingest, then summarize, extract and score what is missing. Makes no digest. Every step
    only does work that isn't done yet, so it is safe to repeat. False if a source failed."""
    started, tokens = utcnow(), tokens_from_env(os.environ)
    with make_http_client() as http:
        failed = ingest(session, http, days=days, tokens=tokens)
    asyncio.run(_process(session, limit, tokens))
    with make_http_client() as http:  # what this run found that can't wait for the digest
        alert_material(session, load_channels(os.environ, http, AUDIENCES), os.environ.get("APP_URL"), started)
    return not failed


async def _process(session: Session, limit: int | None, tokens: dict[str, str]) -> None:
    llm = LLMClient.from_env(CostTracker(session))
    http = make_http_client()
    try:
        await track_moves(session, llm)  # the talent wire's new moves are documents like any other
        await summarize_documents(session, llm, limit=limit)  # the extractor reads summaries
        await extract_insights(session, llm, limit=limit, fetcher=Fetcher(http, tokens=tokens))
        await score_insights(session, llm, limit=limit)
    finally:
        session.commit()  # keep cost rows from calls that failed after being billed
        http.close()
        await llm.aclose()


def digest(session: Session, force: bool = False, day: date | None = None) -> None:
    """Today's digest per audience, then its alert. A digest already made today is kept and not
    sent again, unless `force` replaces it (for testing).

    `day` backfills a past day instead: the digest it would have had at the 09:00 run, from what
    was published by then. It sends no alert: that news is old."""
    as_of = datetime.combine(day, BACKFILL_AT) if day else None
    asyncio.run(_digest(session, force, as_of))


async def _digest(session: Session, force: bool, as_of: datetime | None) -> None:
    llm = LLMClient.from_env(CostTracker(session))
    try:
        with make_http_client() as http:
            channels = load_channels(os.environ, http, AUDIENCES)
            for audience in AUDIENCES:
                report = await generate_report(session, llm, audience, REPORT_DAYS, TOP, force, as_of)
                if as_of is None:
                    send_alert(session, report, channels, os.environ.get("APP_URL"))
    finally:
        session.commit()
        await llm.aclose()


def alert_failure(job: str, error: str) -> None:
    """Tell every configured channel that a job failed. With no channels it only logs, which the
    scheduler has already done. Called for the first failure of a streak, not for each retry."""
    delivered: list[str] = []
    with make_http_client() as http:
        for channels in load_channels(os.environ, http, AUDIENCES).values():
            delivered += deliver(
                channels,
                Message(
                    subject=f"Frontier Intelligence: the {job} job failed",
                    text=f"The {job} job failed: {error}\n"
                    f"It is retried every {RETRY_MINUTES} minutes until it succeeds.",
                ),
            )
    log.info("failure alert for %s delivered to: %s", job, ", ".join(delivered) or "nobody (no channels)")


def schedule(
    now: datetime,
    collect_at: tuple[time, ...] = COLLECT_AT,
    digest_at: tuple[time, ...] = DIGEST_AT,
    demo_minutes: int | None = None,
) -> tuple[list[Job], float]:
    """The jobs and how often the scheduler checks them. `now` is the time in the schedule's zone.

    Demo mode collects at once, then replaces today's digest and alert `demo_minutes` later."""
    if demo_minutes is not None:
        collect_now = (now - timedelta(minutes=1)).time().replace(microsecond=0)  # already due
        digest_soon = (now + timedelta(minutes=demo_minutes)).time().replace(microsecond=0)
        jobs = [
            Job("collect", (collect_now,), collect),
            Job("digest", (digest_soon,), partial(digest, force=True)),
        ]
        return jobs, DEMO_CHECK_SECONDS
    jobs = [
        Job("collect", collect_at, collect),
        Job("digest", digest_at, digest, digests_exist),  # a digest made by hand counts
    ]
    return jobs, CHECK_SECONDS
