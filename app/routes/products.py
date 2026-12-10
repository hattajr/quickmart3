"""
Product search and catalog route handlers.
"""

import html
import json
import sqlite3
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from app.config import NO_IMAGE_URL, PAYMENT_TEMPLATE_CONTEXT, PRODUCT_IMAGE_BASE_URL
from app.db.database import get_db
from app.utils import get_client_ip
from app.utils.event_cap import EventCap
from app.utils.product_cache import product_cache
from app.utils.product_image import resolve_product_image

SEARCH_EVENTS_BATCH_MAX = 20
SEARCH_EVENTS_BODY_BYTES_MAX = 8 * 1024
SEARCH_EVENTS_PER_SESSION_PER_HOUR = 300
SEARCH_EVENT_CAP_KEYS_MAX = 10_000
SEARCH_EVENT_QUERY_LEN_MAX = 100
SEARCH_EVENT_RESULT_COUNT_MAX = 1000
SEARCH_EVENT_TOP_IDS_MAX = 5

router: APIRouter = APIRouter()
templates: Jinja2Templates = Jinja2Templates(directory="app/templates")
templates.env.globals.update(PAYMENT_TEMPLATE_CONTEXT)


def log_search_selection(
    session_id: str, product_id: int, product_name: str, search_query: str, ip_address: str
) -> None:
    """
    Background task: Log search selection to database.
    """
    try:
        for conn in get_db():
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO search_selections 
                (session_id, product_id, product_name, search_query, ip_address) 
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, product_id, product_name, search_query, ip_address),
            )
            conn.commit()
        logger.info(f"Logged search selection: product_id={product_id}, query='{search_query}'")
    except Exception as e:
        logger.error(f"Failed to log search selection: {e}")


@router.post("/api/log-search-selection")
async def log_selection(request: Request, background_tasks: BackgroundTasks) -> Response:
    """
    Log when a user selects a product from search results.
    """
    try:
        body = await request.json()
        product_id = body.get("product_id")
        product_name = body.get("product_name", "")
        search_query = body.get("search_query", "")

        if not product_id:
            return Response(status_code=400)

        session_id = request.session.get("session_id", "unknown")
        ip_address = get_client_ip(request)

        background_tasks.add_task(
            log_search_selection,
            session_id=session_id,
            product_id=product_id,
            product_name=product_name,
            search_query=search_query,
            ip_address=ip_address,
        )

        return Response(status_code=200)
    except Exception as e:
        logger.error(f"Error in log_selection endpoint: {e}")
        return Response(status_code=500)


class SearchEvent(BaseModel):
    """One search the phone reports; strict, so a string never passes for an int."""

    model_config = ConfigDict(strict=True)

    query: str
    result_count: int = Field(ge=0, le=SEARCH_EVENT_RESULT_COUNT_MAX)
    top_product_ids: list[int] = Field(max_length=SEARCH_EVENT_TOP_IDS_MAX)
    tapped_product_id: int | None = None

    @field_validator("query")
    @classmethod
    def trim_and_bound_query(cls, value: str) -> str:
        """Trim the query, then require 1 to 100 characters."""
        trimmed = value.strip()
        if not 1 <= len(trimmed) <= SEARCH_EVENT_QUERY_LEN_MAX:
            raise ValueError(f"query must be 1 to {SEARCH_EVENT_QUERY_LEN_MAX} characters")
        return trimmed


search_events_adapter: TypeAdapter[list[SearchEvent]] = TypeAdapter(list[SearchEvent])
search_event_cap = EventCap(limit=SEARCH_EVENTS_PER_SESSION_PER_HOUR, window_s=3600, keys_max=SEARCH_EVENT_CAP_KEYS_MAX)


