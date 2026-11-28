"""Fixtures shared by the tests below this directory."""

import pytest

from frontier_intl.pipeline import report as report_module
from tests.helpers import make_document


@pytest.fixture
def document(session, source):
    item = make_document(source, "gemini-next")
    session.add(item)
    session.commit()
    return item


@pytest.fixture
def tmp_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(report_module, "REPORTS_DIR", tmp_path)
    return tmp_path
