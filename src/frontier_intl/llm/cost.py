"""Logs what each LLM call cost and stores it in llm_calls."""

from sqlalchemy.orm import Session

from ..logger import get_logger
from ..models import LlmCall, current_run

log = get_logger(__name__)


class CostTracker:
    def __init__(self, session: Session):
        self._session = session

    def record(
        self,
        *,
        prompt: str,
        model: str,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        cost_usd: float,
    ) -> None:
        log.info(
            "%s on %s: %d in (%d cached), %d out, $%.5f",
            prompt,
            model,
            input_tokens,
            cached_tokens,
            output_tokens,
            cost_usd,
        )
        self._session.add(
            LlmCall(
                prompt=prompt,
                model=model,
                input_tokens=input_tokens,
                cached_tokens=cached_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
                run_id=current_run.get(),
            )
        )
