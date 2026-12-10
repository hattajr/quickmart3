"""Critical integration tests for the SQLite-backed app."""

import importlib
import os
import sqlite3
import sys
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MODULE_NAMES = [
    "app.config",
    "app.db.database",
    "app.utils",
    "app.utils.product_cache",
    "app.routes.admin_common",
    "app.routes.admin",
    "app.routes.admin_invoices",
    "app.routes.admin_customers",
    "app.routes.products",
    "app.routes.main",
]


@dataclass
class AppHarness:
    """Loaded modules, test app, and isolated SQLite path."""

    client: TestClient
    database: Any
    product_cache: Any
    sqlite_path: Path


def _reload_modules() -> dict[str, Any]:
    """Reload app modules after environment changes."""
    loaded: dict[str, Any] = {}
    for module_name in MODULE_NAMES:
        module = importlib.import_module(module_name)
        loaded[module_name] = importlib.reload(module)
    return loaded


def _build_test_app(secret_key: str, modules: dict[str, Any]) -> FastAPI:
    """Construct a minimal integration app using the project routers."""
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key=secret_key)
    app.mount("/static", StaticFiles(directory=str(REPO_ROOT / "app/static")), name="static")
    app.include_router(modules["app.routes.main"].router)
    app.include_router(modules["app.routes.products"].router)
    app.include_router(modules["app.routes.admin"].router)
    app.include_router(modules["app.routes.admin_invoices"].router)
    app.include_router(modules["app.routes.admin_customers"].router)
    return app


