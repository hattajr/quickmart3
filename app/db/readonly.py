"""Query a QuickMart SQLite database read-only, for scripts and agents.

Usage: uv run python -m app.db.readonly --db data/quickmart.sqlite3 "SELECT id, name, price FROM products LIMIT 5"

SQLite has no users or GRANT, so the read-only "user" is the connection: the file is opened
with mode=ro, and an authorizer lets through only reads and schema pragmas. Prints one JSON
object per row on stdout; errors and the truncation warning go to stderr.
"""

import argparse
import json
import logging
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ROWS_MAX_DEFAULT = 1000
ROWS_MAX_LIMIT = 100_000
TIME_LIMIT_S_DEFAULT = 30.0
TIME_LIMIT_S_LIMIT = 600.0
BUSY_TIMEOUT_MS = 5000
# SQLite calls the progress handler every this many VM instructions; small enough to stop on time.
PROGRESS_INSTRUCTIONS = 10_000

_READ_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
# Schema lookups an agent needs to find its way; each one only reads.
_READ_PRAGMAS = frozenset(
    {"table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo", "foreign_key_list"}
)


@dataclass
class QueryResult:
    """Column names and rows of one query; truncated when more rows matched than were kept."""

    columns: list[str]
    rows: list[tuple[object, ...]]
    truncated: bool


def _authorize(action: int, arg1: str | None, arg2: str | None, db_name: str | None, trigger: str | None) -> int:
    """Allow reads and schema pragmas; deny writes, DDL, ATTACH, transactions and pragma changes."""
    if action in _READ_ACTIONS:
        return sqlite3.SQLITE_OK
    # A pragma with a value (arg2) sets something; table_info(products) passes its table as arg2 too.
    if action == sqlite3.SQLITE_PRAGMA and arg1 is not None and arg1.lower() in _READ_PRAGMAS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite file so no statement on the connection can change it."""
    if not db_path.is_file():
        raise FileNotFoundError(f"no database at {db_path}")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
    conn.set_authorizer(_authorize)
    return conn


def run_query(conn: sqlite3.Connection, sql: str, rows_max: int, time_limit_s: float) -> QueryResult:
    """Run one statement and keep at most rows_max rows; raise TimeoutError past time_limit_s."""
    if not 1 <= rows_max <= ROWS_MAX_LIMIT:
        raise ValueError(f"rows_max must be 1..{ROWS_MAX_LIMIT}, got {rows_max}")
    if not 0 < time_limit_s <= TIME_LIMIT_S_LIMIT:
        raise ValueError(f"time_limit_s must be above 0 and at most {TIME_LIMIT_S_LIMIT}, got {time_limit_s}")
    deadline_s = time.monotonic() + time_limit_s

    def past_deadline() -> int:
        return 1 if time.monotonic() > deadline_s else 0

    conn.set_progress_handler(past_deadline, PROGRESS_INSTRUCTIONS)
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchmany(rows_max + 1)
        columns = [d[0] for d in cursor.description or ()]
        cursor.close()
    except sqlite3.OperationalError as e:
        if time.monotonic() > deadline_s:
            raise TimeoutError(f"query ran over {time_limit_s} s") from e
        raise
    finally:
        conn.set_progress_handler(None, 0)
    return QueryResult(columns=columns, rows=rows[:rows_max], truncated=len(rows) > rows_max)


def _json_value(value: object) -> object:
    """Return value as JSON can hold it; a BLOB (photos) becomes its size."""
    if isinstance(value, bytes):
        return f"<blob {len(value)} bytes>"
    return value


def json_lines(result: QueryResult) -> list[str]:
    """Return one JSON object per row, keyed by column name."""
    if len(set(result.columns)) != len(result.columns):
        raise ValueError(f"duplicate column names in {result.columns}; give each one its own name with AS")
    return [
        json.dumps({c: _json_value(v) for c, v in zip(result.columns, row, strict=True)}, ensure_ascii=False)
        for row in result.rows
    ]


def main() -> int:
    """Read the command line, run the query read-only and print its rows."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sql", help="one SQL statement that only reads (SELECT, WITH, PRAGMA table_info(...))")
    parser.add_argument("--db", type=Path, required=True, help="SQLite database to read, e.g. data/quickmart.sqlite3")
    parser.add_argument(
        "--rows-max", type=int, default=ROWS_MAX_DEFAULT, help=f"rows to print at most (default {ROWS_MAX_DEFAULT})"
    )
    parser.add_argument(
        "--time-limit-s",
        type=float,
        default=TIME_LIMIT_S_DEFAULT,
        help=f"seconds before the query is stopped (default {TIME_LIMIT_S_DEFAULT:g})",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    if not args.sql.strip():
        parser.error("the SQL statement is empty")
    try:
        conn = connect_readonly(args.db)
    except FileNotFoundError as e:
        parser.error(str(e))
    try:
        result = run_query(conn, args.sql, args.rows_max, args.time_limit_s)
        lines = json_lines(result)
    except sqlite3.Error as e:
        if "not authorized" in str(e):
            logger.error("refused: this connection is read-only (SELECT, WITH and schema pragmas only): %s", e)
        else:
            logger.error("query failed: %s", e)
        return 1
    except (TimeoutError, ValueError) as e:
        logger.error("query failed: %s", e)
        return 1
    finally:
        conn.close()
    sys.stdout.write("".join(line + "\n" for line in lines))
    if result.truncated:
        logger.warning("stopped at %d rows; add a LIMIT or raise --rows-max", args.rows_max)
    return 0


if __name__ == "__main__":
    sys.exit(main())
