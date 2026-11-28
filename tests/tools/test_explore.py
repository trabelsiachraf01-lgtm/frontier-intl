"""The browsing views made by tools/explore.py."""

from sqlalchemy import event

from frontier_intl.db import get_engine
from tools.explore import VIEWS, create_views


def test_every_browsing_view_runs():
    engine = get_engine(":memory:")
    create_views(engine)
    with engine.connect() as connection:
        for name in VIEWS:
            connection.exec_driver_sql(f"SELECT * FROM {name}").fetchall()


def test_the_product_makes_no_views():
    engine = get_engine(":memory:")
    with engine.connect() as connection:
        views = connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall()
    assert views == []


def test_views_are_left_alone_when_they_already_match(tmp_path):
    engine = get_engine(tmp_path / "views.db")
    create_views(engine)
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cur, statement, *rest: statements.append(statement))

    create_views(engine)  # a refresh while a job writes must not need a write lock

    assert not [s for s in statements if s.lstrip().upper().startswith(("DROP", "CREATE"))]


def test_a_view_that_changed_is_rewritten(tmp_path):
    engine = get_engine(tmp_path / "views.db")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE VIEW v_costs AS SELECT 1 AS stale")

    create_views(engine)

    with engine.connect() as connection:
        columns = [column[0] for column in connection.exec_driver_sql("SELECT * FROM v_costs").cursor.description]
    assert "usd" in columns
