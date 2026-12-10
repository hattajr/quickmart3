"""fuzzy.js ranks products exactly like the server's rapidfuzz search."""

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from rapidfuzz import fuzz, process, utils

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER = REPO_ROOT / "tests" / "js" / "fuzzy_parity_runner.js"
CUTOFF = 60
LIMIT = 20

WORDS = [
    "indomie", "mie", "goreng", "ayam", "bawang", "soto", "kari", "rendang", "teh", "botol", "sosro", "kopi",
    "susu", "coklat", "silverqueen", "kerupuk", "tempe", "pedas", "sambal", "abc", "kecap", "manis", "beras",
    "gula", "pasir", "minyak", "bimoli", "frozen", "keju", "roti", "tawar", "biskuit", "wafer", "tango",
    "chitato", "sapi", "balado", "jeruk", "apel", "pocari", "sweat", "aqua", "gelas", "300ml", "1.5L", "500g",
    "pack", "isi", "5", "kimchi", "ramyun", "신라면", "Mr.", "Joe's", "A+", "pop-mie", "x_y",
]  # fmt: skip


def _make_catalog(rng: random.Random, size: int) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    while len(items) < size:
        name = " ".join(rng.choice(WORDS) for _ in range(rng.randint(1, 4)))
        if rng.random() < 0.3:
            name = name.upper()
        if name in seen:
            continue
        seen.add(name)
        keyword = " ".join(rng.choice(WORDS) for _ in range(rng.randint(1, 2))) if rng.random() < 0.4 else ""
        items.append({"id": len(items) + 1, "text": f"{name} {keyword}".strip() if keyword else name})
    return items


def _typo(rng: random.Random, text: str) -> str:
    if len(text) < 3:
        return text
    i = rng.randrange(len(text))
    return text[:i] + text[i + 1 :] if rng.random() < 0.5 else text[:i] + rng.choice("aeiouxz") + text[i + 1 :]


def _queries(rng: random.Random, items: list[dict], count: int) -> list[str]:
    queries: list[str] = []
    for item in rng.sample(items, count):
        text = item["text"]
        first_word = text.split()[0]
        queries += [text, first_word, _typo(rng, text), _typo(rng, first_word), " ".join(text.split()[:2])]
    queries += [
        "  ",
        "!!!",
        "i",
        "zzzzzzzzzz",
        "MIE   goreng",
        "teh-botol",
        "a" * 60,
        "신라",
        "indomie goreng ayam bawang pedas",
    ]
    return queries  # fmt: skip


def _python_ranking(query: str, items: list[dict]) -> list[int]:
    matches = process.extract(
        query,
        [item["text"] for item in items],
        scorer=fuzz.partial_ratio,
        processor=utils.default_process,
        score_cutoff=CUTOFF,
        limit=LIMIT,
    )
    return [items[match[2]]["id"] for match in matches]


def _node_ranking(queries: list[str], items: list[dict]) -> list[list[int]]:
    payload = json.dumps({"items": items, "queries": queries, "cutoff": CUTOFF, "limit": LIMIT})
    result = subprocess.run(
        ["node", str(RUNNER)], input=payload, capture_output=True, text=True, check=True, timeout=120
    )
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
@pytest.mark.parametrize("seed", [20260101, 7])
def test_fuzzy_js_ranks_ids_in_the_same_order_as_rapidfuzz(seed: int) -> None:
    rng = random.Random(seed)
    items = _make_catalog(rng, 312)
    queries = _queries(rng, items, 30)
    assert len(queries) >= 50

    expected = [_python_ranking(query, items) for query in queries]
    actual = _node_ranking(queries, items)

    mismatches = [(q, e, a) for q, e, a in zip(queries, expected, actual, strict=True) if e != a]
    assert mismatches == []
    assert any(len(ranking) == LIMIT for ranking in expected), "catalog never filled the result limit"
    assert any(0 < len(ranking) < LIMIT for ranking in expected), "no query returned a partial list"
    assert any(not ranking for ranking in expected), "no query returned nothing"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_fuzzy_js_returns_nothing_for_blank_queries_and_empty_catalogs() -> None:
    items = [{"id": 1, "text": "Indomie goreng"}]

    assert _node_ranking(["", "   ", "!!"], items) == [[], [], []]
    assert _node_ranking(["indomie"], []) == [[]]
