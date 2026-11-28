"""Digests: selection, citations, one digest per audience per day."""

import asyncio
import json
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import text as sql
from sqlalchemy.exc import IntegrityError

from frontier_intl.models import (
    Alert,
    Lab,
    LlmCall,
    Report,
    ReportCitation,
    Source,
    utcnow,
)
from frontier_intl.pipeline import report as report_module
from frontier_intl.pipeline.alert import create_alert
from frontier_intl.pipeline.report import generate_report, resolve_citations, split_digest
from tests.helpers import DIGEST, STRONG, add_insight, briefing, fake_llm, make_document, ok, section


def writer(title, calls):
    def handler(_request):
        calls.append(title)
        return ok(briefing(section(1, title=title), tldr=["Pricing moved this week."]).model_dump())

    return handler


def test_citations_are_mapped_from_ids_to_documents(session, source):
    first, second = make_document(source, "first"), make_document(source, "second")
    session.add_all([first, second])
    session.commit()
    insights = [
        add_insight(session, first, text="a"),
        add_insight(session, first, text="b"),
        add_insight(session, second, text="c"),
    ]
    sections = [
        section(3, 99),
        section(1, 2, 3),  # 1 and 2 share a document
        section(42),  # nothing valid, so it is dropped
    ]

    cited, documents = resolve_citations(sections, insights)

    assert [numbers for _, numbers in cited] == [[1], [2, 1]]
    assert [document.url for document in documents] == [second.url, first.url]


def test_selection_keeps_the_bar_and_orders_by_relevance_and_freshness(session, source):
    older, newer = make_document(source, "older"), make_document(source, "newer")
    older.published_at = utcnow() - timedelta(days=10)
    newer.published_at = utcnow() - timedelta(days=1)
    session.add_all([older, newer])
    session.commit()
    for text, document, score in (
        ("Three", newer, 3),
        ("Five, older", older, 5),
        ("Two", newer, 2),
        ("Five, newer", newer, 5),
        ("Four", newer, 4),
    ):
        add_insight(session, document, text=text, scores={"ai_team": score, "research": 1})
    audience = report_module.AUDIENCES["ai_team"]

    selected = report_module.select_insights(session, audience, days=30, top=10)
    assert [insight.text for insight in selected] == [
        "Five, newer",
        "Four",
        "Five, older",  # ten days old, so faded far down, but a five still clears the bar
    ]  # a plain three no longer does: from the judge alone it is 0.5, under the bar
    assert len(report_module.select_insights(session, audience, days=30, top=2)) == 2


def test_no_lab_can_fill_the_digest(session, source):
    other = Source(name="Other", url="https://other.test/feed", official=True, lab=Lab(slug="other", name="Other Lab"))
    session.add(other)
    session.commit()
    for number in range(6):  # six strong insights from one lab, three from another
        add_insight(
            session, make_document(source, f"big{number}"), text=f"Big {number}", scores={"ai_team": 5, "research": 1}
        )
    for number in range(3):
        add_insight(
            session,
            make_document(other, f"small{number}"),
            text=f"Small {number}",
            scores={"ai_team": 5, "research": 1},
        )

    selected = report_module.select_insights(session, report_module.AUDIENCES["ai_team"], days=30, top=10)

    texts = [insight.text for insight in selected]
    assert sum(text.startswith("Big") for text in texts) == report_module.MAX_PER_LAB == 4
    assert sum(text.startswith("Small") for text in texts) == 3  # the rest of the room goes to other labs


