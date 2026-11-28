"""Async client for OpenRouter: structured outputs with retries, and a bounded tool loop."""

import asyncio
import inspect
import os
import random
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar
from urllib.parse import urljoin

import openai
import pydantic
from pydantic import BaseModel

from ..config import DEFAULT_LLM_BASE_URL, ModelConfig
from ..logger import get_logger
from ..prompts import Prompt
from .cost import CostTracker

log = get_logger(__name__)

SchemaT = TypeVar("SchemaT", bound=BaseModel)
ResultT = TypeVar("ResultT")

MAX_ATTEMPTS = 4
BASE_DELAY_SECONDS = 2.0
MAX_DELAY_SECONDS = 60.0
CONCURRENCY = 6
REQUEST_TIMEOUT_SECONDS = 180.0

RETRYABLE_STATUSES = {408, 409, 429, 500, 502, 503, 504, 524, 529}
# Bad request, bad key, no credits, unknown model: every other call would fail the same way.
FATAL_STATUSES = {400, 401, 402, 404}


class LLMError(Exception):
    """This call failed. The caller logs it and moves on to the next item."""


class LLMFatalError(Exception):
    """Continuing can't help, so the whole run stops."""


class _BadOutput(Exception):
    """The API call worked but the output was unusable, which a retry can fix."""


@dataclass(frozen=True)
class Tool:
    """A function the model may call. `run` gets the validated arguments and returns text."""

    name: str
    description: str
    arguments: type[BaseModel]
    run: Callable[[Any], str | Awaitable[str]]

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.arguments.model_json_schema(),
            "strict": True,
        }


@dataclass(frozen=True)
class ToolStep:
    """One tool call in an agent run, for the trace we store."""

    tool: str
    arguments: str
    output: str
    error: bool = False


@dataclass
class AgentResult(Generic[SchemaT]):
    output: SchemaT
    steps: list[ToolStep] = field(default_factory=list)


async def run_all(tasks: Iterable[Awaitable[None]]) -> None:
    """Run tasks concurrently. A fatal error cancels whatever hasn't finished."""
    try:
        async with asyncio.TaskGroup() as group:
            for task in tasks:
                group.create_task(task)
    except* LLMFatalError as errors:
        raise errors.exceptions[0] from None


def describe_status_error(error: openai.APIStatusError) -> str:
    """Build a readable message, keeping the provider detail OpenRouter passes through."""
    body = error.body if isinstance(error.body, dict) else {}
    parts = [f"HTTP {error.status_code}: {body.get('message') or error.message}"]
    metadata = body.get("metadata") or {}
    if metadata.get("provider_name"):
        parts.append(f"provider={metadata['provider_name']}")
    if metadata.get("raw"):
        parts.append(f"upstream={str(metadata['raw'])[:300]}")
    return " ".join(parts)


