"""Everything the web pages read. Routes call these functions; no SQL lives anywhere else."""

from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import and_, case, func, select
from sqlalchemy.engine import Row
from sqlalchemy.orm import Session, contains_eager, selectinload

from ..audiences import Audience
from ..models import Alert, Document, Insight, Lab, Report, Score, Source, utcnow


def digests(session: Session, audience: Audience, limit: int = 50) -> list[Report]:
    return list(
        session.scalars(
            select(Report)
            .where(Report.audience == audience.key)
            .options(selectinload(Report.citations))
            .order_by(Report.created_at.desc(), Report.id.desc())
            .limit(limit)
        ).all()
    )


def digest(session: Session, report_id: int) -> Report | None:
    return session.get(Report, report_id)


def alerts_by_report(session: Session, reports: Sequence[Report]) -> dict[int, Alert]:
    alerts = session.scalars(select(Alert).where(Alert.report_id.in_([r.id for r in reports])))
    return {alert.report_id: alert for alert in alerts}


def alert_for(session: Session, report_id: int) -> Alert | None:
    return session.scalar(select(Alert).where(Alert.report_id == report_id))


def unseen_alerts(session: Session, audience: Audience, seen_id: int, limit: int = 3) -> list[Alert]:
    """The audience's alerts newer than the last one this browser saw, newest first."""
    return list(
        session.scalars(
            select(Alert)
            .where(Alert.audience == audience.key, Alert.id > seen_id)
            .order_by(Alert.id.desc())
            .limit(limit)
        ).all()
    )


def unseen_count(session: Session, audience: Audience, seen_id: int) -> int:
    return session.scalar(select(func.count(Alert.id)).where(Alert.audience == audience.key, Alert.id > seen_id)) or 0


def latest_alert_id(session: Session, audience: Audience) -> int:
    return session.scalar(select(func.max(Alert.id)).where(Alert.audience == audience.key)) or 0


def labs(session: Session) -> list[Lab]:
    return list(session.scalars(select(Lab).order_by(Lab.name)).all())


def insights(
    session: Session,
    audience: Audience,
    min_score: int,
    lab_slug: str,
    days: int,
    limit: int = 100,
) -> list[Insight]:
    """Verified insights this audience's judge scored at or above `min_score`, by relevance (the
    number on each card: see ranking.relevance), then newest."""
    judge = (Score.value - 1) / 4.0
    relevance = case((Score.jev.is_(None), judge), else_=(judge + Score.jev) / 2)
    query = (
        select(Insight)
        .join(Insight.document)
        .join(Document.source)
        .join(Source.lab)
        .join(Score, and_(Score.insight_id == Insight.id, Score.metric == audience.key))
        .where(
            Insight.quote_verified.is_(True),
            Score.value >= min_score,
            Document.published_at >= utcnow() - timedelta(days=days),
        )
        .options(
            contains_eager(Insight.document).contains_eager(Document.source).contains_eager(Source.lab),
            selectinload(Insight.scores),
        )
        .order_by(relevance.desc(), Document.published_at.desc())
        .limit(limit)
    )
    if lab_slug:
        query = query.where(Lab.slug == lab_slug)
    return list(session.scalars(query).all())


def register(session: Session) -> list[Row]:
    """Every source with its lab, document count, newest document, and last poll result."""
    return list(
        session.execute(
            select(
                Lab.name.label("lab"),
                Source.name.label("source"),
                Source.official,
                Source.last_checked_at,
                Source.last_error,
                func.count(Document.id).label("documents"),
                func.max(Document.published_at).label("latest"),
            )
            .join(Source, Source.lab_id == Lab.id)
            .outerjoin(Document, Document.source_id == Source.id)
            .group_by(Source.id)
            .order_by(Lab.name, Source.name)
        ).all()
    )
