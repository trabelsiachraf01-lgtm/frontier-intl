"""Deterministic checks on a digest: no model, no cost, the same answer every run.

- numbers: every figure in the digest should appear in the insights of the sources it cites.
  A figure that doesn't is either invented or derived (5.7x from 948 and 166); both are worth a look.
- links: every [n](url) in the text must be source n, and the sources must be the digest's citations.
- repetition: how close the headline is to the last few, and whether the lead re-uses a recent lead's sources.
"""

import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from frontier_intl.models import Document, Insight, Report
from frontier_intl.pipeline.report import RECENT_DIGESTS, TLDR_HEADING, recent_digests, split_digest

# A figure: 1,234 or 16.3 or 87, not part of a word, a date or a URL. Years are skipped below.
NUMBER = re.compile(r"(?<![\w.\-/:])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\w\-/])")
LINK = re.compile(r"\[(\d+)\]\((\S+?)\)")
WORD = re.compile(r"[a-z][a-z0-9\-]{3,}")
STOP = {"with", "from", "that", "this", "into", "than", "more", "their", "about", "after", "over", "still"}


@dataclass
class DigestCheck:
    report: Report
    numbers: int = 0
    unsupported: list[str] = field(default_factory=list)
    broken_links: list[str] = field(default_factory=list)
    headline_overlap: float = 0.0  # 0 to 1, against the most similar recent headline
    lead_repeats: bool = False  # the lead cites a source a recent lead already led with


def body_of(markdown: str) -> str:
    """The digest without its title line and its Sources list."""
    text = markdown.split("\n", 1)[1] if "\n" in markdown else ""
    return text.split("\n## Sources\n", 1)[0]


def figures(text: str) -> list[str]:
    """The figures in prose, normalized (no thousands separators). Citation links, years and
    small whole numbers (which are usually words: two, three) are left out."""
    text = LINK.sub(" ", text)
    found = []
    for whole, decimals in NUMBER.findall(text):
        value = whole.replace(",", "") + (decimals or "")
        if not decimals and (int(value) < 10 or 1990 <= int(value) <= 2035):
            continue
        found.append(value)
    return found


def sources_of(markdown: str) -> dict[int, str]:
    """The numbered Sources list: {number: url}. Titles may contain brackets, so the url is
    taken from the last '](' on the line."""
    sources = {}
    if "\n## Sources\n" not in markdown:
        return sources
    for line in markdown.split("\n## Sources\n", 1)[1].splitlines():
        match = re.match(r"^(\d+)\. ", line)
        if match and "](" in line:
            sources[int(match.group(1))] = line.rpartition("](")[2].split(")")[0]
    return sources


def lead_urls(markdown: str) -> set[str]:
    """The sources cited by the digest's first story."""
    rest = split_digest(markdown)[3]
    first = re.split(r"\n(?=## )", rest.strip())[0]
    if not first.startswith("## ") or first.startswith(TLDR_HEADING):
        return set()
    return {url for _, url in LINK.findall(first)}


def headline_words(markdown: str) -> set[str]:
    return {word for word in WORD.findall(split_digest(markdown)[1].lower()) if word not in STOP}


def check(session: Session, report: Report) -> DigestCheck:
    result = DigestCheck(report)
    cited = {citation.document_id for citation in report.citations}
    evidence = " ".join(
        f"{insight.text} {insight.document.title}"
        for insight in session.scalars(select(Insight).where(Insight.document_id.in_(cited)))
    ).replace(",", "")
    numbers = figures(body_of(report.markdown))
    result.numbers = len(numbers)
    result.unsupported = sorted({value for value in numbers if value not in evidence})

    sources = sources_of(report.markdown)
    for number, url in LINK.findall(body_of(report.markdown)):
        if sources.get(int(number)) != url:
            result.broken_links.append(f"[{number}] does not match source {number}")
    citation_urls = set(session.scalars(select(Document.url).where(Document.id.in_(cited))))
    if set(sources.values()) != citation_urls:
        result.broken_links.append("the Sources list differs from the digest's citations")

    words, lead = headline_words(report.markdown), lead_urls(report.markdown)
    for previous in recent_digests(session, report.audience, report.created_at):
        other = headline_words(previous.markdown)
        if words and other:
            result.headline_overlap = max(result.headline_overlap, len(words & other) / len(words | other))
        result.lead_repeats |= bool(lead & lead_urls(previous.markdown))
    return result


def reachable(urls: list[str], get) -> dict[str, int | str]:
    """HTTP status per url, with `get` an httpx-like client. Many lab sites refuse bots (403), so a
    403 is reported as blocked, not dead."""
    statuses = {}
    for url in urls:
        try:
            statuses[url] = get(url).status_code
        except Exception as error:  # a dead host is a finding, not a crash
            statuses[url] = type(error).__name__
    return statuses


__all__ = ["RECENT_DIGESTS", "DigestCheck", "check", "figures", "reachable", "sources_of"]