def _seed_product(
    sqlite_path: Path,
    product_id: int,
    name: str,
    keyword: str,
    *,
    barcode: str | None = None,
    created_at: str = "2000-01-01 00:00:00",
    updated_at: str = "2000-01-01 00:00:00",
    image_url: str | None = None,
) -> None:
    """Insert a product row directly into the isolated test database."""
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute(
            """
            INSERT INTO products (
                id, barcode, name, brand, price, unit, stock, description,
                category_id, keyword, image_url, created_at, updated_at,
                purchase_price, latest_price
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                product_id,
                barcode or f"{product_id:04d}",
                name,
                "Test Brand",
                100,
                "pcs",
                10,
                f"Description for {name}",
                None,
                keyword,
                image_url,
                created_at,
                updated_at,
                80,
                100,
            ),
        )
        conn.commit()


def _query_one(sqlite_path: Path, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Row:
    """Execute a query and return one row."""
    with sqlite3.connect(sqlite_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
        assert row is not None
        return row


def _query_value(sqlite_path: Path, sql: str, params: tuple[object, ...] = ()) -> Any:
    """Execute a scalar query and return the first column."""
    return _query_one(sqlite_path, sql, params)[0]


@pytest.fixture()
def harness(tmp_path: Path) -> Iterator[AppHarness]:
    """Provide an isolated SQLite-backed test app."""
    sqlite_dir = tmp_path / "data"
    sqlite_dir.mkdir()
    sqlite_path = sqlite_dir / "quickmart.test.sqlite3"

    env_keys = ["SQLITE_DIR", "SQLITE_PATH", "SESSION_SECRET_KEY", "ADMIN_PASSWORD"]
    original_env = {key: os.environ.get(key) for key in env_keys}

    os.environ["SQLITE_DIR"] = str(sqlite_dir)
    os.environ["SQLITE_PATH"] = str(sqlite_path)
    os.environ["SESSION_SECRET_KEY"] = "t" * 32
    os.environ["ADMIN_PASSWORD"] = "test-admin-password"

    modules = _reload_modules()
    database = modules["app.db.database"]
    database.init_db()
    app = _build_test_app(modules["app.config"].SESSION_SECRET_KEY, modules)
    client = TestClient(app)

    try:
        yield AppHarness(
            client=client,
            database=database,
            product_cache=modules["app.utils.product_cache"].product_cache,
            sqlite_path=sqlite_path,
        )
    finally:
        client.close()
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_init_db_enables_pragmas_and_rejects_orphaned_sold_items(harness: AppHarness) -> None:
    """Cold start creates schema, enables WAL, and enforces foreign keys."""
    assert harness.sqlite_path.exists()

    for conn in harness.database.get_db():
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='products'").fetchone()[0]
            == "products"
        )
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO sold_items (
                    session_id, item_id, item_name, price_at_purchase, quantity, total_price
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("session-1", 9999, "Missing Product", 10.0, 1, 10.0),
            )


def test_root_page_renders_and_initializes_a_session(harness: AppHarness) -> None:
    """The public home page should render successfully and establish a session."""
    response = harness.client.get("/")

    assert response.status_code == 200
    assert "session=" in response.headers.get("set-cookie", "")


def test_admin_verify_search_and_duplicate_name_behaviour(harness: AppHarness) -> None:
    """Admin login, case-insensitive search, and duplicate-name handling should work."""
    _seed_product(harness.sqlite_path, 1, "MiXeD Tea", "beverage")

    verify_response = harness.client.post("/admin/verify", data={"password": "test-admin-password"})
    assert verify_response.status_code == 200
    assert "MiXeD Tea" in verify_response.text

    search_response = harness.client.get("/admin/products/rows", params={"q": "mixed"})
    assert search_response.status_code == 200
    assert "MiXeD Tea" in search_response.text

    no_match = harness.client.get("/admin/products/rows", params={"q": "coffee"})
    assert "MiXeD Tea" not in no_match.text

    duplicate_response = harness.client.post(
        "/admin/products/add",
        data={
            "barcode": "0001",
            "name": "MiXeD Tea",
            "brand": "Brand",
            "price": 100,
            "unit": "pcs",
            "stock": 5,
            "description": "duplicate",
            "keyword": "tea",
            "image_url": "",
        },
    )
    assert duplicate_response.status_code == 200
    assert "A product with this name already exists." in duplicate_response.text
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM products") == 1


def test_admin_mutations_require_session_and_do_not_echo_password(harness: AppHarness) -> None:
    """Admin actions require the signed session created by login, not a form password."""
    _seed_product(harness.sqlite_path, 1, "Protected Milk", "dairy")

    unauthorized_response = harness.client.get(
        "/admin/products/rows", params={"password": "test-admin-password", "q": "milk"}
    )
    assert unauthorized_response.status_code == 401

    wrong_password = harness.client.post("/admin/verify", data={"password": "nope"})
    assert "That password is not right." in wrong_password.text

    login_response = harness.client.post("/admin/verify", data={"password": "test-admin-password"})
    assert login_response.status_code == 200
    assert 'name="password"' not in login_response.text

    authorized_response = harness.client.get("/admin/products/rows", params={"q": "milk"})
    assert authorized_response.status_code == 200
    assert "Protected Milk" in authorized_response.text


def test_admin_edit_delete_and_catalog_refresh(harness: AppHarness) -> None:
    """Admin edits should update timestamps and deletes should invalidate cached search data."""
    _seed_product(harness.sqlite_path, 1, "Old Milk", "dairy")
    login_response = harness.client.post("/admin/verify", data={"password": "test-admin-password"})
    assert login_response.status_code == 200

    harness.product_cache.refresh()
    assert harness.product_cache._invalidated is False

    edit_response = harness.client.post(
        "/admin/products/1/edit",
        data={
            "barcode": "0001",
            "name": "Updated Milk",
            "brand": "Brand",
            "price": 150,
            "unit": "pcs",
            "stock": 7,
            "description": "updated",
            "keyword": "fresh milk",
            "image_url": "",
        },
    )
    assert edit_response.status_code == 200
    assert 'id="product-1"' in edit_response.text
    assert "Saved Updated Milk" in edit_response.text

    updated_row = _query_one(
        harness.sqlite_path,
        "SELECT name, created_at, updated_at FROM products WHERE id = ?",
        (1,),
    )
    assert updated_row["name"] == "Updated Milk"
    assert updated_row["updated_at"] > updated_row["created_at"]

    delete_response = harness.client.delete("/admin/products/1")
    assert delete_response.status_code == 200
    assert 'hx-swap-oob="delete"' in delete_response.text
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM products") == 0
    assert harness.product_cache._invalidated is True

    catalog_response = harness.client.get("/catalog")
    assert catalog_response.status_code == 200


def test_search_results_preserve_rank_order_and_log_selection(harness: AppHarness) -> None:
    """Search output should follow fuzzy rank order and log product selections."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    _seed_product(harness.sqlite_path, 2, "Milk Chocolate", "sweet")
    _seed_product(harness.sqlite_path, 3, "Oat Drink", "milk alternative")

    catalog_response = harness.client.get("/catalog")
    assert catalog_response.status_code == 200
    assert "Fresh Milk" in catalog_response.text

    ranked_ids = harness.product_cache.fuzzy_search("milk")
    assert ranked_ids

    search_response = harness.client.get("/search", params={"q": "milk"})
    assert search_response.status_code == 200

    positions = [search_response.text.index(f"search-item-{product_id}") for product_id in ranked_ids]
    assert positions == sorted(positions)

    log_response = harness.client.post(
        "/api/log-search-selection",
        json={
            "product_id": ranked_ids[0],
            "product_name": "Fresh Milk",
            "search_query": "milk",
        },
    )
    assert log_response.status_code == 200
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM search_selections") == 1


def test_search_results_escape_product_names(harness: AppHarness) -> None:
    """Search HTML should escape product names before rendering them into the page."""
    _seed_product(harness.sqlite_path, 1, '<img src=x onerror="alert(1)">', "milk")

    search_response = harness.client.get("/search", params={"q": "milk"})

    assert search_response.status_code == 200
    assert '<img src=x onerror="alert(1)">' not in search_response.text
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in search_response.text


def test_product_cache_detects_direct_sqlite_edits_with_delimiter_ambiguous_text(harness: AppHarness) -> None:
    """Direct DB edits should invalidate the cache even when names reshuffle delimiter text."""
    _seed_product(harness.sqlite_path, 1, "a|2:b", "")
    _seed_product(harness.sqlite_path, 2, "c", "")

    harness.product_cache.refresh()
    assert harness.product_cache.is_stale() is False

    # Simulate sqlite-web edits that change searchable text without touching updated_at.
    # These two row sets serialize to the same naive "id:text|id:text" string, so a
    # delimiter-unsafe fingerprint will miss the change.
    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.execute("UPDATE products SET name = ?, keyword = ? WHERE id = ?", ("a", "", 1))
        conn.execute("UPDATE products SET name = ?, keyword = ? WHERE id = ?", ("b|2:c", "", 2))
        conn.commit()

    assert _query_value(harness.sqlite_path, "SELECT name FROM products WHERE id = ?", (1,)) == "a"
    assert _query_value(harness.sqlite_path, "SELECT name FROM products WHERE id = ?", (2,)) == "b|2:c"
    assert harness.product_cache.is_stale() is True


def test_search_fails_closed_when_sqlite_becomes_unreadable_after_cache_warmup(harness: AppHarness) -> None:
    """Search should return an empty result instead of a server error after DB loss."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")

    assert harness.product_cache.refresh() is True

    for suffix in ("", "-wal", "-shm"):
        db_path = Path(f"{harness.sqlite_path}{suffix}")
        if db_path.exists():
            db_path.unlink()

    with TestClient(harness.client.app, raise_server_exceptions=False) as no_raise_client:
        response = no_raise_client.get("/search", params={"q": "milk"})

    assert response.status_code == 200
    assert "No results found" in response.text


def test_checkout_and_feedback_persist_expected_rows(harness: AppHarness) -> None:
    """Checkout should batch sold items, dedupe sold sessions, and persist feedback."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    _seed_product(harness.sqlite_path, 2, "Bread", "bakery")

    payload = {
        "items": {
            "1": {"id": 1, "name": "Fresh Milk", "price": 12.5, "qty": 2},
            "2": {"id": 2, "name": "Bread", "price": 5.0, "qty": 1},
        }
    }

    first_checkout = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})
    second_checkout = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert first_checkout.status_code == 200
    assert second_checkout.status_code == 200
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 4
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_sessions") == 1

    feedback_response = harness.client.post("/feedback", data={"feedback_text": "Works well"})
    assert feedback_response.status_code == 200
    assert "Terima kasih" in feedback_response.text

    feedback_row = _query_one(
        harness.sqlite_path,
        "SELECT message, is_deleted FROM feedback_messages ORDER BY id DESC LIMIT 1",
    )
    assert feedback_row["message"] == "Works well"
    assert feedback_row["is_deleted"] == "N"


