"""
Embedding backlog, drained straight from PostgreSQL.

Three kinds of chunks need work, handled in this order:
  1. missing   : embedding IS NULL (inserted with --no-embed, or the embedding
                 API was down or out of quota at ingest time).
  2. legacy    : embedding set but embedding_model IS NULL: written before the
                 column existed, by either Gemini or the local fallback model.
                 They are simply re-embedded with the canonical model. Telling
                 the two apart with the local model loaded torch into the worker
                 (~1.5 GB of RAM on a saturated host) to save re-embedding a
                 few thousand short chunks.
  3. stale     : embedding_model set but not the canonical model (e.g. after
                 switching models).

Order of the missing chunks. The daily quota is tiny compared to the backlog
(1000 texts a day on the free tier), so what goes first matters: documents
with few pending chunks (ordinary pages and articles) are served first, newest
first, and become fully searchable one after the other. Large documents (long
PDFs) then get a fixed number of chunks per run each, from their beginning, so
they progress without starving everything else. Sorting by collection date
alone let one 15,000-chunk page absorb the quota for weeks.

Budget. Every run stops once the day's shared budget, minus the part reserved
for user questions, is used up, and returns at once while the API is known to
be out of daily quota (see rag.indexation.embed_budget).

Each call is bounded (max_chunks, deadline_s) and commits per batch, so it is
safe to interrupt and is meant to be called repeatedly (see
corpus.tasks.embed_pending_chunks). An embedding API error ends the run early;
the next run picks up where this one stopped.
"""

import os
import time

import numpy as np
from psycopg2.extras import execute_batch

from db import get_conn
from rag.indexation import embed_budget
from rag.indexation.embedder import get_embedder

BATCH_SIZE = 20
# A document with at most this many pending chunks is "small" and goes first.
SMALL_DOC_PENDING = int(os.getenv("EMBED_SMALL_DOC_PENDING", "40"))
# Chunks taken from one large document per run.
LARGE_DOC_CHUNKS_PER_RUN = int(os.getenv("EMBED_LARGE_DOC_CHUNKS_PER_RUN", "40"))
# Documents looked at per run: far more than one day of quota can serve.
PLAN_DOCUMENTS = int(os.getenv("EMBED_PLAN_DOCUMENTS", "2000"))

_canonical = None


def _canonical_embedder():
    global _canonical
    if _canonical is None:
        _canonical = get_embedder()
    return _canonical


# Both queries filter on embedding_model IS NULL so that PostgreSQL can use the
# partial index chunks_embedding_pending_idx (document_id) WHERE
# embedding_model IS NULL. A chunk without a vector never has a model tag: the
# ingestor, this module and the migrations always clear or set both together.
#
# The plan counts index entries only (pending = missing + legacy chunks of the
# document, which is precise enough to tell small documents from large ones)
# and skips documents that are not active (split issues, filtered spam).
_PLAN_SQL = """
    WITH pending AS (
        SELECT document_id, COUNT(*) AS n
        FROM chunks
        WHERE embedding_model IS NULL
        GROUP BY document_id
    )
    SELECT p.document_id, p.n
    FROM pending p
    JOIN documents d ON d.id = p.document_id
    WHERE d.status = 'active'
    ORDER BY (p.n > %s), d.collected_at DESC NULLS LAST, p.document_id
    LIMIT %s
"""

_MISSING_SQL = """
    SELECT id, content, NULL
    FROM chunks
    WHERE document_id = %s
      AND embedding IS NULL
      AND embedding_model IS NULL
    ORDER BY chunk_index
    LIMIT %s
    FOR UPDATE SKIP LOCKED
"""

_LEGACY_SQL = """
    SELECT id, content, embedding
    FROM chunks
    WHERE embedding IS NOT NULL AND embedding_model IS NULL
    LIMIT %s
    FOR UPDATE SKIP LOCKED
"""

_STALE_SQL = """
    SELECT id, content, NULL
    FROM chunks
    WHERE embedding IS NOT NULL
      AND embedding_model IS NOT NULL
      AND embedding_model <> %s
    LIMIT %s
    FOR UPDATE SKIP LOCKED
"""


def _process_batch(cur, rows, canonical) -> dict:
    """Embed one batch of (id, content, _) rows with the canonical model."""
    ids = [r[0] for r in rows]
    texts = [r[1] for r in rows]
    embedded = 0
    for i in range(0, len(texts), BATCH_SIZE):
        batch_ids = ids[i : i + BATCH_SIZE]
        vectors = canonical.encode(texts[i : i + BATCH_SIZE])
        execute_batch(
            cur,
            "UPDATE chunks SET embedding = %s, embedding_model = %s WHERE id = %s",
            [(np.asarray(v), canonical.model_id, cid) for v, cid in zip(vectors, batch_ids)],
        )
        embedded += len(batch_ids)
    return {"embedded": embedded, "tagged": 0}