def test_report_end_to_end(session, document, tmp_reports):
    add_insight(session, document, text="Top", scores=STRONG)
    add_insight(session, document, text="Unverified", scores=STRONG, verified=False)
    add_insight(session, document, text="Weak", scores={"ai_team": 2})
    add_insight(session, document, text="Unscored")
    seen = []
    answer = briefing(
        section(1, title="Price cut"),
        section(5, title="Invented"),
        tldr=["Pricing moved this week.", "Margins are under pressure."],
        headline="Margins are under pressure.",
        quick_hits=[("A cheaper tier arrived.", [1]), ("An invented hit.", [7])],
        watch=[("The next price list.", [1]), ("An uncited guess.", [])],
    ).model_dump()

    def handler(request):
        seen.append(json.loads(request.content))
        return ok(answer)

    llm, _ = fake_llm(session, handler)
    result = asyncio.run(generate_report(session, llm, "ai_team"))

    assert [item["insight"] for item in json.loads(seen[0]["input"])["insights"]] == ["Top"]
    assert "AI engineering team" in seen[0]["instructions"]
    assert result.markdown.split("\n")[2:9] == [
        "**Margins are under pressure**",  # the headline, without a closing period
        "",
        "## TL;DR",
        "",
        "- Pricing moved this week.",
        "- Margins are under pressure.",
        "",
    ]
    assert "## Price cut" in result.markdown
    assert f"Sources: [1]({document.url})" in result.markdown
    assert f"## Quick hits\n\n- A cheaper tier arrived. [1]({document.url})\n" in result.markdown
    assert f"## What to watch\n\n- The next price list. [1]({document.url})\n" in result.markdown
    assert "uncited guess" not in result.markdown  # a watch item must cite its evidence too
    assert "Invented" not in result.markdown and "invented" not in result.markdown  # uncited: dropped

    citation = session.query(ReportCitation).one()
    assert (citation.number, citation.document_id) == (1, document.id)
    assert (tmp_reports / f"{utcnow().date()}-ai_team.md").exists()


def test_audiences_share_one_prompt_and_rank_on_their_own_metric(session, document, tmp_reports):
    add_insight(session, document, text="For researchers", scores=STRONG)
    add_insight(
        session,
        document,
        text="For engineers",
        scores={"ai_team": 1, "research": 5},
    )
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return ok(briefing(section(1), tldr=["Quiet."]).model_dump())

    llm, _ = fake_llm(session, handler)
    asyncio.run(generate_report(session, llm, "ai_team"))
    asyncio.run(generate_report(session, llm, "research"))

    ai_team, research = seen
    assert "AI engineering team" in ai_team["instructions"]
    assert "Research scientists" in research["instructions"]
    assert [item["insight"] for item in json.loads(ai_team["input"])["insights"]] == ["For researchers"]
    assert [item["insight"] for item in json.loads(research["input"])["insights"]] == ["For engineers"]


def test_empty_report_makes_no_llm_call(session, document, tmp_reports):
    add_insight(session, document, scores=STRONG)  # weak for the Research team
    result = asyncio.run(generate_report(session, None, "research"))
    assert "Nothing cleared" in result.markdown
    assert session.query(Report).count() == 1


def test_a_digest_splits_into_title_headline_tldr_and_the_rest():
    title, headline, bullets, rest = split_digest(DIGEST)

    assert title == "AI team briefing: 2026-11-07"
    assert headline == "Anthropic ships a new model"
    assert bullets == [
        "Anthropic shipped a model; it cuts latency by 48%.",
        "NVIDIA says its stack cuts memory use per task.",
    ]
    assert rest.startswith("## Anthropic's release") and "TL;DR" not in rest


def test_a_second_digest_on_the_same_day_is_not_made(session, document, tmp_reports):
    add_insight(session, document, scores=STRONG)
    calls = []
    llm, _ = fake_llm(session, writer("Version one", calls))
    first = asyncio.run(generate_report(session, llm, "ai_team"))
    alert = create_alert(session, first)

    llm, _ = fake_llm(session, writer("Version two", calls))
    second = asyncio.run(generate_report(session, llm, "ai_team"))

    assert second.id == first.id and "Version one" in second.markdown
    assert calls == ["Version one"]  # the second run made no model call
    assert session.query(Report).count() == 1 and session.query(Alert).count() == 1
    assert alert is not None and create_alert(session, second) is None  # and nobody is told again


