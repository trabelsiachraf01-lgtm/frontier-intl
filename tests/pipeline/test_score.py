"""Scoring: one LLM judge per audience plus Jev's yes/no answers."""

import asyncio
import json

import httpx

from frontier_intl.models import (
    Insight,
    LlmCall,
)
from frontier_intl.pipeline import report as report_module
from frontier_intl.pipeline.score import score_insights
from frontier_intl.schemas import Judgment
from tests.helpers import (
    CONFIG,
    PROMPT,
    STRONG,
    add_insight,
    decisions,
    error_response,
    fake_llm,
    ok,
    sequence,
)


def judgment(score, reason="because") -> httpx.Response:
    return ok({"reason": reason, "score": score})


def with_jev(handler, **probabilities):
    """Route the decision-model call to a canned answer, and everything else to `handler`."""
    calls = []

    def route(request):
        if request.url.path.endswith("/alpha/decisions"):
            body = json.loads(request.content)
            calls.append(body)
            # every question of an audience gets that audience's probability; others get 0.5
            return decisions(**{name: probabilities.get(name.split(".")[0], 0.5) for name in body["questions"]})
        return handler(request)

    route.jev_calls = calls
    return route


def test_judgment_asks_for_the_reason_first_and_a_1_to_5_score():
    schema = Judgment.model_json_schema()
    assert list(schema["properties"]) == ["reason", "score"]
    assert schema["properties"]["score"]["enum"] == [1, 2, 3, 4, 5]


def test_out_of_range_score_is_retried(session):
    llm, delays = fake_llm(session, sequence(judgment(9), judgment(4)))
    result = asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Judgment))
    assert result.score == 4
    assert len(delays) == 1


def test_each_audience_has_its_own_judge_and_only_verified_unscored_insights_are_scored(session, document):
    add_insight(session, document, text="To score")
    add_insight(session, document, text="Rejected", verified=False)
    add_insight(session, document, text="Already scored", scores=STRONG)
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return judgment(5 if "AI engineering team" in body["instructions"] else 2, reason="why")

    handler = with_jev(handler, ai_team=0.9, research=0.2)
    llm, _ = fake_llm(session, handler)
    asyncio.run(score_insights(session, llm))

    assert len(seen) == 2  # one judge call per audience, for the one insight that needs scores
    (jev_call,) = handler.jev_calls  # and one Jev call that asks both questions
    assert set(jev_call["questions"]) == {
        "ai_team.name",
        "ai_team.read",
        "ai_team.test",
        "research.name",
        "research.read",
        "research.test",
    }  # three point-blank questions per audience, in one request
    assert "To score" in jev_call["state"]["insight"] and jev_call["model"] == "typesafe/jev-1.13"
    assert "concrete model" in jev_call["questions"]["ai_team.name"]["instructions"]
    assert all("To score" in call["input"] for call in seen)
    assert all("Google DeepMind" in call["input"] for call in seen)
    ai_team = next(call for call in seen if "AI engineering team" in call["instructions"])
    assert any("Research scientists" in call["instructions"] for call in seen)  # each judge reads as its own audience
    assert "Research scientists" not in ai_team["instructions"]

    insight = session.query(Insight).filter_by(text="To score").one()
    assert {score.metric: (score.value, score.reason, score.jev) for score in insight.scores} == {
        "ai_team": (5, "why", 0.9),
        "research": (2, "why", 0.2),
    }
    ai_team = next(score for score in insight.scores if score.metric == "ai_team")
    assert ai_team.jev_detail == {"name": 0.9, "read": 0.9, "test": 0.9}  # every answer is kept
    assert session.query(LlmCall).filter_by(prompt="jev").count() == 1  # its cost is tracked too


def test_a_failed_judgment_is_retried_alone_on_the_next_run(session, document):
    insight = add_insight(session, document)

    def ai_team_judge_down(request):
        instructions = json.loads(request.content)["instructions"]
        return error_response(503) if "AI engineering team" in instructions else judgment(2)

    failing, _ = fake_llm(session, with_jev(ai_team_judge_down, ai_team=0.8, research=0.3))
    asyncio.run(score_insights(session, failing))
    assert {score.metric for score in insight.scores} == {"research"}

    seen = []

    def working(request):
        seen.append(json.loads(request.content))
        return judgment(4)

    healthy, _ = fake_llm(session, with_jev(working, ai_team=0.8))
    asyncio.run(score_insights(session, healthy))
    session.refresh(insight)

    assert len(seen) == 1
    assert "AI engineering team" in seen[0]["instructions"]
    assert {score.metric: score.value for score in insight.scores} == {
        "ai_team": 4,
        "research": 2,
    }


def test_a_jev_failure_leaves_the_judge_to_score_alone(session, document):
    insight = add_insight(session, document)
    llm, _ = fake_llm(
        session, lambda request: error_response(503) if request.url.path.endswith("/alpha/decisions") else judgment(4)
    )

    asyncio.run(score_insights(session, llm))

    assert {score.metric: (score.value, score.jev) for score in insight.scores} == {
        "ai_team": (4, None),
        "research": (4, None),
    }


def test_scores_written_in_a_run_are_visible_to_the_report_in_the_same_session(session, document, tmp_reports):
    add_insight(session, document)  # the CLI's `run` scores and reports on one session
    llm, _ = fake_llm(session, with_jev(lambda _: judgment(5), ai_team=0.9, research=0.9))
    asyncio.run(score_insights(session, llm))

    selected = report_module.select_insights(session, report_module.AUDIENCES["ai_team"], days=30, top=5)

    assert len(selected) == 1
