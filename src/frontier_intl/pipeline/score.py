"""Score verified insights for each audience: an LLM judge that writes its reason and then a 1-5
score, and Jev's independent probability of the same. Every score row has a reason; Jev only
adds a second opinion, which ranking combines with the judge's (see ranking.py)."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..audiences import AUDIENCES, Audience
from ..config import ModelConfig, model_config
from ..llm import LLMClient, LLMError, run_all
from ..logger import get_logger
from ..models import Insight, Score
from ..prompts import Prompt, load_prompt
from ..schemas import Judgment

log = get_logger(__name__)


@dataclass(frozen=True)
class Question:
    key: str
    label: str  # how the board names it
    text: str
    yes: str
    no: str


# Point-blank yes/no questions for Jev, three per audience. One of each (MAIN_QUESTION) is the
# deciding one that feeds the score; the others are facts shown on the board as the "why". The
# deciding ones were chosen by how closely they agreed with the judge on a 250-insight sample.
JEV_QUESTIONS = {
    "ai_team": [
        Question(
            "name",
            "Names a model, API, price or number",
            "Does this name a concrete model, API, price, tool or benchmark number?",
            "Yes: a specific name or number.",
            "No: only general statements.",
        ),
        Question(
            "read",
            "Worth opening the source",
            "Would an AI engineer want to open the source article because of this?",
            "Yes.",
            "No.",
        ),
        Question(
            "test",
            "Could test it this week",
            "Could an engineer test or adopt something in this insight this week?",
            "Yes: a model, API, tool or technique that is available now.",
            "No: nothing to try.",
        ),
    ],
}
MAIN_QUESTION = {"ai_team": "read"}


def render_insight(insight: Insight) -> str:
    return (
        f"<insight>\n<lab>{insight.document.source.lab.name}</lab>\n"
        f"<published>{insight.document.published_at.date().isoformat()}</published>\n"
        f"<text>\n{insight.text}\n</text>\n</insight>"
    )


def jev_questions(audiences: list[Audience]) -> dict:
    """All the audiences' questions for one request, named "audience.key"."""
    return {
        f"{audience.key}.{question.key}": {
            "type": "noul",
            "instructions": question.text,
            "criteria": {"true": question.yes, "false": question.no},
        }
        for audience in audiences
        for question in JEV_QUESTIONS[audience.key]
    }


def jev_facts(score: Score) -> list[dict]:
    """Jev's answers behind a score, for the board: what was asked, how likely yes, how sure."""
    detail = score.jev_detail or {}
    return [
        {
            "label": question.label,
            "probability": detail[question.key],
            "confidence": abs(2 * detail[question.key] - 1),  # 0 at a coin flip, 1 when certain
            "deciding": question.key == MAIN_QUESTION[score.metric],
        }
        for question in JEV_QUESTIONS[score.metric]
        if question.key in detail
    ]


async def score_insight(
    session: Session,
    llm: LLMClient,
    judge: ModelConfig,
    jev_model: str,
    prompts: dict[str, Prompt],
    audiences: list[Audience],
    insight: Insight,
) -> None:
    """Judge one insight for the audiences that lack a score. A failed call leaves that part
    unscored, so the next run retries it."""
    jev: dict[str, float] = {}
    try:
        jev = await llm.decide(
            jev_model,
            prompt="jev",
            state={"source": insight.document.source.lab.name, "insight": insight.text},
            questions=jev_questions(audiences),
        )
    except LLMError as error:
        log.warning("jev failed for insight %d: %s", insight.id, error)  # the judge still scores it

    async def judge_for(audience: Audience) -> None:
        try:
            judgment = await llm.parse(
                judge, prompt=prompts[audience.key], input=render_insight(insight), schema=Judgment
            )
        except LLMError as error:
            log.error("scoring failed for insight %d (%s): %s", insight.id, audience.key, error)
            return
        detail = {
            question.key: jev[f"{audience.key}.{question.key}"]
            for question in JEV_QUESTIONS[audience.key]
            if f"{audience.key}.{question.key}" in jev
        }
        session.add(
            Score(
                insight_id=insight.id,
                metric=audience.key,
                value=judgment.score,
                reason=judgment.reason,
                jev=detail.get(MAIN_QUESTION[audience.key]),
                jev_detail=detail or None,
            )
        )
        session.commit()

    await asyncio.gather(*(judge_for(audience) for audience in audiences))


async def score_insights(session: Session, llm: LLMClient, limit: int | None = None) -> None:
    """Score every verified insight that is missing a score for some audience."""
    judge = model_config("score")
    jev_model = model_config("jev").model
    prompts = {
        audience.key: load_prompt("score", audience=load_prompt(audience.context_prompt).text)
        for audience in AUDIENCES.values()
    }
    insights = session.scalars(select(Insight).where(Insight.quote_verified.is_(True)).order_by(Insight.id)).all()
    # Asked of the table, not of `insight.scores`: loading that collection here would leave a
    # stale copy in the session, and a report built in the same run would never see new scores.
    scored = defaultdict(set)
    for insight_id, metric in session.execute(select(Score.insight_id, Score.metric)):
        scored[insight_id].add(metric)
    missing = []
    for insight in insights:
        lacking = [audience for audience in AUDIENCES.values() if audience.key not in scored[insight.id]]
        if lacking:
            missing.append((insight, lacking))
    await run_all(
        score_insight(session, llm, judge, jev_model, prompts, lacking, insight) for insight, lacking in missing[:limit]
    )
    log.info("scoring finished for %d insights", len(missing[:limit]))
