"""Web tests: render the pages over a small database and check what a reader would see."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from frontier_intl.db import get_engine, session_factory
from frontier_intl.models import (
    Alert,
    Document,
    Insight,
    Lab,
    Report,
    ReportCitation,
    Score,
    Source,
    utcnow,
)
from frontier_intl.web.app import create_app

OLDER = """# AI team briefing: 2026-11-01

## Older lead item

Text.

## Sources

1. Somewhere
"""

NEWER = """# AI team briefing: 2026-11-03

## Anthropic ships a model

Why it matters. See [the filing](https://x.test/s1). <script>alert(1)</script>

[unsafe](javascript:alert(1))

## A second item

More text.

## Sources

1. Anthropic
"""


def add_insight(session, source, slug, text, *, ai_team=1, research=1, verified=True, days=1):
    document = Document(
        source=source,
        url=f"https://x.test/{slug}",
        title=f"Post {slug}",
        published_at=utcnow() - timedelta(days=days),
        text="body",
    )
    insight = Insight(document=document, text=text, quote=f"quote {slug}", quote_verified=verified)
    session.add(insight)
    session.flush()
    for metric, value in (("ai_team", ai_team), ("research", research)):
        session.add(Score(insight_id=insight.id, metric=metric, value=value, reason=f"reason {metric} {slug}"))
    return document


@pytest.fixture
def client(tmp_path):
    # a file database, because the test client serves requests from another thread
    sessions = session_factory(get_engine(tmp_path / "web.db"))
    with sessions() as session:
        deepmind = Source(
            name="DeepMind feed",
            url="https://dm.test/feed",
            official=True,
            last_checked_at=utcnow(),
            last_error="HTTP 500",
            lab=Lab(slug="gdm", name="Google DeepMind"),
        )
        anthropic = Source(
            name="Anthropic mirror",
            url="https://a.test/feed",
            official=False,
            last_checked_at=utcnow(),
            lab=Lab(slug="anthropic", name="Anthropic"),
        )
        session.add_all([deepmind, anthropic])
        session.flush()

        s1 = add_insight(session, anthropic, "s1", "Anthropic shipped a model", ai_team=5, research=3)
        carbon = add_insight(session, deepmind, "carbon", "Carbon launched", ai_team=2, research=4)
        add_insight(session, deepmind, "weak", "Minor update", ai_team=2, research=2)
        add_insight(session, deepmind, "old", "Old but big", ai_team=5, research=1, days=60)
        add_insight(session, anthropic, "bad", "Unverified claim", ai_team=5, verified=False)

        older = Report(audience="ai_team", markdown=OLDER, created_at=utcnow() - timedelta(days=2))
        newer = Report(
            audience="ai_team",
            markdown=NEWER,
            citations=[
                ReportCitation(number=1, document_id=s1.id),
                ReportCitation(number=2, document_id=carbon.id),
            ],
        )
        other = Report(audience="research", markdown="# Research team briefing\n\n## Carbon for agents\n\nText.")
        session.add_all([older, newer, other])
        session.flush()
        session.add_all(
            [
                Alert(
                    audience="ai_team",
                    report_id=newer.id,
                    text=(
                        "AI team briefing is ready with 2 new sources:\n"
                        "- Anthropic: Post s1 (https://x.test/s1)\n"
                        "- Google DeepMind: Post carbon (https://x.test/carbon)"
                    ),
                ),
                Alert(
                    audience="research",
                    report_id=other.id,
                    text="Research team briefing is ready with 1 new source:\n- Google DeepMind: Post carbon (https://x.test/carbon)",
                ),
            ]
        )
        session.commit()
    return TestClient(create_app(sessions))


def digest_links(html):
    """Ids of the digest cards on the page, newest first (not the alert banner's link)."""
    return [part.split('"')[0] for part in html.split('class="card digest-card" href="/digests/')[1:]]


def test_home_lists_the_audiences_digests_as_cards_newest_first(client):
    html = client.get("/").text

    assert len(digest_links(html)) == 2  # one card per ai_team digest, none from the Research team
    assert html.index("Anthropic ships a model") < html.index("Older lead item")  # newest first
    assert "Carbon for agents" not in html
    assert "2 items · 2 sources" in html  # the newer digest's card
    assert "1 item · 0 sources" in html  # the older one
    assert html.count("ALERT · 2 new sources") == 1  # only the digest that triggered an alert
    assert "Today" not in html  # there is no separate alerts or today page anymore


def test_audience_switch_shows_the_other_audiences_cards(client):
    html = client.get("/?audience=research").text
    assert "Carbon for agents" in html and "Older lead item" not in html
    assert "ALERT · 1 new source" in html  # singular


def test_opening_a_digest_shows_what_was_new_above_the_full_report(client):
    newest = digest_links(client.get("/").text)[0]
    html = client.get(f"/digests/{newest}").text

    box = html[: html.index('<article class="digest">')]
    assert "New since the previous digest" in box
    assert '<a href="https://x.test/s1">Post s1</a>' in box
    assert '<a href="https://x.test/carbon">Post carbon</a>' in box
    assert "<h2>A second item</h2>" in html  # the full report follows


def test_a_digest_without_an_alert_has_no_alert_box(client):
    oldest = digest_links(client.get("/").text)[1]
    html = client.get(f"/digests/{oldest}").text
    assert "New since the previous digest" not in html
    assert "Older lead item" in html


def test_digest_renders_markdown_with_raw_html_turned_into_text(client):
    newest = digest_links(client.get("/").text)[0]
    html = client.get(f"/digests/{newest}").text
    assert '<a href="https://x.test/s1">the filing</a>' in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="javascript:' not in html


def test_audience_switch_on_a_digest_page_goes_back_to_the_list(client):
    newest = digest_links(client.get("/").text)[0]
    html = client.get(f"/digests/{newest}").text
    assert 'href="/?audience=research"' in html


def test_insights_show_what_clears_the_bar_best_first_with_the_reason(client):
    html = client.get("/insights?audience=research").text

    assert html.index("Carbon launched") < html.index("Anthropic shipped a model")  # score 4 before 3
    assert "Minor update" not in html  # below the bar of 3
    assert "Old but big" not in html  # outside 30 days
    assert "Unverified claim" not in html  # quote not found in the source
    assert "reason research carbon" in html  # why it was flagged, for this audience
    assert "quote carbon" in html and "found in the source" in html
    assert '<a href="https://x.test/carbon">Post carbon</a>' in html
    assert "2 insights" in html


def test_insight_filters(client):
    only_top = client.get("/insights?audience=research&min_score=4").text
    assert "Carbon launched" in only_top and "Anthropic shipped a model" not in only_top

    one_lab = client.get("/insights?audience=research&lab=anthropic").text
    assert "Anthropic shipped a model" in one_lab and "Carbon launched" not in one_lab

    longer = client.get("/insights?audience=ai_team&days=90").text
    assert "Old but big" in longer

    nothing = client.get("/insights?audience=ai_team&min_score=5&lab=gdm").text
    assert "Nothing matches" in nothing


def test_filter_pills_mark_the_current_choice_and_keep_the_others(client):
    html = client.get("/insights?audience=research&min_score=4&days=7").text

    assert 'aria-current="true">4+</a>' in html
    assert 'aria-current="true">7 days</a>' in html
    assert 'aria-current="true">All</a>' in html  # no lab chosen yet
    # picking a lab keeps the audience, score and window
    assert '<a href="/insights?audience=research&amp;min_score=4&amp;days=7&amp;lab=anthropic"' in html
    assert "<select" not in html and "<button" not in html

    chosen = client.get("/insights?audience=research&lab=anthropic").text
    assert 'aria-current="true">Anthropic</a>' in chosen
    assert '<a href="/insights?audience=research" >All</a>' in chosen  # All drops the lab


def test_insights_are_ranked_on_the_selected_audiences_own_score(client):
    ai_team = client.get("/insights?audience=ai_team").text
    assert "Anthropic shipped a model" in ai_team and "Carbon launched" not in ai_team
    assert "score 5/5" in ai_team


def test_register_shows_each_sources_health(client):
    html = client.get("/register").text
    assert "Google DeepMind" in html and "official" in html
    assert "error: HTTP 500" in html
    assert "Anthropic mirror" in html and "mirror" in html


def test_unknown_audience_and_digest_are_404(client):
    assert client.get("/?audience=nobody").status_code == 404
    assert client.get("/digests/999").status_code == 404
    assert client.get("/insights?min_score=9").status_code == 422


def test_empty_database_says_so_instead_of_failing(tmp_path):
    empty = TestClient(create_app(session_factory(get_engine(tmp_path / "empty.db"))))
    assert "No digests yet" in empty.get("/").text
    assert "Nothing matches" in empty.get("/insights").text
    assert empty.get("/register").status_code == 200


def test_a_digest_with_nothing_in_it_gets_a_plain_title(tmp_path):
    sessions = session_factory(get_engine(tmp_path / "quiet.db"))
    with sessions() as session:
        session.add(Report(audience="ai_team", markdown="# T\n\nNothing cleared the materiality bar.\n"))
        session.commit()
    html = TestClient(create_app(sessions)).get("/").text
    assert "Nothing cleared the bar" in html and "0 items" in html


def test_a_new_alert_is_pushed_to_the_top_of_the_board(client):
    html = client.get("/").text

    banner = html[html.index('aria-label="New alerts"') : html.index('class="card digest-card"')]
    assert "NEW ALERT" in banner and "AI team briefing: 2 new sources" in banner
    assert '<a href="https://x.test/s1">Post s1</a>' in banner
    assert "Open the digest" in banner and "Mark all as seen" in banner
    assert html.count('class="badge"') == 2  # one unseen alert for each audience's pill


def test_marking_seen_clears_the_banner_and_badge_but_keeps_the_cards_tag(client):
    response = client.post("/alerts/seen?audience=ai_team", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/?audience=ai_team"
    assert "seen_ai_team=1" in response.headers["set-cookie"]

    html = client.get("/").text
    assert "NEW ALERT" not in html
    assert "ALERT · 2 new sources" in html  # the digest keeps its tag
    assert html.count('class="badge"') == 1  # the Research team's alert is still unseen


def test_opening_a_digest_reads_its_alert(client):
    newest = digest_links(client.get("/").text)[0]
    html = client.get(f"/digests/{newest}").text
    assert html.count('class="badge"') == 1  # already gone for this audience on this very page
    assert "NEW ALERT" not in client.get("/").text


def test_a_garbage_seen_cookie_is_treated_as_nothing_seen(client):
    client.cookies.set("seen_ai_team", "abc")
    assert "NEW ALERT" in client.get("/").text


def test_a_digest_card_does_not_count_the_tldr_as_an_item():
    from frontier_intl.models import Report
    from frontier_intl.web.app import digest_summary

    report = Report(
        audience="ai_team",
        markdown="# T\n\n## TL;DR\n\n- a\n\n## First item\n\nx\n\n## Second item\n\ny\n\n## Sources\n\n1. z\n",
        citations=[],
    )
    assert digest_summary(report)["title"] == "First item" and digest_summary(report)["items"] == 2


def test_why_flagged_shows_the_judges_reason_and_jevs_answers_with_its_confidence(tmp_path):
    from frontier_intl.models import Score

    engine = get_engine(tmp_path / "jev.db")
    sessions = session_factory(engine)
    with sessions() as session:
        source = Source(name="Blog", url="https://x.test/feed", official=True, lab=Lab(slug="x", name="X Lab"))
        session.add(source)
        session.commit()
        add_insight(session, source, "jev", "Jev insight text", ai_team=4, research=1)
        mine = session.query(Score).filter_by(metric="ai_team").one()
        mine.jev, mine.jev_detail = 0.8, {"name": 0.85, "read": 0.8, "test": 0.99}
        session.commit()
    html = TestClient(create_app(sessions)).get("/insights?audience=ai_team").text

    assert "Relevance 0.78" in html  # (0.75 + 0.80) / 2
    assert "Names a model, API, price or number: <b>0.85</b>" in html and "confidence 70%" in html
    assert "Worth opening the source: <b>0.80</b>" in html and 'class="deciding"' in html


def test_the_board_has_no_labelling_in_it(client):
    assert client.get("/label").status_code == 404
    assert "Label" not in client.get("/").text  # no nav entry either


def test_a_digest_card_shows_the_headline_and_counts_quick_hits_as_items():
    from frontier_intl.web.app import digest_summary

    report = Report(
        audience="ai_team",
        markdown="# T\n\n**Memory beats search**\n\n## TL;DR\n\n- a\n\n## Lead story\n\nx\n\n"
        "## Quick hits\n\n- one [1](u)\n- two [1](u)\n\n## What to watch\n\n- w\n\n## Sources\n\n1. z\n",
    )
    summary = digest_summary(report)
    assert (summary["title"], summary["items"]) == ("Memory beats search", 3)


def test_a_digest_page_leads_with_the_headline_and_the_tldr_box(tmp_path):
    sessions = session_factory(get_engine(tmp_path / "web.db"))
    with sessions() as session:
        report = Report(
            audience="ai_team",
            markdown="# AI team briefing: 2026-11-10\n\n**Memory beats search**\n\n## TL;DR\n\n"
            "- One **bold** point.\n\n## The story\n\nText.\n\n## Sources\n\n1. z\n",
        )
        session.add(report)
        session.commit()
        report_id = report.id
    html = TestClient(create_app(sessions)).get(f"/digests/{report_id}").text
    assert '<h1 class="headline">Memory beats search</h1>' in html
    assert '<section class="tldr"' in html and "<li>One <strong>bold</strong> point.</li>" in html
    assert "<h2>The story</h2>" in html and html.count("TL;DR</h2>") == 0  # the box replaces the heading


def test_insights_are_ordered_by_the_relevance_on_their_cards_not_the_judge_alone(tmp_path):
    sessions = session_factory(get_engine(tmp_path / "order.db"))
    with sessions() as session:
        source = Source(name="Blog", url="https://x.test/feed", official=True, lab=Lab(slug="x", name="X"))
        session.add(source)
        session.commit()
        for text, value, jev in (("Judge five, Jev doubts", 5, 0.2), ("Judge four, Jev sure", 4, 0.95)):
            slug = text.split(",")[0].lower().replace(" ", "-")
            add_insight(session, source, slug, text, research=value)
            session.flush()
            session.query(Score).filter_by(reason=f"reason research {slug}").update({"jev": jev})
        session.commit()
    html = TestClient(create_app(sessions)).get("/insights?audience=research").text
    # (0.75 + 0.95) / 2 = 0.85 beats (1.00 + 0.20) / 2 = 0.60
    assert html.index("Judge four, Jev sure") < html.index("Judge five, Jev doubts")


def test_a_material_alert_tops_the_board_and_links_to_why_the_insight_was_flagged(tmp_path):
    sessions = session_factory(get_engine(tmp_path / "material.db"))
    with sessions() as session:
        source = Source(name="Blog", url="https://x.test/feed", official=True, lab=Lab(slug="x", name="Anthropic"))
        session.add(source)
        session.commit()
        add_insight(session, source, "s1", "Anthropic ships a model.", ai_team=5)
        session.flush()
        insight = session.query(Insight).one()
        session.add(
            Alert(
                audience="ai_team",
                insight_id=insight.id,
                text="Anthropic: Anthropic ships a model.\n- Anthropic: Post s1 (https://x.test/s1)",
            )
        )
        session.commit()
        insight_id = insight.id
    html = TestClient(create_app(sessions)).get("/?audience=ai_team").text
    assert "MATERIAL" in html and "Anthropic: Anthropic ships a model." in html
    assert f'href="/insights?audience=ai_team#insight-{insight_id}"' in html
    assert '<a href="https://x.test/s1">Post s1</a>' in html
    page = TestClient(create_app(sessions)).get("/insights?audience=ai_team").text
    assert f'id="insight-{insight_id}"' in page
