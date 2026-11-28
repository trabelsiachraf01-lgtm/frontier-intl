"""The extractor's GitHub tools."""

import httpx

from frontier_intl.pipeline.ingest.fetch import Fetcher
from frontier_intl.pipeline.tools import github_tools


def test_github_file_paths_cannot_leave_the_repository():
    fetcher = Fetcher(httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="x"))))
    read_file = github_tools(fetcher, "acme/agent")[1]
    assert read_file.run(read_file.arguments(path="../../other/repo/secret")).startswith("error")
