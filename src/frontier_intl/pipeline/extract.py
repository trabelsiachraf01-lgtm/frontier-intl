"""Extract insights from documents with a bounded agent, one run per document.

Most documents fit in the prompt and need no tools. A long one (a transcript, a big release) is
given as its summary, with search tools over the full text. A day of repo activity comes with
GitHub tools to read a pull request or a file. Web search is offered to every run for context.

Whatever the agent read, the quote check runs in code against the primary source: the
document's full text plus what the GitHub tools fetched. Web results never count as evidence:
they are someone else's account of the news, not the source.
"""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import ModelConfig, model_config
from ..llm import LLMClient, LLMError, Tool, run_all
from ..logger import get_logger
from ..models import Document, Insight, ToolCall, utcnow
from ..prompts import Prompt, load_prompt
from ..schemas import Extraction
from .ingest.fetch import Fetcher
from .passages import PassageIndex
from .tools import document_tools, github_tools, repo_of, web_search_tool

log = get_logger(__name__)

FULL_TEXT_CHARS = 24_000  # about 6k tokens: cheaper to send whole than to search for
MAX_STEPS = 6
MAX_WEB_SEARCHES = 2
WEB_SEARCH = {"engine": "exa", "max_results": 5}

QUOTE_TRANSLATION = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
MARKDOWN_MARKS = re.compile(r"[*_`#>]")


def normalize_for_match(text: str) -> str:
    text = MARKDOWN_MARKS.sub("", text.translate(QUOTE_TRANSLATION))
    return re.sub(r"\s+", " ", text).strip().casefold()


def quote_in_source(quote: str, source_text: str) -> bool:
    """The hallucination guard: the quoted passage must really appear in the source.

    The quote's closing punctuation is ignored: models end a quote cut mid-sentence with a
    period ("...graded criteria." where the source goes on "(figure 10).").
    """
    needle = normalize_for_match(quote).rstrip(".,;:!?\"' ")
    return bool(needle) and needle in normalize_for_match(source_text)


def render_document(document: Document, index: PassageIndex | None) -> str:
    """The document as the agent sees it: whole, or summarized with a pointer to the tools."""
    source = document.source
    origin = "the entity's own channel" if source.official else "a third party"
    lab = source.lab
    who = f"{lab.name} ({lab.type})" + (f": {lab.about}" if lab.about else "")
    head = (
        f"<document>\n<entity>{who}</entity>\n"
        f"<source>{source.name} ({origin})</source>\n"
        f"<kind>{document.kind}</kind>\n"
        f"<title>{document.title}</title>\n"
        f"<published>{document.published_at.date().isoformat()}</published>\n"
        f"<url>{document.url}</url>\n"
    )
    if index is None:
        return f"{head}<text>\n{document.text}\n</text>\n</document>"
    overview = document.summary or document.text[:FULL_TEXT_CHARS]
    label = "summary" if document.summary else "beginning"
    note = (
        f"You were given the {label} of the document. The full text is "
        f"{len(document.text):,} characters in {len(index.passages)} passages; search and "
        f"read it with the tools, and copy quotes only from passages."
    )
    return f"{head}<{label}>\n{overview}\n</{label}>\n<note>{note}</note>\n</document>"


def tools_for(document: Document, index: PassageIndex | None, fetcher: Fetcher | None, web: Tool | None) -> list[Tool]:
    tools = document_tools(index) if index is not None else []
    if document.kind == "repo_activity" and fetcher is not None:
        tools += github_tools(fetcher, repo_of(document.url))
    return tools + ([web] if web is not None else [])


class WebSearch:
    """Builds a fresh web_search tool (with its own budget) for each document."""

    def __init__(self, llm: LLMClient):
        self._llm = llm
        self._config = model_config("web_search")

    def tool(self) -> Tool:
        return web_search_tool(self._llm, self._config, MAX_WEB_SEARCHES, WEB_SEARCH)


async def extract_document(
    session: Session,
    llm: LLMClient,
    config: ModelConfig,
    prompt: Prompt,
    document: Document,
    fetcher: Fetcher | None,
    web: WebSearch | None,
) -> None:
    index = PassageIndex(document.text) if len(document.text) > FULL_TEXT_CHARS else None
    tools = tools_for(document, index, fetcher, web.tool() if web else None)
    try:
        result = await llm.run_agent(
            config,
            prompt=prompt,
            input=render_document(document, index),
            schema=Extraction,
            tools=tools,
            max_steps=MAX_STEPS,
        )
    except LLMError as error:
        log.error("extraction failed for %s: %s", document.url, error)
        return  # stays unextracted, so the next run retries it

    fetched = [step.output for step in result.steps if not step.error and step.tool != "web_search"]
    evidence = "\n".join([document.title, document.text, *fetched])
    for item in result.output.insights:
        verified = quote_in_source(item.quote, evidence)
        if not verified:
            log.warning("quote not found in %s: %s", document.url, item.quote)
        session.add(Insight(document_id=document.id, text=item.insight, quote=item.quote, quote_verified=verified))
    for step in result.steps:
        session.add(
            ToolCall(
                document_id=document.id,
                tool=step.tool,
                arguments=step.arguments,
                output_chars=len(step.output),
                error=step.error,
            )
        )
    document.extracted_at = utcnow()
    session.commit()


async def extract_insights(
    session: Session,
    llm: LLMClient,
    limit: int | None = None,
    fetcher: Fetcher | None = None,
    web_search: bool = True,
) -> None:
    """Process unextracted documents, newest first."""
    config = model_config("extract")
    prompt = load_prompt("extract_insights")
    documents = session.scalars(
        select(Document).where(Document.extracted_at.is_(None)).order_by(Document.published_at.desc()).limit(limit)
    ).all()
    web = WebSearch(llm) if web_search else None
    await run_all(extract_document(session, llm, config, prompt, document, fetcher, web) for document in documents)
    log.info("extraction finished for %d documents", len(documents))
