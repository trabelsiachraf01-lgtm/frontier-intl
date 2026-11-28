"""The web app: server-rendered pages over the database. It only ever reads.

The one thing it remembers is, per browser, the last alert each audience has seen. That lives
in a cookie, so there are no accounts and nothing is written to the database.
"""

import re
from collections.abc import Iterator
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from sqlalchemy.orm import Session, sessionmaker

from ..audiences import AUDIENCES, Audience
from ..db import get_engine, session_factory
from ..models import Alert, Report
from ..pipeline.ranking import BARS, relevance
from ..pipeline.report import NOT_STORIES, split_digest
from ..pipeline.score import jev_facts
from . import queries

WEB_DIR = Path(__file__).parent
ONE_YEAR = 365 * 24 * 3600

# html=False turns any HTML in the text into plain text: digests derive from web content.
markdown = MarkdownIt("commonmark", {"html": False})

# The alert text is written by us as one "- Lab: Title (url)" line per new source.
ALERT_LINE = re.compile(r"^- (?P<lab>[^:]+): (?P<title>.+) \((?P<url>https?://[^)\s]+)\)$", re.MULTILINE)


def digest_summary(report: Report) -> dict:
    """What a digest card shows: its headline (or, for older digests, its lead item), and how many
    items and sources it has. Each quick hit counts as an item."""
    _, headline, _, rest = split_digest(report.markdown)
    titles = [t for t in re.findall(r"^## (.+)$", report.markdown, re.MULTILINE) if t not in NOT_STORIES]
    quick_hits = rest.split("## Quick hits", 1)[1].split("\n## ", 1)[0] if "## Quick hits" in rest else ""
    return {
        "title": headline or (titles[0] if titles else "Nothing cleared the bar"),
        "items": len(titles) + quick_hits.count("\n- "),
        "sources": len(report.citations),
    }


def alert_sources(alert: Alert) -> list[dict]:
    return [match.groupdict() for match in ALERT_LINE.finditer(alert.text)]


def seen_id(request: Request, audience: Audience) -> int:
    value = request.cookies.get(f"seen_{audience.key}", "")
    return int(value) if value.isdigit() else 0


def remember_seen(response: Response, audience: Audience, alert_id: int) -> None:
    response.set_cookie(f"seen_{audience.key}", str(alert_id), max_age=ONE_YEAR, httponly=True, samesite="lax")


templates = Jinja2Templates(directory=WEB_DIR / "templates")
templates.env.filters["markdown"] = lambda text: Markup(markdown.render(text))
templates.env.filters["markdown_inline"] = lambda text: Markup(markdown.renderInline(text))
templates.env.globals["split"] = split_digest
templates.env.filters["day"] = lambda value: value.strftime("%Y-%m-%d")
templates.env.filters["stamp"] = lambda value: value.strftime("%Y-%m-%d %H:%M UTC")
templates.env.globals["summary"] = digest_summary
templates.env.globals["alert_sources"] = alert_sources
templates.env.globals["jev_facts"] = jev_facts
templates.env.globals["relevance"] = lambda score: relevance(score.value, score.jev)


def audience_from(audience: str = "ai_team") -> Audience:
    if audience not in AUDIENCES:
        raise HTTPException(status_code=404, detail="Unknown audience")
    return AUDIENCES[audience]


def create_app(sessions: sessionmaker[Session] | None = None) -> FastAPI:
    app = FastAPI(title="Frontier Lab Intelligence")
    sessions = sessions or session_factory(get_engine())
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")

    def get_session() -> Iterator[Session]:
        with sessions() as session:
            yield session

    def page(
        request: Request,
        session: Session,
        name: str,
        audience: Audience,
        viewed: Alert | None = None,
        **context,
    ) -> HTMLResponse:
        """Render a page. `viewed` is an alert this very request is showing, so it counts as seen."""
        unseen = {}
        for each in AUDIENCES.values():
            seen = seen_id(request, each)
            if viewed is not None and each is audience:
                seen = max(seen, viewed.id)
            unseen[each.key] = queries.unseen_count(session, each, seen)
        context |= {"audience": audience, "audiences": AUDIENCES.values(), "unseen": unseen}
        response = templates.TemplateResponse(request, name, context)
        if viewed is not None and viewed.id > seen_id(request, audience):
            remember_seen(response, audience, viewed.id)
        return response

    @app.get("/", response_class=HTMLResponse)
    def home(
        request: Request,
        audience: Audience = Depends(audience_from),
        session: Session = Depends(get_session),
    ):
        reports = queries.digests(session, audience)
        return page(
            request,
            session,
            "digests.html",
            audience,
            rows=reports,
            alerts=queries.alerts_by_report(session, reports),
            new_alerts=queries.unseen_alerts(session, audience, seen_id(request, audience)),
        )

    @app.post("/alerts/seen")
    def mark_seen(audience: Audience = Depends(audience_from), session: Session = Depends(get_session)):
        response = RedirectResponse(f"/?audience={audience.key}", status_code=303)
        remember_seen(response, audience, queries.latest_alert_id(session, audience))
        return response

    @app.get("/digests/{report_id}", response_class=HTMLResponse)
    def digest(request: Request, report_id: int, session: Session = Depends(get_session)):
        report = queries.digest(session, report_id)
        if report is None:
            raise HTTPException(status_code=404, detail="No such digest")
        alert = queries.alert_for(session, report_id)
        return page(
            request,
            session,
            "digest.html",
            AUDIENCES[report.audience],
            viewed=alert,  # opening a digest reads its alert
            report=report,
            alert=alert,
        )

    @app.get("/insights", response_class=HTMLResponse)
    def insights(
        request: Request,
        min_score: int = Query(3, ge=1, le=5),
        lab: str = "",
        days: int = Query(30, ge=1, le=365),
        audience: Audience = Depends(audience_from),
        session: Session = Depends(get_session),
    ):
        return page(
            request,
            session,
            "insights.html",
            audience,
            rows=queries.insights(session, audience, min_score, lab, days),
            labs=queries.labs(session),
            min_score=min_score,
            lab=lab,
            days=days,
            bar=BARS[audience.key],
        )

    @app.get("/register", response_class=HTMLResponse)
    def register(
        request: Request,
        audience: Audience = Depends(audience_from),
        session: Session = Depends(get_session),
    ):
        return page(request, session, "register.html", audience, rows=queries.register(session))

    return app
