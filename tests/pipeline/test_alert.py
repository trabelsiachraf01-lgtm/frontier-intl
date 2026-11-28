"""Alerts: what is new since the last digest, and announcing it to each audience's channels."""

import asyncio
from datetime import timedelta

import pytest

from frontier_intl.models import (
    Alert,
    LlmCall,
    Report,
    ReportCitation,
    Score,
    utcnow,
)
from frontier_intl.notify import DeliveryError
from frontier_intl.pipeline.alert import MATERIAL, alert_material, announce, create_alert, send_alert
from frontier_intl.pipeline.report import generate_report
from tests.helpers import DIGEST, STRONG, add_insight, briefing, fake_llm, make_document, ok, section


class Spy:
    """A channel that records what it was sent, or fails when told to."""

    def __init__(self, name="spy", fail=False):
        self.name, self.sent, self._fail = name, [], fail

    def send(self, message):
        if self._fail:
            raise DeliveryError("down")
        self.sent.append(message)


@pytest.fixture
def three_documents(session, source):
    documents = [make_document(source, slug) for slug in ("alpha", "beta", "gamma")]
    session.add_all(documents)
    session.commit()
    return documents


def make_report(session, audience, at, *documents):
    report = Report(
        audience=audience,
        markdown="digest",
        created_at=at,
        citations=[
            ReportCitation(number=number, document_id=document.id) for number, document in enumerate(documents, start=1)
        ],
    )
    session.add(report)
    session.commit()
    return report


def an_alert(session, documents, audience="ai_team"):
    report = make_report(session, audience, utcnow(), documents[0])
    return create_alert(session, report), report


def test_alert_lists_only_what_arrived_since_the_audiences_previous_digest(session, three_documents):
    alpha, beta, gamma = three_documents
    t0 = utcnow() - timedelta(days=3)
    alpha.extracted_at = beta.extracted_at = t0 - timedelta(hours=1)
    gamma.extracted_at = t0 + timedelta(hours=1)
    session.commit()

    first = create_alert(session, make_report(session, "ai_team", t0, alpha, beta))
    assert "AI team briefing is ready with 2 new sources" in first.text  # no earlier digest

    later = t0 + timedelta(hours=2)
    second = create_alert(session, make_report(session, "ai_team", later, beta, gamma))
    assert "with 1 new source:" in second.text
    assert gamma.url in second.text and beta.url not in second.text

    # The writer picks differently on a rerun, but nothing arrived since, so nothing is new.
    rerun = make_report(session, "ai_team", t0 + timedelta(hours=3), alpha, beta, gamma)
    assert create_alert(session, rerun) is None
    assert session.query(Alert).count() == 2

    other = make_report(session, "research", t0 + timedelta(hours=3), alpha)
    assert alpha.url in create_alert(session, other).text  # other audiences don't count


def test_an_empty_digest_sends_no_alert(session):
    assert create_alert(session, make_report(session, "ai_team", utcnow())) is None
    assert session.query(Alert).count() == 0


def test_a_digest_gets_its_alert_only_once(session, three_documents):
    report = make_report(session, "ai_team", utcnow(), three_documents[0])
    assert create_alert(session, report) is not None
    assert create_alert(session, report) is None
    assert session.query(Alert).count() == 1


def test_digest_then_alert(session, document, tmp_reports):
    add_insight(session, document, scores=STRONG)
    llm, _ = fake_llm(session, lambda _: ok(briefing(section(1), tldr=["Pricing moved this week."]).model_dump()))

    report = asyncio.run(generate_report(session, llm, "ai_team"))
    alert = create_alert(session, report)

    assert document.url in alert.text
    assert alert.report_id == report.id
    assert session.query(LlmCall).filter_by(prompt="report").count() == 1  # the alert made no call


def test_announce_sends_one_message_to_the_audiences_channels_only(session, three_documents):
    alert, report = an_alert(session, three_documents)
    ai_team, research = Spy("slack"), Spy("email")

    delivered = announce(alert, report, {"ai_team": [ai_team], "research": [research]})

    assert delivered == ["slack"] and research.sent == []
    (message,) = ai_team.sent
    assert message.subject == "AI team briefing is ready with 1 new source"
    assert message.text == alert.text
    assert message.details == "digest"  # the digest rides along for channels that want it


