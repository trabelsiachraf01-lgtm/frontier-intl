"""The `frontier` command: serve the product, or run its jobs and checks by hand.

serve        the board, plus the schedule (collect twice a day, one digest)
collect      ingest, summarize, extract and score what is missing
report       today's digest per audience, then its alert
test-alerts  send a test message to every configured channel
stats        source health, counts and cost
"""

import argparse
import os
import sys
from collections.abc import Callable
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import uvicorn
from dotenv import load_dotenv
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import jobs
from .audiences import AUDIENCES
from .config import ROOT
from .db import get_engine, session_factory
from .llm import LLMError, LLMFatalError
from .logger import setup_logging
from .models import Alert, Document, Insight, LlmCall, Run, Score, Source, current_run, utcnow
from .notify import Message, deliver, load_channels
from .pipeline.ingest import make_http_client
from .scheduler import Scheduler
from .web.app import create_app


def recorded(session: Session, job: str, work: Callable[[], bool]) -> int:
    """Run by hand, recorded in `runs` like a scheduled run, so its cost is attributed to it and a
    collect made by hand counts for the schedule."""
    run = Run(job=job)
    session.add(run)
    session.commit()
    token = current_run.set(run.id)
    try:
        ok = work()
    except Exception as error:
        session.rollback()
        run.error = f"{type(error).__name__}: {error}"[:500]
        raise
    finally:
        current_run.reset(token)
        run.finished_at = utcnow()
        session.commit()
    return 0 if ok else 1


def cmd_collect(session: Session, args: argparse.Namespace) -> int:
    return recorded(session, "collect", lambda: jobs.collect(session, days=args.days, limit=args.limit))


def cmd_report(session: Session, args: argparse.Namespace) -> int:
    # a backfill must not count as today's digest run
    name = "backfill" if args.date else "digest"
    return recorded(session, name, lambda: jobs.digest(session, force=args.force, day=args.date) or True)


def parse_times(value: str) -> tuple[time, ...]:
    return tuple(time.fromisoformat(part) for part in value.split(","))


def cmd_serve(_session: Session, args: argparse.Namespace) -> int:
    if not args.no_schedule:
        zone = ZoneInfo(args.timezone)
        planned, check_seconds = jobs.schedule(datetime.now(zone), args.collect_at, args.digest_at, args.demo)
        Scheduler(session_factory(get_engine()), planned, zone, check_seconds, on_failure=jobs.alert_failure).start()
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_test_alerts(_session: Session, _args: argparse.Namespace) -> int:
    """Send a test message to every configured alert channel, to check the settings."""
    with make_http_client() as http:
        channels = load_channels(os.environ, http, AUDIENCES)
        configured = {key: found for key, found in channels.items() if found}
        if not configured:
            print("No alert channels are configured. See the alert settings in .env.example.")
            return 1
        board = os.environ.get("APP_URL", "").rstrip("/")
        ok = True
        for key, found in configured.items():
            title = AUDIENCES[key].title
            message = Message(
                subject=f"Test alert: {title}",
                text=f"This is a test alert for the {title}. If you can read it, alerts reach you."
                + (f"\n\nThe board: {board}/" if board else ""),
                details="In a real alert, the digest's full text follows here.",
            )
            delivered = deliver(found, message)
            failed = [channel.name for channel in found if channel.name not in delivered]
            ok &= not failed
            print(
                f"{key}: sent to {', '.join(delivered) or 'nobody'}"
                + (f"; FAILED: {', '.join(failed)}" if failed else "")
            )
    return 0 if ok else 1


def cmd_stats(session: Session, _args: argparse.Namespace) -> int:
    print("Sources:")
    for source in session.scalars(select(Source).order_by(Source.id)).all():
        health = f"ERROR: {source.last_error}" if source.last_error else "ok"
        print(f"  {source.name}: {health}, last checked {source.last_checked_at}")

    documents = session.scalar(select(func.count()).select_from(Document))
    extracted = session.scalar(select(func.count()).select_from(Document).where(Document.extracted_at.is_not(None)))
    print(f"\nDocuments: {documents}, {extracted} extracted")

    insights = session.scalar(select(func.count()).select_from(Insight))
    verified = session.scalar(select(func.count()).select_from(Insight).where(Insight.quote_verified.is_(True)))
    scored = session.scalar(select(func.count(func.distinct(Score.insight_id))))
    print(f"Insights: {insights}, {insights - verified} failed the quote check, {scored} scored")
    print(f"Alerts: {session.scalar(select(func.count()).select_from(Alert))}")

    print("\nCost per prompt:")
    for prompt, model, calls, tokens_in, cached, tokens_out, cost in session.execute(
        select(
            LlmCall.prompt,
            LlmCall.model,
            func.count(),
            func.sum(LlmCall.input_tokens),
            func.sum(LlmCall.cached_tokens),
            func.sum(LlmCall.output_tokens),
            func.sum(LlmCall.cost_usd),
        ).group_by(LlmCall.prompt, LlmCall.model)
    ):
        print(f"  {prompt} ({model}): {calls} calls, {tokens_in} in ({cached} cached), {tokens_out} out, ${cost:.4f}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frontier", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)

    collect = commands.add_parser("collect", help="ingest, summarize, extract and score what is missing")
    collect.add_argument("--days", type=int, default=jobs.INGEST_DAYS, help="how far back to ingest")
    collect.add_argument("--limit", type=int, help="at most this many items per step (for a cheap trial)")
    collect.set_defaults(func=cmd_collect)
    report = commands.add_parser("report", help="today's digest per audience, then its alert")
    report.add_argument("--force", action="store_true", help="replace today's digest and its alert (for testing)")
    report.add_argument(
        "--date",
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="backfill a past day's digest from what was published by then; sends no alert",
    )
    report.set_defaults(func=cmd_report)
    serve = commands.add_parser("serve", help="the board, plus the schedule")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--collect-at",
        type=parse_times,
        default=jobs.COLLECT_AT,
        help="when collection runs, as HH:MM,HH:MM in --timezone (default 06:00,18:00)",
    )
    serve.add_argument(
        "--digest-at",
        type=parse_times,
        default=jobs.DIGEST_AT,
        help="when the day's digest is made and alerted, as HH:MM (default 09:00)",
    )
    serve.add_argument("--timezone", default="Europe/Berlin", help="for the times above")
    serve.add_argument(
        "--demo",
        type=int,
        metavar="MINUTES",
        help="test mode: collect now, then make a fresh digest and alert after MINUTES, "
        "replacing today's; checks every 5 seconds",
    )
    serve.add_argument("--no-schedule", action="store_true", help="serve only; run no jobs")
    serve.set_defaults(func=cmd_serve)
    commands.add_parser(
        "test-alerts", help="send a test message to every configured Slack and email channel"
    ).set_defaults(func=cmd_test_alerts)
    commands.add_parser("stats", help="source health, counts and cost").set_defaults(func=cmd_stats)
    return parser


def main() -> None:
    load_dotenv(ROOT / ".env")
    setup_logging()
    args = build_parser().parse_args()
    with session_factory(get_engine())() as session:
        try:
            sys.exit(args.func(session, args))
        except (LLMError, LLMFatalError) as error:
            print(f"LLM call failed: {error}", file=sys.stderr)
            sys.exit(2)
