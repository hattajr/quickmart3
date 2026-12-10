/*
 * Pure fuzzy scoring: an exact port of the server search,
 *   rapidfuzz.process.extract(query, texts, scorer=fuzz.partial_ratio,
 *                             processor=utils.default_process,
 *                             score_cutoff=cutoff, limit=limit)
 * so the phone ranks products exactly as the server did. No DOM, no network.
 *
 * partial_ratio of a shorter and a longer string is the best indel ratio
 * (2 * LCS / (len_a + len_b)) over the longer string's windows of the shorter
 * string's length, plus the shrinking windows at both ends. rapidfuzz skips a
 * window whose last (or first) character does not occur in the shorter
 * string, and for equal lengths it also scores the swapped direction. Both
 * rules are kept: ranking parity depends on them.
 *
 * Exposed as globalThis.QMFuzzy and, under node, as module.exports.
 */
(function (root) {
  'use strict';

  // rapidfuzz default_process: every character that is not a letter or digit
  // (underscore included) becomes a space; then strip + lower. Runs of spaces
  // are NOT collapsed.
  function defaultProcess(text) {
    return String(text || '')
      .replace(/[^\p{L}\p{N}]/gu, ' ')
      .trim()
      .toLowerCase();
  }

  function toCodes(text) {
    return Array.from(text, (ch) => ch.codePointAt(0));
  }

  function countCodes(codes) {
    const counts = new Map();
    for (const code of codes) counts.set(code, (counts.get(code) || 0) + 1);
    return counts;
  }

  function prepare(text) {
    const processed = defaultProcess(text);
    const codes = toCodes(processed);
    return { processed, codes, counts: countCodes(codes), charset: new Set(codes) };
  }

  // LCS length of a[aStart, aEnd) and b[bStart, bEnd) with two reusable rows.
  function makeLcsLength(rowA, rowB) {
    return function lcsLength(a, aStart, aEnd, b, bStart, bEnd) {
      const bLen = bEnd - bStart;
      let prev = rowA;
      let cur = rowB;
      prev.fill(0, 0, bLen + 1);
      for (let i = aStart; i < aEnd; i++) {
        cur[0] = 0;
        const ca = a[i];
        for (let j = 0; j < bLen; j++) {
          cur[j + 1] = ca === b[bStart + j] ? prev[j] + 1 : Math.max(prev[j + 1], cur[j]);
        }
        const swap = prev;
        prev = cur;
        cur = swap;
      }
      return prev[bLen];
    };
  }

  // rapidfuzz _partial_ratio_impl for len(shorter) <= len(longer).
  function windowBestScore(shorter, longer, shorterSet, lcsLength) {
    const shortLen = shorter.length;
    const longLen = longer.length;
    let best = 0;
    // Returns true when a perfect score is reached and the scan can stop.
    const consider = (winStart, winEnd) => {
      const winLen = winEnd - winStart;
      if ((200 * Math.min(shortLen, winLen)) / (shortLen + winLen) <= best) return false;
      const score = (200 * lcsLength(shorter, 0, shortLen, longer, winStart, winEnd)) / (shortLen + winLen);
      if (score > best) best = score;
      return best === 100;
    };
    for (let i = 1; i < shortLen; i++) {
      if (shorterSet.has(longer[i - 1]) && consider(0, i)) return 100;
    }
    for (let i = 0; i < longLen - shortLen; i++) {
      if (shorterSet.has(longer[i + shortLen - 1]) && consider(i, i + shortLen)) return 100;
    }
    for (let i = longLen - shortLen; i < longLen; i++) {
      if (shorterSet.has(longer[i]) && consider(i, longLen)) return 100;
    }
    return best;
  }

  function partialRatio(a, b, lcsLength) {
    if (!a.codes.length || !b.codes.length) return 0;
    const aIsShorter = a.codes.length <= b.codes.length;
    const shorter = aIsShorter ? a : b;
    const longer = aIsShorter ? b : a;
    if (longer.processed.includes(shorter.processed)) return 100;
    let best = windowBestScore(shorter.codes, longer.codes, shorter.charset, lcsLength);
    if (best !== 100 && a.codes.length === b.codes.length) {
      best = Math.max(best, windowBestScore(longer.codes, shorter.codes, longer.charset, lcsLength));
    }
    return best;
  }

  // LCS(shorter, any window) is at most the multiset overlap of the two
  // strings, so no window can score above 200 * overlap / (shortLen + overlap).
  function scoreUpperBound(query, item) {
    const queryIsShorter = query.codes.length <= item.codes.length;
    const shortLen = queryIsShorter ? query.codes.length : item.codes.length;
    const [small, large] = queryIsShorter ? [query.counts, item.counts] : [item.counts, query.counts];
    let overlap = 0;
    for (const [code, count] of small) overlap += Math.min(count, large.get(code) || 0);
    return overlap === 0 ? 0 : (200 * overlap) / (shortLen + overlap);
  }

  const preparedItems = new WeakMap();
  function preparedFor(item) {
    let prepared = preparedItems.get(item);
    if (!prepared) {
      prepared = prepare(item.text);
      preparedItems.set(item, prepared);
    }
    return prepared;
  }

  /**
   * Rank items for a query. items: [{id, text}] in catalog order. Returns up
   * to `limit` ids, best score first, catalog order breaking ties, scoring at
   * least `cutoff`.
   */
  function extract(query, items, cutoff, limit) {
    const q = prepare(query);
    if (!q.codes.length || limit <= 0) return [];
    const prepared = items.map(preparedFor);
    const maxLen = prepared.reduce((max, p) => Math.max(max, p.codes.length), q.codes.length);
    const lcsLength = makeLcsLength(new Uint32Array(maxLen + 2), new Uint32Array(maxLen + 2));

    let ranked = [];
    let floor = null; // the score to beat once `limit` results are held
    for (let idx = 0; idx < items.length; idx++) {
      const bound = scoreUpperBound(q, prepared[idx]);
      // Scanning in catalog order, a tie with the held floor cannot win.
      if (floor === null ? bound < cutoff : bound <= floor) continue;
      const score = partialRatio(q, prepared[idx], lcsLength);
      if (score < cutoff) continue;
      ranked.push({ id: items[idx].id, score, idx });
      if (ranked.length > limit) {
        ranked.sort((a, b) => b.score - a.score || a.idx - b.idx);
        ranked.length = limit;
      }
      if (ranked.length === limit) floor = Math.min(...ranked.map((r) => r.score));
    }
    ranked.sort((a, b) => b.score - a.score || a.idx - b.idx);
    return ranked.map((r) => r.id);
  }

  const api = { defaultProcess, extract };
  root.QMFuzzy = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
