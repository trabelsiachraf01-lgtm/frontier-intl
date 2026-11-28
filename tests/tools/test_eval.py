"""The digest evaluation: deterministic checks, the model judge, and the blind grading page."""

import asyncio
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from frontier_intl.db import get_engine, session_factory
from frontier_intl.models import Lab, Report, ReportCitation, Source, utcnow
from tests.helpers import add_insight, fake_llm, make_document, ok, sequence
from tools.eval.app import create_app
from tools.eval.checks import check, figures, sources_of
from tools.eval.judge import HUMAN, DigestScore, judge, save_grade
from tools.eval.report import agreement_report

DIGEST = """# AI team briefing: {day}

**{headline}**

## TL;DR

- One.

## {story}

Revenue reached $16.3 billion, up from 1,200 units, in 2026; two labs agree. [1]({url})

## What to watch

- 4 more things.

## Sources

1. Lab, [A [bracketed] title]({url}), 2026-11-01
"""


@pytest.fixture
def document(session, source):
    item = make_document(source, "doc")
    session.add(item)
    session.commit()
    return item


def digest(session, document, *, day, headline="Prices fell", story="The story", url=None, created=None):
    report = Report(
        audience="ai_team",
        markdown=DIGEST.format(day=day, headline=headline, story=story, url=url or document.url),
        created_at=created or utcnow(),
        citations=[ReportCitation(number=1, document_id=document.id)],
    )
    session.add(report)
    session.commit()
    return report


def test_figures_skip_years_small_numbers_dates_and_citations():
    text = "Up 16.3% to $1,200 in 2026 from 7 labs on 2026-11-07, see [12](https://x.test/a-99) and v5.6."
    assert figures(text) == ["16.3", "1200"]


def test_sources_take_the_url_after_a_title_with_brackets():
    assert sources_of(DIGEST.format(day="d", headline="h", story="s", url="https://x.test/1")) == {
        1: "https://x.test/1"
    }


def test_a_figure_missing_from_the_cited_sources_is_flagged(session, document):
    add_insight(session, document, text="Revenue was $16.3 billion.")
    result = check(session, digest(session, document, day="2026-11-09"))
    assert result.numbers == 2 and result.unsupported == ["1200"]
    assert result.broken_links == []


def test_a_link_that_is_not_its_numbered_source_is_broken(session, document):
    report = digest(session, document, day="2026-11-09")
    report.markdown = report.markdown.replace(f"[1]({document.url})", "[1](https://elsewhere.test)", 1)
    assert check(session, report).broken_links == ["[1] does not match source 1"]


def test_a_lead_on_the_same_source_as_yesterdays_is_a_repeat(session, source):
    document, other = make_document(source, "ipo"), make_document(source, "other")
    session.add_all([document, other])
    session.commit()
    digest(session, document, day="d1", headline="Anthropic files", created=utcnow() - timedelta(days=1))
    same = check(session, digest(session, document, day="d2", headline="Anthropic prices"))
    assert same.lead_repeats and same.headline_overlap == pytest.approx(
        1 / 3
    )  # {anthropic} of {anthropic, files, prices}


def test_the_judge_makes_one_call_per_metric_each_with_its_own_prompt_and_input(session, document):
    add_insight(session, document, text="Revenue was $16.3 billion.")
    report = digest(session, document, day="2026-11-09")
    seen = []
    answers = sequence(
        ok({"reason": "Two items to act on.", "score": 4}),
        ok({"unsupported_claims": ["1,200 units"], "reason": "One figure is missing.", "score": 3}),
        ok({"reason": "Read it all.", "score": 5}),
    )

    def handler(request):
        seen.append(json.loads(request.content))
        return answers(request)

    llm, _ = fake_llm(session, handler)
    score = asyncio.run(judge(session, llm, report))

    assert (score.usefulness, score.factuality, score.engagement) == (4, 3, 5)
    assert score.notes["factuality"]["unsupported_claims"] == ["1,200 units"]
    usefulness, factuality, engagement = seen
    assert (
        "usefulness to the reader" in usefulness["instructions"] and "AI engineering team" in usefulness["instructions"]
    )
    assert "Revenue was $16.3 billion." in factuality["input"]  # only factuality reads the evidence
    assert "evidence" not in usefulness["input"] and "evidence" not in engagement["input"]
    assert "read it to the end" in engagement["instructions"]


def test_grading_is_blind_saves_each_click_and_moves_on_when_complete(tmp_path):
    sessions = session_factory(get_engine(tmp_path / "grade.db"))
    with sessions() as session:
        source = Source(name="Blog", url="https://x.test/feed", official=True, lab=Lab(slug="x", name="X"))
        session.add(source)
        session.commit()
        documents = [make_document(source, slug) for slug in ("a", "b")]
        session.add_all(documents)
        session.commit()
        first = digest(session, documents[0], day="d1", created=utcnow() - timedelta(days=2))
        digest(session, documents[1], day="d2", created=utcnow() - timedelta(days=1))
        digest(session, documents[1], day="today")  # today's can still change, so it is not graded
        session.add(DigestScore(report_id=first.id, rater="some/model", usefulness=5, factuality=5, engagement=5))
        session.commit()
    client = TestClient(create_app(sessions))

    page = client.get("/1").text
    assert "some/model" not in page and "Prices fell" in page
    for dimension, value in (("usefulness", 2), ("factuality", 3)):
        assert (
            client.post(f"/1?dimension={dimension}&value={value}", follow_redirects=False).headers["location"] == "/1"
        )
    assert client.post("/1?dimension=engagement&value=5", follow_redirects=False).headers["location"] == "/2"
    assert client.post("/1?dimension=nonsense&value=5").status_code == 404
    assert client.get("/3").status_code == 404  # only the two settled digests
    with sessions() as session:
        mine = session.get(DigestScore, (first.id, HUMAN))
        assert (mine.usefulness, mine.factuality, mine.engagement) == (2, 3, 5)


def test_agreement_compares_the_model_with_you_only_when_there_is_enough(session, document):
    reports = [digest(session, document, day=f"d{n}", created=utcnow() - timedelta(days=n + 1)) for n in range(4)]
    for n, report in enumerate(reports):
        for dimension in ("usefulness", "factuality", "engagement"):
            save_grade(session, report.id, dimension, 2 + n % 3)
        session.add(DigestScore(report_id=report.id, rater="m", usefulness=3 + n % 3, factuality=3, engagement=5))
    session.commit()
    text = agreement_report(session)
    assert "you graded 4 digests" in text and "m: graded 4, 4 also graded by you" in text
    assert "usefulness  model mean" in text and "bias +1.00" in text