class LLMClient:
    """The SDK's own retries are off so this class owns the policy and logs every failure."""

    def __init__(
        self,
        client: openai.AsyncOpenAI,
        tracker: CostTracker,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        concurrency: int = CONCURRENCY,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._client = client
        self._tracker = tracker
        self._max_attempts = max_attempts
        self._semaphore = asyncio.Semaphore(concurrency)
        self._sleep = sleep

    @classmethod
    def from_env(cls, tracker: CostTracker) -> "LLMClient":
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            raise LLMFatalError("OPENROUTER_API_KEY is not set; add it to .env")
        client = openai.AsyncOpenAI(
            api_key=api_key,
            base_url=os.getenv("LLM_BASE_URL", DEFAULT_LLM_BASE_URL),
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        return cls(client, tracker)

    async def aclose(self) -> None:
        await self._client.close()

    async def parse(
        self,
        config: ModelConfig,
        *,
        prompt: Prompt,
        input: str,
        schema: type[SchemaT],
    ) -> SchemaT:
        """Generate an output that matches the schema."""
        request = self._request(config, prompt, input, schema)

        async def attempt() -> SchemaT:
            response = await self._create(prompt, request)
            return self._read_output(response, schema)

        return await self._with_retries(config.model, attempt)

    async def decide(
        self, model: str, *, prompt: str, state: dict[str, Any], questions: dict[str, Any]
    ) -> dict[str, float]:
        """Ask a decision model several yes/no questions about `state`; each answer is the
        probability of yes. The questions are answered in parallel and can't see each other."""
        url = urljoin(str(self._client.base_url), "../alpha/decisions")

        async def attempt() -> dict[str, float]:
            data = await self._client.post(
                url, body={"model": model, "state": state, "questions": questions}, cast_to=object
            )
            try:
                usage = data["usage"]
                answers = {name: float(answer["noul"]) for name, answer in data["answers"].items()}
            except (KeyError, TypeError, ValueError) as error:
                raise _BadOutput(f"unreadable decision response: {error!r}") from error
            self._tracker.record(
                prompt=prompt,
                model=data.get("model", model),
                input_tokens=usage.get("input_tokens", 0),
                cached_tokens=0,
                output_tokens=usage.get("output_tokens", 0),
                cost_usd=usage.get("cost") or 0.0,
            )
            return answers

        return await self._with_retries(model, attempt)

    async def run_agent(
        self,
        config: ModelConfig,
        *,
        prompt: Prompt,
        input: str,
        schema: type[SchemaT],
        tools: Sequence[Tool] = (),
        max_steps: int = 6,
    ) -> AgentResult[SchemaT]:
        """Let the model call tools, then return its structured answer.

        The loop is bounded: after `max_steps` rounds of tool calls the model must answer
        with what it has. The API is stateless, so every round resends the conversation.

        Only function tools: adding OpenRouter's server-side web search to a request turns off
        strict schema enforcement (tested: the model then invents fields), so web search is a
        function tool that makes its own call (see `search_web`).
        """
        by_name = {tool.name: tool for tool in tools}
        conversation: list[dict[str, Any]] = [{"role": "user", "content": input}]
        result_steps: list[ToolStep] = []

        for round_number in range(max_steps + 1):
            offered = [tool.spec() for tool in tools]
            request = self._request(config, prompt, conversation, schema)
            if offered:
                request["tools"] = offered
                if round_number == max_steps:
                    request["tool_choice"] = "none"  # out of steps: answer with what you have

            async def attempt(request: dict[str, Any] = request) -> tuple[Any, SchemaT | None]:
                response = await self._create(prompt, request)
                if any(item.type == "function_call" for item in response.output):
                    return response, None
                return response, self._read_output(response, schema)

            response, answer = await self._with_retries(config.model, attempt)
            if answer is not None:
                return AgentResult(answer, result_steps)

            for call in (item for item in response.output if item.type == "function_call"):
                step = await self._run_tool(by_name, call.name, call.arguments)
                result_steps.append(step)
                conversation += [
                    {
                        "type": "function_call",
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": call.arguments,
                    },
                    {"type": "function_call_output", "call_id": call.call_id, "output": step.output},
                ]
        raise LLMError(f"{config.model}: still calling tools after {max_steps} rounds")

    async def search_web(self, config: ModelConfig, *, prompt: Prompt, query: str, search: dict[str, Any]) -> str:
        """A cited answer to `query` from OpenRouter's web search, as plain text."""
        request: dict[str, Any] = {
            "model": config.model,
            "instructions": prompt.text,
            "input": query,
            "max_output_tokens": config.max_output_tokens,
            "store": False,
            "tools": [{"type": "openrouter:web_search", "parameters": search}],
        }
        if config.reasoning_effort:
            request["reasoning"] = {"effort": config.reasoning_effort}

        async def attempt() -> str:
            response = await self._create(prompt, request)
            if response.error:
                raise _BadOutput(f"upstream error: {response.error.message}")
            return response.output_text

        return await self._with_retries(config.model, attempt)

    @staticmethod
    async def _run_tool(tools: dict[str, Tool], name: str, raw_arguments: str) -> ToolStep:
        """Errors go back to the model as text, so it can correct itself; they never raise."""
        tool = tools.get(name)
        if tool is None:
            return ToolStep(name, raw_arguments, f"error: there is no tool named {name}", True)
        try:
            arguments = tool.arguments.model_validate_json(raw_arguments)
            if inspect.iscoroutinefunction(tool.run):
                output = await tool.run(arguments)
            else:  # blocking tools (HTTP) run in a thread so other documents keep going
                output = await asyncio.to_thread(tool.run, arguments)
        except pydantic.ValidationError as error:
            return ToolStep(name, raw_arguments, f"error: bad arguments: {error}", True)
        except Exception as error:  # a tool failing must not end the run
            log.warning("tool %s failed: %s", name, error)
            return ToolStep(name, raw_arguments, f"error: {type(error).__name__}: {error}", True)
        return ToolStep(name, raw_arguments, output)

    @staticmethod
    def _request(
        config: ModelConfig, prompt: Prompt, input: str | list[dict[str, Any]], schema: type[BaseModel]
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": config.model,
            "instructions": prompt.text,
            "input": input,
            "max_output_tokens": config.max_output_tokens,
            "store": False,  # OpenRouter's endpoint is stateless and rejects store=true
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema.__name__,
                    "schema": schema.model_json_schema(),
                    "strict": True,
                }
            },
            # Keeps OpenRouter from routing to a provider that would ignore the schema.
            "extra_body": {"provider": {"require_parameters": True}},
        }
        if config.reasoning_effort:
            request["reasoning"] = {"effort": config.reasoning_effort}
        return request

    async def _create(self, prompt: Prompt, request: dict[str, Any]) -> Any:
        """One API call, recorded in llm_calls whatever its output turns out to be."""
        response = await self._client.responses.create(**request)
        usage = response.usage
        self._tracker.record(
            prompt=prompt.name,
            model=response.model,
            input_tokens=usage.input_tokens,
            cached_tokens=usage.input_tokens_details.cached_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=getattr(usage, "cost", None) or 0.0,
        )
        return response

    async def _with_retries(self, model: str, attempt: Callable[[], Awaitable[ResultT]]) -> ResultT:
        last_error = ""
        for number in range(1, self._max_attempts + 1):
            retry_after = None
            try:
                async with self._semaphore:
                    return await attempt()
            except _BadOutput as error:
                last_error = str(error)
            except openai.APIStatusError as error:
                last_error = describe_status_error(error)
                if error.status_code in FATAL_STATUSES:
                    raise LLMFatalError(f"{model}: {last_error}") from error
                if error.status_code not in RETRYABLE_STATUSES:
                    raise LLMError(f"{model}: {last_error}") from error
                retry_after = error.response.headers.get("retry-after")
            except openai.APIConnectionError as error:  # includes timeouts
                last_error = f"connection error: {error}"

            log.warning("%s attempt %d/%d failed: %s", model, number, self._max_attempts, last_error)
            if number < self._max_attempts:
                await self._sleep(self._delay(number, retry_after))

        raise LLMError(f"{model}: gave up after {self._max_attempts} attempts: {last_error}")

    @staticmethod
    def _read_output(response: Any, schema: type[SchemaT]) -> SchemaT:
        if response.error:
            raise _BadOutput(f"upstream error: {response.error.message}")
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else "unknown"
            raise LLMError(f"{response.model}: incomplete output ({reason})")
        for item in response.output:
            for part in getattr(item, "content", None) or []:
                if part.type == "refusal":
                    raise LLMError(f"{response.model}: refused: {part.refusal}")
        try:
            return schema.model_validate_json(response.output_text)
        except pydantic.ValidationError as error:
            raise _BadOutput(f"output failed validation: {error}") from error

    @staticmethod
    def _delay(attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), MAX_DELAY_SECONDS)
            except ValueError:
                pass  # HTTP-date form; fall through to backoff
        backoff = min(BASE_DELAY_SECONDS * 2 ** (attempt - 1), MAX_DELAY_SECONDS)
        return backoff + random.uniform(0, 1)
