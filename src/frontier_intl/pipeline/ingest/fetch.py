"""HTTP fetching for every source: robots.txt, a per-host delay, retries, and a reader service.

The reader (Jina Reader) is for sites whose robots.txt allows us but whose bot wall answers
403 to any non-browser client; OpenAI is the case. It returns the page as markdown.
"""

import time
import urllib.robotparser
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from ...config import USER_AGENT
from ...logger import get_logger

log = get_logger(__name__)

READER_URL = "https://r.jina.ai/"
READER_HOST = "r.jina.ai"
READER_DELAY_SECONDS = 3.1  # its keyless limit is 20 requests a minute
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER_SECONDS = 30.0


def make_http_client() -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=30, headers={"User-Agent": USER_AGENT})


def tokens_from_env(env: Mapping[str, str]) -> dict[str, str]:
    """Optional API tokens, by host. Without them GitHub allows 60 requests an hour and the
    reader 20 a minute, which is enough for the current register."""
    hosts = {"api.github.com": "GITHUB_TOKEN", READER_HOST: "JINA_API_KEY"}
    return {host: env[name] for host, name in hosts.items() if env.get(name)}


@dataclass(frozen=True)
class Page:
    """A response as it came back. `url` is the page we wanted, even when read through the reader."""

    url: str
    status: int
    content_type: str
    body: bytes

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Fetcher:
    def __init__(
        self,
        http: httpx.Client,
        *,
        delay_seconds: float = 1.0,
        max_attempts: int = 3,
        tokens: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._http = http
        self._delay = delay_seconds
        self._max_attempts = max_attempts
        self._tokens = dict(tokens or {})
        self._sleep = sleep
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_request: dict[str, float] = {}

    def get(
        self,
        url: str,
        *,
        robots: bool = True,
        reader: bool = False,
        headers: dict[str, str] | None = None,
    ) -> Page | None:
        """Fetch a URL. None if robots.txt forbids it or the network fails on every attempt.

        `robots=False` is for feeds and APIs, which are published for programs to read.
        """
        if robots and not self.allowed(url):
            log.info("robots.txt disallows %s", url)
            return None
        target, request_headers = url, dict(headers or {})
        if reader:
            target = READER_URL + url
            request_headers["X-Retain-Images"] = "none"
        token = self._tokens.get(urlsplit(target).netloc)
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        return self._get_with_retries(url, target, request_headers)

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.netloc not in self._robots:
            self._robots[parts.netloc] = None  # no readable policy means allowed
            try:
                response = self._http.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
            except httpx.HTTPError:
                response = None
            if response is not None and response.status_code == 200:
                parser = urllib.robotparser.RobotFileParser()
                parser.parse(response.text.splitlines())
                self._robots[parts.netloc] = parser
        parser = self._robots[parts.netloc]
        return parser is None or parser.can_fetch(USER_AGENT, url)

    def _get_with_retries(self, url: str, target: str, headers: dict[str, str]) -> Page | None:
        """The first non-retryable response, else the last response, else None."""
        last = None
        for attempt in range(1, self._max_attempts + 1):
            self._throttle(urlsplit(target).netloc)
            retry_after = None
            try:
                response = self._http.get(target, headers=headers)
            except httpx.HTTPError as error:
                problem = f"{type(error).__name__}: {error}"
            else:
                last = Page(
                    url=url,
                    status=response.status_code,
                    content_type=response.headers.get("content-type", ""),
                    body=response.content,
                )
                if response.status_code not in RETRY_STATUSES:
                    return last
                problem = f"HTTP {response.status_code}"
                retry_after = response.headers.get("retry-after")
            log.warning("fetch %s attempt %d/%d failed: %s", url, attempt, self._max_attempts, problem)
            if attempt < self._max_attempts:
                self._sleep(self._backoff(attempt, retry_after))
        return last

    def _throttle(self, host: str) -> None:
        keyless_reader = host == READER_HOST and host not in self._tokens
        delay = READER_DELAY_SECONDS if keyless_reader else self._delay
        wait = self._last_request.get(host, 0) + delay - time.monotonic()
        if wait > 0:
            self._sleep(wait)
        self._last_request[host] = time.monotonic()

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), MAX_RETRY_AFTER_SECONDS)
            except ValueError:
                pass
        return float(2 ** (attempt - 1))
