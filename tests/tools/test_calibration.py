"""Calibration: how the hand-labelled sample is drawn, and the blind app that collects the labels."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from frontier_intl.db import get_engine, session_factory
from frontier_intl.models import Document, Insight, Lab, Score, Source, utcnow
from tools.calibration import create_app
from tools.calibration.labels import SAMPLE_SIZE, SCALE, Label, ensure_sample, save_label


@pytest.fixture
def sessions(tmp_path):
    factory = session_factory(get_engine(tmp_path / "labels.db"))
    with factory() as session:
        sources = [
            Source(
                name=f"Blog {n}",
                url=f"https://x.test/{n}/feed",
                official=True,
                lab=Lab(slug=f"x{n}", name=f"X Lab {n}"),
            )
            for n in range(5)
        ]
        session.add_all(sources)
        session.commit()
        for number in range(30):
            document = Document(
                source=sources[number % 5],
                url=f"https://x.test/{number}",
                title=f"Post {number}",
                published_at=utcnow() - timedelta(days=1),
                text="t",
            )
            session.add(document)
            session.flush()
            insight = Insight(document_id=document.id, text=f"Insight number {number}", quote="q", quote_verified=True)
            session.add(insight)
            session.flush()
            liked = number < 10  # ten insights some judge liked, two from each lab
            session.add(
                Score(
                    insight_id=insight.id,
                    metric="ai_team",
                    value=4 if liked else 1,
                    reason="SECRET REASON text",
                    jev=0.9 if liked else 0.1,
                )
            )
        session.add(Insight(document_id=1, text="Unverified claim", quote="q", quote_verified=False))
        session.commit()
    return factory


def sample_of(sessions, audience="ai_team"):
    with sessions() as session:
        return [
            (label.position, label.insight_id)
            for label in session.query(Label).filter_by(audience=audience).order_by(Label.position)
        ]


# the sample


def test_the_sample_is_half_random_and_half_insights_a_judge_liked(sessions):
    with sessions() as session:
        ensure_sample(session, "ai_team", size=10)
        picked = [label.insight_id for label in session.query(Label).filter_by(audience="ai_team")]
        liked = {score.insight_id for score in session.query(Score).filter(Score.value >= 3)}

    assert len(picked) == 10 and len(set(picked)) == 10
    assert len(liked & set(picked)) >= 5  # the candidate half; a random pick may add more


def test_the_sample_is_drawn_once_shuffled_and_never_includes_unverified_insights(sessions):
    with sessions() as session:
        ensure_sample(session, "ai_team", size=10)
    first = sample_of(sessions)
    with sessions() as session:
        ensure_sample(session, "ai_team", size=10)  # a second visit draws nothing new
    assert sample_of(sessions) == first
    assert [position for position, _ in first] == list(range(1, 11))
    with sessions() as session:
        assert session.query(Insight).filter_by(text="Unverified claim").one().id not in {i for _, i in first}


def test_each_audience_has_its_own_sample(sessions):
    with sessions() as session:
        ensure_sample(session, "ai_team", size=8)
        ensure_sample(session, "research", size=8)
        assert session.query(Label).count() == 16


def test_save_label_rejects_a_value_off_the_scale_and_a_missing_position(sessions):
    with sessions() as session:
        ensure_sample(session, "ai_team", size=4)
        assert save_label(session, "ai_team", 1, 3) is True
        assert save_label(session, "ai_team", 1, 9) is False
        assert save_label(session, "ai_team", 99, 3) is False
        assert session.query(Label).filter_by(position=1).one().value == 3


# the page


@pytest.fixture
def client(sessions):
    return TestClient(create_app(sessions), follow_redirects=False)


def test_the_page_starts_at_the_first_unlabelled_item_and_draws_the_sample_on_first_visit(client, sessions):
    response = client.get("/?audience=ai_team")
    assert response.status_code == 303 and response.headers["location"] == "/1?audience=ai_team"
    assert len(sample_of(sessions)) == SAMPLE_SIZE == 25


def test_the_page_is_blind_it_shows_the_insight_and_no_score_or_reason(client):
    html = client.get("/1?audience=ai_team").text

    assert "Insight number" in html and "X Lab" in html
    assert "SECRET REASON" not in html
    assert "0.9" not in html and "jev" not in html.lower() and "Jev" not in html
    for _, name, _ in SCALE:
        assert name in html


def test_rating_saves_and_moves_on_to_the_next_unlabelled_item(client, sessions):
    client.get("/?audience=ai_team")
    response = client.post("/1?audience=ai_team&value=4")

    assert response.status_code == 303 and response.headers["location"] == "/2?audience=ai_team"
    with sessions() as session:
        assert session.query(Label).filter_by(audience="ai_team", position=1).one().value == 4
    assert "1 labelled" in client.get("/2?audience=ai_team").text


def test_going_back_shows_the_chosen_label_and_it_can_be_changed(client, sessions):
    client.get("/?audience=ai_team")
    client.post("/1?audience=ai_team&value=2")
    assert "v2 chosen" in client.get("/1?audience=ai_team").text
    client.post("/1?audience=ai_team&value=5")
    with sessions() as session:
        assert session.query(Label).filter_by(position=1, audience="ai_team").one().value == 5


def test_a_bad_value_or_position_is_refused(client):
    client.get("/?audience=ai_team")
    assert client.post("/1?audience=ai_team&value=9").status_code == 422
    assert client.post("/999?audience=ai_team&value=3").status_code == 422
    assert client.get("/999?audience=ai_team").status_code == 404


def test_the_last_label_leads_to_the_done_page_with_your_spread(client, sessions):
    client.get("/?audience=ai_team")
    with sessions() as session:
        total = session.query(Label).filter_by(audience="ai_team").count()
    for position in range(1, total + 1):
        response = client.post(f"/{position}?audience=ai_team&value={1 if position % 2 else 3}")
    assert response.headers["location"] == "/done?audience=ai_team"

    html = client.get("/done?audience=ai_team").text
    assert "All done for the AI team reader" in html
    assert client.get("/?audience=ai_team").headers["location"] == "/done?audience=ai_team"


# the comparison with the scores


def test_metrics_on_known_values():
    from tools.calibration.report import auc, spearman, weighted_kappa

    assert weighted_kappa([1, 2, 3, 4, 5, 1, 2], [1, 2, 3, 4, 5, 1, 2]) == pytest.approx(1)
    assert weighted_kappa([1, 1, 5, 5], [5, 5, 1, 1]) < 0  # worse than chance
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1)
    assert spearman([1, 1, 1], [1, 2, 3]) is None  # one side never varies
    assert auc([0.9, 0.8, 0.3, 0.2], [True, True, False, False]) == 1
    assert auc([0.5, 0.5], [True, False]) == 0.5
    assert auc([0.5, 0.6], [True, True]) is None  # no negatives to compare with


def test_the_evaluation_compares_your_labels_with_the_judge_jev_and_the_combined_relevance(sessions):
    from tools.calibration.report import evaluate

    with sessions() as session:
        ensure_sample(session, "ai_team", size=30)
        labels = session.query(Label).filter_by(audience="ai_team").order_by(Label.position).all()
        for index, label in enumerate(labels):
            worth_it = index % 2 == 0
            label.value = 4 if worth_it else 1  # you: half worth a line, half noise
            score = session.query(Score).filter_by(insight_id=label.insight_id, metric="ai_team").one()
            score.value, score.jev = (4, 0.9) if worth_it else (1, 0.1)  # the models agree with you completely
            score.jev_detail = {"position": score.jev}
        session.commit()
        report = evaluate(session)

    assert "ai_team: 30 labelled and scored" in report
    assert "exact 100%, within 1 point 100%, kappa 1.00, mean bias +0.00" in report
    assert "AUC 1.00" in report and "precision 100%, recall 100% of your 3+" in report


def test_too_few_labels_are_not_read_into(sessions):
    from tools.calibration.report import evaluate

    with sessions() as session:
        ensure_sample(session, "ai_team", size=10)
        label = session.query(Label).first()
        label.value = 3
        session.commit()
        assert "too few to read anything into" in evaluate(session)


# one lab must not fill the sample


def labs_in(sessions, audience="ai_team"):
    from collections import Counter

    from tools.calibration.labels import lab_of

    with sessions() as session:
        owner = lab_of(session)
        return Counter(owner[label.insight_id] for label in session.query(Label).filter_by(audience=audience))


def test_no_lab_fills_more_than_a_quarter_of_the_sample(sessions):
    with sessions() as session:
        ensure_sample(session, "ai_team", size=20)
    assert max(labs_in(sessions).values()) <= 5  # 20 items over 5 labs, a quarter each at most


def test_the_cap_gives_way_when_there_are_too_few_labs_to_fill_the_sample(tmp_path):
    factory = session_factory(get_engine(tmp_path / "one.db"))
    with factory() as session:
        source = Source(name="Only", url="https://o.test/feed", official=True, lab=Lab(slug="o", name="Only Lab"))
        session.add(source)
        session.commit()
        for number in range(12):
            document = Document(
                source=source, url=f"https://o.test/{number}", title="t", published_at=utcnow(), text="t"
            )
            session.add(document)
            session.flush()
            session.add(Insight(document_id=document.id, text=f"i{number}", quote="q", quote_verified=True))
        session.commit()
        ensure_sample(session, "ai_team", size=8)
        assert session.query(Label).count() == 8  # one lab only: the cap is dropped so the sample still fills


def test_redraw_keeps_every_label_made_and_replaces_only_the_unlabelled(sessions):
    from tools.calibration.labels import redraw

    with sessions() as session:
        ensure_sample(session, "ai_team", size=20)
        for position in (1, 2, 3, 4, 5):
            save_label(session, "ai_team", position, 3)
        labelled = {
            (label.insight_id, label.position) for label in session.query(Label).filter(Label.value.is_not(None))
        }
        drawn = redraw(session, "ai_team", size=20)

        after = session.query(Label).filter_by(audience="ai_team").all()
        assert drawn == 15 and len(after) == 20
        assert {
            (label.insight_id, label.position) for label in after if label.value is not None
        } == labelled  # untouched
        assert min(label.position for label in after if label.value is None) > 5  # new items come after what you did
    assert max(labs_in(sessions).values()) <= 5
