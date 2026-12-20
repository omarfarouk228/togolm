"""
Ingest scraped JSONL documents into PostgreSQL + pgvector.

Usage:
    uv run python -m rag.indexation.ingestor corpus/datasets/service_public.jsonl
    uv run python -m rag.indexation.ingestor corpus/datasets/*.jsonl --no-embed
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import psycopg2
from dotenv import load_dotenv
from pgvector.psycopg2 import register_vector
from tqdm import tqdm

from rag.indexation import embed_budget
from rag.indexation.chunker import chunk_by_words
from rag.indexation.cleaner import clean_document, is_useful
from rag.indexation.embedder import get_embedder, max_chunk_words
from rag.indexation.guards import (  # noqa: F401  (thresholds re-exported for callers)
    MAX_HTML_WORDS,
    MAX_NON_LATIN_RATIO,
    MAX_NUMERIC_TOKEN_RATIO,
    is_mostly_numeric,
    rejection_reason,
)
from rag.indexation.titles import better_title

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

EMBED_BATCH_SIZE = 20
# Sized to the embedding model's token window so chunks are never silently
# truncated at embed time (see rag.indexation.embedder.max_chunk_words).
CHUNK_SIZE = max_chunk_words()  # words per chunk
CHUNK_OVERLAP = max(1, CHUNK_SIZE // 8)  # ~12% overlap between consecutive chunks

# Module-level embedder cache: avoids re-instantiating (and re-checking Gemini quota) per batch
_embedder = None
# Why embedding is switched off for the rest of this run (quota, budget, API
# down), or None while it is on. Chunks are then stored without vectors and
# rag.indexation.backfill embeds them later.
_embed_off: str | None = None
_transient_failures = 0
MAX_TRANSIENT_FAILURES = 3

FR_MONTHS = {
    "janvier": "01",
    "février": "02",
    "mars": "03",
    "avril": "04",
    "mai": "05",
    "juin": "06",
    "juillet": "07",
    "août": "08",
    "septembre": "09",
    "octobre": "10",
    "novembre": "11",
    "décembre": "12",
}
FR_DATE_RE = re.compile(r"(\d{1,2})\s+(" + "|".join(FR_MONTHS) + r")\s+(\d{4})", re.IGNORECASE)


def normalize_date(raw: str | None) -> str | None:
    """Convert any date string to ISO YYYY-MM-DD, or return None."""
    if not raw:
        return None
    raw = raw.strip()
    # Already ISO
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw
    # French long format: "28 avril 2025"
    m = FR_DATE_RE.search(raw)
    if m:
        d, month_fr, y = m.group(1), m.group(2).lower(), m.group(3)
        return f"{y}-{FR_MONTHS[month_fr]}-{d.zfill(2)}"
    # ISO-like with time: "2026-04-29T...": truncate
    if re.match(r"^\d{4}-\d{2}-\d{2}T", raw):
        return raw[:10]
    return None


def get_connection() -> psycopg2.extensions.connection:
    password = os.getenv("POSTGRES_PASSWORD") or None
    conn = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "togolm"),
        user=os.getenv("POSTGRES_USER"),
        password=password,
    )
    register_vector(conn)
    return conn


def _switch_embedding_off(reason: str) -> None:
    global _embed_off
    _embed_off = reason
    print(f"  [EMBEDDINGS OFF] {reason}: storing chunks without vectors (backfill will embed)")


def embed_batch(texts: list[str]) -> tuple[list[list[float]] | None, str]:
    """
    Embed a batch of texts with the canonical embedder.

    Returns (vectors, model_id), or (None, model_id) when the embedding API
    can't be used. The chunks are then stored without a vector and picked up
    later by rag.indexation.backfill. This used to fall back to the local
    model instead, which silently wrote vectors from a different vector space
    than the one queries are embedded in, making those chunks unfindable.

    Nothing waits here any more. A refusal used to cost 15 + 30 + 60 s of
    sleep per document, which turned a quota-less weekly ingest into hours of
    sleeping. On a quota error, or once the day's budget for background work
    is used (rag.indexation.embed_budget), embedding is switched off for the
    rest of the run.
    """
    global _embedder, _transient_failures
    if _embedder is None:
        _embedder = get_embedder()
    model_id = _embedder.model_id
    if _embed_off:
        return None, model_id

    if embed_budget.is_metered(_embedder):
        until = embed_budget.exhausted_until()
        if until is not None:
            _switch_embedding_off(embed_budget.describe_exhausted(until))
            return None, model_id
        allowance = embed_budget.backfill_allowance()
        if allowance is not None and allowance < len(texts):
            _switch_embedding_off("daily embedding budget reached")
            return None, model_id

    try:
        vectors = _embedder.encode(texts)
    except Exception as e:
        msg = str(e)
        if embed_budget.is_quota_error(e):
            embed_budget.note_error(e)
            _switch_embedding_off(f"embedding quota ({msg[:120]})")
            return None, model_id
        is_transient = "503" in msg or "UNAVAILABLE" in msg or "502" in msg or "500" in msg
        if not is_transient:
            raise
        _transient_failures += 1
        if _transient_failures >= MAX_TRANSIENT_FAILURES:
            _switch_embedding_off("embedding API unavailable")
        return None, model_id
    _transient_failures = 0
    return vectors, model_id


def content_hash(clean_content: str) -> str:
    """md5 hex of the cleaned text, identical to PostgreSQL's md5(clean_content)."""
    data = clean_content.encode("utf-8", errors="replace")
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def fetch_existing_document(cur, url: str) -> tuple[str, str] | None:
    """Return (id, clean_content) for an existing document by URL, or None."""
    if not url:
        return None
    cur.execute("SELECT id, clean_content FROM documents WHERE url = %s", (url,))
    row = cur.fetchone()
    return (row[0], row[1] or "") if row else None


