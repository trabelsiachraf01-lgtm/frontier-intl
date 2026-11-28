"""The calibration app: label a sample of insights by hand, blind to every model's score."""

from collections.abc import Iterator
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, sessionmaker

from frontier_intl.audiences import AUDIENCES, Audience
from frontier_intl.db import get_engine, session_factory
from frontier_intl.prompts import load_prompt

from .labels import SCALE, counts, ensure_sample, label_at, next_unlabelled, save_label, spread

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["day"] = lambda value: value.strftime("%Y-%m-%d")


def audience_from(audience: str = "ai_team") -> Audience:
    if audience not in AUDIENCES:
        raise HTTPException(status_code=404, detail="Unknown audience")
    return AUDIENCES[audience]


def create_app(sessions: sessionmaker[Session] | None = None) -> FastAPI:
    app = FastAPI(title="Frontier Intel calibration")
    sessions = sessions or session_factory(get_engine())
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def get_session() -> Iterator[Session]:
        with sessions() as session:
            yield session

    def page(request: Request, name: str, audience: Audience, **context) -> HTMLResponse:
        context |= {"audience": audience, "audiences": AUDIENCES.values(), "scale": SCALE}
        return templates.TemplateResponse(request, name, context)

    def go(session: Session, audience: Audience, after: int = 0) -> RedirectResponse:
        position = next_unlabelled(session, audience.key, after)
        target = f"/{position}" if position else "/done"
        return RedirectResponse(f"{target}?audience={audience.key}", status_code=303)

    @app.get("/")
    def start(audience: Audience = Depends(audience_from), session: Session = Depends(get_session)):
        ensure_sample(session, audience.key)
        return go(session, audience)

    @app.get("/done", response_class=HTMLResponse)
    def done(request: Request, audience: Audience = Depends(audience_from), session: Session = Depends(get_session)):
        labelled, total = counts(session, audience.key)
        return page(
            request, "done.html", audience, labelled=labelled, total=total, spread=spread(session, audience.key)
        )

    @app.get("/{position}", response_class=HTMLResponse)
    def card(
        request: Request,
        position: int,
        audience: Audience = Depends(audience_from),
        session: Session = Depends(get_session),
    ):
        ensure_sample(session, audience.key)
        label = label_at(session, audience.key, position)
        if label is None:
            raise HTTPException(status_code=404, detail="No such item")
        labelled, total = counts(session, audience.key)
        return page(
            request,
            "card.html",
            audience,
            label=label,
            insight=label.insight,
            position=position,
            total=total,
            labelled=labelled,
            reader=load_prompt(audience.context_prompt).text,
        )

    @app.post("/{position}")
    def save(
        position: int,
        value: int = Query(...),  # in the URL, so the page needs no form parsing
        audience: Audience = Depends(audience_from),
        session: Session = Depends(get_session),
    ):
        if not save_label(session, audience.key, position, value):
            raise HTTPException(status_code=422, detail="Not a label")
        return go(session, audience, after=position)

    return app
