"""Tests for the read-only query connection that scripts and agents use."""

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import readonly  # noqa: E402


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "shop.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.executescript(
        """
        CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL, price INTEGER NOT NULL, photo BLOB);
        INSERT INTO products (name, price, photo) VALUES ('Indomie', 1200, x'FFD8FF'), ('Teh botol', 1800, NULL),
            ('Kecap', 3500, NULL);
        """
    )
    conn.commit()
    conn.close()
    return path


def product_count(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    finally:
        conn.close()


def test_reads_rows_by_column(db_path: Path) -> None:
    conn = readonly.connect_readonly(db_path)
    try:
        result = readonly.run_query(conn, "SELECT name, price FROM products ORDER BY id", 1000, 5.0)
    finally:
        conn.close()
    assert result.columns == ["name", "price"]
    assert result.rows == [("Indomie", 1200), ("Teh botol", 1800), ("Kecap", 3500)]
    assert result.truncated is False


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO products (name, price) VALUES ('x', 1)",
        "UPDATE products SET price = 0",
        "DELETE FROM products",
        "CREATE TABLE t (a)",
        "DROP TABLE products",
        "ALTER TABLE products ADD COLUMN c",
        "CREATE TEMP TABLE t (a)",
        "ATTACH DATABASE ':memory:' AS other",
        "BEGIN IMMEDIATE",
        "VACUUM",
        "PRAGMA journal_mode = DELETE",
        "PRAGMA query_only = 0",
        "PRAGMA user_version = 7",
    ],
)
def test_every_write_is_refused_and_the_file_is_unchanged(db_path: Path, sql: str) -> None:
    conn = readonly.connect_readonly(db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            readonly.run_query(conn, sql, 1000, 5.0)
    finally:
        conn.close()
    assert product_count(db_path) == 3


def test_schema_can_be_looked_up(db_path: Path) -> None:
    conn = readonly.connect_readonly(db_path)
    try:
        pragma = readonly.run_query(conn, "PRAGMA table_info(products)", 1000, 5.0)
        table_fn = readonly.run_query(conn, "SELECT name FROM pragma_table_info('products')", 1000, 5.0)
        schema = readonly.run_query(conn, "SELECT name FROM sqlite_schema WHERE type = 'table'", 1000, 5.0)
    finally:
        conn.close()
    assert [row[1] for row in pragma.rows] == ["id", "name", "price", "photo"]
    assert [row[0] for row in table_fn.rows] == ["id", "name", "price", "photo"]
    assert schema.rows == [("products",)]


def test_sees_only_committed_rows_while_the_app_writes(db_path: Path) -> None:
    writer = sqlite3.connect(db_path)
    reader = readonly.connect_readonly(db_path)
    try:
        writer.execute("INSERT INTO products (name, price) VALUES ('Sambal', 2500)")
        during = readonly.run_query(reader, "SELECT COUNT(*) FROM products", 1, 5.0)
        writer.commit()
        after = readonly.run_query(reader, "SELECT COUNT(*) FROM products", 1, 5.0)
    finally:
        reader.close()
        writer.close()
    assert during.rows == [(3,)]
    assert after.rows == [(4,)]


def test_rows_max_keeps_the_first_rows_and_says_so(db_path: Path) -> None:
    conn = readonly.connect_readonly(db_path)
    try:
        cut = readonly.run_query(conn, "SELECT id FROM products ORDER BY id", 2, 5.0)
        exact = readonly.run_query(conn, "SELECT id FROM products ORDER BY id", 3, 5.0)
    finally:
        conn.close()
    assert cut.rows == [(1,), (2,)]
    assert cut.truncated is True
    assert exact.truncated is False


@pytest.mark.parametrize(
    ("rows_max", "time_limit_s"),
    [(0, 5.0), (readonly.ROWS_MAX_LIMIT + 1, 5.0), (10, 0.0), (10, readonly.TIME_LIMIT_S_LIMIT + 1)],
)
def test_limits_out_of_range_are_rejected(db_path: Path, rows_max: int, time_limit_s: float) -> None:
    conn = readonly.connect_readonly(db_path)
    try:
        with pytest.raises(ValueError):
            readonly.run_query(conn, "SELECT 1", rows_max, time_limit_s)
    finally:
        conn.close()


def test_a_runaway_query_stops_at_the_time_limit(db_path: Path) -> None:
    endless = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n"
    conn = readonly.connect_readonly(db_path)
    started_s = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            readonly.run_query(conn, endless, 1, 0.2)
        assert readonly.run_query(conn, "SELECT 1", 1, 5.0).rows == [(1,)]
    finally:
        conn.close()
    assert time.monotonic() - started_s < 5.0


def test_a_missing_file_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "nothing.sqlite3"
    with pytest.raises(FileNotFoundError):
        readonly.connect_readonly(path)
    assert not path.exists()


def test_json_lines_show_blobs_as_their_size_and_refuse_duplicate_names() -> None:
    result = readonly.QueryResult(
        columns=["name", "photo"], rows=[("Indomie", b"\xff\xd8\xff"), ("Kecap", None)], truncated=False
    )
    assert [json.loads(line) for line in readonly.json_lines(result)] == [
        {"name": "Indomie", "photo": "<blob 3 bytes>"},
        {"name": "Kecap", "photo": None},
    ]
    with pytest.raises(ValueError):
        readonly.json_lines(readonly.QueryResult(columns=["id", "id"], rows=[(1, 2)], truncated=False))


def test_main_prints_rows_and_fails_on_a_write(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["readonly", "--db", str(db_path), "SELECT name FROM products ORDER BY id LIMIT 1"]
    )
    assert readonly.main() == 0
    assert capsys.readouterr().out == '{"name": "Indomie"}\n'

    monkeypatch.setattr(sys, "argv", ["readonly", "--db", str(db_path), "DELETE FROM products"])
    assert readonly.main() == 1
    assert capsys.readouterr().out == ""
    assert product_count(db_path) == 3
