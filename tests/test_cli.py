"""CLI tests for commands the pipeline tests don't cover."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from frontier_intl.cli import cmd_test_alerts, recorded
from frontier_intl.db import get_engine, session_factory
from frontier_intl.llm import CostTracker
from frontier_intl.models import LlmCall, Run

ALERT_SETTINGS = (
    "ALERT_WEBHOOK_AI_TEAM",
    "ALERT_WEBHOOK_RESEARCH",
    "ALERT_EMAIL_AI_TEAM",
    "ALERT_EMAIL_RESEARCH",
    "APP_URL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_SECURITY",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_FROM",
)


@pytest.fixture(autouse=True)
def no_alert_settings(monkeypatch):
    for name in ALERT_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def slack_server():
    """A real local HTTP server that stands in for Slack and records what it is sent."""
    received = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/hook", received
    server.shutdown()


def test_test_alerts_says_what_to_do_when_nothing_is_configured(capsys):
    assert cmd_test_alerts(None, None) == 1
    assert "No alert channels are configured" in capsys.readouterr().out


def test_test_alerts_sends_a_labelled_message_to_each_configured_channel(capsys, monkeypatch, slack_server):
    url, received = slack_server
    monkeypatch.setenv("ALERT_WEBHOOK_AI_TEAM", url)
    monkeypatch.setenv("APP_URL", "https://board.test/")

    assert cmd_test_alerts(None, None) == 0

    assert "ai_team: sent to slack" in capsys.readouterr().out
    (body,) = received  # only the audience that has a channel gets one
    assert "test alert for the AI team briefing" in body["text"]
    assert "The board: https://board.test/" in body["text"]


def test_test_alerts_reports_a_channel_that_fails(capsys, monkeypatch):
    monkeypatch.setenv("ALERT_WEBHOOK_RESEARCH", "http://127.0.0.1:1/hook")  # nothing listens here

    assert cmd_test_alerts(None, None) == 1
    assert "research: sent to nobody; FAILED: slack" in capsys.readouterr().out


def test_a_command_run_by_hand_is_recorded_and_its_calls_are_stamped(tmp_path):
    session = session_factory(get_engine(tmp_path / "cli.db"))()

    def work():
        CostTracker(session).record(
            prompt="report", model="m", input_tokens=1, cached_tokens=0, output_tokens=1, cost_usd=0.002
        )
        return True

    assert recorded(session, "backfill", work) == 0
    run = session.query(Run).one()
    assert (run.job, run.error, run.finished_at is not None) == ("backfill", None, True)
    assert session.query(LlmCall).one().run_id == run.id


def test_a_failing_command_is_recorded_with_its_error_and_still_raises(tmp_path):
    session = session_factory(get_engine(tmp_path / "cli.db"))()

    def work():
        raise RuntimeError("no key")

    with pytest.raises(RuntimeError):
        recorded(session, "collect", work)
    run = session.query(Run).one()
    assert run.error == "RuntimeError: no key" and run.finished_at is not None
