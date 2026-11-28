"""Browse the database: read-only views, then Datasette.

    uv run python -m tools.explore               refresh the views and open Datasette
    uv run python -m tools.explore --views-only  refresh the views for another SQLite UI

Each view joins what a person wants to see side by side (an insight with its lab, source, both
scores and the judge's reasons) so exploring needs no SQL. Nothing in the product reads them, so
they are made here, on demand, rather than on every start of the app.
"""

import argparse
import os

from dotenv import load_dotenv
from sqlalchemy import Engine

from frontier_intl.config import ROOT, db_path
from frontier_intl.db import get_engine

from .calibration.labels import Label  # noqa: F401  registers the labels table that v_labels reads

VIEWS = {
    "v_sources": """
        SELECT l.name AS lab, l.type, s.name AS source, s.official,
               COUNT(d.id) AS documents,
               date(MAX(d.published_at)) AS newest,
               s.last_checked_at, s.last_error
        FROM sources s
        JOIN labs l ON l.id = s.lab_id
        LEFT JOIN documents d ON d.source_id = s.id
        GROUP BY s.id
        ORDER BY documents DESC""",
    "v_documents": """
        SELECT d.id, date(d.published_at) AS published, l.name AS lab, s.name AS source,
               d.kind, d.title, length(d.text) AS chars,
               d.summary IS NOT NULL AS summarized,
               (SELECT COUNT(*) FROM insights i WHERE i.document_id = d.id) AS insights,
               d.extracted_at IS NOT NULL AS extracted,
               d.summary, d.url
        FROM documents d
        JOIN sources s ON s.id = d.source_id
        JOIN labs l ON l.id = s.lab_id
        ORDER BY d.published_at DESC""",
    "v_insights": """
        SELECT i.id, date(d.published_at) AS published, l.name AS lab, l.type, s.name AS source, d.kind,
               ai.value AS ai_team, ai.jev AS ai_team_jev, ai.jev_detail AS ai_team_jev_detail,
               i.text AS insight, i.quote, i.quote_verified,
               ai.reason AS ai_team_reason,
               d.title, d.url
        FROM insights i
        JOIN documents d ON d.id = i.document_id
        JOIN sources s ON s.id = d.source_id
        JOIN labs l ON l.id = s.lab_id
        LEFT JOIN scores ai ON ai.insight_id = i.id AND ai.metric = 'ai_team'
        ORDER BY d.published_at DESC, i.id""",
    "v_tool_calls": """
        SELECT t.created_at, l.name AS lab, d.kind, d.title, t.tool, t.arguments,
               t.output_chars, t.error, d.url
        FROM tool_calls t
        JOIN documents d ON d.id = t.document_id
        JOIN sources s ON s.id = d.source_id
        JOIN labs l ON l.id = s.lab_id
        ORDER BY t.id DESC""",
    "v_runs": """
        SELECT r.id, r.job, r.started_at, r.finished_at,
               ROUND((julianday(r.finished_at) - julianday(r.started_at)) * 1440, 1) AS minutes,
               COUNT(c.id) AS llm_calls, ROUND(COALESCE(SUM(c.cost_usd), 0), 4) AS usd, r.error
        FROM runs r
        LEFT JOIN llm_calls c ON c.run_id = r.id
        GROUP BY r.id
        ORDER BY r.id DESC""",
    "v_labels": """
        SELECT lb.audience, lb.position, lb.value AS human, lb.labelled_at,
               s.value AS judge, s.jev, i.text AS insight, l.name AS lab, d.title, d.url
        FROM labels lb
        JOIN insights i ON i.id = lb.insight_id
        JOIN documents d ON d.id = i.document_id
        JOIN sources so ON so.id = d.source_id
        JOIN labs l ON l.id = so.lab_id
        LEFT JOIN scores s ON s.insight_id = lb.insight_id AND s.metric = lb.audience
        ORDER BY lb.audience, lb.position""",
    "v_costs": """
        SELECT date(created_at) AS day, prompt, model, COUNT(*) AS calls,
               SUM(input_tokens) AS tokens_in, SUM(cached_tokens) AS cached,
               SUM(output_tokens) AS tokens_out, ROUND(SUM(cost_usd), 4) AS usd
        FROM llm_calls
        GROUP BY day, prompt, model
        ORDER BY day DESC, usd DESC""",
    "v_digests": """
        SELECT r.id, r.audience, r.created_at,
               (SELECT COUNT(*) FROM report_citations c WHERE c.report_id = r.id) AS sources,
               a.created_at AS alerted_at, r.markdown
        FROM reports r
        LEFT JOIN alerts a ON a.report_id = r.id
        ORDER BY r.created_at DESC""",
}


def create_views(engine: Engine) -> None:
    """Make the views match VIEWS. A view that already matches is left alone, so refreshing
    while a job is writing needs no write lock."""
    with engine.begin() as connection:
        rows = connection.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type = 'view'")
        existing = {name: sql for name, sql in rows}
        for name, query in VIEWS.items():
            wanted = f"CREATE VIEW {name} AS {query}"
            if existing.get(name) == wanted:
                continue
            connection.exec_driver_sql(f"DROP VIEW IF EXISTS {name}")
            connection.exec_driver_sql(wanted.replace("CREATE VIEW", "CREATE VIEW IF NOT EXISTS", 1))


def main() -> None:
    load_dotenv(ROOT / ".env")  # for FRONTIER_DB
    parser = argparse.ArgumentParser(prog="python -m tools.explore")
    parser.add_argument("--views-only", action="store_true", help="refresh the views and stop")
    args = parser.parse_args()
    create_views(get_engine())
    print(f"Views refreshed in {db_path()}: {', '.join(VIEWS)}")
    if not args.views_only:
        os.execvp("uvx", ["uvx", "datasette", str(db_path())])


if __name__ == "__main__":
    main()