def test_force_replaces_todays_digest_and_its_alert(session, document, tmp_reports):
    add_insight(session, document, scores=STRONG)
    calls = []
    llm, _ = fake_llm(session, writer("Version one", calls))
    first = asyncio.run(generate_report(session, llm, "ai_team"))
    assert create_alert(session, first) is not None

    llm, _ = fake_llm(session, writer("Version two", calls))
    forced = asyncio.run(generate_report(session, llm, "ai_team", force=True))

    assert session.query(Report).count() == 1 and "Version two" in forced.markdown
    assert session.query(Alert).count() == 0 and session.query(ReportCitation).count() == 1
    assert create_alert(session, forced) is not None  # a fresh digest can alert again


def test_a_refused_replace_keeps_the_old_digest_whole(session, document, tmp_reports):
    add_insight(session, document, scores=STRONG)
    llm, _ = fake_llm(session, writer("Version one", []))
    first = asyncio.run(generate_report(session, llm, "ai_team"))
    # A row outside the pipeline (an eval grade) still points at the digest, so deleting it fails.
    session.execute(sql("CREATE TABLE grades (report_id INTEGER REFERENCES reports(id))"))
    session.execute(sql("INSERT INTO grades VALUES (:id)"), {"id": first.id})
    session.commit()

    llm, _ = fake_llm(session, writer("Version two", []))
    with pytest.raises(IntegrityError):
        asyncio.run(generate_report(session, llm, "ai_team", force=True))
    session.commit()  # what the digest job does after a failure

    assert session.query(Report).count() == 1 and "Version one" in session.query(Report).one().markdown
    assert session.query(ReportCitation).count() == 1  # its citations survive
    assert session.query(LlmCall).count() == 2  # and the second writer call is still billed


def test_each_day_and_each_audience_gets_its_own_digest(session, document, tmp_reports):
    add_insight(session, document, scores={"ai_team": 5, "research": 5})
    yesterday = Report(audience="ai_team", markdown="old", created_at=utcnow() - timedelta(days=1))
    session.add(yesterday)
    session.commit()
    llm, _ = fake_llm(session, lambda _: ok(briefing(section(1), tldr=["Pricing moved this week."]).model_dump()))

    asyncio.run(generate_report(session, llm, "ai_team"))
    asyncio.run(generate_report(session, llm, "research"))

    assert session.query(Report).count() == 3
    assert session.get(Report, yesterday.id).markdown == "old"


def test_a_backfilled_digest_sees_only_what_was_published_by_then_and_is_dated_that_day(session, source, tmp_reports):
    as_of = utcnow() - timedelta(days=5)
    before, after = make_document(source, "before"), make_document(source, "after")
    before.published_at, after.published_at = as_of - timedelta(days=1), as_of + timedelta(days=1)
    session.add_all([before, after])
    session.commit()
    add_insight(session, before, text="Known then", scores=STRONG)
    add_insight(session, after, text="Not yet published", scores=STRONG)
    today = Report(audience="ai_team", markdown="today's")
    session.add(today)
    session.commit()
    seen = []

    def handler(request):
        seen.append([item["insight"] for item in json.loads(json.loads(request.content)["input"])["insights"]])
        return ok(briefing(section(1), tldr=["Then."]).model_dump())

    llm, _ = fake_llm(session, handler)
    report = asyncio.run(generate_report(session, llm, "ai_team", as_of=as_of))

    assert seen == [["Known then"]]
    assert report.created_at == as_of and str(as_of.date()) in report.markdown
    assert session.get(Report, today.id).markdown == "today's"  # a past day never touches today's
    assert (tmp_reports / f"{as_of.date()}-ai_team.md").exists()


def test_an_older_digest_without_a_headline_still_splits():
    title, headline, bullets, _ = split_digest(DIGEST.replace("**Anthropic ships a new model**\n\n", ""))
    assert (title, headline, len(bullets)) == ("AI team briefing: 2026-11-07", "", 2)