def fetch_existing_state(cur, url: str, new_hash: str) -> tuple[str, bool, bool] | None:
    """Return (id, content unchanged, hash already stored) for a URL, or None.

    Compares hashes instead of pulling the whole stored text to the client
    (one page weighed 5 MB). Rows written before documents.content_hash
    existed have no stored hash: PostgreSQL then hashes the stored text on the
    spot, so they are handled without a bulk backfill.
    """
    if not url:
        return None
    cur.execute(
        """
        SELECT id,
               COALESCE(content_hash, md5(clean_content)) = %s,
               content_hash IS NOT NULL
        FROM documents WHERE url = %s
        """,
        (new_hash, url),
    )
    row = cur.fetchone()
    return (row[0], bool(row[1]), bool(row[2])) if row else None


def is_filtered(cur, document_id: str) -> bool:
    """True for a document taken out of the corpus on purpose (status 'filtered').

    Such a page must not come back through an ingest: an old dataset file can
    still hold it, and its chunks were deleted, which would otherwise look
    like a document to rebuild. Bringing one back is a manual decision (set
    its status to 'active', then re-ingest).
    """
    cur.execute("SELECT status = 'filtered' FROM documents WHERE id = %s", (document_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def store_content_hash(cur, document_id: str, new_hash: str) -> None:
    """Fill the hash of an unchanged document that has none yet."""
    cur.execute(
        "UPDATE documents SET content_hash = %s WHERE id = %s AND content_hash IS NULL",
        (new_hash, document_id),
    )


def backfill_published_at(cur, document_id: str, raw_date: str | None) -> None:
    """Set published_at on an existing document that has none yet."""
    published_at = normalize_date(raw_date)
    if published_at:
        cur.execute(
            "UPDATE documents SET published_at = %s WHERE id = %s AND published_at IS NULL",
            (published_at, document_id),
        )


def needs_reindex(cur, document_id: str, embed: bool) -> bool:
    """True only if the document has no chunks yet.

    Chunks without a vector are NOT a reason to re-index: that deleted and
    recreated every chunk of the document, throwing away the vectors it
    already had (48,690 chunks lost theirs on one weekly crawl day). Missing
    vectors are the job of rag.indexation.backfill. ``embed`` is kept for
    backward compatibility and no longer changes the answer.
    """
    cur.execute("SELECT COUNT(*) FROM chunks WHERE document_id = %s", (document_id,))
    return cur.fetchone()[0] == 0


def upsert_document(cur, doc: dict) -> str:
    """Insert or update a document row, return its UUID."""
    clean = doc.get("clean_content", "")
    cur.execute(
        """
        INSERT INTO documents
            (source, url, category, subcategory, title,
             raw_content, clean_content, content_hash, language, word_count,
             published_at, metadata, status)
        VALUES
            (%(source)s, %(url)s, %(category)s, %(subcategory)s, %(title)s,
             %(raw_content)s, %(clean_content)s, %(content_hash)s, %(language)s,
             %(word_count)s, %(published_at)s, %(metadata)s, 'active')
        ON CONFLICT (url) DO UPDATE SET
            title         = EXCLUDED.title,
            raw_content   = EXCLUDED.raw_content,
            clean_content = EXCLUDED.clean_content,
            content_hash  = EXCLUDED.content_hash,
            word_count    = EXCLUDED.word_count,
            metadata      = EXCLUDED.metadata,
            -- A re-crawl brings dates the first crawl missed (2026-10 spider
            -- date fixes); never erase a known date with a missing one.
            published_at  = COALESCE(EXCLUDED.published_at, documents.published_at),
            updated_at    = NOW()
        RETURNING id
        """,
        {
            "source": doc.get("source", ""),
            "url": doc.get("url", ""),
            "category": doc.get("category", ""),
            "subcategory": doc.get("subcategory", ""),
            "title": better_title(doc.get("title", ""), clean or ""),
            "raw_content": doc.get("raw_content", ""),
            "clean_content": clean,
            "content_hash": content_hash(clean or ""),
            "language": doc.get("language", "fr"),
            "word_count": len(clean.split()) if clean else 0,
            "published_at": normalize_date(doc.get("published_at")),
            "metadata": json.dumps(doc.get("metadata", {})),
        },
    )
    return cur.fetchone()[0]


def chunk_hash(text: str) -> str:
    """md5 hex of a chunk's text, identical to PostgreSQL's md5(content)."""
    return hashlib.md5(text.encode("utf-8", errors="replace"), usedforsecurity=False).hexdigest()


def existing_chunk_vectors(cur, document_id: str) -> dict[str, tuple]:
    """{md5(chunk text): (embedding, embedding_model)} for a document's chunks.

    Read before the chunks are replaced, so that new chunks with the very same
    text get their vector back instead of waiting for the embedding quota
    again. When a page changes, most of its chunks usually do not. Untagged
    (legacy) vectors are left out: the backfill re-embeds those anyway.
    """
    cur.execute(
        """
        SELECT md5(content), embedding, embedding_model
        FROM chunks
        WHERE document_id = %s AND embedding IS NOT NULL AND embedding_model IS NOT NULL
        """,
        (document_id,),
    )
    return {row[0]: (row[1], row[2]) for row in cur.fetchall()}


def upsert_chunks(
    cur,
    document_id: str,
    chunks_text: list[str],
    embeddings: list[list[float] | None],
    model_id: str | None = None,
    reuse: dict[str, tuple] | None = None,
) -> int:
    """Delete existing chunks for a document, then insert fresh ones.

    A chunk given without an embedding takes over the vector of a previous
    chunk of this document with identical text, when there is one (``reuse``,
    read from the database when not supplied). Returns how many did.
    """
    if reuse is None:
        reuse = existing_chunk_vectors(cur, document_id)
    cur.execute("DELETE FROM chunks WHERE document_id = %s", (document_id,))
    reused = 0
    for idx, (text, emb) in enumerate(zip(chunks_text, embeddings)):
        model = model_id if emb is not None else None
        if emb is None and reuse:
            previous = reuse.get(chunk_hash(text))
            if previous is not None:
                emb, model = previous
                reused += 1
        cur.execute(
            """
            INSERT INTO chunks
                (document_id, chunk_index, content, word_count, embedding, embedding_model)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (document_id, idx, text, len(text.split()), emb, model),
        )
    return reused


def process_file(
    jsonl_path: Path, embed: bool, conn, stats: dict | None = None
) -> tuple[int, int, int, int]:
    """
    Process one JSONL file.
    Returns (total, inserted, skipped, unchanged) counts. ``skipped`` includes
    the documents rejected by the ingestion guards; when a ``stats`` dict is
    given it receives the detail: "rejected" (Counter by reason),
    "chunks_dropped_numeric", "vectors_reused" and "chunks_pending".
    """
    with open(jsonl_path, encoding="utf-8") as f:
        raw_docs = [json.loads(line) for line in f if line.strip()]

    total = len(raw_docs)
    inserted = 0
    skipped = 0
    unchanged = 0
    if stats is None:
        stats = {}
    rejected = stats.setdefault("rejected", Counter())
    for key in ("chunks_dropped_numeric", "vectors_reused", "chunks_pending"):
        stats.setdefault(key, 0)

    # Clean all documents first
    cleaned_docs = []
    for doc in raw_docs:
        clean = clean_document(doc.get("raw_content", ""))
        if not is_useful(clean):
            skipped += 1
            continue
        reason = rejection_reason(clean, doc.get("url"))
        if reason:
            rejected[reason] += 1
            skipped += 1
            continue
        doc["clean_content"] = clean
        cleaned_docs.append(doc)

    if not cleaned_docs:
        return total, 0, skipped, unchanged

    with conn.cursor() as cur:
        for doc in tqdm(cleaned_docs, desc=jsonl_path.name):
            new_hash = content_hash(doc["clean_content"])
            existing = fetch_existing_state(cur, doc.get("url") or "", new_hash)
            if existing is not None and is_filtered(cur, existing[0]):
                rejected["filtered"] += 1
                skipped += 1
                continue
            if existing is not None and existing[1] and not needs_reindex(cur, existing[0], embed):
                # Content unchanged and already chunked: nothing is deleted,
                # whether or not every chunk has its vector yet.
                # Still fill a missing publication date: several spiders
                # extracted none until 2026-10, and a re-crawl must be able to
                # backfill it without re-chunking the whole source.
                backfill_published_at(cur, existing[0], doc.get("published_at"))
                if not existing[2]:
                    store_content_hash(cur, existing[0], new_hash)
                unchanged += 1
                conn.commit()
                continue

            # Split into chunks, minus tables of bare numbers
            raw_chunks = chunk_by_words(
                doc["clean_content"],
                "",
                chunk_size=CHUNK_SIZE,
                overlap=CHUNK_OVERLAP,
            )
            chunk_texts = [c.text for c in raw_chunks if not is_mostly_numeric(c.text)]
            stats["chunks_dropped_numeric"] += len(raw_chunks) - len(chunk_texts)
            if not chunk_texts:
                rejected["numeric_only"] += 1
                skipped += 1
                continue

            doc_id = upsert_document(cur, doc)
            reuse = existing_chunk_vectors(cur, doc_id) if existing is not None else {}

            chunk_embeddings: list[list[float] | None] = [None] * len(chunk_texts)
            model_id = None
            if embed:
                # Only text this document did not already have a vector for.
                to_embed = [i for i, t in enumerate(chunk_texts) if chunk_hash(t) not in reuse]
                for start in range(0, len(to_embed), EMBED_BATCH_SIZE):
                    indexes = to_embed[start : start + EMBED_BATCH_SIZE]
                    batch_embs, model_id = embed_batch([chunk_texts[i] for i in indexes])
                    if batch_embs is None:
                        break  # left NULL for rag.indexation.backfill
                    for i, emb in zip(indexes, batch_embs):
                        chunk_embeddings[i] = emb
                    if start + EMBED_BATCH_SIZE < len(to_embed):
                        time.sleep(0.5)  # Rate limit headroom

            reused = upsert_chunks(cur, doc_id, chunk_texts, chunk_embeddings, model_id, reuse)
            stats["vectors_reused"] += reused
            stats["chunks_pending"] += sum(e is None for e in chunk_embeddings) - reused
            inserted += 1
            conn.commit()  # commit per-document so partial progress survives crashes

    return total, inserted, skipped, unchanged


def main():
    parser = argparse.ArgumentParser(description="Ingest scraped JSONL into PostgreSQL + pgvector")
    parser.add_argument("files", nargs="+", type=Path, help="JSONL files to ingest")
    parser.add_argument(
        "--no-embed",
        action="store_true",
        help="Skip embedding generation (insert text only, useful without Gemini API key)",
    )
    args = parser.parse_args()

    conn = get_connection()
    print(
        f"Connected to PostgreSQL: {'embeddings ON' if not args.no_embed else 'embeddings OFF'}\n"
    )

    total_all = inserted_all = skipped_all = unchanged_all = 0
    stats: dict = {}

    failed_files = []
    for path in args.files:
        if not path.exists():
            print(f"[SKIP] {path} not found")
            continue
        print(f"Processing {path}...")
        try:
            t, i, s, u = process_file(path, embed=not args.no_embed, conn=conn, stats=stats)
            print(
                f"  Done: {i} inserted/reindexed, {u} unchanged (skipped), "
                f"{s} skipped (too short or rejected), {t} total\n"
            )
            total_all += t
            inserted_all += i
            skipped_all += s
            unchanged_all += u
        except Exception as exc:
            conn.rollback()
            print(f"  [ERROR] {path.name} failed: {exc}\n")
            failed_files.append(path.name)

    if failed_files:
        print(f"Failed files ({len(failed_files)}): {', '.join(failed_files)}")

    conn.close()
    print(
        f"Summary: {inserted_all}/{total_all} documents ingested "
        f"({unchanged_all} unchanged, {skipped_all} skipped)"
    )
    rejected = dict(stats.get("rejected", {}))
    print(
        f"Guards: rejected {rejected or 'none'}, "
        f"{stats.get('chunks_dropped_numeric', 0)} numeric chunks dropped. "
        f"Vectors: {stats.get('vectors_reused', 0)} reused, "
        f"{stats.get('chunks_pending', 0)} chunks left to the backfill"
        + (f" (embedding off: {_embed_off})" if _embed_off else "")
    )
    if failed_files:
        # A failed file must fail the run: corpus.tasks.ingest_datasets reads
        # the exit code, and it used to report success whatever happened.
        sys.exit(1)


if __name__ == "__main__":
    main()
