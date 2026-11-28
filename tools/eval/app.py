"""The grading page: score each digest on lead, usefulness and factuality, blind to the model."""

from collections.abc import Iterator
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from frontier_intl.audiences import AUDIENCES
from frontier_intl.db import get_engine, session_factory

from .judge import HUMAN, RUBRIC, DigestScore, eval_digests, save_grade

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["markdown"] = lambda text: Markup(MarkdownIt("commonmark", {"html": False}).render(text))


def create_app(sessions: sessionmaker[Session] | None = None) -> FastAPI:
    app = FastAPI(title="Frontier Intel digest grading")
    sessions = sessions or session_factory(get_engine())
    app.mount("/static", StaticFiles(directory=HERE.parent / "calibration" / "static"), name="static")

    def get_session() -> Iterator[Session]:
        with sessions() as session:
            yield session

    def graded(session: Session, report_id: int) -> DigestScore | None:
        return session.get(DigestScore, (report_id, HUMAN))

    def is_done(score: DigestScore | None) -> bool:
        return score is not None and all(getattr(score, dimension) for dimension in RUBRIC)

    @app.get("/")
    def start(session: Session = Depends(get_session)):
        digests = eval_digests(session)
        todo = [index for index, report in enumerate(digests, 1) if not is_done(graded(session, report.id))]
        return RedirectResponse(f"/{todo[0] if todo else 1}", status_code=303)

    @app.get("/{position}", response_class=HTMLResponse)
    def page(request: Request, position: int, session: Session = Depends(get_session)):
        digests = eval_digests(session)
        if not 1 <= position <= len(digests):
            raise HTTPException(status_code=404, detail="No such digest")
        report = digests[position - 1]
        done = sum(is_done(graded(session, r.id)) for r in digests)
        return templates.TemplateResponse(
            request,
            "grade.html",
            {
                "report": report,
                "reader": AUDIENCES[report.audience].title,
                "score": graded(session, report.id),
                "rubric": RUBRIC,
                "position": position,
                "total": len(digests),
                "done": done,
            },
        )

    @app.post("/{position}")
    def grade(
        position: int,
        dimension: str = Query(...),
        value: int = Query(..., ge=1, le=5),
        session: Session = Depends(get_session),
    ):
        digests = eval_digests(session)
        if not 1 <= position <= len(digests) or dimension not in RUBRIC:
            raise HTTPException(status_code=404, detail="No such digest or dimension")
        score = save_grade(session, digests[position - 1].id, dimension, value)
        complete = is_done(score) and position < len(digests)
        return RedirectResponse(f"/{position + 1 if complete else position}", status_code=303)

    return app