def test_checkout_records_database_name_and_price_not_the_browser_values(harness: AppHarness) -> None:
    """A forged price or name in the cart must never reach sold_items."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")

    payload = {"items": {"1": {"id": 1, "name": "Forged Name", "price": 1, "qty": 2}}}

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 200
    row = _query_one(
        harness.sqlite_path,
        "SELECT item_name, price_at_purchase, quantity, total_price FROM sold_items",
    )
    assert row["item_name"] == "Fresh Milk"
    assert row["price_at_purchase"] == 100
    assert row["quantity"] == 2
    assert row["total_price"] == 200


def test_checkout_response_lists_the_lines_it_charged(harness: AppHarness) -> None:
    """The browser corrects its cart from the priced lines in the response."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    _seed_product(harness.sqlite_path, 2, "Bread", "bakery")

    payload = {
        "items": {
            "1": {"id": 1, "name": "x", "price": 1, "qty": 2},
            "2": {"id": 2, "name": "y", "price": 1, "qty": 3},
        }
    }

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "items": [
            {"id": 1, "name": "Fresh Milk", "price": 100, "qty": 2, "total": 200},
            {"id": 2, "name": "Bread", "price": 100, "qty": 3, "total": 300},
        ],
        "total": 500,
    }


def test_checkout_with_an_empty_cart_succeeds_and_writes_nothing(harness: AppHarness) -> None:
    """An empty cart is a no-op that still answers 200 with an empty receipt."""
    response = harness.client.post("/finish", json={"items": {}}, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 200
    assert response.json() == {"ok": True, "items": [], "total": 0}
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0


@pytest.mark.parametrize("bad_qty", [0, -1, 1.5, 2.0, "2", True, None, 10001])
def test_checkout_rejects_invalid_quantities_without_writing(harness: AppHarness, bad_qty: object) -> None:
    """Quantities must be ints in 1..10000; one bad line rejects the whole cart."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    _seed_product(harness.sqlite_path, 2, "Bread", "bakery")
    payload = {
        "items": {
            "1": {"id": 1, "qty": 1},
            "2": {"id": 2, "qty": bad_qty},
        }
    }

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 400
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_sessions") == 0


@pytest.mark.parametrize("bad_id", ["1", 1.5, True, None])
def test_checkout_rejects_non_integer_product_ids_without_writing(harness: AppHarness, bad_id: object) -> None:
    """A product id that is not an int is rejected before any write."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")

    response = harness.client.post(
        "/finish",
        json={"items": {"1": {"id": bad_id, "qty": 1}}},
        headers={"user-agent": "pytest-agent"},
    )

    assert response.status_code == 400
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0


