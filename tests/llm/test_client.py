"""The LLM client: strict schemas, retries, cost tracking and the decision model.

The API is faked at the HTTP layer, so the real OpenAI SDK builds each request and parses each response."""

import asyncio
import json

import httpx
import pytest

from frontier_intl.config import ModelConfig
from frontier_intl.llm import CostTracker, LLMClient, LLMError, LLMFatalError
from frontier_intl.models import (
    LlmCall,
)
from frontier_intl.schemas import Extraction
from tests.helpers import CONFIG, INSIGHT, PROMPT, decisions, error_response, fake_llm, ok, response_body, sequence


def test_parse_sends_a_strict_schema_with_field_descriptions(session):
    seen = []

    def handler(request):
        seen.append(request)
        return ok({"insights": [INSIGHT]})

    config = ModelConfig(model="openai/a", max_output_tokens=500, reasoning_effort="low")
    llm, _ = fake_llm(session, handler)
    result = asyncio.run(llm.parse(config, prompt=PROMPT, input="doc", schema=Extraction))

    request = seen[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://openrouter.test/api/v1/responses"
    assert (body["instructions"], body["input"]) == ("system text", "doc")
    assert body["store"] is False
    assert body["reasoning"] == {"effort": "low"}
    assert body["provider"] == {"require_parameters": True}

    format_ = body["text"]["format"]
    assert (format_["type"], format_["strict"]) == ("json_schema", True)
    assert format_["schema"]["additionalProperties"] is False
    insight_schema = format_["schema"]["$defs"]["ExtractedInsight"]
    assert insight_schema["additionalProperties"] is False
    assert set(insight_schema["required"]) == {"insight", "quote"}
    assert "verbatim" in insight_schema["properties"]["quote"]["description"]

    assert result.insights[0].quote == INSIGHT["quote"]


def test_cost_is_tracked_per_prompt_including_retried_attempts(session):
    handler = sequence(ok({"wrong": "shape"}), ok({"insights": []}))
    llm, _ = fake_llm(session, handler)
    asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
    session.commit()

    calls = session.query(LlmCall).all()
    assert [call.prompt for call in calls] == ["test_prompt", "test_prompt"]
    assert sum(call.cost_usd for call in calls) == pytest.approx(0.0024)
    assert calls[0].model == "test/served-model"


def test_cached_tokens_are_tracked_separately_from_input(session):
    llm, _ = fake_llm(session, lambda _: ok({"insights": []}, cached=400))
    asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
    session.commit()

    call = session.query(LlmCall).one()
    assert (call.input_tokens, call.cached_tokens, call.output_tokens) == (1000, 400, 500)


def test_retries_on_rate_limit_and_honors_retry_after(session):
    handler = sequence(error_response(429, headers={"retry-after": "7"}), ok({"insights": []}))
    llm, delays = fake_llm(session, handler)
    asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
    assert delays == [7.0]


def test_gives_up_with_the_upstream_error_visible(session, caplog):
    metadata = {"provider_name": "Azure", "raw": "capacity exceeded"}
    llm, delays = fake_llm(session, lambda _: error_response(503, "busy", metadata=metadata))
    with pytest.raises(LLMError) as raised:
        asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))

    message = str(raised.value)
    assert "4 attempts" in message
    assert "HTTP 503" in message
    assert "provider=Azure" in message
    assert "capacity exceeded" in message
    assert len(delays) == 3  # no sleep after the last attempt
    assert "attempt 1/4" in caplog.text  # every failed attempt is visible


@pytest.mark.parametrize("status", [400, 401, 402, 404])
def test_fatal_statuses_are_not_retried(session, status):
    calls = []

    def handler(_request):
        calls.append(1)
        return error_response(status, "nope")

    llm, delays = fake_llm(session, handler)
    with pytest.raises(LLMFatalError, match="nope"):
        asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
    assert (len(calls), delays) == (1, [])


def test_refusal_and_truncation_fail_without_retrying(session):
    refusal = response_body(content=[{"type": "refusal", "refusal": "no"}])
    truncated = response_body("{", status="incomplete", incomplete_details={"reason": "max_output_tokens"})
    for body, message in ((refusal, "refused"), (truncated, "max_output_tokens")):
        calls = []

        def handler(_request, calls=calls, body=body):
            calls.append(1)
            return httpx.Response(200, json=body)

        llm, _ = fake_llm(session, handler)
        with pytest.raises(LLMError, match=message):
            asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
        assert len(calls) == 1


def test_error_inside_a_200_response_is_retried(session):
    failed = response_body("", status="failed", error={"code": "server_error", "message": "provider died"})
    llm, _ = fake_llm(session, sequence(httpx.Response(200, json=failed), ok({"insights": []})))
    result = asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))
    assert result.insights == []


def test_connection_errors_are_retried(session):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused", request=request)
        return ok({"insights": []})

    llm, _ = fake_llm(session, handler)
    assert asyncio.run(llm.parse(CONFIG, prompt=PROMPT, input="i", schema=Extraction))


def test_missing_key_gives_a_clear_error(session, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(LLMFatalError, match="OPENROUTER_API_KEY"):
        LLMClient.from_env(CostTracker(session))


def test_decide_posts_every_question_in_one_request_and_tracks_the_cost(session):
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return decisions(ai_team=0.86, research=0.08)

    llm, _ = fake_llm(session, handler)
    questions = {
        "ai_team": {"type": "noul", "instructions": "q1"},
        "research": {"type": "noul", "instructions": "q2"},
    }
    answers = asyncio.run(llm.decide("typesafe/jev-1.13", prompt="jev", state={"insight": "x"}, questions=questions))

    assert answers == {"ai_team": 0.86, "research": 0.08}
    assert seen == [
        ("/api/alpha/decisions", {"model": "typesafe/jev-1.13", "state": {"insight": "x"}, "questions": questions})
    ]
    (call,) = session.query(LlmCall).all()
    assert (call.prompt, call.cost_usd) == ("jev", 0.00003)


def test_an_unreadable_decision_is_retried(session):
    llm, delays = fake_llm(session, sequence(httpx.Response(200, json={"answers": {}}), decisions(ai_team=0.5)))
    answers = asyncio.run(llm.decide("m", prompt="jev", state={}, questions={}))
    assert answers == {"ai_team": 0.5} and len(delays) == 1
