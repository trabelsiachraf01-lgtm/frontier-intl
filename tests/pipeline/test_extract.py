"""Extraction: the agent's view of a document, its tools, and the quote check."""

import asyncio
from datetime import timedelta

import httpx
import pytest

from frontier_intl.llm import LLMFatalError
from frontier_intl.models import (
    Document,
    Insight,
    Lab,
    Score,
    Source,
    ToolCall,
    utcnow,
)
from frontier_intl.pipeline.extract import extract_insights, quote_in_source, render_document
from frontier_intl.pipeline.ingest.fetch import Fetcher
from frontier_intl.pipeline.passages import PassageIndex
from tests.helpers import (
    INSIGHT,
    TRANSCRIPT,
    answer,
    call,
    error_response,
    fake_llm,
    llm_for,
    make_document,
    ok,
    scripted,
    sequence,
)


@pytest.fixture
def podcast(session):
    """A third party's channel: what it says about a lab is reported, not published by the lab."""
    item = Source(name="Podcast", url="https://pod.test/feed", official=False, lab=Lab(slug="pod", name="Pod"))
    session.add(item)
    session.commit()
    return item


def long_document(source):
    return Document(
        source=source,
        url="https://pod.test/ep1",
        title="Episode 1",
        kind="podcast",
        published_at=utcnow() - timedelta(days=1),
        text=TRANSCRIPT,
        summary="Dario Amodei talks about the next Claude model and its context window.",
    )


def test_quote_check_tolerates_typography_but_not_invention():
    source = "The model’s  price\nis $2 — effective today."
    assert quote_in_source("the model's price is $2 - effective", source)
    assert not quote_in_source("price is $1", source)
    assert not quote_in_source("   ", source)


def test_quote_check_ignores_a_period_closing_a_cut_sentence():
    source = "Performance grew from 13% to 48% of graded criteria (figure 10). Next, memory."
    assert quote_in_source("Performance grew from 13% to 48% of graded criteria.", source)
    assert not quote_in_source("Performance grew from 13% to 49% of graded criteria.", source)


def test_extraction_keeps_insights_and_flags_invented_quotes(session, document):
    payload = {"insights": [INSIGHT, INSIGHT | {"quote": "Costs $1 flat"}]}
    llm, _ = fake_llm(session, lambda _: ok(payload))
    asyncio.run(extract_insights(session, llm))

    assert document.extracted_at is not None
    assert session.query(Insight).filter_by(quote_verified=True).count() == 1
    assert session.query(Insight).filter_by(quote_verified=False).count() == 1
    assert session.query(Score).count() == 0  # extraction never scores


def test_failed_document_is_retried_on_the_next_run(session, document, caplog):
    failing, _ = fake_llm(session, lambda _: error_response(503))
    asyncio.run(extract_insights(session, failing))
    assert document.extracted_at is None
    assert "HTTP 503" in caplog.text

    working, _ = fake_llm(session, lambda _: ok({"insights": []}))
    asyncio.run(extract_insights(session, working))
    assert document.extracted_at is not None


def test_fatal_error_stops_the_run_and_leaves_documents_unextracted(session, document):
    llm, _ = fake_llm(session, lambda _: error_response(401, "bad key"))
    with pytest.raises(LLMFatalError):
        asyncio.run(extract_insights(session, llm))
    assert document.extracted_at is None


def test_finished_documents_survive_a_fatal_error_elsewhere(session, source):
    session.add_all(make_document(source, f"doc-{n}") for n in range(2))
    session.commit()
    handler = sequence(ok({"insights": []}), error_response(401, "bad key"))
    llm, _ = fake_llm(session, handler)
    with pytest.raises(LLMFatalError):
        asyncio.run(extract_insights(session, llm))
    extracted = session.query(Document).filter(Document.extracted_at.is_not(None)).count()
    assert extracted == 1