def test_checkout_with_one_unknown_product_writes_no_lines_at_all(harness: AppHarness) -> None:
    """A valid line next to an unknown product id must not be recorded either."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    payload = {"items": {"1": {"id": 1, "qty": 1}, "999": {"id": 999, "qty": 1}}}

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 400
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_sessions") == 0


def test_checkout_merges_lines_that_share_a_product_id(harness: AppHarness) -> None:
    """Two cart keys for one product become one priced line with summed quantity."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    payload = {"items": {"a": {"id": 1, "qty": 2}, "b": {"id": 1, "qty": 3}}}

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.json()["items"] == [{"id": 1, "name": "Fresh Milk", "price": 100, "qty": 5, "total": 500}]
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 1


def test_checkout_rejects_merged_quantity_over_the_limit(harness: AppHarness) -> None:
    """The quantity cap also applies to the sum of lines for one product."""
    _seed_product(harness.sqlite_path, 1, "Fresh Milk", "dairy")
    payload = {"items": {"a": {"id": 1, "qty": 10000}, "b": {"id": 1, "qty": 1}}}

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 400
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0


def test_checkout_rejects_carts_with_missing_products(harness: AppHarness) -> None:
    """Checkout should fail fast when the cart references a product that no longer exists."""
    payload = {
        "items": {
            "999": {"id": 999, "name": "Ghost Product", "price": 9.0, "qty": 1},
        }
    }

    response = harness.client.post("/finish", json=payload, headers={"user-agent": "pytest-agent"})

    assert response.status_code == 400
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_items") == 0
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM sold_sessions") == 0


