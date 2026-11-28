"""The hand-labelled set the scoring is judged against.

A sample of verified insights is drawn once per audience and shown in a fixed, shuffled order.
Half is random, so it stands for the corpus; half is drawn from insights that any judge liked
(a score of 3 or more, or Jev leaning yes), because with about a tenth of insights worth a line a
random sample alone holds too few of them to measure recall. The page that collects the labels
never shows a score, a reason or which half an insight came from.
"""

import collections
import random
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, delete, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship, selectinload

from frontier_intl.models import Base, Document, Insight, Score, Source, utcnow

SAMPLE_SIZE = 25  # per reader: 50 labels in all, as much as one sitting allows
CANDIDATE_JEV = 0.6

# What a label means: the same five steps the LLM judge is given, so the two can be compared.
SCALE = [
    (1, "Noise", "Marketing, a customer story, a tutorial, an event, a restatement, or nothing to act on."),
    (2, "Background", "True and on topic, but you would not miss it."),
    (3, "Worth a line", "A concrete fact with a clear consequence for you, but not a lead."),
    (4, "Lead item", "It changes what you do or think this week."),
    (5, "Must know", "You would interrupt your day for it."),
]


class Label(Base):
    """A human judgment of one insight for one audience, 1 to 5, made blind to every model's score.
    Rows exist from the moment the sample is drawn; `value` stays empty until it is labelled."""

    __tablename__ = "labels"

    insight_id: Mapped[int] = mapped_column(ForeignKey("insights.id"), primary_key=True)
    audience: Mapped[str] = mapped_column(String(32), primary_key=True)
    position: Mapped[int]  # the order the sample is shown in
    value: Mapped[int | None]
    labelled_at: Mapped[datetime | None] = mapped_column(DateTime)

    insight: Mapped[Insight] = relationship()


def lab_of(session: Session) -> dict[int, int]:
    """Which lab each insight came from."""
    rows = session.execute(
        select(Insight.id, Source.lab_id)
        .join(Document, Document.id == Insight.document_id)
        .join(Source, Source.id == Document.source_id)
    )
    return {insight_id: lab_id for insight_id, lab_id in rows}


def draw(session: Session, audience: str, count: int, seed: int, kept: list[int]) -> list[int]:
    """`count` insight ids for the sample, none of them in `kept`, and no lab above a quarter of it.

    Half random, half from what some judge liked (see the module docstring). The lab cap is what
    stops the lab that publishes most from filling the sample; it makes the random half slightly
    less representative, in return for a sample you can sit through. If the cap can't be met
    (too few labs) it is dropped for the last picks, so the sample still fills."""
    labs = lab_of(session)
    verified = [
        i for i in session.scalars(select(Insight.id).where(Insight.quote_verified.is_(True)).order_by(Insight.id))
    ]
    liked = set(
        session.scalars(
            select(Score.insight_id).where(Score.metric == audience, (Score.value >= 3) | (Score.jev >= CANDIDATE_JEV))
        )
    )
    cap = max(1, -(-(len(kept) + count) // 4))  # a quarter of the finished sample, rounded up
    per_lab = collections.Counter(labs[i] for i in kept)
    chosen: list[int] = []
    rng = random.Random(seed)

    def take(pool: list[int], n: int, capped: bool = True) -> None:
        pool = [i for i in pool if i not in kept and i not in chosen]
        rng.shuffle(pool)
        added = 0
        for insight_id in pool:
            if added >= n:
                return
            if capped and per_lab[labs[insight_id]] >= cap:
                continue
            per_lab[labs[insight_id]] += 1
            chosen.append(insight_id)
            added += 1

    take(verified, count // 2)
    take(sorted(liked & set(verified)), count - len(chosen))
    take(verified, count - len(chosen))
    take(verified, count - len(chosen), capped=False)
    rng.shuffle(chosen)
    return chosen


def ensure_sample(session: Session, audience: str, size: int = SAMPLE_SIZE, seed: int = 7) -> None:
    """Draw the audience's sample if it has none yet."""
    if session.scalar(select(func.count()).select_from(Label).where(Label.audience == audience)):
        return
    session.add_all(
        Label(insight_id=insight_id, audience=audience, position=position)
        for position, insight_id in enumerate(draw(session, audience, size, seed, kept=[]), start=1)
    )
    session.commit()


def redraw(session: Session, audience: str, size: int = SAMPLE_SIZE, seed: int = 11) -> int:
    """Replace the unlabelled part of the sample, keeping every label already made. Returns how many were drawn."""
    session.execute(delete(Label).where(Label.audience == audience, Label.value.is_(None)))
    kept = list(session.scalars(select(Label.insight_id).where(Label.audience == audience)))
    last = session.scalar(select(func.max(Label.position)).where(Label.audience == audience)) or 0
    fresh = draw(session, audience, max(size - len(kept), 0), seed, kept)
    session.add_all(
        Label(insight_id=insight_id, audience=audience, position=last + offset)
        for offset, insight_id in enumerate(fresh, start=1)
    )
    session.commit()
    return len(fresh)


def save_label(session: Session, audience: str, position: int, value: int, now: datetime | None = None) -> bool:
    """Record a label. False if there is no such position or the value is off the scale."""
    label = session.scalar(select(Label).where(Label.audience == audience, Label.position == position))
    if label is None or value not in {step[0] for step in SCALE}:
        return False
    label.value, label.labelled_at = value, now or utcnow()
    session.commit()
    return True


def next_unlabelled(session: Session, audience: str, after: int = 0) -> int | None:
    """The next unlabelled position after `after`, wrapping round to the start; None when all are done."""
    positions = [
        position
        for (position,) in session.execute(
            select(Label.position).where(Label.audience == audience, Label.value.is_(None)).order_by(Label.position)
        )
    ]
    return next((p for p in positions if p > after), positions[0] if positions else None)


def counts(session: Session, audience: str) -> tuple[int, int]:
    """(labelled, total) for the audience's sample."""
    values = [value for (value,) in session.execute(select(Label.value).where(Label.audience == audience))]
    return sum(1 for value in values if value is not None), len(values)


def spread(session: Session, audience: str) -> dict[int, int]:
    rows = session.execute(
        select(Label.value, func.count())
        .where(Label.audience == audience, Label.value.is_not(None))
        .group_by(Label.value)
    )
    return {value: count for value, count in rows}


def label_at(session: Session, audience: str, position: int) -> Label | None:
    """One sample item with its insight and source. Nothing here reads a score: the page is blind."""
    return session.scalar(
        select(Label)
        .where(Label.audience == audience, Label.position == position)
        .options(
            selectinload(Label.insight)
            .selectinload(Insight.document)
            .selectinload(Document.source)
            .selectinload(Source.lab)
        )
    )
