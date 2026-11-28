"""The tools the extractor agent may call. Each one is scoped to the document being read."""

import json
from urllib.parse import urlsplit

from pydantic import Field

from ..config import ModelConfig
from ..llm import LLMClient, Tool
from ..prompts import Prompt
from ..schemas import StrictModel
from .ingest.fetch import Fetcher
from .ingest.sources import GITHUB_API, GITHUB_HEADERS
from .passages import PassageIndex

# The web_search tool answers with its own small call; these are that call's instructions.
SEARCH_INSTRUCTIONS = (
    "Answer the question from the web search results, in at most 150 words. Give the facts "
    "that answer it, each with the URL it came from. If the results don't answer the question, "
    "say so instead of guessing."
)
MAX_READ_PASSAGES = 4
PR_BODY_CHARS = 3000
PATCH_CHARS = 6000
FILE_CHARS = 8000


class SearchArgs(StrictModel):
    query: str = Field(description="Words the passage would contain: names, numbers, technical terms.")


class ReadArgs(StrictModel):
    start: int = Field(description="Number of the first passage to read.")
    count: int = Field(description=f"How many consecutive passages to read, 1 to {MAX_READ_PASSAGES}.")


class WebSearchArgs(StrictModel):
    query: str = Field(description="A question about context the document assumes, e.g. 'What is Muse Spark?'")


class PullRequestArgs(StrictModel):
    number: int = Field(description="The pull request number, as in #1234.")


class FileArgs(StrictModel):
    path: str = Field(description="A file path in the repository, e.g. 'src/agent/loop.ts'.")


def document_tools(index: PassageIndex) -> list[Tool]:
    """Search and read the full text of a document the agent only got a summary of."""
    last = len(index.passages) - 1

    async def search(arguments: SearchArgs) -> str:
        hits = index.search(arguments.query)
        return index.render(hits) if hits else "No passage matches. Try other words."

    async def read(arguments: ReadArgs) -> str:
        start = min(max(arguments.start, 0), last)
        stop = min(start + max(1, min(arguments.count, MAX_READ_PASSAGES)), last + 1)
        return index.render(list(range(start, stop)))

    return [
        Tool(
            "search_document",
            "Search the full text of the document for passages matching your words. Returns up "
            "to 4 numbered passages, best match first.",
            SearchArgs,
            search,
        ),
        Tool(
            "read_passages",
            f"Read consecutive passages of the full text by number (0 to {last}), e.g. to see "
            "what surrounds a search hit.",
            ReadArgs,
            read,
        ),
    ]


def web_search_tool(
    llm: LLMClient, config: ModelConfig, budget: int, search: dict, instructions: str = SEARCH_INSTRUCTIONS
) -> Tool:
    """Context from the web, at most `budget` times per document. Never evidence: the quote
    check doesn't count its output. `instructions` tell the search model how to answer."""
    prompt = Prompt("web_search", instructions)  # the name labels its cost in llm_calls
    used = 0

    async def search_web(arguments: WebSearchArgs) -> str:
        nonlocal used
        if used >= budget:
            return f"error: the {budget} web searches for this document are used up; answer with what you have"
        used += 1
        return await llm.search_web(config, prompt=prompt, query=arguments.query, search=search)

    return Tool(
        "web_search",
        f"Search the web for context the document assumes, such as what a named model, company "
        f"or term is. At most {budget} searches. Its results are never a source for an insight.",
        WebSearchArgs,
        search_web,
    )


def repo_of(url: str) -> str:
    """owner/name from a GitHub URL."""
    owner, name = urlsplit(url).path.strip("/").split("/")[:2]
    return f"{owner}/{name}"


def github_tools(fetcher: Fetcher, repo: str) -> list[Tool]:
    """Read one pull request or one file of the repo the document is about, and no other."""

    def get_json(path: str) -> object:
        page = fetcher.get(f"{GITHUB_API}{repo}/{path}", robots=False, headers=GITHUB_HEADERS)
        if page is None or not page.ok:
            raise RuntimeError(f"GitHub answered {page.status if page else 'nothing'}")
        return json.loads(page.body)

    def pull_request(arguments: PullRequestArgs) -> str:
        pr = get_json(f"pulls/{arguments.number}")
        files = get_json(f"pulls/{arguments.number}/files?per_page=100")
        lines = [
            f"#{pr['number']} {pr['title']} by {pr['user']['login']}, merged {pr.get('merged_at')}",
            (pr.get("body") or "")[:PR_BODY_CHARS],
            "Files changed:",
            *(f"- {f['filename']} (+{f['additions']} -{f['deletions']})" for f in files),
        ]
        patches = "\n".join(f"--- {f['filename']}\n{f.get('patch', '')}" for f in files)
        return "\n".join(lines) + "\n\nDiff (truncated):\n" + patches[:PATCH_CHARS]

    def read_file(arguments: FileArgs) -> str:
        path = arguments.path.strip().lstrip("/")
        if ".." in path.split("/"):
            return "error: the path must stay inside the repository"
        page = fetcher.get(f"https://raw.githubusercontent.com/{repo}/HEAD/{path}", robots=False)
        if page is None or not page.ok:
            return f"error: no such file ({page.status if page else 'unreachable'})"
        text = page.text
        return text[:FILE_CHARS] + ("\n[truncated]" if len(text) > FILE_CHARS else "")

    return [
        Tool(
            "github_pull_request",
            f"Read a merged pull request of {repo}: its description, the files it changed and "
            "the start of its diff. Use it when a title alone doesn't say what changed.",
            PullRequestArgs,
            pull_request,
        ),
        Tool(
            "github_file",
            f"Read a file of {repo} at its current version, such as a README, a changelog or source code.",
            FileArgs,
            read_file,
        ),
    ]
