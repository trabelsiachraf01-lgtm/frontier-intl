"""The talent wire: the agent searches, code keeps only moves tied to a real search result."""

import asyncio
import json
from datetime import timedelta

import httpx

from frontier_intl.models import Document, Source, utcnow
from frontier_intl.pipeline.talent import WIRE_URL, normalize, sweep_since, track_moves, wire_source
from tests.helpers import answer, body, call, llm_for, scripted

SEARCH_RESULT = (
    "Cat Wu left Anthropic for OpenAI to lead core product, per Business Insider "
    "([businessinsider.com](https://www.businessinsider.com/cat-wu-openai?utm_source=openai))."
)


def text_answer(text):
    message = {
        "type": "message",
        "id": "m",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    return httpx.Response(200, json=body([message], searches=1))


def move(person, url, to="OpenAI"):
    return {
        "person": person,
        "from_org": "Anthropic",
        "to_org": to,
        "role": "Head of core product",
        "announced": "2026-11-05",
        "source_url": url,
        "summary": f"{person} led the Claude Code product.",
    }


def sweep(session, *moves):
    handler, requests = scripted(
        call("web_search", {"query": "people who left Anthropic since 2026-10-27"}),
        text_answer(SEARCH_RESULT),
        answer({"moves": list(moves)}),
    )
    stored = asyncio.run(track_moves(session, llm_for(session, handler)))
    return stored, requests


def test_a_move_is_kept_only_if_its_url_came_back_from_a_search(session):
    stored, requests = sweep(
        session,
        move("Cat Wu", "https://www.businessinsider.com/cat-wu-openai"),
        move("Invented Person", "https://news.example/never-searched"),
    )

    assert stored == 1
    (document,) = session.query(Document).all()
    assert document.title == "Cat Wu: Anthropic → OpenAI"
    assert document.kind == "talent_move" and document.source.official is False
    assert document.published_at.date().isoformat() == "2026-11-05"
    assert "led the Claude Code product" in document.text
    agent_input = json.loads(requests[0]["input"][0]["content"])
    assert {"since", "today", "companies", "people"} <= set(agent_input)


def test_the_same_move_found_again_is_not_stored_twice(session):
    sweep(session, move("Cat Wu", "https://www.businessinsider.com/cat-wu-openai"))
    stored, _ = sweep(session, move("Cat Wu", "https://www.businessinsider.com/cat-wu-openai"))
    assert stored == 0 and session.query(Document).count() == 1


def test_a_failed_sweep_is_recorded_and_does_not_move_the_start_date(session):
    source = wire_source(session)
    refusal = {
        "type": "message",
        "id": "m",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "refusal", "refusal": "no"}],
    }
    handler, _ = scripted(httpx.Response(200, json=body([refusal])))  # an ordinary failure, not a fatal one
    assert asyncio.run(track_moves(session, llm_for(session, handler))) == 0
    assert source.last_error and source.last_checked_at is None
    assert sweep_since(source) == (utcnow() - timedelta(days=30)).date()


def test_the_next_sweep_starts_a_little_before_the_last_one():
    source = Source(name="w", url=WIRE_URL, official=False, last_checked_at=utcnow())
    assert sweep_since(source) == (utcnow() - timedelta(days=2)).date()


def test_urls_match_without_tracking_parameters_or_trailing_slash():
    assert normalize("https://x.test/a/?utm_source=openai") == "https://x.test/a"
    assert normalize("https://x.test/a?id=3&utm_medium=x.") == "https://x.test/a?id=3"
