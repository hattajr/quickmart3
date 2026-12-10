/*
 * Shop product search that runs on the phone.
 *
 * The whole catalog (GET /api/products, ~300 rows) is kept in IndexedDB and
 * searched on every input event with fuzzy.js, so results need no network and
 * no debounce. Until the index is ready, the htmx server search on the input
 * keeps working; once it is ready this script cancels those requests.
 *
 * Freshness: GET /api/products/version is a tiny probe. On a new version the
 * list is refetched (conditional on its ETag), cart names and prices are
 * patched, and an open search is redrawn. /finish prices from the DB anyway.
 *
 * Logging: typing pauses, taps and closes are queued as search events and sent
 * with sendBeacon to POST /api/search-events.
 */
(() => {
  'use strict';

  const CUTOFF = Number(document.currentScript && document.currentScript.dataset.cutoff) || 60;
  const RESULT_LIMIT = 20;
  const QUERY_MIN_LEN = 2;
  const QUERY_MAX_LEN = 100; // the server rejects more
  const TOP_IDS_MAX = 5;
  const POLL_MS = 30000;
  const CHECK_MIN_GAP_MS = 3000;
  const PAUSE_MS = 1500;
  const FLUSH_MS = 2000;
  const BATCH_MAX = 10; // under the server's 20 events and 8 KB per request
  const QUEUE_MAX = 50;
  const IDB_TIMEOUT_MS = 2000;
  const IDB_NAME = 'quickmart-shop';
  const IDB_STORE = 'kv';
  const IDB_KEY = 'products';
  const NO_IMAGE_URL = 'https://upload.wikimedia.org/wikipedia/commons/1/14/No_Image_Available.jpg?20200913095930';

  const input = document.getElementById('search-input');
  const resultsEl = document.getElementById('search-results');

  const state = { ready: false, version: -1, items: [], byId: new Map() };
  const elementCache = new Map(); // product id -> result row, so images are not rebuilt per keystroke
  let shown = { query: '', ids: [] }; // what the results list currently shows

  function alpineStore(name) {
    return window.Alpine && typeof window.Alpine.store === 'function' ? window.Alpine.store(name) : undefined;
  }

  // --- index ---------------------------------------------------------------

  function isRow(row) {
    return Array.isArray(row) && Number.isInteger(row[0]) && typeof row[1] === 'string' && typeof row[3] === 'number';
  }

  function isPayload(payload) {
    return Boolean(payload) && Number.isInteger(payload.v) && Array.isArray(payload.items) && payload.items.every(isRow);
  }

  function applyPayload(payload) {
    state.version = payload.v;
    state.items = payload.items.map(([id, name, keyword, price, image]) => ({
      id,
      name,
      price,
      image: image || '',
      text: `${name} ${keyword || ''}`,
    }));
    state.byId = new Map(state.items.map((item) => [item.id, item]));
    elementCache.clear();
  }

  function withTimeout(promise, label) {
    const timeout = new Promise((unused, reject) =>
      setTimeout(() => reject(new Error(`${label} timed out`)), IDB_TIMEOUT_MS),
    );
    return Promise.race([promise, timeout]);
  }

  // Runs one request on the single-store database, then closes it.
  function idb(mode, makeRequest) {
    return withTimeout(
      new Promise((resolve, reject) => {
        if (!window.indexedDB) {
          reject(new Error('IndexedDB unavailable'));
          return;
        }
        const open = indexedDB.open(IDB_NAME, 1);
        open.onupgradeneeded = () => open.result.createObjectStore(IDB_STORE, { keyPath: 'key' });
        open.onerror = () => reject(open.error);
        open.onblocked = () => reject(new Error('IndexedDB open blocked'));
        open.onsuccess = () => {
          const db = open.result;
          const request = makeRequest(db.transaction(IDB_STORE, mode).objectStore(IDB_STORE));
          request.onsuccess = () => {
            db.close();
            resolve(request.result);
          };
          request.onerror = () => {
            db.close();
            reject(request.error);
          };
        };
      }),
      'IndexedDB',
    );
  }

  async function loadFromIndexedDb() {
    try {
      const record = await idb('readonly', (store) => store.get(IDB_KEY));
      if (record && isPayload(record.payload) && record.payload.items.length > 0) {
        applyPayload(record.payload);
        return true;
      }
    } catch (err) {
      console.warn('IndexedDB read failed, fetching the product index', err);
    }
    return false;
  }

  // Resolves true when a newer index replaced the current one.
  async function fetchIndex() {
    const headers = state.version >= 0 ? { 'If-None-Match': `"${state.version}"` } : {};
    const res = await fetch('/api/products', { headers, cache: 'no-cache' });
    if (res.status === 304) return false;
    if (!res.ok) throw new Error(`GET /api/products failed: ${res.status}`);
    const payload = await res.json();
    if (!isPayload(payload)) throw new Error('GET /api/products returned a malformed payload');
    applyPayload(payload);
    idb('readwrite', (store) => store.put({ key: IDB_KEY, payload })).catch((err) =>
      console.warn('Could not save the product index to IndexedDB', err),
    );
    return true;
  }

  // --- freshness -----------------------------------------------------------

  let checkInFlight = false;
  let lastCheckAtMs = 0;

  function patchCart() {
    const cart = alpineStore('cart');
    if (!cart || !cart.items) return;
    const patched = { ...cart.items };
    let changed = false;
    for (const [id, line] of Object.entries(patched)) {
      const fresh = state.byId.get(Number(id));
      if (fresh && (line.price !== fresh.price || line.name !== fresh.name)) {
        patched[id] = { ...line, name: fresh.name, price: fresh.price };
        changed = true;
      }
    }
    if (changed) cart.items = patched;
  }

  async function checkVersion(force) {
    const nowMs = Date.now();
    if (checkInFlight || (!force && nowMs - lastCheckAtMs < CHECK_MIN_GAP_MS)) return;
    checkInFlight = true;
    lastCheckAtMs = nowMs;
    try {
      const res = await fetch('/api/products/version', { cache: 'no-store' });
      if (!res.ok) return;
      const { v } = await res.json();
      if (v === state.version || !(await fetchIndex())) return;
      patchCart();
      const store = alpineStore('search');
      if (store && store.isOpen) renderFor(input.value);
    } catch (err) {
      console.warn('Product version check failed', err);
    } finally {
      checkInFlight = false;
    }
  }

  // --- results ---------------------------------------------------------------

  function cartIds() {
    const cart = alpineStore('cart');
    return new Set(cart && cart.items ? Object.keys(cart.items).map(Number) : []);
  }

  function buildRow(item) {
    const row = document.createElement('div');
    row.id = `search-item-${item.id}`;
    row.className = 'flex border-2 rounded-md border-gray-900 h-16 bg-white cursor-pointer hover:bg-gray-50';
    row.addEventListener('click', () => selectProduct(item));

    const imageBox = document.createElement('div');
    imageBox.className = 'aspect-[3/4] w-16 overflow-hidden p-1 flex-shrink-0';
    const img = document.createElement('img');
    img.className = 'object-cover w-full h-full rounded-md';
    img.src = item.image || NO_IMAGE_URL;
    img.onerror = () => {
      img.onerror = null;
      img.src = NO_IMAGE_URL;
    };
    imageBox.appendChild(img);

    const textBox = document.createElement('div');
    textBox.className = 'flex-1 p-2 flex items-center min-w-0';
    const name = document.createElement('div');
    name.className = 'truncate w-full';
    name.textContent = item.name;
    textBox.appendChild(name);

    row.append(imageBox, textBox);
    return row;
  }

  function rowFor(item) {
    let row = elementCache.get(item.id);
    if (!row) {
      row = buildRow(item);
      elementCache.set(item.id, row);
    }
    return row;
  }

  function renderIds(ids) {
    if (!ids.length) {
      const empty = document.createElement('div');
      empty.className = 'p-4 text-center text-gray-600';
      empty.textContent = 'No results found';
      resultsEl.replaceChildren(empty);
      return;
    }
    const list = document.createElement('div');
    list.className = 'p-1.5 flex flex-col gap-2';
    list.append(...ids.map((id) => rowFor(state.byId.get(id))));
    resultsEl.replaceChildren(list);
  }

  function renderFor(rawQuery) {
    if (rawQuery.trim().length < QUERY_MIN_LEN) {
      shown = { query: '', ids: [] };
      resultsEl.replaceChildren();
      return;
    }
    const inCart = cartIds();
    const candidates = state.items.filter((item) => !inCart.has(item.id));
    const ids = window.QMFuzzy.extract(rawQuery, candidates, CUTOFF, RESULT_LIMIT);
    shown = { query: rawQuery.trim(), ids };
    renderIds(ids);
  }

  function onInput() {
    renderFor(input.value);
    clearTimeout(pauseTimer);
    if (shown.query) pauseTimer = setTimeout(() => recordEvent(null), PAUSE_MS);
  }

  function selectProduct(item) {
    const cart = alpineStore('cart');
    const search = alpineStore('search');
    if (!cart || !search) {
      console.error('Cart or search store unavailable, cannot add product', item.id);
      return;
    }
    // The query must be read before close() clears it.
    const query = input.value;
    recordEvent(item.id);
    cart.addItem({ id: item.id, name: item.name, price: item.price, image_url: item.image });
    search.close();
    fetch('/api/log-search-selection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ product_id: item.id, product_name: item.name, search_query: query }),
    }).catch((err) => console.error('Log failed:', err));
    checkVersion(false);
  }

  // --- search events -----------------------------------------------------------

  const queue = [];
  let pauseTimer = 0;
  let flushTimer = 0;
  let lastRecordedQuery = '';

  // tappedId is null for a typing pause or a close; a tap always records.
  function recordEvent(tappedId) {
    clearTimeout(pauseTimer);
    const query = shown.query.slice(0, QUERY_MAX_LEN).trim();
    if (query.length < QUERY_MIN_LEN) return;
    if (tappedId === null && query === lastRecordedQuery) return;
    lastRecordedQuery = query;
    queue.push({
      query,
      result_count: shown.ids.length,
      top_product_ids: shown.ids.slice(0, TOP_IDS_MAX),
      tapped_product_id: tappedId,
    });
    if (queue.length > QUEUE_MAX) queue.shift();
    clearTimeout(flushTimer);
    flushTimer = setTimeout(flushEvents, FLUSH_MS);
  }

  function flushEvents() {
    clearTimeout(flushTimer);
    while (queue.length) {
      const batch = queue.splice(0, BATCH_MAX);
      const body = new Blob([JSON.stringify(batch)], { type: 'application/json' });
      if (typeof navigator.sendBeacon !== 'function' || !navigator.sendBeacon('/api/search-events', body)) {
        console.warn('Search events not sent, the browser refused the beacon');
        return;
      }
    }
  }

  function watchSearchClose() {
    const search = alpineStore('search');
    if (!search || !window.Alpine) return;
    let wasOpen = Boolean(search.isOpen);
    window.Alpine.effect(() => {
      const isOpen = Boolean(search.isOpen);
      if (wasOpen && !isOpen) {
        recordEvent(null);
        lastRecordedQuery = ''; // the next search session may repeat this query
        shown = { query: '', ids: [] };
      }
      wasOpen = isOpen;
    });
  }

  // --- start ---------------------------------------------------------------------

  function takeOverFromHtmx() {
    // htmx bound its listeners at load. Cancel what it would send or swap now that the phone answers.
    input.addEventListener('htmx:confirm', (event) => event.preventDefault());
    input.addEventListener('htmx:beforeSwap', (event) => {
      event.detail.shouldSwap = false;
    });
  }

  function onAlpineReady(callback) {
    if (alpineStore('search')) callback();
    else document.addEventListener('alpine:initialized', callback, { once: true });
  }

  async function init() {
    let fromCache = false;
    if (!input || !resultsEl || !window.QMFuzzy) return;
    try {
      fromCache = await loadFromIndexedDb();
      if (!fromCache) await fetchIndex();
    } catch (err) {
      console.error('Product index unavailable, the server search stays in use', err);
      return;
    }
    state.ready = true;
    takeOverFromHtmx();
    input.addEventListener('input', onInput);
    if (input.value.trim().length >= QUERY_MIN_LEN) renderFor(input.value);

    onAlpineReady(watchSearchClose);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') checkVersion(false);
      else flushEvents();
    });
    window.addEventListener('pagehide', flushEvents);
    window.addEventListener('focus', () => checkVersion(false));
    setInterval(() => {
      if (document.visibilityState === 'visible') checkVersion(false);
    }, POLL_MS);
    if (fromCache) checkVersion(true); // a network fetch just made the index current
    document.documentElement.dataset.searchIndex = 'ready';
  }

  init();
})();
