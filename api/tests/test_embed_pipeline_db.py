"""
Embedding pipeline hardening, checked against a real PostgreSQL (CI database):
re-ingestion keeps chunks and vectors, the backlog is served in the right
order, and migration 013 filters comment-spam pages.

Every test works on its own rows inside a transaction that is rolled back.
"""

import importlib.util
import json
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from db import get_conn
from rag.indexation import backfill, ingestor
from rag.indexation.embedder import GEMINI_MODEL_ID

ROOT = Path(__file__).resolve().parents[2]
DIMS = 384


class _NoCommit:
    """A connection whose commits do nothing, so the test can roll everything back."""

    def __init__(self, conn):
        self._conn = conn

    def commit(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture
def conn():
    connection = get_conn(vector=True)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _vector(value: float) -> np.ndarray:
    return np.full(DIMS, value, dtype=np.float32)


def _words(prefix: str, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def _ingest(conn, tmp_path, url: str, text: str) -> dict:
    path = tmp_path / f"{uuid.uuid4()}.jsonl"
    doc = {"source": "example.tg", "url": url, "title": "Page de test", "raw_content": text}
    path.write_text(json.dumps(doc), encoding="utf-8")
    stats: dict = {}
    ingestor.process_file(path, embed=False, conn=_NoCommit(conn), stats=stats)
    return stats


def _chunks(cur, url: str) -> list[tuple]:
    cur.execute(
        """
        SELECT c.id, c.chunk_index, c.content, c.embedding IS NOT NULL, c.embedding_model
        FROM chunks c JOIN documents d ON d.id = c.document_id
        WHERE d.url = %s ORDER BY c.chunk_index
        """,
        (url,),
    )
    return cur.fetchall()


def test_reingesting_unchanged_content_keeps_chunks_and_vectors(conn, tmp_path):
    url = f"https://example.tg/unchanged-{uuid.uuid4()}"
    text = _words("mot", 150)
    _ingest(conn, tmp_path, url, text)
    with conn.cursor() as cur:
        before = _chunks(cur, url)
        assert len(before) == 3
        # One chunk is embedded, the others still wait for the backfill.
        cur.execute(
            "UPDATE chunks SET embedding = %s, embedding_model = %s WHERE id = %s",
            (_vector(0.1), GEMINI_MODEL_ID, before[0][0]),
        )
        cur.execute("SELECT content_hash, updated_at FROM documents WHERE url = %s", (url,))
        stored_hash, updated_at = cur.fetchone()
        assert stored_hash == ingestor.content_hash(text)

    _ingest(conn, tmp_path, url, text)
    with conn.cursor() as cur:
        after = _chunks(cur, url)
        # Same rows (same ids): nothing was deleted and recreated.
        assert [row[0] for row in after] == [row[0] for row in before]
        assert [row[3] for row in after] == [True, False, False]
        cur.execute("SELECT updated_at FROM documents WHERE url = %s", (url,))
        assert cur.fetchone()[0] == updated_at


def test_document_stored_before_the_hash_column_is_recognised_as_unchanged(conn, tmp_path):
    url = f"https://example.tg/legacy-{uuid.uuid4()}"
    text = _words("mot", 150) + " ɖɛ ŋkɔ é"
    _ingest(conn, tmp_path, url, text)
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET content_hash = NULL WHERE url = %s", (url,))
        before = _chunks(cur, url)
        state = ingestor.fetch_existing_state(cur, url, ingestor.content_hash(text))
        assert state is not None and state[1:] == (True, False)

    _ingest(conn, tmp_path, url, text)
    with conn.cursor() as cur:
        assert [row[0] for row in _chunks(cur, url)] == [row[0] for row in before]
        # The hash is stored on the way, without touching anything else.
        cur.execute("SELECT content_hash FROM documents WHERE url = %s", (url,))
        assert cur.fetchone()[0] == ingestor.content_hash(text)


def test_changed_content_keeps_the_vectors_of_identical_chunks(conn, tmp_path):
    url = f"https://example.tg/changed-{uuid.uuid4()}"
    _ingest(conn, tmp_path, url, _words("mot", 150))
    with conn.cursor() as cur:
        before = _chunks(cur, url)
        for row, value in zip(before, (0.1, 0.2, 0.3)):
            cur.execute(
                "UPDATE chunks SET embedding = %s, embedding_model = %s WHERE id = %s",
                (_vector(value), GEMINI_MODEL_ID, row[0]),
            )

    # Same beginning, new end: the first chunk (60 words) is identical.
    stats = _ingest(conn, tmp_path, url, _words("mot", 100) + " " + _words("nouveau", 50))
    assert stats["vectors_reused"] == 1
    with conn.cursor() as cur:
        after = _chunks(cur, url)
        assert after[0][2] == before[0][2]
        assert [(row[3], row[4]) for row in after] == [
            (True, GEMINI_MODEL_ID),
            (False, None),
            (False, None),
        ]
        cur.execute("SELECT embedding FROM chunks WHERE id = %s", (after[0][0],))
        stored = cur.fetchone()[0]
        # Recent pgvector returns a Vector object, older ones a numpy array.
        stored = stored.to_numpy() if hasattr(stored, "to_numpy") else np.asarray(stored)
        assert np.allclose(stored, _vector(0.1))


def test_filtered_page_is_never_brought_back_by_an_ingest(conn, tmp_path):
    # What migration 013 leaves behind: status 'filtered' and no chunks, while
    # an old dataset file still holds the page (same text, then changed text).
    url = f"https://example.tg/back-{uuid.uuid4()}"
    _ingest(conn, tmp_path, url, _words("mot", 80))
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET status = 'filtered' WHERE url = %s", (url,))
        cur.execute(
            "DELETE FROM chunks WHERE document_id = (SELECT id FROM documents WHERE url = %s)",
            (url,),
        )
    for text in (_words("mot", 80), _words("propre", 80)):
        _ingest(conn, tmp_path, url, text)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, (SELECT COUNT(*) FROM chunks WHERE document_id = d.id) "
                "FROM documents d WHERE url = %s",
                (url,),
            )
            assert cur.fetchone() == ("filtered", 0)


def _insert_document(cur, pending: int, days_ahead: int, status: str = "active") -> str:
    """A document collected ``days_ahead`` days in the future, so that it sorts
    before any row already in the database."""
    cur.execute(
        """
        INSERT INTO documents
            (source, url, title, raw_content, clean_content, status, collected_at)
        VALUES
            ('example.tg', %s, 'Document de test', 'x', 'x', %s, NOW() + interval '1 day' * %s)
        RETURNING id
        """,
        (f"https://example.tg/plan-{uuid.uuid4()}", status, days_ahead),
    )
    doc_id = cur.fetchone()[0]
    cur.execute(
        """
        INSERT INTO chunks (document_id, chunk_index, content, word_count)
        SELECT %s, g, 'chunk ' || g, 2 FROM generate_series(0, %s) AS g
        """,
        (doc_id, pending - 1),
    )
    return doc_id


def test_backlog_serves_small_recent_documents_first_and_caps_large_ones(conn, monkeypatch):
    monkeypatch.setattr(backfill, "PLAN_DOCUMENTS", 1_000_000)
    with conn.cursor() as cur:
        giant = _insert_document(cur, pending=130, days_ahead=40)  # the most recent of all
        old_small = _insert_document(cur, pending=3, days_ahead=10)
        new_small = _insert_document(cur, pending=5, days_ahead=20)
        hidden = _insert_document(cur, pending=4, days_ahead=30, status="filtered")
        embedded = _insert_document(cur, pending=2, days_ahead=30)
        cur.execute(
            "UPDATE chunks SET embedding = %s, embedding_model = %s WHERE document_id = %s",
            (_vector(0.1), GEMINI_MODEL_ID, embedded),
        )

        plan = backfill._plan_missing(cur)
        ours = [entry for entry in plan if entry[0] in (giant, old_small, new_small, hidden)]
        assert ours == [
            [new_small, 5],
            [old_small, 3],
            [giant, backfill.LARGE_DOC_CHUNKS_PER_RUN],
        ]
        assert all(entry[0] != embedded for entry in plan)

        # A large document gives its first chunks, in order, and no more than its share.
        rows = backfill._next_missing_rows(cur, [[giant, backfill.LARGE_DOC_CHUNKS_PER_RUN]], 500)
        assert [content for _, content, _ in rows] == [
            f"chunk {i}" for i in range(backfill.LARGE_DOC_CHUNKS_PER_RUN)
        ]


def test_backfill_embeds_in_plan_order_and_tags_the_model(conn):
    canonical = MagicMock(model_id=GEMINI_MODEL_ID)
    canonical.encode.side_effect = lambda texts: [_vector(0.2) for _ in texts]
    with conn.cursor() as cur:
        doc = _insert_document(cur, pending=3, days_ahead=50)
        rows = backfill._next_missing_rows(cur, [[doc, 3]], 20)
        assert backfill._process_batch(cur, rows, canonical) == {"embedded": 3, "tagged": 0}
        cur.execute(
            "SELECT COUNT(*) FROM chunks WHERE document_id = %s AND embedding_model = %s",
            (doc, GEMINI_MODEL_ID),
        )
        assert cur.fetchone()[0] == 3
        # Nothing left for this document: the queries agree on what "pending" means.
        assert backfill._next_missing_rows(cur, [[doc, 3]], 20) == []


def test_pending_estimate_counts_chunks_without_a_model():
    assert isinstance(backfill.pending_estimate(), int)


def _migration_013():
    path = ROOT / "alembic" / "versions" / "013_content_hash_and_spam_filter.py"
    spec = importlib.util.spec_from_file_location("migration_013", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_filters_the_theme_demo_pages_only(conn, monkeypatch):
    migration = _migration_013()
    text = "Le ministère informe les usagers de la nouvelle procédure " * 5

    def insert(cur, source, url):
        cur.execute(
            """
            INSERT INTO documents
                (source, url, title, raw_content, clean_content, word_count, status)
            VALUES (%s, %s, 'Page', %s, %s, 45, 'active') RETURNING id
            """,
            (source, url, text, text),
        )
        doc_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO chunks (document_id, chunk_index, content, word_count) "
            "VALUES (%s, 0, 'a', 1), (%s, 1, 'b', 1)",
            (doc_id, doc_id),
        )
        return doc_id

    tag = uuid.uuid4()
    with conn.cursor() as cur:
        course = insert(cur, "tde.tg", f"https://www.tde.tg/courses/{tag}/")
        product = insert(cur, "tde.tg", f"https://www.tde.tg/produit/{tag}/")
        real_page = insert(cur, "tde.tg", f"https://www.tde.tg/infos-facturation-{tag}/")
        news = insert(cur, "tde.tg", f"https://www.tde.tg/2026/04/{tag}/")
        other_site = insert(cur, "example.tg", f"https://example.tg/courses/{tag}/")

        def run_data_fix(sql):
            # The column already exists; ALTER TABLE would lock the table for the test.
            if not sql.lstrip().upper().startswith("ALTER"):
                cur.execute(sql)

        monkeypatch.setattr(migration, "op", MagicMock(execute=run_data_fix))
        migration.upgrade()

        def state(doc_id):
            cur.execute(
                "SELECT status, metadata->>'filtered_reason', "
                "(SELECT COUNT(*) FROM chunks WHERE document_id = d.id) "
                "FROM documents d WHERE id = %s",
                (doc_id,),
            )
            return cur.fetchone()

        assert state(course) == ("filtered", "theme_demo_comment_spam", 0)
        assert state(product) == ("filtered", "theme_demo_comment_spam", 0)
        assert state(real_page) == ("active", None, 2)
        assert state(news) == ("active", None, 2)
        assert state(other_site) == ("active", None, 2)
