"""The talent wire: an agent that searches the web for people moving between tracked companies."""

import json
import re
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import model_config
from ..llm import LLMClient, LLMError
from ..logger import get_logger
from ..models import Document, Lab, Source, utcnow
from ..prompts import load_prompt
from ..schemas import Move, Moves
from .tools import web_search_tool

log = get_logger(__name__)

WIRE_SLUG = "talent-wire"
WIRE_URL = "agent://talent-moves"  # a source with no feed: the agent is how it is read
FIRST_LOOKBACK_DAYS = 30  # the digests draw on 30 days
OVERLAP_DAYS = 2  # search a little before the last sweep, since reports lag moves
MAX_SEARCHES = 8
SEARCH = {"engine": "exa", "max_results": 10}
MAX_STEPS = 12
# The extractor's searches answer one question briefly; a sweep needs every move in the results.
SEARCH_INSTRUCTIONS = (
    "List every person the search results report as joining, leaving or moving between companies in "
    "the period asked, one line each: name, from, to, role, date reported, and the URL it came from. "
    "Include every one you find, up to 15. If the results report none, say so instead of guessing."
)
URL = re.compile(r"https?://[^\s)\]>\"']+")


def wire_source(session: Session) -> Source:
    """The Talent wire's lab and source, created on first use. Third party, like a podcast."""
    source = session.scalar(select(Source).where(Source.url == WIRE_URL))
    if source is None:
        lab = session.scalar(select(Lab).where(Lab.slug == WIRE_SLUG)) or Lab(
            slug=WIRE_SLUG,
            name="Talent wire",
            type="wire",
            about="People moving into, out of and between tracked companies, found by a web-search agent.",
        )
        source = Source(name="Talent moves (web search agent)", url=WIRE_URL, official=False, lab=lab)
        session.add(source)
        session.commit()
    return source


def normalize(url: str) -> str:
    """For matching a reported URL with the search results: no tracking parameters, no trailing
    punctuation, no trailing slash."""
    url = re.sub(r"[?&]utm_[^&#]*", "", url).rstrip(".,;:").rstrip("/")
    return url.replace("?&", "?").rstrip("?")


def searched_urls(outputs: list[str]) -> set[str]:
    return {normalize(url) for output in outputs for url in URL.findall(output)}


def sweep_since(source: Source) -> date:
    """From the last successful sweep (a failed one doesn't move it), or two weeks back the first time."""
    if source.last_checked_at is None:
        return (utcnow() - timedelta(days=FIRST_LOOKBACK_DAYS)).date()
    return (source.last_checked_at - timedelta(days=OVERLAP_DAYS)).date()


def tracked(session: Session) -> dict[str, list[str]]:
    labs = session.scalars(select(Lab).where(Lab.slug != WIRE_SLUG).order_by(Lab.name)).all()
    return {
        "companies": [lab.name for lab in labs if lab.type == "lab"],
        "people": [lab.name for lab in labs if lab.type == "person"],
    }


def title_of(move: Move) -> str:
    return f"{move.person}: {move.from_org} → {move.to_org}"


def document_for(source: Source, move: Move) -> Document:
    try:
        published = datetime.combine(date.fromisoformat(move.announced), datetime.min.time())
    except ValueError:
        published = utcnow()
    text = (
        f"{move.person} moved from {move.from_org} to {move.to_org} ({move.role}), reported on "
        f"{move.announced}. {move.summary.strip()}\n\nReported at: {move.source_url}"
    )
    # The URL keys the document, so the same report found again is skipped. One report can name
    # several people, so the person is part of the key.
    slug = re.sub(r"[^a-z0-9]+", "-", move.person.lower()).strip("-")
    return Document(
        source=source,
        url=f"{normalize(move.source_url)}#move-{slug}",
        title=title_of(move),
        published_at=min(published, utcnow()),
        text=text,
        kind="talent_move",
    )


async def track_moves(session: Session, llm: LLMClient) -> int:
    """Search for moves since the last sweep; store the ones tied to a real search result.
    Returns how many new moves were stored. A failed sweep is logged and retried next run."""
    source = wire_source(session)
    since = sweep_since(source)
    search_tool = web_search_tool(llm, model_config("web_search"), MAX_SEARCHES, SEARCH, SEARCH_INSTRUCTIONS)
    try:
        result = await llm.run_agent(
            model_config("track_moves"),
            prompt=load_prompt("track_moves"),
            input=json.dumps({"since": since.isoformat(), "today": utcnow().date().isoformat(), **tracked(session)}),
            schema=Moves,
            tools=[search_tool],
            max_steps=MAX_STEPS,
        )
    except LLMError as error:
        log.error("talent sweep failed: %s", error)
        source.last_error = str(error)[:500]
        session.commit()
        return 0

    found = searched_urls([step.output for step in result.steps if step.tool == "web_search" and not step.error])
    known_titles = set(session.scalars(select(Document.title).where(Document.source_id == source.id)))
    known_urls = set(session.scalars(select(Document.url).where(Document.source_id == source.id)))
    stored = 0
    for move in result.output.moves:
        if normalize(move.source_url) not in found:
            log.warning("talent: dropped %s, its URL was not in the search results: %s", move.person, move.source_url)
            continue
        document = document_for(source, move)
        if document.title in known_titles or document.url in known_urls:
            continue
        session.add(document)
        known_titles.add(document.title)
        known_urls.add(document.url)
        stored += 1
    source.last_error, source.last_checked_at = None, utcnow()
    session.commit()
    log.info("talent wire: %d new moves since %s (%d reported by the agent)", stored, since, len(result.output.moves))
    return stored