def insert_search_events(session_id: str | None, events: list[SearchEvent]) -> None:
    """Background task: store one batch of search events in a single transaction."""
    rows = [
        (
            session_id,
            event.query,
            event.result_count,
            ",".join(str(product_id) for product_id in event.top_product_ids),
            event.tapped_product_id,
        )
        for event in events
    ]
    try:
        for conn in get_db():
            conn.executemany(
                """
                INSERT INTO search_events (session_id, query, result_count, top_product_ids, tapped_product_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        logger.info(f"Logged {len(rows)} search events")
    except sqlite3.Error as e:
        logger.error(f"Failed to log search events: {e}")


async def read_body_capped(request: Request, bytes_max: int) -> bytes | None:
    """Read the request body, or return None as soon as it grows past bytes_max."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > bytes_max:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > bytes_max:
            return None
    return bytes(body)


@router.post("/api/search-events")
async def log_search_events(request: Request, background_tasks: BackgroundTasks) -> Response:
    """Store a batch of search events sent by the phone (sendBeacon); any invalid event rejects the batch."""
    body = await read_body_capped(request, SEARCH_EVENTS_BODY_BYTES_MAX)
    if body is None:
        return Response(status_code=413)
    try:
        events = search_events_adapter.validate_json(body)
    except ValidationError:
        return Response(status_code=400)
    if not 1 <= len(events) <= SEARCH_EVENTS_BATCH_MAX:
        return Response(status_code=400)

    session_id = request.session.get("session_id")
    if not search_event_cap.allow(session_id or get_client_ip(request), len(events)):
        return Response(status_code=429)

    background_tasks.add_task(insert_search_events, session_id, events)
    return Response(status_code=204)


@router.get("/api/items/{item_id}")
async def get_item_api(item_id: int):
    """
    Get product data as JSON for Alpine.js cart.
    """
    for conn in get_db():
        cursor = conn.cursor()
        cursor.execute("SELECT id, barcode, name, price, image_url FROM products WHERE id = ?", (item_id,))
        row = cursor.fetchone()

        if row is None:
            raise HTTPException(status_code=404, detail="Item not found")

        img_url = resolve_product_image(row["image_url"], row["barcode"])
        return JSONResponse(
            content={"id": row["id"], "name": row["name"], "price": float(row["price"]), "image_url": img_url}
        )


def _render_search_item(row: object) -> str:
    """Render one product card for the search results fragment.

    Isolating this here keeps the route handler free of escaping/rendering
    details and gives a single place to audit output encoding.
    """

    # sqlite3.Row supports dict-style access
    img_url = resolve_product_image(row["image_url"], row["barcode"])  # type: ignore[index]

    safe_img_url = html.escape(img_url or NO_IMAGE_URL, quote=True)
    safe_fallback_url = html.escape(NO_IMAGE_URL, quote=True)
    safe_name = html.escape(row["name"])  # type: ignore[index]
    product_id = row["id"]  # type: ignore[index]

    return f"""
        <div id="search-item-{product_id}"
            class="flex border-2 rounded-md border-gray-900 h-16 bg-white cursor-pointer hover:bg-gray-50"
            @click="
                const query = $store.search.query;
                fetch('/api/items/{product_id}')
                    .then(res => res.json())
                    .then(data => {{
                        $store.cart.addItem(data);
                        $store.search.close();
                        fetch('/api/log-search-selection', {{
                            method: 'POST',
                            headers: {{ 'Content-Type': 'application/json' }},
                            body: JSON.stringify({{
                                product_id: {product_id},
                                product_name: data.name,
                                search_query: query
                            }})
                        }}).catch(err => console.error('Log failed:', err));
                    }})
                    .catch(err => $store.toasts.show('Failed to add item', 'error'))
            "
            >
            <div class="aspect-[3/4] w-16 overflow-hidden p-1 flex-shrink-0">
            <img src="{safe_img_url}"
                data-fallback="{safe_fallback_url}"
                onerror="this.onerror=null;this.src=this.dataset.fallback"
                 class="object-cover w-full h-full rounded-md" />
            </div>
            <div class="flex-1 p-2 flex items-center min-w-0">
            <div class="truncate w-full">
                {safe_name}
            </div>
            </div>
        </div>
            """


def _read_search_version(cursor: sqlite3.Cursor) -> int:
    """Read the products version counter that the products triggers bump."""
    row = cursor.execute("SELECT value FROM _cache_meta WHERE key = 'search_version'").fetchone()
    return int(row[0]) if row else 0


def _fetch_index_payload() -> dict:
    """Read the version and every product row in one read transaction, so they describe the same DB state."""
    for conn in get_db():
        cursor = conn.cursor()
        # An explicit BEGIN pins one snapshot: autocommit reads could straddle a write.
        cursor.execute("BEGIN")
        version = _read_search_version(cursor)
        rows = cursor.execute("SELECT id, name, keyword, price, image_url, barcode FROM products ORDER BY id")
        items = [
            [
                row["id"],
                row["name"],
                row["keyword"] or "",
                row["price"],
                resolve_product_image(row["image_url"], row["barcode"]),
            ]
            for row in rows
        ]
        conn.rollback()
        return {"v": version, "items": items}
    raise RuntimeError("get_db yielded no connection")


@router.get("/api/products")
async def list_products(request: Request) -> Response:
    """Serve the whole catalog for on-phone search; a client holding the current version gets an empty 304."""
    payload = _fetch_index_payload()
    headers = {"ETag": f'"{payload["v"]}"', "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/api/products/version")
async def products_version() -> JSONResponse:
    """Tiny freshness probe: the catalog version, never cached."""
    for conn in get_db():
        version = _read_search_version(conn.cursor())
        return JSONResponse({"v": version}, headers={"Cache-Control": "no-store"})
    raise RuntimeError("get_db yielded no connection")


@router.get("/search")
async def search_products(request: Request, q: str, exclude_ids: Optional[str] = None):
    """
    Search for products using fuzzy matching, excluding items already in cart.
    """
    logger.debug(f"Search query: {q}, exclude_ids: {exclude_ids}")

    # Parse excluded IDs
    excluded_id_list = []
    if exclude_ids and exclude_ids.strip():
        try:
            excluded_id_list = [int(id.strip()) for id in exclude_ids.split(",") if id.strip()]
        except ValueError:
            logger.warning(f"Invalid exclude_ids format: {exclude_ids}")

    # Perform fuzzy search
    ranked_ids = product_cache.fuzzy_search(q, exclude_ids=excluded_id_list if excluded_id_list else None)

    if not ranked_ids:
        response = '<div class="p-4 text-center text-gray-600">No results found</div>'
        return HTMLResponse(content=response)

    # Query database for ranked products
    for conn in get_db():
        cursor = conn.cursor()
        placeholders = ",".join("?" * len(ranked_ids))
        cursor.execute(
            f"SELECT id, barcode, name, image_url FROM products WHERE id IN ({placeholders})",
            ranked_ids,
        )
        results = cursor.fetchall()

        # Create ID->row mapping
        row_map = {row["id"]: row for row in results}

        # Reorder results to match fuzzy ranking
        ordered_results = [row_map[pid] for pid in ranked_ids if pid in row_map]

        items = [_render_search_item(row) for row in ordered_results]
        response = f'<div class="p-1.5 flex flex-col gap-2">{"".join(items)}</div>'
        return HTMLResponse(content=response)


@router.get("/catalog")
async def show_catalog(request: Request):
    """
    Display the full product catalog.
    """
    results: list = []
    for conn in get_db():
        cursor = conn.cursor()
        cursor.execute("SELECT id, barcode, name, image_url, price FROM products")
        results = cursor.fetchall()

        if not results:
            results = []

    logger.debug(f"Catalog loaded with {len(results)} products")

    return templates.TemplateResponse(
        request, "home/catalog.html", {"items": results, "assets_url": f"{PRODUCT_IMAGE_BASE_URL}/"}
    )


@router.get("/favorites")
async def show_favorite_items(request: Request):
    """
    Display most frequently purchased items.
    """
    items: list = []
    for db in get_db():
        cursor = db.cursor()
        cursor.execute("""
            SELECT item_id, item_name, SUM(quantity) as total_quantity
            FROM sold_items si
            GROUP BY item_id, item_name
            ORDER BY total_quantity DESC
            LIMIT 15
        """)
        items = cursor.fetchall()

    return templates.TemplateResponse(request, "home/_favorites.html", {"items": items})


@router.post("/api/identify")
async def identify_product(file: UploadFile = File(...)) -> JSONResponse:
    """
    POST /api/identify
    Upload product image to identify product using Vision LLM and internal database search.
    """
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Invalid image file format.")

    try:
        image_bytes = await file.read()
        if not image_bytes:
            raise HTTPException(status_code=400, detail="Empty image uploaded.")

        from app.services.image_analyzer.service import analyze_product_image

        result = await analyze_product_image(image_bytes, mime_type=file.content_type)
        return JSONResponse(content=result)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error identifying product image: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "error": str(e)})
