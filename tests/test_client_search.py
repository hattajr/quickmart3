"""Shop search: server quick wins, image resolver, client-index endpoints and search-event logging."""

import importlib
import json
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


# --- commit 3: the client index endpoints -------------------------------------


def _version(sqlite_path: Path) -> int:
    return _scalar(sqlite_path, "SELECT value FROM _cache_meta WHERE key = 'search_version'")


def test_products_payload_is_compact_with_resolved_images(harness: Harness) -> None:
    base = harness.modules["app.config"].PRODUCT_IMAGE_BASE_URL
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", 800, "mie instan", barcode="0001")
    _seed_product(harness.sqlite_path, 2, "SilverQueen", 3500, image_url="https://cdn.example/sq.jpg", barcode="0002")
    _seed_product(harness.sqlite_path, 3, "Loose candy", 100)

    response = harness.client.get("/api/products")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["etag"] == f'"{_version(harness.sqlite_path)}"'
    assert response.json() == {
        "v": _version(harness.sqlite_path),
        "items": [
            [1, "Indomie mie goreng", "mie instan", 800, f"{base}/0001.png"],
            [2, "SilverQueen", "", 3500, "https://cdn.example/sq.jpg"],
            [3, "Loose candy", "", 100, ""],
        ],
    }


def test_products_payload_of_an_empty_catalog_is_valid(harness: Harness) -> None:
    response = harness.client.get("/api/products")

    assert response.status_code == 200
    assert response.json() == {"v": _version(harness.sqlite_path), "items": []}


def test_products_payload_revalidates_with_304_until_the_version_bumps(harness: Harness) -> None:
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", 800)
    etag = harness.client.get("/api/products").headers["etag"]

    cached = harness.client.get("/api/products", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached.headers["etag"] == etag

    with sqlite3.connect(harness.sqlite_path) as conn:
        conn.execute("UPDATE products SET price = 900 WHERE id = 1")
        conn.commit()

    refreshed = harness.client.get("/api/products", headers={"If-None-Match": etag})
    assert refreshed.status_code == 200
    assert refreshed.headers["etag"] != etag
    assert refreshed.json()["items"][0][3] == 900


def test_products_payload_ignores_a_garbage_etag(harness: Harness) -> None:
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", 800)

    response = harness.client.get("/api/products", headers={"If-None-Match": '"not-a-version"'})

    assert response.status_code == 200
    assert len(response.json()["items"]) == 1


def test_version_endpoint_is_tiny_uncacheable_and_follows_product_writes(harness: Harness) -> None:
    before = harness.client.get("/api/products/version")
    _seed_product(harness.sqlite_path, 1, "Indomie mie goreng", 800)
    after = harness.client.get("/api/products/version")

    assert before.headers["cache-control"] == "no-store"
    assert after.headers["cache-control"] == "no-store"
    assert after.json() == {"v": _version(harness.sqlite_path)}
    assert after.json()["v"] > before.json()["v"]
    assert len(after.content) < 32


def test_home_page_loads_fuzzy_before_the_search_script_with_the_server_cutoff(harness: Harness) -> None:
    html_text = harness.client.get("/").text

    cutoff = harness.modules["app.config"].FUZZY_SEARCH_THRESHOLD
    assert html_text.index("/static/js/fuzzy.js") < html_text.index("/static/js/product_search.js")
    assert f'data-cutoff="{cutoff}"' in html_text


# --- commit 4: search events ---------------------------------------------------


def _event(query: str = "indomie", **overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {"query": query, "result_count": 3, "top_product_ids": [1, 2, 3], "tapped_product_id": None}
    event.update(overrides)
    return event


def _post_events(client: TestClient, payload: Any, **kwargs: Any) -> Any:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return client.post("/api/search-events", content=body, headers={"Content-Type": "application/json"}, **kwargs)


def _event_rows(sqlite_path: Path) -> list[tuple[Any, ...]]:
    with sqlite3.connect(sqlite_path) as conn:
        return conn.execute(
            "SELECT session_id, query, result_count, top_product_ids, tapped_product_id FROM search_events ORDER BY id"
        ).fetchall()


def test_search_events_are_stored_with_the_session_trimmed_and_comma_joined(harness: Harness) -> None:
    harness.client.get("/")  # starts a session

    response = _post_events(
        harness.client,
        [_event("  indomie  "), _event("teh", result_count=0, top_product_ids=[], tapped_product_id=7)],
    )

    rows = _event_rows(harness.sqlite_path)
    assert response.status_code == 204
    assert [row[1:] for row in rows] == [("indomie", 3, "1,2,3", None), ("teh", 0, "", 7)]
    assert rows[0][0] and rows[0][0] == rows[1][0]


def test_search_events_without_a_session_are_stored_with_a_null_session(harness: Harness) -> None:
    response = _post_events(harness.client, [_event()])

    assert response.status_code == 204
    assert _event_rows(harness.sqlite_path)[0][0] is None


def test_search_events_accept_the_limits_exactly(harness: Harness) -> None:
    events = [_event("q" * 100, result_count=1000, top_product_ids=[1, 2, 3, 4, 5])] * 20

    response = _post_events(harness.client, events)

    assert response.status_code == 204
    assert len(_event_rows(harness.sqlite_path)) == 20


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="empty batch"),
        pytest.param([_event()] * 21, id="21 events"),
        pytest.param([_event("")], id="empty query"),
        pytest.param([_event("   ")], id="blank query"),
        pytest.param([_event("q" * 101)], id="101 chars"),
        pytest.param([_event(5)], id="query is a number"),
        pytest.param([_event(result_count="3")], id="count is a string"),
        pytest.param([_event(result_count=True)], id="count is a bool"),
        pytest.param([_event(result_count=1.5)], id="count is a float"),
        pytest.param([_event(result_count=-1)], id="negative count"),
        pytest.param([_event(result_count=1001)], id="count over 1000"),
        pytest.param([_event(top_product_ids=[1, 2, 3, 4, 5, 6])], id="six ids"),
        pytest.param([_event(top_product_ids=["1"])], id="id is a string"),
        pytest.param([_event(top_product_ids="1,2")], id="ids is a string"),
        pytest.param([_event(tapped_product_id="7")], id="tapped is a string"),
        pytest.param({"query": "indomie"}, id="not an array"),
        pytest.param([_event(), _event("")], id="one bad event among good ones"),
        pytest.param([{"query": "indomie"}], id="missing fields"),
        pytest.param(b"not json", id="not json"),
    ],
)
def test_search_events_reject_the_whole_batch_on_any_invalid_event(harness: Harness, payload: Any) -> None:
    response = _post_events(harness.client, payload)

    assert response.status_code == 400
    assert _event_rows(harness.sqlite_path) == []


