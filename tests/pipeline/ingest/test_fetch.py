"""The fetcher: retries, robots.txt and per-host tokens."""

import httpx

from frontier_intl.pipeline.ingest.fetch import tokens_from_env
from tests.helpers import fetcher_for


def test_github_sends_the_token_only_to_github():
    seen = {}

    def handler(request):
        seen[request.url.host] = request.headers.get("authorization")
        return httpx.Response(200, json=[])

    fetcher = fetcher_for(handler, tokens=tokens_from_env({"GITHUB_TOKEN": "gh-secret", "OTHER": "x"}))
    fetcher.get("https://api.github.com/repos/a/b/releases", robots=False)
    fetcher.get("https://example.com/feed", robots=False)
    assert seen == {"api.github.com": "Bearer gh-secret", "example.com": None}


def test_fetcher_retries_server_errors_then_succeeds():
    responses = iter([httpx.Response(503), httpx.Response(200, text="ok")])
    page = fetcher_for(lambda _: next(responses)).get("https://example.com/x", robots=False)
    assert (page.status, page.text) == (200, "ok")


def test_fetcher_gives_up_with_the_last_status():
    page = fetcher_for(lambda _: httpx.Response(500), max_attempts=2).get("https://example.com/x", robots=False)
    assert page.status == 500


def test_fetcher_honors_robots_txt():
    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/")
        return httpx.Response(200, text="page")

    fetcher = fetcher_for(handler)
    assert fetcher.get("https://example.com/private/x") is None
    assert fetcher.get("https://example.com/public/x").ok
