"""The database: additive migrations."""

import sqlite3

from frontier_intl.db import get_engine


def test_columns_added_to_a_model_are_added_to_an_old_database(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as connection:  # a documents table from before kind/summary existed
        connection.execute(
            "CREATE TABLE documents (id INTEGER PRIMARY KEY, source_id INTEGER, url VARCHAR(1024) UNIQUE,"
            " title TEXT, published_at DATETIME, text TEXT, extracted_at DATETIME)"
        )
        connection.execute(
            "INSERT INTO documents (source_id, url, title, published_at, text) VALUES (1, 'u', 't', '2026-01-01', 'x')"
        )

    get_engine(path)
    get_engine(path)  # a second start changes nothing

    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)")}
        kind = connection.execute("SELECT kind FROM documents").fetchone()[0]
    assert {"kind", "content_hash", "summary", "raw_page_id"} <= columns
    assert kind == "article"