def test_search_events_reject_a_body_over_8_kb(harness: Harness) -> None:
    padded = [{**_event(), "pad": "x" * 9000}]

    response = _post_events(harness.client, padded)

    assert response.status_code == 413
    assert _event_rows(harness.sqlite_path) == []


def test_search_events_cap_each_session_at_300_an_hour_and_429_after(harness: Harness) -> None:
    harness.client.get("/")
    statuses = [_post_events(harness.client, [_event()] * 20).status_code for _ in range(16)]
    other_session = TestClient(harness.client.app)
    other_session.get("/")

    assert statuses == [204] * 15 + [429]
    assert len(_event_rows(harness.sqlite_path)) == 300
    assert _post_events(other_session, [_event()]).status_code == 204
    other_session.close()


def test_event_cap_counts_per_key_and_refuses_without_consuming() -> None:
    from app.utils.event_cap import EventCap

    cap = EventCap(limit=5, window_s=60, keys_max=10, clock=lambda: 0.0)

    assert cap.allow("a", 3)
    assert not cap.allow("a", 3)  # 3 + 3 > 5 and nothing was consumed
    assert cap.allow("a", 2)
    assert not cap.allow("a", 1)
    assert cap.allow("b", 5)


def test_event_cap_starts_a_new_window_after_the_window_passes() -> None:
    from app.utils.event_cap import EventCap

    now_s = [0.0]
    cap = EventCap(limit=2, window_s=3600, keys_max=10, clock=lambda: now_s[0])
    assert cap.allow("a", 2)
    assert not cap.allow("a", 1)

    now_s[0] = 3599.0
    assert not cap.allow("a", 1)
    now_s[0] = 3600.0
    assert cap.allow("a", 2)


def test_event_cap_forgets_the_least_recently_used_key_when_full() -> None:
    from app.utils.event_cap import EventCap

    cap = EventCap(limit=1, window_s=60, keys_max=3, clock=lambda: 0.0)
    for key in ("a", "b", "c"):
        assert cap.allow(key, 1)
    assert not cap.allow("a", 1)  # "a" is now the most recent
    assert cap.allow("d", 1)  # evicts "b"

    assert len(cap) == 3
    assert cap.allow("b", 1)  # forgotten, so it starts fresh
    assert not cap.allow("a", 1)


@pytest.mark.parametrize("kwargs", [{"limit": 0}, {"window_s": 0}, {"keys_max": 0}])
def test_event_cap_rejects_nonsense_settings(kwargs: dict[str, float]) -> None:
    from app.utils.event_cap import EventCap

    settings = {"limit": 1, "window_s": 1.0, "keys_max": 1} | kwargs
    with pytest.raises(ValueError):
        EventCap(**settings)  # type: ignore[arg-type]


def test_schema_creates_search_events_idempotently(harness: Harness) -> None:
    harness.modules["app.db.database"].init_db()

    with sqlite3.connect(harness.sqlite_path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(search_events)")]
        indexes = [row[1] for row in conn.execute("PRAGMA index_list(search_events)")]
    assert columns == [
        "id",
        "session_id",
        "query",
        "result_count",
        "top_product_ids",
        "tapped_product_id",
        "created_at",
    ]
    assert "idx_search_events_created_at" in indexes
