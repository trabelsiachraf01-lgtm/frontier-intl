"""Three scores per digest, from a model and from you, on the same rubric.

usefulness: is this reader better off for having read it?
factuality: is every claim backed by the evidence of the source it cites?
engagement: would this reader read it to the end?

Each metric is its own call with its own prompt (prompts/<metric>.md), so a good impression on
one can't lift the others, and each sees only what it needs: factuality gets the evidence,
the other two get the reader. You grade the same digests on the grading page, blind to the model.
"""

import json
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Literal

from pydantic import Field
from sqlalchemy import JSON, DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from frontier_intl.audiences import AUDIENCES
from frontier_intl.config import ModelConfig
from frontier_intl.llm import LLMClient
from frontier_intl.models import Base, Document, Insight, Report, utcnow
from frontier_intl.prompts import Prompt, load_prompt
from frontier_intl.schemas import StrictModel

JUDGE = ModelConfig(model="anthropic/claude-sonnet-5.5", max_output_tokens=3000)
HUMAN = "human"
PROMPTS = Path(__file__).parent / "prompts"

RUBRIC = {
    "usefulness": {
        5: "Changes what this reader does or thinks today",
        4: "Several items this reader would act on or bring up",
        3: "Worth skimming: a few useful lines",
        2: "Mostly known, or not for this reader",
        1: "A waste of this reader's time",
    },
    "factuality": {
        5: "Every claim is backed by its cited evidence",
        4: "A minor overstatement",
        3: "One unsupported or wrongly attributed claim",
        2: "Several unsupported claims",
        1: "A central claim is wrong or invented",
    },
    "engagement": {
        5: "Read to the end and forwarded: a hook, a story, a view",
        4: "Read to the end",
        3: "Readable but flat; skimmed the second half",
        2: "A list of announcements; stopped early",
        1: "Repetitive or filler; would not open tomorrow's",
    },
}


class DigestScore(Base):
    """One rater's three scores for one digest. `rater` is "human" or a model id."""

    __tablename__ = "digest_scores"

    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id"), primary_key=True)
    rater: Mapped[str] = mapped_column(String(64), primary_key=True)
    usefulness: Mapped[int | None]
    factuality: Mapped[int | None]
    engagement: Mapped[int | None]
    notes: Mapped[dict | None] = mapped_column(JSON)  # per metric: the model's reason and any unsupported claims
    scored_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


def anchors(metric: str) -> str:
    return " ".join(f"{score}: {text}." for score, text in RUBRIC[metric].items())


REASON = "Your reasoning, written before the score, in two to four sentences."
Score = Literal[1, 2, 3, 4, 5]


def verdict_schema(metric: str) -> type[StrictModel]:
    """Reason first, then the score, with this metric's anchors in the score's description where the
    model reads them. Factuality first lists what it found unsupported."""
    fields = {}
    if metric == "factuality":
        fields["unsupported_claims"] = (
            list[str],
            Field(
                description="Every unsupported, overstated or wrongly attributed claim, quoted briefly. Empty if none."
            ),
        )
    fields["reason"] = (str, Field(description=REASON))
    fields["score"] = (Score, Field(description=anchors(metric)))
    annotations = {name: annotation for name, (annotation, _) in fields.items()}
    namespace = {name: field for name, (_, field) in fields.items()} | {"__annotations__": annotations}
    return type(f"{metric.title()}Verdict", (StrictModel,), namespace)


@dataclass(frozen=True)
class Metric:
    name: str
    needs_evidence: bool  # factuality reads the cited evidence; the others read only the digest


METRICS = [Metric("usefulness", False), Metric("factuality", True), Metric("engagement", False)]


def evidence_input(session: Session, report: Report) -> str:
    evidence = {}
    for citation in sorted(report.citations, key=lambda citation: citation.number):
        document = session.get(Document, citation.document_id)
        texts = session.scalars(select(Insight.text).where(Insight.document_id == document.id)).all()
        evidence[f"[{citation.number}] {document.title}"] = list(texts)
    return json.dumps({"briefing": report.markdown, "evidence": evidence}, ensure_ascii=False, indent=1)


def eval_digests(session: Session) -> list[Report]:
    """The digests under evaluation: every one in the current format (it has a TL;DR) made before
    today, since today's can still be replaced."""
    today = datetime.combine(utcnow().date(), time.min)
    reports = session.scalars(
        select(Report).where(Report.created_at < today).order_by(Report.created_at, Report.audience)
    )
    return [report for report in reports if "\n## TL;DR\n" in report.markdown]


async def judge(session: Session, llm: LLMClient, report: Report, config: ModelConfig = JUDGE) -> DigestScore:
    """One call per metric; the three scores are saved together once all are in."""
    reader = load_prompt(AUDIENCES[report.audience].context_prompt).text
    score = session.get(DigestScore, (report.id, config.model)) or DigestScore(report_id=report.id, rater=config.model)
    notes = {}
    for metric in METRICS:
        text = (PROMPTS / f"{metric.name}.md").read_text().replace("{reader}", reader)
        verdict = await llm.parse(
            config,
            prompt=Prompt(f"eval_{metric.name}", text),
            input=evidence_input(session, report) if metric.needs_evidence else report.markdown,
            schema=verdict_schema(metric.name),
        )
        setattr(score, metric.name, verdict.score)
        notes[metric.name] = verdict.model_dump(exclude={"score"})
    score.notes, score.scored_at = notes, utcnow()
    session.add(score)
    session.commit()
    return score


def save_grade(session: Session, report_id: int, metric: str, value: int) -> DigestScore:
    """Your score for one metric of one digest; each click saves at once."""
    if metric not in RUBRIC or not 1 <= value <= 5:
        raise ValueError(f"bad grade: {metric}={value}")
    score = session.get(DigestScore, (report_id, HUMAN)) or DigestScore(report_id=report_id, rater=HUMAN)
    setattr(score, metric, value)
    score.scored_at = utcnow()
    session.add(score)
    session.commit()
    return score
