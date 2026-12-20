import pytest
from fastapi.testclient import TestClient

from api.app.main import app

client = TestClient(app)


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_categories():
    from api.app.features.corpus.router import CATEGORIES

    response = client.get("/v1/categories")
    assert response.status_code == 200
    data = response.json()
    assert set(data["counts"]) == set(CATEGORIES)
    # Only categories that hold documents are announced.
    assert data["categories"] == [c for c in CATEGORIES if data["counts"][c] > 0]
    assert data["total"] == len(data["categories"])


def test_categories_hide_empty_and_count_subcategories():
    """A category with no document must not be announced; one only present as
    a subcategory (press articles about health) must be."""
    from unittest.mock import MagicMock, patch

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = [("legal", 12), ("health", 3)]
    with patch("api.app.features.corpus.router.get_conn", return_value=conn):
        response = client.get("/v1/categories")

    assert response.status_code == 200
    data = response.json()
    assert data["categories"] == ["legal", "health"]
    assert data["total"] == 2
    assert data["counts"]["health"] == 3
    assert data["counts"]["agriculture"] == 0
    sql = cur.execute.call_args.args[0]
    assert "d.subcategory" in sql


def test_stats():
    response = client.get("/v1/stats")
    assert response.status_code == 200
    data = response.json()
    assert "total_documents" in data
    assert "languages" in data


def test_query_returns_answer():
    response = client.post("/v1/query", json={"question": "Comment créer une SARL au Togo ?"})
    assert response.status_code == 200
    data = response.json()
    assert "answer" in data
    assert "sources" in data
    assert "latency_ms" in data


def test_embed_returns_vector():
    pytest.importorskip("sentence_transformers")
    response = client.post("/v1/embed", json={"text": "Test text"})
    assert response.status_code == 200
    data = response.json()
    assert "embedding" in data
    assert len(data["embedding"]) == 384


def test_stats_includes_sources():
    response = client.get("/v1/stats")
    assert response.status_code == 200
    data = response.json()
    assert "sources" in data
    assert len(data["sources"]) > 0
    first = data["sources"][0]
    assert "source" in first
    assert "documents" in first
    assert "chunks" in first


def test_list_documents():
    response = client.get("/v1/documents")
    assert response.status_code == 200
    data = response.json()
    assert "documents" in data
    assert "total" in data
    assert "pages" in data
    assert data["total"] > 0


def test_list_documents_filter_by_source():
    response = client.get("/v1/documents?source=jo.gouv.tg&page_size=5")
    assert response.status_code == 200
    data = response.json()
    assert all(d["source"] == "jo.gouv.tg" for d in data["documents"])


def test_get_document_by_id():
    # Get any valid ID from the list
    list_resp = client.get("/v1/documents?page_size=1")
    doc_id = list_resp.json()["documents"][0]["id"]

    response = client.get(f"/v1/documents/{doc_id}")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == doc_id
    assert "chunks" in data
    assert isinstance(data["chunks"], list)