def test_a_message_is_the_tldr_with_the_sections_as_the_body_and_no_list_of_new_sources(session, three_documents):
    alert, report = an_alert(session, three_documents)
    report.markdown = DIGEST
    spy = Spy()

    announce(alert, report, {"ai_team": [spy]}, board_url="https://board.test")

    (message,) = spy.sent
    assert message.subject == "Anthropic ships a new model | AI team briefing: 2026-11-07"
    assert message.text == (
        "AI team briefing: 2026-11-07\n"
        "Anthropic ships a new model\n\n"
        "- Anthropic shipped a model; it cuts latency by 48%.\n"
        "- NVIDIA says its stack cuts memory use per task.\n\n"
        f"Open the digest: https://board.test/digests/{report.id}"
    )
    assert message.details.startswith("## Anthropic's release") and "new source" not in message.text


def test_the_message_links_to_the_board_when_its_address_is_known(session, three_documents):
    alert, report = an_alert(session, three_documents)
    spy = Spy()

    announce(alert, report, {"ai_team": [spy]}, board_url="https://board.test/")

    assert spy.sent[0].text == f"{alert.text}\n\nOpen the digest: https://board.test/digests/{report.id}"
    assert "Open the digest" not in alert.text  # the stored text, which the board parses, is untouched


def test_an_alert_with_no_channels_stays_on_the_board(session, three_documents, caplog):
    caplog.set_level("INFO")
    alert, report = an_alert(session, three_documents)
    assert announce(alert, report, {}) == []
    assert "delivered to: the board only" in caplog.text


def test_a_failing_channel_does_not_block_the_others_or_lose_the_alert(session, three_documents, caplog):
    working = Spy("email")
    channels = {"ai_team": [Spy("slack", fail=True), working]}

    alert = send_alert(session, make_report(session, "ai_team", utcnow(), three_documents[0]), channels)

    assert alert is not None and session.query(Alert).count() == 1
    assert len(working.sent) == 1
    assert "slack delivery failed: down" in caplog.text


def test_send_alert_announces_once_per_digest(session, three_documents):
    spy = Spy()
    report = make_report(session, "ai_team", utcnow(), three_documents[0])

    assert send_alert(session, report, {"ai_team": [spy]}) is not None
    assert send_alert(session, report, {"ai_team": [spy]}) is None
    assert len(spy.sent) == 1


def test_no_alert_means_nothing_is_announced(session):
    spy = Spy()
    assert send_alert(session, make_report(session, "ai_team", utcnow()), {"ai_team": [spy]}) is None
    assert spy.sent == []


def test_a_material_insight_is_alerted_at_once_and_only_once(session, source):
    started = utcnow() - timedelta(minutes=5)
    fresh, old = make_document(source, "fresh"), make_document(source, "old")
    fresh.extracted_at, old.extracted_at = utcnow(), utcnow() - timedelta(days=1)
    backfilled = make_document(source, "backfilled")  # read in this run, but published weeks ago
    backfilled.extracted_at, backfilled.published_at = utcnow(), utcnow() - timedelta(days=20)
    fresh.published_at = utcnow() - timedelta(hours=3)
    session.add_all([fresh, old, backfilled])
    session.commit()
    add_insight(session, backfilled, text="An old paper read today.", scores={"ai_team": 5, "research": 1})
    big = add_insight(session, fresh, text="Anthropic ships a model.", scores={"ai_team": 5, "research": 1})
    add_insight(session, fresh, text="A minor update.", scores={"ai_team": 3, "research": 1})
    add_insight(session, old, text="Big but from an earlier run.", scores={"ai_team": 5, "research": 1})
    for score in session.query(Score).filter_by(insight_id=big.id):
        score.jev = 0.9 if score.metric == "ai_team" else 0.1  # (1.0 + 0.9) / 2 = 0.95 >= MATERIAL
    session.commit()
    ai_team, research = Spy("slack"), Spy("email")
    channels = {"ai_team": [ai_team], "research": [research]}

    (alert,) = alert_material(session, channels, "https://board.test", started)

    assert (alert.audience, alert.insight_id, alert.report_id) == ("ai_team", big.id, None)
    (message,) = ai_team.sent
    assert message.subject.startswith("Material: Google DeepMind: Anthropic ships a model")
    assert "Why it matters to you: r" in message.text
    assert f"https://board.test/insights?audience=ai_team#insight-{big.id}" in message.text
    assert research.sent == [] and MATERIAL == 0.90
    assert alert_material(session, channels, "https://board.test", started) == []  # once only
