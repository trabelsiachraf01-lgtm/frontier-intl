"""Fixtures shared by the tests below this directory."""

import shutil

import pytest

from frontier_intl import prompts
from frontier_intl.audiences import AUDIENCES, Audience
from frontier_intl.db import get_engine, session_factory
from frontier_intl.models import (
    Lab,
    Source,
)
from frontier_intl.pipeline.ranking import BARS
from frontier_intl.pipeline.score import JEV_QUESTIONS, MAIN_QUESTION


@pytest.fixture(autouse=True)
def second_reader(tmp_path, monkeypatch):
    """The product ships one reader but is built for several; every test sees a second, made up
    here, so that what keeps readers apart (scores, digests, alerts, unseen counts) is exercised."""
    prompt_dir = tmp_path / "prompts"
    shutil.copytree(prompts.PROMPTS_DIR, prompt_dir)
    (prompt_dir / "audience_research.md").write_text("Research scientists. They read for methods and results.\n")
    monkeypatch.setattr(prompts, "PROMPTS_DIR", prompt_dir)
    monkeypatch.setitem(AUDIENCES, "research", Audience("research", "Research team briefing", "audience_research"))
    monkeypatch.setitem(BARS, "research", 0.55)
    monkeypatch.setitem(JEV_QUESTIONS, "research", JEV_QUESTIONS["ai_team"])
    monkeypatch.setitem(MAIN_QUESTION, "research", MAIN_QUESTION["ai_team"])


@pytest.fixture
def session():
    with session_factory(get_engine(":memory:"))() as db:
        yield db


@pytest.fixture
def source(session):
    item = Source(
        name="Blog",
        url="https://example.com/feed",
        official=True,
        lab=Lab(slug="gdm", name="Google DeepMind"),
    )
    session.add(item)
    session.commit()
    return item