def test_get_document_not_found():
    response = client.get("/v1/documents/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404


def test_preview_document():
    list_resp = client.get("/v1/documents?page_size=1")
    doc = list_resp.json()["documents"][0]
    if not doc["url"]:
        pytest.skip("sampled document has no url")

    response = client.get("/v1/documents/preview", params={"url": doc["url"]})
    assert response.status_code == 200
    data = response.json()
    assert data["url"] == doc["url"]
    assert data["source"] == doc["source"]
    # Favicon is derived from our own source field, never fetched from the target URL.
    assert data["favicon"] == f"https://www.google.com/s2/favicons?sz=64&domain={doc['source']}"


def test_preview_document_not_found():
    response = client.get(
        "/v1/documents/preview", params={"url": "https://example.com/does-not-exist"}
    )
    assert response.status_code == 404


def test_preview_document_has_its_own_cap_not_the_plan_quota(monkeypatch):
    """Previews skip the anonymous plan quota (20/day per IP) and use their own cap."""
    import api.app.core.rate_limit as rl
    import api.app.features.documents.router as documents

    # An exhausted plan quota must not block previews...
    monkeypatch.setitem(rl._LIMITS, "anon", (0, 86_400))
    url = "https://example.com/does-not-exist"
    assert client.get("/v1/documents/preview", params={"url": url}).status_code == 404

    # ...only the preview's own per-IP cap does.
    monkeypatch.setattr(documents, "within_limit", lambda *a, **k: False)
    response = client.get("/v1/documents/preview", params={"url": url})
    assert response.status_code == 429
    assert "preview" in response.json()["detail"]


def test_search():
    response = client.get("/v1/search?q=budget+togo")
    assert response.status_code == 200
    data = response.json()
    assert "results" in data
    assert "total" in data
    assert data["query"] == "budget togo"


def test_document_with_invalid_id_is_not_found():
    response = client.get("/v1/documents/abc")
    assert response.status_code == 404


def test_search_requires_all_words_before_any_word():
    """AND first; OR only when no document has every word."""
    from unittest.mock import MagicMock, patch

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    row = ("00000000-0000-0000-0000-000000000002", "jo.gouv.tg", "u", "Budget", "budget", 0.5)
    cur.fetchall.side_effect = [[], [row]]
    cur.fetchone.return_value = (1,)
    with patch("api.app.features.documents.router.get_conn", return_value=conn):
        response = client.get("/v1/search?q=budget+zzqx&category=health")

    assert response.status_code == 200
    assert response.json()["total"] == 1
    queries = [c.args[0] for c in cur.execute.call_args_list]
    assert "websearch_to_tsquery" in queries[0]
    assert "' | '" in queries[1]
    assert "IN (category, subcategory)" in queries[0]
    assert "ILIKE" not in " ".join(queries)


def test_recent_documents():
    response = client.get("/v1/documents/recent")
    assert response.status_code == 200
    data = response.json()
    assert "documents" in data
    assert len(data["documents"]) <= 6  # default limit
    if data["documents"]:
        doc = data["documents"][0]
        assert {"id", "source", "url", "title", "category"} <= doc.keys()


def test_recent_documents_respects_limit():
    response = client.get("/v1/documents/recent?limit=2")
    assert response.status_code == 200
    assert len(response.json()["documents"]) <= 2


def test_recent_documents_rejects_limit_over_max():
    response = client.get("/v1/documents/recent?limit=999")
    assert response.status_code == 422


# ── Caching of the public read endpoints (no database needed) ────────────────


def _stats_conn():
    """A fake connection answering the queries of /v1/stats and /v1/categories."""
    import datetime
    from unittest.mock import MagicMock

    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.side_effect = [(5,), (datetime.datetime(2026, 12, 1, 8, 30),)]
    cur.fetchall.side_effect = [
        [("fr",), ("ee",)],  # languages
        [("jo.gouv.tg", 4, 9), ("otr.tg", 1, 0)],  # per source
        [("legal", 4), ("economy", 1)],  # category counts
    ]
    return conn


def test_stats_are_computed_once_then_served_from_the_cache():
    from unittest.mock import patch

    from api.app.features.corpus import router as corpus

    conn = _stats_conn()
    with (
        patch.object(corpus, "get_conn", return_value=conn) as get_conn,
        patch.object(corpus, "chunk_counts", return_value=(12, 9)) as counts,
    ):
        first = client.get("/v1/stats")
        again = [client.get("/v1/stats") for _ in range(4)]

    assert first.status_code == 200
    assert first.json() == {
        "total_documents": 5,
        "total_chunks": 9,  # chunks with an embedding, as before
        "languages": ["ee", "fr"],
        "categories": ["legal", "economy"],
        "sources": [
            {"source": "jo.gouv.tg", "documents": 4, "chunks": 9},
            {"source": "otr.tg", "documents": 1, "chunks": 0},
        ],
        "last_updated": "2026-12-01T08:30:00",
        "model_version": "togolm-embed-v1",
    }
    assert all(r.json() == first.json() for r in again)
    # One connection for the statistics, one for the category counts: 5 requests.
    assert get_conn.call_count == 2
    counts.assert_called_once()
    assert first.headers["Cache-Control"] == f"public, max-age={corpus.STATS_MAX_AGE_S}"


def test_stats_keep_working_from_the_cache_when_the_database_goes_away():
    from unittest.mock import patch

    import psycopg2

    from api.app.core import cache
    from api.app.features.corpus import router as corpus

    with (
        patch.object(corpus, "get_conn", return_value=_stats_conn()),
        patch.object(corpus, "chunk_counts", return_value=(12, 9)),
    ):
        fresh = client.get("/v1/stats").json()
    # Expire both entries, then lose the database.
    for name, (_, value) in list(cache._local.items()):
        cache._local[name] = (0.0, value)
    with patch.object(corpus, "get_conn", side_effect=psycopg2.OperationalError("down")):
        response = client.get("/v1/stats")
    assert response.status_code == 200
    assert response.json() == fresh


def test_categories_are_cached_and_cacheable():
    from unittest.mock import MagicMock, patch

    from api.app.features.corpus import router as corpus

    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchall.return_value = [("health", 3)]
    with patch.object(corpus, "get_conn", return_value=conn) as get_conn:
        responses = [client.get("/v1/categories") for _ in range(3)]
    assert [r.json()["categories"] for r in responses] == [["health"]] * 3
    assert get_conn.call_count == 1
    assert responses[0].headers["Cache-Control"].startswith("public, max-age=")


def test_recent_documents_are_cached_whatever_the_limit():
    from unittest.mock import MagicMock, patch

    from api.app.features.corpus import router as corpus

    rows = [
        (f"id-{n}", "jo.gouv.tg", f"https://jo.gouv.tg/{n}", f"Doc {n}", "legal") for n in range(12)
    ]
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = rows
    with patch.object(corpus, "get_conn", return_value=conn) as get_conn:
        default = client.get("/v1/documents/recent")
        two = client.get("/v1/documents/recent?limit=2")
        all_of_them = client.get("/v1/documents/recent?limit=12")

    assert [d["id"] for d in default.json()["documents"]] == [f"id-{n}" for n in range(6)]
    assert [d["id"] for d in two.json()["documents"]] == ["id-0", "id-1"]
    assert len(all_of_them.json()["documents"]) == 12
    assert get_conn.call_count == 1  # one query, at the maximum limit
    assert cur.execute.call_args.args[1] == (corpus.RECENT_DOCUMENTS_MAX_LIMIT,)
    assert default.headers["Cache-Control"] == f"public, max-age={corpus.RECENT_MAX_AGE_S}"


@pytest.mark.parametrize("path", ["/v1/stats", "/v1/categories", "/v1/documents/recent"])
def test_public_reads_have_a_per_ip_cap(path, monkeypatch):
    from unittest.mock import patch

    from api.app.features.corpus import router as corpus

    seen = []

    def refuse(name, identifier, limit, window_s):
        seen.append((name, identifier, limit, window_s))
        return False

    monkeypatch.setattr(corpus, "within_limit", refuse)
    with patch.object(corpus, "get_conn", side_effect=AssertionError("database touched")):
        response = client.get(path, headers={"X-Real-IP": "41.207.9.9"})
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert "Cache-Control" not in response.headers
    assert seen == [("public_read", "41.207.9.9", corpus.PUBLIC_READS_PER_IP_PER_MIN, 60)]


def test_public_read_handlers_do_not_run_on_the_event_loop():
    """They use synchronous psycopg2: as coroutines they froze a whole worker."""
    import inspect

    from api.app.features.corpus import router as corpus

    for handler in (corpus.corpus_stats, corpus.recent_documents, corpus.list_categories):
        assert not inspect.iscoroutinefunction(handler)