def test_template_routes_do_not_emit_deprecation_warnings(harness: AppHarness) -> None:
    """Template-rendering routes should not rely on deprecated Starlette call signatures."""
    _seed_product(harness.sqlite_path, 1, "Warn Test Product", "warning")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        verify_response = harness.client.post("/admin/verify", data={"password": "test-admin-password"})
        catalog_response = harness.client.get("/catalog")

    assert verify_response.status_code == 200
    assert catalog_response.status_code == 200

    deprecations = [warning for warning in caught if issubclass(warning.category, DeprecationWarning)]
    assert not deprecations


def _jpeg_bytes() -> bytes:
    """Return a small real JPEG."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 60), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


def _store_invoice(sqlite_path: Path) -> int:
    """Store a one-line 하나피아 invoice for Hydro Coco and return its id."""
    from app.services.supplier_invoices.ledger import build_invoices, store_invoice
    from app.services.supplier_invoices.parse import Item, Page

    items = [Item("하이드로코코", "Hydro Coco 330ml", "24 EA", "1", 1, 37008, 37008, "", False)]
    page = Page(
        "a.jpg",
        "sha-a",
        0,
        _jpeg_bytes(),
        40,
        60,
        "{}",
        "하나피아",
        "거래명세표",
        "1",
        "2026-11-19",
        1,
        1,
        1,
        37008,
        items,
    )
    invoices, failures = build_invoices([page])
    assert failures == []
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        return store_invoice(conn, invoices[0], "opus")


def _login(harness: AppHarness) -> None:
    response = harness.client.post("/admin/verify", data={"password": "test-admin-password"})
    assert response.status_code == 200


def test_invoice_photos_are_queued_only_for_the_admin(harness: AppHarness) -> None:
    """Sending photos needs a login, accepts real images, and rejects other files."""
    photo = ("photos", ("page-1.jpg", _jpeg_bytes(), "image/jpeg"))
    assert harness.client.post("/admin/invoices/uploads", files=[photo]).status_code == 401

    _login(harness)
    response = harness.client.post("/admin/invoices/uploads", files=[photo, photo])
    assert response.status_code == 200
    assert "Waiting to be read" in response.text
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM supplier_invoice_upload_photos") == 2

    bad = harness.client.post("/admin/invoices/uploads", files=[("photos", ("x.jpg", b"not an image", "image/jpeg"))])
    assert bad.status_code == 400
    assert "not a photo" in bad.text

    page = harness.client.get("/admin/invoices")
    assert page.status_code == 200
    assert "Waiting to be read" in page.text


def test_upload_status_sends_the_page_to_the_invoice_when_read(harness: AppHarness) -> None:
    """A read upload's status call points the page at its invoice."""
    from app.services.supplier_invoices import uploads

    invoice_id = _store_invoice(harness.sqlite_path)
    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        upload_id = uploads.create_upload(conn, [_jpeg_bytes()])
        uploads.claim_next(conn)
        uploads.finish_upload(conn, upload_id, invoice_id, "")

    _login(harness)
    response = harness.client.get(f"/admin/invoices/uploads/{upload_id}")
    assert response.headers["HX-Redirect"] == f"/admin/invoices/{invoice_id}?upload={upload_id}"


