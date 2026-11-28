"""Alerts, of two kinds, each decided and recorded here and delivered through notify:

- a digest alert: once a digest is ready, tell its reader what in it arrived since their last one
  (`create_alert`, then `announce`);
- a material alert: at the end of a collect, an insight extracted in that run whose relevance to a
  reader is at least MATERIAL goes to that reader at once, instead of waiting for the next digest
  (`alert_material`).

Nothing here knows how a channel works.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from ..audiences import AUDIENCES
from ..logger import get_logger
from ..models import Alert, Document, Insight, Report, ReportCitation, Score
from ..notify import Channel, Message, deliver
from .ranking import relevance
from .report import split_digest

MATERIAL = 0.90  # 0.7% of AI-team insights, about one a week
MATERIAL_MAX_AGE = timedelta(days=2)  # material means fresh: a backfilled old paper must not interrupt anyone

log = get_logger(__name__)


def new_documents(session: Session, report: Report) -> list[Document]:
    """Documents this digest cites that were extracted after the audience's previous digest.

    "New" means newly arrived, not newly cited: the writer picks differently on each run, so
    rerunning on the same data must not alert.
    """
    previous = session.scalar(
        select(func.max(Report.created_at)).where(
            Report.audience == report.audience, Report.created_at < report.created_at
        )
    )
    query = (
        select(Document)
        .join(ReportCitation, ReportCitation.document_id == Document.id)
        .where(ReportCitation.report_id == report.id)
    )
    if previous is not None:  # with no earlier digest, all of this one is new
        query = query.where(Document.extracted_at > previous)
    return list(session.scalars(query.order_by(Document.published_at.desc())).all())


def render_alert(title: str, documents: list[Document]) -> str:
    noun = "source" if len(documents) == 1 else "sources"
    lines = [f"{title} is ready with {len(documents)} new {noun}:"]
    lines += [f"- {doc.source.lab.name}: {doc.title} ({doc.url})" for doc in documents]
    return "\n".join(lines)


def create_alert(session: Session, report: Report) -> Alert | None:
    """Record an alert if this digest holds sources new to its audience and has none yet."""
    audience = AUDIENCES[report.audience]
    if session.scalar(select(Alert.id).where(Alert.report_id == report.id)) is not None:
        log.info("no alert for %s: this digest already sent one", audience.key)
        return None
    documents = new_documents(session, report)
    if not documents:
        log.info("no alert for %s: nothing new since the previous digest", audience.key)
        return None

    alert = Alert(audience=audience.key, report_id=report.id, text=render_alert(audience.title, documents))
    session.add(alert)
    session.commit()
    log.info("ALERT for %s:\n%s", audience.key, alert.text)
    return alert


def announce(
    alert: Alert,
    report: Report,
    channels: Mapping[str, Sequence[Channel]],
    board_url: str | None = None,
) -> list[str]:
    """Push a recorded alert to its audience's channels. Returns the channels that got it.

    The message is the digest's headline and TL;DR, with the rest as the email's body; the email's
    subject is the headline, so it says what happened rather than which day it is. The alert's own
    text (the board's banner, which lists what is new) is used only for a digest with no TL;DR.
    The link to the board is added here, to the message only.
    """
    title, headline, bullets, body = split_digest(report.markdown)
    if bullets:
        subject = f"{headline} | {title}" if headline else title
        lead = [title, headline] if headline else [title]
        text, details = "\n".join([*lead, "", *(f"- {bullet}" for bullet in bullets)]), body
    else:
        subject, text, details = alert.text.splitlines()[0].rstrip(":"), alert.text, report.markdown
    if board_url:
        text += f"\n\nOpen the digest: {board_url.rstrip('/')}/digests/{report.id}"
    message = Message(subject=subject, text=text, details=details)
    delivered = deliver(channels.get(report.audience, ()), message)
    log.info("alert for %s delivered to: %s", report.audience, ", ".join(delivered) or "the board only")
    return delivered


def send_alert(
    session: Session,
    report: Report,
    channels: Mapping[str, Sequence[Channel]],
    board_url: str | None = None,
) -> Alert | None:
    """Create the alert and, if there is one, announce it."""
    alert = create_alert(session, report)
    if alert is not None:
        announce(alert, report, channels, board_url)
    return alert


def material_insights(session: Session, audience_key: str, since: datetime) -> list[tuple[Insight, Score]]:
    """Verified insights extracted since `since`, published within MATERIAL_MAX_AGE, whose relevance
    to this reader is at least MATERIAL and that have not been alerted yet. Scores are read from
    the table, not `insight.scores`, which may be stale in a session that just scored them."""
    rows = session.execute(
        select(Insight, Score)
        .join(Insight.document)
        .join(Score, and_(Score.insight_id == Insight.id, Score.metric == audience_key))
        .where(
            Insight.quote_verified.is_(True),
            Document.extracted_at >= since,
            Document.published_at >= since - MATERIAL_MAX_AGE,
        )
    ).all()
    alerted = set(session.scalars(select(Alert.insight_id).where(Alert.audience == audience_key)))
    material = [(i, s) for i, s in rows if i.id not in alerted and relevance(s.value, s.jev) >= MATERIAL]
    return sorted(material, key=lambda pair: relevance(pair[1].value, pair[1].jev), reverse=True)


def alert_material(
    session: Session,
    channels: Mapping[str, Sequence[Channel]],
    board_url: str | None,
    since: datetime,
) -> list[Alert]:
    """Record and send one alert per material insight per reader. Each insight alerts once."""
    sent = []
    for audience in AUDIENCES.values():
        for insight, score in material_insights(session, audience.key, since):
            document = insight.document
            lab = document.source.lab.name
            alert = Alert(
                audience=audience.key,
                insight_id=insight.id,
                text=f"{lab}: {insight.text}\n- {lab}: {document.title} ({document.url})",
            )
            session.add(alert)
            session.commit()
            first_sentence = insight.text.split(". ")[0].rstrip(".")
            text = (
                f"{lab}: {insight.text}\n\nWhy it matters to you: {score.reason}\n\n"
                f"Source: {document.title} {document.url}"
            )
            if board_url:
                text += (
                    f"\n\nOn the board: {board_url.rstrip('/')}/insights?audience={audience.key}#insight-{insight.id}"
                )
            message = Message(subject=f"Material: {lab}: {first_sentence[:110]}", text=text)
            delivered = deliver(channels.get(audience.key, ()), message)
            log.info(
                "MATERIAL alert for %s (relevance %.2f) delivered to: %s",
                audience.key,
                relevance(score.value, score.jev),
                ", ".join(delivered) or "the board only",
            )
            sent.append(alert)
    return sent
