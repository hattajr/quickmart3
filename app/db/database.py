"""
Database connection and transaction management (SQLite).
"""

import sqlite3
from pathlib import Path
from typing import Generator

from loguru import logger

from app.config import SQLITE_DIR, SQLITE_PATH


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    """Apply required SQLite runtime settings on every new connection."""
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    # FULL favors durability over write throughput so committed sales survive
    # abrupt host/container restarts more reliably.
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")


def init_db() -> None:
    """Apply the schema on every startup.

    All DDL uses IF NOT EXISTS and seed rows use INSERT OR IGNORE, so this is
    idempotent: new databases are fully initialised, existing ones receive any
    new tables, triggers, or seed rows added since they were last created.
    """
    Path(SQLITE_DIR).mkdir(parents=True, exist_ok=True)
    schema_path = Path(__file__).parent / "schema.sql"
    conn = sqlite3.connect(SQLITE_PATH)
    try:
        _apply_pragmas(conn)
        conn.executescript(schema_path.read_text())
        logger.info("Schema applied successfully")
    finally:
        conn.close()


def get_db() -> Generator[sqlite3.Connection, None, None]:
    """Yield a SQLite connection with all required PRAGMAs applied."""
    conn = sqlite3.connect(SQLITE_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        _apply_pragmas(conn)
        yield conn
    except sqlite3.Error as e:
        logger.error(f"Database error: {e}")
        raise
    finally:
        conn.close()


def insert_transaction(
    session_id: str,
    item_id: int,
    item_name: str,
    price_at_purchase: float,
    quantity: int,
    total_price: float,
) -> None:
    """Insert a single sold item transaction."""
    for conn in get_db():
        conn.execute(
            """
            INSERT INTO sold_items
            (session_id, item_id, item_name, price_at_purchase, quantity, total_price)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, item_id, item_name, price_at_purchase, quantity, total_price),
        )
        conn.commit()
        logger.debug(f"Inserted transaction for item {item_name} (ID: {item_id})")


QTY_MIN = 1
QTY_MAX = 10_000


def _quantities_by_product_id(items: list[dict]) -> dict[int, int]:
    """Validate the client cart and keep only product id and quantity.

    Name and price are never read from the client. Lines that share a product
    id are merged so each product is priced and recorded once.
    """
    qty_by_id: dict[int, int] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"Cart item must be an object, got {type(item).__name__}")
        product_id = item.get("id")
        qty = item.get("qty")
        # type() is int, not isinstance: JSON true must not pass as 1.
        if type(product_id) is not int:
            raise ValueError(f"Invalid product id in cart item: {product_id!r}")
        if type(qty) is not int or not QTY_MIN <= qty <= QTY_MAX:
            raise ValueError(f"Quantity for product {product_id} must be an int in {QTY_MIN}..{QTY_MAX}: {qty!r}")
        merged_qty = qty_by_id.get(product_id, 0) + qty
        if merged_qty > QTY_MAX:
            raise ValueError(f"Merged quantity for product {product_id} exceeds {QTY_MAX}: {merged_qty}")
        qty_by_id[product_id] = merged_qty
    return qty_by_id


def insert_transactions_batch(session_id: str, items: list[dict]) -> list[dict]:
    """Record a cart in one transaction, priced from the products table.

    Only id and qty are taken from the client; name and price come from the
    database, so a forged or stale browser price never reaches sold_items.
    The read and the inserts share one write transaction. Bad input or an
    unknown product id raises ValueError before anything is written.

    Returns the priced lines: [{id, name, price, qty, total}].
    """
    if not items:
        return []

    qty_by_id = _quantities_by_product_id(items)
    product_ids = sorted(qty_by_id)

    priced_items: list[dict] = []
    for conn in get_db():
        # IMMEDIATE takes the write lock before the price read, so no other
        # writer can change a price between the read and the insert.
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" * len(product_ids))
        rows = conn.execute(
            f"SELECT id, name, price FROM products WHERE id IN ({placeholders})",
            product_ids,
        ).fetchall()
        row_by_id = {row["id"]: row for row in rows}
        missing_ids = [product_id for product_id in product_ids if product_id not in row_by_id]
        if missing_ids:
            conn.rollback()
            raise ValueError(f"Cart references unknown product ids: {missing_ids}")

        for product_id in product_ids:
            row = row_by_id[product_id]
            qty = qty_by_id[product_id]
            priced_items.append(
                {"id": product_id, "name": row["name"], "price": row["price"], "qty": qty, "total": row["price"] * qty}
            )
        conn.executemany(
            """
            INSERT INTO sold_items
            (session_id, item_id, item_name, price_at_purchase, quantity, total_price)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [(session_id, i["id"], i["name"], i["price"], i["qty"], i["total"]) for i in priced_items],
        )
        conn.commit()
        logger.debug(f"Batch inserted {len(priced_items)} transactions for session {session_id}")
    return priced_items


def insert_sold_session(
    session_id: str,
    ip_address: str | None,
    user_agent: str,
    device_type: str,
    browser: str,
    os: str,
    country: str | None,
) -> None:
    """Insert a sold session record, ignoring duplicates."""
    for conn in get_db():
        conn.execute(
            """
            INSERT OR IGNORE INTO sold_sessions
            (session_id, ip_address, user_agent, device_type, browser, os, country)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, ip_address, user_agent, device_type, browser, os, country),
        )
        conn.commit()
        logger.debug(f"Logged sold session {session_id}")
