"""Turn whatever a source returns (an HTML page, a feed's HTML fragment, reader markdown, a model
card) into clean text that keeps its paragraphs and headings.

Paragraph breaks matter downstream: long documents are searched passage by passage, and a
transcript squashed into one line has no passages.
"""

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import trafilatura

MIN_TEXT_CHARS = 200  # a fetched page shorter than this is a shell or an error page
TRACKING_PARAMS = ("utm_", "ref", "fbclid", "gclid")

BLOCK_END = re.compile(r"<\s*(?:br|/p|/div|/li|/h[1-6]|/tr|/blockquote|/pre|/section)\b[^>]*>", re.I)
TAG = re.compile(r"<[^>]+>")
# Inline tags trafilatura can leave in its markdown (e.g. "<u>coding</u>" on mistral.ai).
INLINE_TAG = re.compile(r"</?(?:u|sup|sub|mark|span|small|ins|del|s|abbr|font)\b[^>]*>", re.I)
MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\((?:[^()]|\([^)]*\))*\)")
FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)
BOILERPLATE = re.compile(
    r"^(?:share(?: this)?(?: on \w+)?|subscribe(?: now)?|skip to (?:main )?content|back to top"
    r"|accept (?:all )?cookies.*|we use cookies.*|sign up for (?:our|the) newsletter.*)$",
    re.I,
)


@dataclass(frozen=True)
class Article:
    text: str
    title: str = ""
    published: datetime | None = None


def tidy(text: str) -> str:
    """Normalize unicode and whitespace, drop boilerplate lines, keep paragraph breaks."""
    lines = []
    for line in unicodedata.normalize("NFC", text).replace("\r", "").split("\n"):
        line = re.sub(r"[ \t ]+", " ", line).strip()
        if not BOILERPLATE.match(line):
            lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def markup_to_text(raw: str) -> str:
    """A feed's HTML fragment to text, with a line break wherever a block ended."""
    return tidy(html.unescape(TAG.sub(" ", BLOCK_END.sub("\n", raw))))


def unlink_markdown(text: str) -> str:
    """Drop images and keep link text: URLs are noise to the extractor and break passages."""
    return MARKDOWN_LINK.sub(r"\1", MARKDOWN_IMAGE.sub("", text))


def html_to_article(page_html: str) -> Article | None:
    """The main content of a web page as markdown, with its title and date when the page has them."""
    text = trafilatura.extract(
        page_html,
        output_format="markdown",
        include_tables=True,
        include_comments=False,
        include_links=False,
        include_images=False,
    )
    if not text or len(text) < MIN_TEXT_CHARS:
        return None
    metadata = trafilatura.extract_metadata(page_html)
    return Article(
        text=tidy(INLINE_TAG.sub("", text)),
        title=(metadata.title or "") if metadata else "",
        published=parse_date(metadata.date) if metadata else None,
    )


def reader_to_article(markdown: str) -> Article | None:
    """Jina Reader output: a few `Key: value` header lines, then `Markdown Content:`."""
    header, marker, body = markdown.partition("Markdown Content:")
    if not marker:
        return None
    fields = dict(re.findall(r"^([A-Za-z ]+): (.*)$", header, re.M))
    text = tidy(unlink_markdown(body))
    if len(text) < MIN_TEXT_CHARS or fields.get("Warning", "").startswith("Target URL returned error"):
        return None
    return Article(
        text=text,
        title=fields.get("Title", "").strip(),
        published=parse_date(fields.get("Published Time", "")),
    )


def model_card_text(readme: str) -> str:
    """A Hugging Face README without its YAML front matter, links or images."""
    return tidy(unlink_markdown(FRONT_MATTER.sub("", readme)))


def parse_date(value: str | None) -> datetime | None:
    """ISO dates and timestamps to naive UTC; anything else to None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


def normalize_url(url: str) -> str:
    """Canonical form used as the dedup key."""
    parts = urlsplit(url.strip())
    query = [(key, value) for key, value in parse_qsl(parts.query) if not key.lower().startswith(TRACKING_PARAMS)]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), ""))


def content_hash(text: str) -> str:
    """Same text under two URLs (a mirror and the original) hashes the same."""
    canonical = re.sub(r"\s+", " ", text).strip().casefold()
    return hashlib.sha256(canonical.encode()).hexdigest()