def test_a_long_document_is_given_as_summary_and_quotes_are_checked_against_the_full_text(session, podcast):
    document = long_document(podcast)
    session.add(document)
    session.commit()
    quote = "Claude 7 will ship with a 10 million token context window next quarter."
    handler, requests = scripted(
        call("search_document", {"query": "Claude context window"}),
        answer(
            {
                "insights": [
                    {"insight": "Amodei says Claude 7 gets a 10M context.", "quote": quote},
                    {"insight": "Invented.", "quote": "Claude 7 is free forever."},
                ]
            }
        ),
    )
    asyncio.run(extract_insights(session, llm_for(session, handler)))

    first_input = requests[0]["input"][0]["content"]
    assert "<summary>" in first_input and "Speaker 3:" not in first_input  # the transcript isn't sent
    assert "(a third party)" in first_input
    assert {tool["name"] for tool in requests[0]["tools"]} == {"search_document", "read_passages", "web_search"}
    assert quote in requests[1]["input"][-1]["output"]  # BM25 found the passage

    verified = {insight.text: insight.quote_verified for insight in session.query(Insight)}
    assert verified == {"Amodei says Claude 7 gets a 10M context.": True, "Invented.": False}
    (logged,) = session.query(ToolCall).all()
    assert (logged.tool, logged.document_id, logged.error) == ("search_document", document.id, False)
    assert document.extracted_at is not None


def test_a_short_document_is_sent_whole_with_no_document_tools(session, source):
    document = Document(
        source=source,
        url="https://pod.test/short",
        title="Short",
        kind="article",
        published_at=utcnow(),
        text="Mistral cut prices by half.",
    )
    session.add(document)
    session.commit()
    handler, requests = scripted(answer({"insights": []}))
    asyncio.run(extract_insights(session, llm_for(session, handler)))

    assert "<text>\nMistral cut prices by half.\n</text>" in requests[0]["input"][0]["content"]
    assert [tool["name"] for tool in requests[0]["tools"]] == ["web_search"]


def test_repo_activity_gets_github_tools_and_their_output_counts_as_evidence(session, source):
    document = Document(
        source=source,
        url="https://github.com/acme/agent/pulls?q=is%3Apr",
        title="acme/agent",
        kind="repo_activity",
        published_at=utcnow(),
        text="- #5 Add subagents (by dev)",
    )
    session.add(document)
    session.commit()

    def github(request):
        if request.url.path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/subagent.ts",
                        "additions": 120,
                        "deletions": 3,
                        "patch": "+export function spawnSubagent()",
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                "number": 5,
                "title": "Add subagents",
                "user": {"login": "dev"},
                "merged_at": "2026-11-05",
                "body": "Subagents run in parallel worktrees.",
            },
        )

    fetcher = Fetcher(httpx.Client(transport=httpx.MockTransport(github)), delay_seconds=0, sleep=lambda _: None)
    handler, requests = scripted(
        call("github_pull_request", {"number": 5}),
        answer(
            {"insights": [{"insight": "acme/agent adds subagents.", "quote": "Subagents run in parallel worktrees."}]}
        ),
    )
    asyncio.run(extract_insights(session, llm_for(session, handler), fetcher=fetcher))

    assert "src/subagent.ts (+120 -3)" in requests[1]["input"][-1]["output"]
    assert session.query(Insight).one().quote_verified  # found in the PR body the tool fetched


def test_the_extractor_is_told_who_a_person_is(session):
    ada = Lab(slug="ada", name="Ada Example", type="person", about="Researcher at Example Labs.")
    blog = Source(name="Blog", url="https://ada.test/feed", official=True, lab=ada)
    document = Document(
        source=blog, url="https://ada.test/p", title="T", kind="article", published_at=utcnow(), text="Short post."
    )
    rendered = render_document(document, None)
    assert "<entity>Ada Example (person): Researcher at Example Labs.</entity>" in rendered
    assert "(the entity's own channel)" in rendered and "lab's" not in rendered


def test_render_falls_back_to_the_beginning_when_there_is_no_summary(source):
    document = long_document(source)
    document.summary = None
    rendered = render_document(document, PassageIndex(document.text))
    assert "<beginning>" in rendered and "Speaker 0:" in rendered
