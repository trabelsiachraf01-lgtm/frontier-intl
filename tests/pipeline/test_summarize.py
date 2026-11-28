"""Summaries of long documents."""

import asyncio

from frontier_intl.models import Document, utcnow
from frontier_intl.pipeline.summarize import summarize_documents
from tests.helpers import answer, llm_for, scripted


def test_only_long_unextracted_non_paper_documents_are_summarized(session, source):
    long_text = "Long text. " * 300
    documents = {
        "long": Document(source=source, url="u1", title="t", kind="podcast", published_at=utcnow(), text=long_text),
        "short": Document(source=source, url="u2", title="t", kind="article", published_at=utcnow(), text="Short."),
        "paper": Document(source=source, url="u3", title="t", kind="paper", published_at=utcnow(), text=long_text),
        "done": Document(
            source=source,
            url="u4",
            title="t",
            kind="article",
            published_at=utcnow(),
            text=long_text,
            extracted_at=utcnow(),
        ),
    }
    session.add_all(documents.values())
    session.commit()
    handler, requests = scripted(answer({"summary": "What the episode says."}))

    asyncio.run(summarize_documents(session, llm_for(session, handler)))

    assert len(requests) == 1
    assert documents["long"].summary == "What the episode says."
    assert documents["short"].summary is documents["paper"].summary is documents["done"].summary is None
