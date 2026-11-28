"""Fakes and factories shared across test files."""

import json
from datetime import timedelta

import httpx
import openai

from frontier_intl.config import ModelConfig
from frontier_intl.llm import CostTracker, LLMClient
from frontier_intl.models import (
    Document,
    Insight,
    Score,
    utcnow,
)
from frontier_intl.notify import Message
from frontier_intl.pipeline.ingest.fetch import Fetcher
from frontier_intl.prompts import Prompt
from frontier_intl.schemas import Briefing, MoveLine, QuickHit, Story, Watch

ARTICLE = "Gemini Next costs $2 per million tokens and runs on TPU v9. " * 10


CONFIG = ModelConfig(model="test/model", max_output_tokens=100)


PROMPT = Prompt("test_prompt", "system text")


INSIGHT = {
    "insight": "Gemini Next costs $2 and runs on TPU v9, which pressures API margins.",
    "quote": "Gemini Next costs $2 per million tokens",
}


def response_body(text=None, *, status="completed", content=None, cost=0.0012, cached=0, **overrides):
    parts = content if content is not None else [{"type": "output_text", "text": text, "annotations": []}]
    body = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": status,
        "error": None,
        "incomplete_details": None,
        "model": "test/served-model",
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "status": "completed",
                "role": "assistant",
                "content": parts,
            }
        ],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": 1000,
            "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": 500,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 1500,
            "cost": cost,
        },
    }
    return body | overrides


def ok(payload, cached=0) -> httpx.Response:
    return httpx.Response(200, json=response_body(json.dumps(payload), cached=cached))


def decisions(**probabilities) -> httpx.Response:
    """A decision model's answer: a probability of yes per question."""
    return httpx.Response(
        200,
        json={
            "id": "gen-dec-1",
            "model": "typesafe/jev-test",
            "provider": "TypeSafe",
            "answers": {name: {"type": "noul", "noul": p} for name, p in probabilities.items()},
            "usage": {"input_tokens": 600, "output_tokens": 60, "cost": 0.00003},
        },
    )


def error_response(status, message="boom", headers=None, metadata=None) -> httpx.Response:
    error = {"code": status, "message": message}
    if metadata:
        error["metadata"] = metadata
    return httpx.Response(status, json={"error": error}, headers=headers)


def fake_llm(session, handler) -> tuple[LLMClient, list[float]]:
    """A real client over a fake transport. Sleeps are recorded instead of waited on."""
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    client = openai.AsyncOpenAI(
        api_key="test",
        base_url="https://openrouter.test/api/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return LLMClient(client, CostTracker(session), sleep=sleep), delays


def sequence(*responses):
    """Serve the given responses in order; the last one repeats."""
    remaining = list(responses)

    def handler(_request):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return handler


def make_document(source, slug):
    return Document(
        source=source,
        url=f"https://example.com/{slug}",
        title=slug.title(),
        published_at=utcnow() - timedelta(days=2),
        text=ARTICLE,
    )


def add_insight(session, document, *, scores=None, verified=True, text="Price cut"):
    insight = Insight(document=document, text=text, quote="q", quote_verified=verified)
    session.add(insight)
    session.flush()
    for metric, value in (scores or {}).items():
        session.add(Score(insight_id=insight.id, metric=metric, value=value, reason="r"))
    session.commit()
    return insight


STRONG = {"ai_team": 5, "research": 1}


def section(*insight_ids, title="t"):
    return Story(title=title, text="x", insight_ids=list(insight_ids))


def briefing(*stories, tldr=("Pricing moved this week.",), headline="Prices fell", quick_hits=(), watch=(), moves=()):
    """A writer's answer: the first story leads, the rest follow."""
    return Briefing(
        lead=stories[0],
        stories=list(stories[1:]),
        quick_hits=[QuickHit(text=text, insight_ids=list(ids)) for text, ids in quick_hits],
        people_moves=[MoveLine(text=text, insight_ids=list(ids)) for text, ids in moves],
        watch=[Watch(text=text, insight_ids=list(ids)) for text, ids in watch],
        tldr=list(tldr),
        headline=headline,
    )


DIGEST = """# AI team briefing: 2026-11-07

**Anthropic ships a new model**

## TL;DR

- Anthropic shipped a model; it cuts latency by 48%.
- NVIDIA says its stack cuts memory use per task.

## Anthropic's release

Anthropic shipped a model.

Sources: [1](https://example.com/s1)

## Sources

1. Anthropic, [Release notes](https://example.com/s1), 2026-10-26
"""


def usage(searches=0):
    return {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 10,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 110,
        "cost": 0.001,
        "server_tool_use_details": {"web_search_requests": searches},
    }


def body(output, searches=0):
    return {
        "id": "resp",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "model": "test/served",
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": usage(searches),
    }


def answer(payload, searches=0):
    message = {
        "type": "message",
        "id": "m",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": json.dumps(payload), "annotations": []}],
    }
    return httpx.Response(200, json=body([message], searches))


def call(name, arguments, call_id="call_1"):
    item = {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
        "status": "completed",
    }
    return httpx.Response(200, json=body([item]))


def scripted(*responses):
    """Serve responses in order and keep every request body for inspection."""
    remaining, requests = list(responses), []

    def handler(request):
        requests.append(json.loads(request.content))
        return remaining.pop(0)

    return handler, requests


def llm_for(session, handler):
    client = openai.AsyncOpenAI(
        api_key="test",
        base_url="https://openrouter.test/api/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return LLMClient(client, CostTracker(session))


TRANSCRIPT = (
    "\n".join(f"Speaker {n}: we talked about topic {n} and nothing else of note today." for n in range(800))
    + "\nDario Amodei: Claude 7 will ship with a 10 million token context window next quarter."
)


PARAGRAPH = "Gemini Next costs $2 per million tokens and runs on TPU v9. " * 5


def fetcher_for(handler, **kwargs):
    """A fetcher over a fake network that never sleeps."""
    return Fetcher(
        httpx.Client(transport=httpx.MockTransport(handler)), delay_seconds=0, sleep=lambda _: None, **kwargs
    )


MESSAGE = Message(subject="Subject line", text="Body text", details="Digest text")
