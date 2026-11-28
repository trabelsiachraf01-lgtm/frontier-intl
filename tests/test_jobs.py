"""The jobs: a backfilled digest is made for each audience and announced to nobody."""

from datetime import date, datetime

from frontier_intl import jobs


class Recorder:
    def __init__(self):
        self.reports, self.alerts = [], []


def test_a_backfill_makes_each_audiences_digest_for_that_day_and_sends_no_alert(session, monkeypatch):
    seen = Recorder()

    async def fake_report(session, llm, audience, days, top, force, as_of):
        seen.reports.append((audience, as_of))
        return audience

    class FakeLLM:
        async def aclose(self):
            pass

    monkeypatch.setattr(jobs, "generate_report", fake_report)
    monkeypatch.setattr(jobs, "send_alert", lambda *args: seen.alerts.append(args))
    monkeypatch.setattr(jobs.LLMClient, "from_env", staticmethod(lambda tracker: FakeLLM()))

    jobs.digest(session, day=date(2026, 11, 6))
    assert seen.reports == [("ai_team", datetime(2026, 11, 6, 8)), ("research", datetime(2026, 11, 6, 8))]
    assert seen.alerts == []

    jobs.digest(session)  # today's is announced
    assert [args[1] for args in seen.alerts] == ["ai_team", "research"]


def test_a_failure_goes_to_every_configured_channel_and_names_the_job(monkeypatch):
    sent = []

    class Channel:
        name = "fake"

        def send(self, message):
            sent.append(message)

    monkeypatch.setattr(
        jobs, "load_channels", lambda env, http, audiences: {"ai_team": [Channel()], "research": [Channel()]}
    )

    jobs.alert_failure("collect", "RuntimeError: provider down")

    assert len(sent) == 2
    assert "collect job failed" in sent[0].subject and "provider down" in sent[0].text
