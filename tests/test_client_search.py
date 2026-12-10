"""Shop search: server quick wins, image resolver, client-index endpoints and search-event logging."""

import importlib
import os
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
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
    "app.utils.product_image",
    "app.routes.products",
    "app.routes.main",
]


@dataclass
class Harness:
    client: TestClient
    sqlite_path: Path
    modules: dict[str, Any]


def _reload_modules() -> dict[str, Any]:
    loaded: dict[str, Any] = {}
    for module_name in MODULE_NAMES:
        module = importlib.import_module(module_name)
        loaded[module_name] = importlib.reload(module)
    return loaded


def _seed_product(
    sqlite_path: Path,
    product_id: int,
    name: str,
    price: int,
    keyword: str = "",
    *,
    barcode: str | None = None,
    image_url: str | None = None,
) -> None:
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute(
            "INSERT INTO products (id, barcode, name, keyword, price, image_url) VALUES (?, ?, ?, ?, ?, ?)",
            (product_id, barcode, name, keyword, price, image_url),
        )
        conn.commit()


def _scalar(sqlite_path: Path, sql: str, params: tuple[object, ...] = ()) -> Any:
    with sqlite3.connect(sqlite_path) as conn:
        row = conn.execute(sql, params).fetchone()
        assert row is not None
        return row[0]


@pytest.fixture()
def harness(tmp_path: Path) -> Iterator[Harness]:
    sqlite_dir = tmp_path / "data"
    sqlite_dir.mkdir()
    sqlite_path = sqlite_dir / "quickmart.test.sqlite3"
    env_keys = ["SQLITE_DIR", "SQLITE_PATH", "SESSION_SECRET_KEY", "ADMIN_PASSWORD", "S3_ENDPOINT_URL"]
    original_env = {key: os.environ.get(key) for key in env_keys}
    os.environ["SQLITE_DIR"] = str(sqlite_dir)
    os.environ["SQLITE_PATH"] = str(sqlite_path)
    os.environ["SESSION_SECRET_KEY"] = "t" * 32
    os.environ["ADMIN_PASSWORD"] = "test-admin-password"
    os.environ["S3_ENDPOINT_URL"] = "https://proj.storage.supabase.co"
    modules = _reload_modules()
    modules["app.db.database"].init_db()
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key=modules["app.config"].SESSION_SECRET_KEY)
    app.include_router(modules["app.routes.main"].router)
    app.include_router(modules["app.routes.products"].router)
    client = TestClient(app)
    try:
        yield Harness(client=client, sqlite_path=sqlite_path, modules=modules)
    finally:
        client.close()
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# --- commit 1: server quick wins ---------------------------------------------


def test_text_responses_over_512_bytes_are_gzipped_and_small_ones_are_not(harness: Harness) -> None:
    from app.main import app

    client = TestClient(app)
    big = client.get("/static/css/tailwind.css", headers={"Accept-Encoding": "gzip"})
    small = client.get("/static/favicon/about.txt", headers={"Accept-Encoding": "gzip"})

    assert big.status_code == 200
    assert big.headers["content-encoding"] == "gzip"
    assert small.status_code == 200
    assert len(small.content) < 512
    assert "content-encoding" not in small.headers


def test_home_search_input_debounces_150ms_replaces_in_flight_requests_and_keeps_enter(harness: Harness) -> None:
    html_text = harness.client.get("/").text

    assert "input[this.value.length >= 2] changed delay:150ms" in html_text
    assert "keyup[key=='Enter' && this.value.length >= 2]" in html_text
    assert 'hx-sync="this:replace"' in html_text
    assert "delay:500ms" not in html_text


def test_server_fragment_reads_the_query_before_the_search_closes(harness: Harness) -> None:
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", 800, "mie instan", barcode="0001")

    fragment = harness.client.get("/search", params={"q": "indomie"}).text

    read_at = fragment.index("const query = $store.search.query")
    close_at = fragment.index("$store.search.close()")
    assert read_at < close_at
    assert "search_query: query" in fragment
    assert fragment.count("$store.search.query") == 1


def test_server_fragment_with_no_matches_still_renders(harness: Harness) -> None:
    fragment = harness.client.get("/search", params={"q": "zzzzzzzzzz"}).text

    assert "No results found" in fragment


# --- commit 2: one image resolver ---------------------------------------------

IMAGE_BASE = "https://img.example/shop"


@pytest.mark.parametrize(
    ("image_url", "barcode", "expected"),
    [
        ("https://cdn.example/a.jpg", "123", "https://cdn.example/a.jpg"),
        (None, "123", f"{IMAGE_BASE}/123.png"),
        ("", "123", f"{IMAGE_BASE}/123.png"),
        ("   ", "123", f"{IMAGE_BASE}/123.png"),
        ("https://cdn.example/a.jpg", None, "https://cdn.example/a.jpg"),
        (None, None, ""),
        ("", "", ""),
        (None, "  ", ""),
    ],
)
def test_resolver_prefers_stored_url_then_barcode_png_then_empty(
    image_url: str | None, barcode: str | None, expected: str
) -> None:
    from app.utils.product_image import resolve_product_image

    assert resolve_product_image(image_url, barcode, IMAGE_BASE) == expected


def test_resolver_gives_empty_when_no_image_base_is_configured() -> None:
    from app.utils.product_image import resolve_product_image

    assert resolve_product_image(None, "123", "") == ""
    assert resolve_product_image("https://cdn.example/a.jpg", "123", "") == "https://cdn.example/a.jpg"


def test_item_api_uses_the_resolver_and_never_says_none(harness: Harness) -> None:
    base = harness.modules["app.config"].PRODUCT_IMAGE_BASE_URL
    _seed_product(harness.sqlite_path, 1, "Stored", 100, image_url="https://cdn.example/s.jpg", barcode="111")
    _seed_product(harness.sqlite_path, 2, "By barcode", 100, barcode="222")
    _seed_product(harness.sqlite_path, 3, "No picture", 100)

    images = [harness.client.get(f"/api/items/{pid}").json()["image_url"] for pid in (1, 2, 3)]

    assert images == ["https://cdn.example/s.jpg", f"{base}/222.png", ""]
    assert "None" not in "".join(images)


def test_search_fragment_has_one_onerror_to_the_placeholder_and_no_extension_chain(harness: Harness) -> None:
    base = harness.modules["app.config"].PRODUCT_IMAGE_BASE_URL
    no_image = harness.modules["app.config"].NO_IMAGE_URL
    _seed_product(harness.sqlite_path, 1, "Indomie goreng", 800, barcode="222")
    _seed_product(harness.sqlite_path, 2, "Indomie soto", 800)

    fragment = harness.client.get("/search", params={"q": "indomie"}).text

    assert f'src="{base}/222.png"' in fragment
    assert f'src="{no_image}"' in fragment
    assert fragment.count('onerror="this.onerror=null;this.src=this.dataset.fallback"') == 2
    assert ".jpg'" not in fragment
    assert ".jpeg" not in fragment
