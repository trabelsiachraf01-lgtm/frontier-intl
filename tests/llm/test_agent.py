"""The bounded tool loop and the web-search call."""

import asyncio

import httpx
import pytest

from frontier_intl.config import ModelConfig
from frontier_intl.llm import LLMError, Tool
from frontier_intl.models import Document, Insight, ToolCall, utcnow
from frontier_intl.pipeline.extract import extract_insights
from frontier_intl.prompts import Prompt
from frontier_intl.schemas import Extraction, StrictModel
from tests.helpers import answer, body, call, llm_for, scripted

CONFIG = ModelConfig(model="test/model", max_output_tokens=100)


PROMPT = Prompt("test_prompt", "system text")


class EchoArgs(StrictModel):
    text: str


async def echo(arguments: EchoArgs) -> str:
    return f"echo: {arguments.text}"


ECHO = Tool("echo", "Repeat the text.", EchoArgs, echo)


def text_answer(text):
    message = {
        "type": "message",
        "id": "m",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    return httpx.Response(200, json=body([message], searches=1))


def test_the_agent_runs_a_tool_then_answers_and_resends_the_conversation(session):
    handler, requests = scripted(call("echo", {"text": "hi"}), answer({"insights": []}))
    result = asyncio.run(
        llm_for(session, handler).run_agent(CONFIG, prompt=PROMPT, input="doc", schema=Extraction, tools=[ECHO])
    )

    assert result.output == Extraction(insights=[])
    assert [(step.tool, step.output) for step in result.steps] == [("echo", "echo: hi")]
    second = requests[1]["input"]
    assert [item.get("type", item.get("role")) for item in second] == ["user", "function_call", "function_call_output"]
    assert second[2] == {"type": "function_call_output", "call_id": "call_1", "output": "echo: hi"}
    assert requests[0]["tools"][0]["name"] == "echo" and requests[0]["text"]["format"]["strict"]


def test_tool_errors_go_back_to_the_model_instead_of_ending_the_run(session):
    handler, requests = scripted(
        call("echo", {"wrong": 1}, "a"), call("missing_tool", {}, "b"), answer({"insights": []})
    )
    result = asyncio.run(
        llm_for(session, handler).run_agent(CONFIG, prompt=PROMPT, input="doc", schema=Extraction, tools=[ECHO])
    )
    assert [step.error for step in result.steps] == [True, True]
    assert requests[1]["input"][-1]["output"].startswith("error: bad arguments")
    assert "no tool named missing_tool" in requests[2]["input"][-1]["output"]


def test_out_of_steps_the_model_must_answer(session):
    handler, requests = scripted(call("echo", {"text": "1"}), answer({"insights": []}))
    asyncio.run(
        llm_for(session, handler).run_agent(
            CONFIG, prompt=PROMPT, input="doc", schema=Extraction, tools=[ECHO], max_steps=1
        )
    )
    assert "tool_choice" not in requests[0]
    assert requests[1]["tool_choice"] == "none"


def test_a_model_that_ignores_the_step_limit_fails_the_run(session):
    handler, _ = scripted(call("echo", {"text": "1"}), call("echo", {"text": "2"}))
    with pytest.raises(LLMError, match="still calling tools"):
        asyncio.run(
            llm_for(session, handler).run_agent(
                CONFIG, prompt=PROMPT, input="doc", schema=Extraction, tools=[ECHO], max_steps=1
            )
        )


def test_web_search_is_its_own_call_with_a_budget_and_never_evidence(session, source):
    document = Document(
        source=source,
        url="https://pod.test/s",
        title="Short",
        kind="article",
        published_at=utcnow(),
        text="Inkling 2 beats Muse Spark.",
    )
    session.add(document)
    session.commit()
    handler, requests = scripted(
        call("web_search", {"query": "What is Muse Spark?"}, "a"),
        text_answer("Muse Spark is a small model from Meta (https://ai.meta.test/muse)."),
        call("web_search", {"query": "again"}, "b"),
        text_answer("more"),
        call("web_search", {"query": "a third time"}, "c"),
        answer({"insights": [{"insight": "x", "quote": "Muse Spark is a small model from Meta"}]}),
    )
    asyncio.run(extract_insights(session, llm_for(session, handler)))

    search_request = requests[1]
    assert search_request["tools"] == [
        {"type": "openrouter:web_search", "parameters": {"engine": "exa", "max_results": 5}}
    ]
    assert search_request["input"] == "What is Muse Spark?"
    assert "text" not in search_request or "format" not in search_request.get("text", {})
    assert all(tool["type"] == "function" for tool in requests[0]["tools"])  # strict output stays on
    assert requests[5]["input"][-1]["output"].startswith("error: the 2 web searches")  # budget spent
    assert not session.query(Insight).one().quote_verified  # a web result is not the source
    logged = [(row.tool, row.arguments) for row in session.query(ToolCall).order_by(ToolCall.id)]
    assert logged[0] == ("web_search", '{"query": "What is Muse Spark?"}')
