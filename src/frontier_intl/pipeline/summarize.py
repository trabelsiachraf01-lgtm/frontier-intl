"""Summarize long documents: for the extractor to read first, and for people browsing the board.

The summary is never evidence. The extractor's quotes are checked against the full text.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import ModelConfig, model_config
from ..llm import LLMClient, LLMError, run_all
from ..logger import get_logger
from ..models import Document
from ..prompts import Prompt, load_prompt
from ..schemas import Summary

log = get_logger(__name__)

SUMMARY_MIN_CHARS = 2000
NO_SUMMARY_KINDS = ("paper",)  # an arXiv abstract already is the authors' summary


def render(document: Document) -> str:
    return (
        f"<document>\n<source>{document.source.name}</source>\n<kind>{document.kind}</kind>\n"
        f"<title>{document.title}</title>\n<text>\n{document.text}\n</text>\n</document>"
    )


async def summarize_document(
    session: Session, llm: LLMClient, config: ModelConfig, prompt: Prompt, document: Document
) -> None:
    try:
        result = await llm.parse(config, prompt=prompt, input=render(document), schema=Summary)
    except LLMError as error:
        log.error("summary failed for %s: %s", document.url, error)
        return  # the extractor falls back to the beginning of the text
    document.summary = result.summary
    session.commit()


async def summarize_documents(session: Session, llm: LLMClient, limit: int | None = None) -> None:
    """Summarize long documents that are still waiting for extraction."""
    config = model_config("summarize")
    prompt = load_prompt("summarize")
    documents = session.scalars(
        select(Document)
        .where(
            Document.summary.is_(None),
            Document.extracted_at.is_(None),
            func.length(Document.text) > SUMMARY_MIN_CHARS,
            Document.kind.not_in(NO_SUMMARY_KINDS),
        )
        .order_by(Document.published_at.desc())
        .limit(limit)
    ).all()
    await run_all(summarize_document(session, llm, config, prompt, document) for document in documents)
    log.info("summarized %d documents", len(documents))