def test_price_check_update_undo_and_match(harness: AppHarness) -> None:
    """The invoice page flags a low price; Update sets it, Undo restores it, and matches are saved."""
    _seed_product(harness.sqlite_path, 1, "Hydro coco original", "coconut")
    invoice_id = _store_invoice(harness.sqlite_path)
    assert harness.client.get(f"/admin/invoices/{invoice_id}/pages/1").status_code == 401

    _login(harness)
    page = harness.client.get(f"/admin/invoices/{invoice_id}")
    assert page.status_code == 200
    assert "Hydro Coco 330ml" in page.text
    assert "1 to fix" in page.text
    assert "1,800" in page.text

    item_id = _query_value(harness.sqlite_path, "SELECT id FROM supplier_invoice_items")
    updated = harness.client.post(f"/admin/invoices/items/{item_id}/update", data={"price": "1,800", "product_id": "1"})
    assert "Updated to ₩1,800" in updated.text
    assert "All done" in updated.text
    row = _query_one(harness.sqlite_path, "SELECT price, purchase_price FROM products WHERE id = 1")
    assert (row["price"], row["purchase_price"]) == (1800, 1542)

    undone = harness.client.post(f"/admin/invoices/items/{item_id}/undo")
    assert "Update price" in undone.text
    assert _query_value(harness.sqlite_path, "SELECT price FROM products WHERE id = 1") == 100

    sheet = harness.client.get(f"/admin/invoices/items/{item_id}/match")
    assert "Which shop product is this?" in sheet.text
    not_sold = harness.client.post(f"/admin/invoices/items/{item_id}/match", data={"product_id": ""})
    assert "Not sold in the shop" in not_sold.text
    assert _query_value(harness.sqlite_path, "SELECT product_id FROM supplier_product_matches") is None

    photo = harness.client.get(f"/admin/invoices/{invoice_id}/pages/1")
    assert photo.headers["content-type"] == "image/jpeg"
    assert harness.client.get(f"/admin/invoices/{invoice_id}/pages/9").status_code == 404


def test_invoices_tab_says_when_the_reader_is_stopped_or_cannot_sign_in(harness: AppHarness) -> None:
    """The heartbeat file beside the database decides the banner and the waiting card's note."""
    import time

    from app.services.supplier_invoices import reader_status, uploads

    assert harness.client.get("/admin/invoices/reader").status_code == 401
    _login(harness)
    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.execute("PRAGMA foreign_keys = ON;")
        upload_id = uploads.create_upload(conn, [_jpeg_bytes()])
    page = harness.client.get("/admin/invoices")
    assert "The invoice reader isn't running" in page.text
    assert "this waits until it starts" in harness.client.get(f"/admin/invoices/uploads/{upload_id}").text

    path = reader_status.status_path(harness.sqlite_path)
    reader_status.write_status(path, "", "", time.time())
    assert "isn't running" not in harness.client.get("/admin/invoices/reader").text
    assert "You can close the app" in harness.client.get(f"/admin/invoices/uploads/{upload_id}").text

    reader_status.write_status(path, "login", "Not logged in · Please run /login", time.time())
    banner = harness.client.get("/admin/invoices/reader").text
    assert "sign in to Claude" in banner and "Not logged in" in banner and "claude setup-token" in banner
    card = harness.client.get(f"/admin/invoices/uploads/{upload_id}").text
    assert "so this waits" in card and "Delete" in card