def _plan_missing(cur) -> list[list]:
    """[[document_id, chunks to take this run], ...] in processing order."""
    cur.execute(_PLAN_SQL, (SMALL_DOC_PENDING, PLAN_DOCUMENTS))
    return [
        [doc_id, n if n <= SMALL_DOC_PENDING else LARGE_DOC_CHUNKS_PER_RUN]
        for doc_id, n in cur.fetchall()
    ]


def _next_missing_rows(cur, plan: list[list], limit: int) -> list[tuple]:
    """Take up to ``limit`` missing chunks from the head of the plan.

    A document leaves the plan once its share for this run is taken or it has
    nothing left (already embedded, or locked by a concurrent run).
    """
    rows: list[tuple] = []
    while plan and len(rows) < limit:
        doc_id, share = plan[0]
        wanted = min(share, limit - len(rows))
        cur.execute(_MISSING_SQL, (doc_id, wanted))
        found = cur.fetchall()
        rows.extend(found)
        if len(found) < wanted or share - len(found) <= 0:
            plan.pop(0)
        else:
            plan[0][1] = share - len(found)
    return rows


def embed_pending(max_chunks: int = 4000, deadline_s: float | None = None) -> dict:
    """Work through the backlog until max_chunks rows are handled, the
    deadline passes, the backlog is empty, the day's budget is used up, or
    the embedding API fails."""
    canonical = _canonical_embedder()
    started = time.monotonic()
    stats = {"model": canonical.model_id, "embedded": 0, "tagged": 0, "stopped": "done"}
    by_kind = {"missing": 0, "legacy": 0, "stale": 0}
    metered = embed_budget.is_metered(canonical)

    if metered:
        until = embed_budget.exhausted_until()
        if until is not None:  # the API would only answer 429: no database, no network
            stats["stopped"] = embed_budget.describe_exhausted(until)
            return {**stats, "by_kind": by_kind}

    conn = get_conn(vector=True)
    try:
        plan: list[list] | None = None
        for kind in ("missing", "legacy", "stale"):
            while True:
                handled = stats["embedded"] + stats["tagged"]
                if handled >= max_chunks:
                    stats["stopped"] = "max_chunks"
                    return {**stats, "by_kind": by_kind}
                if deadline_s is not None and time.monotonic() - started > deadline_s:
                    stats["stopped"] = "deadline"
                    return {**stats, "by_kind": by_kind}

                limit = min(BATCH_SIZE, max_chunks - handled)
                if metered:
                    allowance = embed_budget.backfill_allowance()
                    if allowance is not None:
                        if allowance <= 0:
                            stats["stopped"] = (
                                f"daily budget reached ({embed_budget.used_today()} of "
                                f"{embed_budget.daily_budget()} used, "
                                f"{embed_budget.query_reserve()} reserved for questions)"
                            )
                            return {**stats, "by_kind": by_kind}
                        limit = min(limit, allowance)

                with conn.cursor() as cur:
                    if kind == "missing":
                        if plan is None:
                            plan = _plan_missing(cur)
                        rows = _next_missing_rows(cur, plan, limit)
                    elif kind == "legacy":
                        cur.execute(_LEGACY_SQL, (limit,))
                        rows = cur.fetchall()
                    else:
                        cur.execute(_STALE_SQL, (canonical.model_id, limit))
                        rows = cur.fetchall()
                    if not rows:
                        conn.commit()
                        break
                    try:
                        result = _process_batch(cur, rows, canonical)
                    except Exception as e:  # embedding API down / rate limited
                        conn.rollback()
                        if metered and embed_budget.note_error(e):
                            stats["stopped"] = embed_budget.describe_exhausted()
                        else:
                            stats["stopped"] = f"embedding error: {str(e)[:200]}"
                        return {**stats, "by_kind": by_kind}
                conn.commit()
                stats["embedded"] += result["embedded"]
                stats["tagged"] += result["tagged"]
                by_kind[kind] += len(rows)
        return {**stats, "by_kind": by_kind}
    finally:
        conn.close()


def pending_estimate() -> int:
    """Chunks waiting for a vector (missing + legacy), from the partial index.

    Cheap enough for a health endpoint, unlike pending_counts() which scans
    the whole table to also count stale vectors.
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '2s'")
            cur.execute("SELECT COUNT(*) FROM chunks WHERE embedding_model IS NULL")
            count = cur.fetchone()[0]
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def pending_counts() -> dict:
    """Backlog size per kind, for monitoring (admin health endpoint, CLI)."""
    canonical_id = _canonical_embedder().model_id
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE embedding IS NULL),
                    COUNT(*) FILTER (WHERE embedding IS NOT NULL AND embedding_model IS NULL),
                    COUNT(*) FILTER (WHERE embedding_model IS NOT NULL AND embedding_model <> %s)
                FROM chunks
                """,
                (canonical_id,),
            )
            missing, legacy, stale = cur.fetchone()
        return {"missing": missing, "legacy": legacy, "stale": stale}
    finally:
        conn.close()