def test_the_writer_remembers_its_recent_notes_and_knows_what_they_already_covered(session, source, tmp_reports):
    old, new = make_document(source, "old"), make_document(source, "new")
    session.add_all([old, new])
    session.commit()
    add_insight(session, old, text="The release, again", scores=STRONG)
    add_insight(session, new, text="Something new", scores=STRONG)
    yesterday = Report(
        audience="ai_team",
        markdown="# AI team briefing: d\n\n**The release is out**\n\n## TL;DR\n\n- x\n\n## The release story\n\nx\n\n"
        "## Quick hits\n\n- y\n\n## Sources\n\n1. z\n",
        created_at=utcnow() - timedelta(days=1),
        citations=[ReportCitation(number=1, document_id=old.id)],
    )
    other_reader = Report(
        audience="research", markdown="# A\n\n**Not yours**\n", created_at=utcnow() - timedelta(days=1)
    )
    session.add_all([yesterday, other_reader])
    session.commit()
    seen = []

    def handler(request):
        seen.append(json.loads(json.loads(request.content)["input"]))
        return ok(briefing(section(2)).model_dump())

    llm, _ = fake_llm(session, handler)
    asyncio.run(generate_report(session, llm, "ai_team"))

    (evidence,) = seen
    assert evidence["recent_notes"] == [
        {"date": str(yesterday.created_at.date()), "headline": "The release is out", "stories": ["The release story"]}
    ]
    covered = {item["insight"]: item["already_covered"] for item in evidence["insights"]}
    assert covered == {"The release, again": True, "Something new": False}


def test_the_ai_team_gets_every_move_since_their_last_digest_whatever_its_score(session, source, tmp_reports):
    story, move, old_move = make_document(source, "story"), make_document(source, "move"), make_document(source, "old")
    move.kind = old_move.kind = "talent_move"
    move.published_at, old_move.published_at = utcnow() - timedelta(hours=6), utcnow() - timedelta(days=3)
    session.add_all([story, move, old_move])
    session.commit()
    add_insight(session, story, text="A strong story", scores=STRONG)
    add_insight(session, move, text="Zoph joins DeepMind", scores={"ai_team": 1, "research": 1})  # far below the bar
    add_insight(session, old_move, text="An older move", scores={"ai_team": 1, "research": 1})
    dated = make_document(source, "dated")  # reported on the day of the last digest, before it was made
    dated.kind, dated.published_at = "talent_move", datetime.combine((utcnow() - timedelta(days=1)).date(), time.min)
    shown = make_document(source, "shown")  # already listed by the last digest
    shown.kind, shown.published_at = "talent_move", utcnow() - timedelta(hours=20)
    session.add_all([dated, shown])
    session.commit()
    add_insight(session, dated, text="A move dated yesterday", scores={"ai_team": 1, "research": 1})
    add_insight(session, shown, text="A move already shown", scores={"ai_team": 1, "research": 1})
    yesterday = utcnow() - timedelta(days=1)
    yesterday = yesterday.replace(hour=max(yesterday.hour, 8))
    session.add(
        Report(
            audience="ai_team",
            markdown="# d\n",
            created_at=yesterday,
            citations=[ReportCitation(number=1, document_id=shown.id)],
        )
    )
    session.commit()
    seen = []

    def handler(request):
        evidence = json.loads(json.loads(request.content)["input"])
        seen.append({item["insight"]: item["people_move"] for item in evidence["insights"]})
        return ok(briefing(section(1), moves=[("Zoph to DeepMind: they gain a post-training lead.", [2])]).model_dump())

    llm, _ = fake_llm(session, handler)
    ai_team = asyncio.run(generate_report(session, llm, "ai_team"))
    asyncio.run(generate_report(session, llm, "research"))

    assert seen[0] == {"A strong story": False, "Zoph joins DeepMind": True, "A move dated yesterday": True}
    assert f"## People moves\n\n- Zoph to DeepMind: they gain a post-training lead. [2]({move.url})" in ai_team.markdown
    assert len(seen) == 1  # nothing clears the Research team's bar, and moves are not added for it: no call