def test_popular_tab_needs_login_and_shows_taps(harness: AppHarness) -> None:
    """The Popular tab lists tapped products, opens a product's days, and checks the days asked for."""
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", "mie")
    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.executemany(
            "INSERT INTO search_selections (session_id, product_id, product_name, search_query)"
            " VALUES (?, 1, 'Indomie mie goreng', '')",
            [("s1",), ("s2",)],
        )
    assert "Password" in harness.client.get("/admin/popular").text
    assert harness.client.get("/admin/popular/list?days=14").status_code == 401

    _login(harness)
    page = harness.client.get("/admin/popular")
    assert page.status_code == 200
    assert "Indomie mie goreng" in page.text and 'aria-pressed="true"' in page.text

    listing = harness.client.get("/admin/popular/list?days=30&full=1")
    assert listing.status_code == 200 and "Indomie mie goreng" in listing.text

    bad = harness.client.get("/admin/popular/list?days=10")
    assert bad.status_code == 400 and "Pick one of 7, 14, 30 days." in bad.text

    sheet = harness.client.get("/admin/popular/1/sheet?days=7")
    assert sheet.status_code == 200
    assert "Taps per day" in sheet.text and "/admin/products/1/sheet" in sheet.text
    assert "no longer exists" in harness.client.get("/admin/popular/999/sheet").text


def test_messages_tab_marks_messages_seen_on_this_phone(harness: AppHarness) -> None:
    """Opening Messages shows them, then the count on the tab goes back to nothing."""
    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.executemany(
            "INSERT INTO feedback_messages (session_id, message, user_agent, is_deleted) VALUES ('s1', ?, 'iPhone', ?)",
            [("Is there any chicken?", "N"), ("dasdasd", "Y")],
        )
    assert harness.client.get("/admin/messages/new-count").status_code == 401

    _login(harness)
    assert 'class="badge"' in harness.client.get("/admin/messages/new-count").text

    page = harness.client.get("/admin/messages")
    assert page.status_code == 200
    assert "Is there any chicken?" in page.text and "dasdasd" not in page.text
    assert "1 message, 1 new." in page.text

    assert harness.client.get("/admin/messages/new-count").text == ""
    again = harness.client.get("/admin/messages")
    assert "1 message." in again.text and "New</span>" not in again.text


def test_seen_message_cookie_ignores_anything_but_an_id(harness: AppHarness) -> None:
    """A missing, garbled or oversized cookie counts every message as new."""
    from app.routes.admin_customers import seen_message_id

    assert seen_message_id("42") == 42
    for bad in (None, "", "-3", "4.2", "abc", "9" * 20, str(2**63)):
        assert seen_message_id(bad) == 0


def test_add_product_from_an_invoice_line_then_undo(harness: AppHarness) -> None:
    """Add beside the search makes a shop product from the line, matches it, and Undo removes it."""
    invoice_id = _store_invoice(harness.sqlite_path)
    item_id = _query_value(harness.sqlite_path, "SELECT id FROM supplier_invoice_items")
    url = f"/admin/invoices/items/{item_id}/add-product"
    assert harness.client.get(url).status_code == 401

    _login(harness)
    assert "Not in your shop" in harness.client.get(f"/admin/invoices/{invoice_id}").text
    assert url in harness.client.get(f"/admin/invoices/items/{item_id}/match").text
    sheet = harness.client.get(url)
    assert 'value="Hydro Coco 330ml"' in sheet.text and "price: '1,800'" in sheet.text

    no_price = harness.client.post(url, data={"name": "Hydro Coco 330ml", "unit": "pcs", "price": ""})
    assert "Type a price" in no_price.text and 'value="Hydro Coco 330ml"' in no_price.text

    added = harness.client.post(url, data={"name": "Hydro Coco 330ml", "brand": "", "unit": "pcs", "price": "1,800"})
    assert 'hx-swap-oob="outerHTML"' in added.text
    assert "Added at ₩1,800" in added.text and "All done" in added.text
    row = _query_one(harness.sqlite_path, "SELECT id, price, purchase_price, unit FROM products")
    assert (row["price"], row["purchase_price"], row["unit"]) == (1800, 1542, "pcs")
    assert _query_value(harness.sqlite_path, "SELECT product_id FROM supplier_product_matches") == row["id"]
    assert "already handled" in harness.client.post(url, data={"name": "Other", "price": "1,800"}).text

    undone = harness.client.post(f"/admin/invoices/items/{item_id}/undo")
    assert "The new product was removed" in undone.text and "Not in your shop" in undone.text
    assert _query_value(harness.sqlite_path, "SELECT COUNT(*) FROM products") == 0
