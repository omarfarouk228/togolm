"""
GET /v1/categories       — List corpus categories that hold documents, with counts
GET /v1/stats            — Public corpus statistics
GET /v1/documents/recent — Small fixed-size list of recent documents for display

Public, unauthenticated and outside the plan quota, so each answer is cached
(api.app.core.cache: Redis, plus the process itself when Redis is down) and
only a generous per-IP cap applies. /v1/stats used to count the 800k-row
chunks table on every call, inside an async handler: each call froze one of
the two workers, health checks included.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from api.app.core.cache import cached
from api.app.core.rate_limit import _get_client_ip, within_limit
from api.app.features.admin.service import chunk_counts
from db import get_conn

router = APIRouter(tags=["Corpus"])

RECENT_DOCUMENTS_MAX_LIMIT = 12

# The corpus only moves with ingestion (a few crawls a day).
STATS_TTL_S = 600
RECENT_TTL_S = 300
# What browsers and proxies may keep, on top of the server-side cache.
STATS_MAX_AGE_S = 300
RECENT_MAX_AGE_S = 120
# Cached answers are cheap; this only stops a loop from one address. Generous
# because many mobile users share one public IP (carrier-grade NAT).
PUBLIC_READS_PER_IP_PER_MIN = 120

CATEGORIES = [
    "administrative",
    "legal",
    "education",
    "economy",
    "health",
    "agriculture",
    "politics",
    "press",
    "culture",
    "culinary",
]


class CategoryResponse(BaseModel):
    categories: list[str]
    total: int
    counts: dict[str, int]


class SourceStat(BaseModel):
    source: str
    documents: int
    chunks: int


class RecentDocument(BaseModel):
    id: str
    source: str
    url: str | None
    title: str | None
    category: str | None


class RecentDocumentsResponse(BaseModel):
    documents: list[RecentDocument]


class StatsResponse(BaseModel):
    model_config = {"protected_namespaces": ()}

    total_documents: int
    total_chunks: int
    languages: list[str]
    categories: list[str]
    sources: list[SourceStat]
    last_updated: str | None
    model_version: str


def _category_counts(cur) -> dict[str, int]:
    """Active documents per known category, counted the way the search filter
    matches them: on category OR subcategory (news sites file health, economy...
    articles under "press" with the topic in subcategory)."""
    cur.execute(
        """
        SELECT t.cat, COUNT(*)
        FROM documents d
        CROSS JOIN LATERAL (
            SELECT DISTINCT unnest(ARRAY[d.category, d.subcategory]) AS cat
        ) t
        WHERE d.status = 'active' AND t.cat = ANY(%s)
        GROUP BY t.cat
        """,
        (CATEGORIES,),
    )
    found = dict(cur.fetchall())
    return {cat: found.get(cat, 0) for cat in CATEGORIES}


def _non_empty(counts: dict[str, int]) -> list[str]:
    return [cat for cat in CATEGORIES if counts[cat] > 0]


def _load_category_counts() -> dict[str, int]:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            return _category_counts(cur)
    finally:
        conn.close()


def _cached_category_counts() -> dict[str, int]:
    counts = cached("corpus:category_counts", STATS_TTL_S, _load_category_counts)
    # A category added since the value was cached counts as empty until refresh.
    return {cat: int(counts.get(cat, 0)) for cat in CATEGORIES}


def _load_stats() -> dict:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM documents WHERE status = 'active'")
            total_docs = cur.fetchone()[0]

            cur.execute("SELECT DISTINCT language FROM documents WHERE status = 'active'")
            languages = [row[0] for row in cur.fetchall() if row[0]]

            cur.execute(
                "SELECT MAX(GREATEST(collected_at, updated_at)) FROM documents WHERE status = 'active'"
            )
            last_updated = cur.fetchone()[0]

            cur.execute(
                """
                SELECT d.source, COUNT(DISTINCT d.id), COUNT(c.id)
                FROM documents d
                LEFT JOIN chunks c ON c.document_id = d.id
                WHERE d.status = 'active'
                GROUP BY d.source
                ORDER BY COUNT(DISTINCT d.id) DESC
                """
            )
            source_rows = cur.fetchall()
        # Chunks with an embedding: the count the admin pages already cache.
        _, embedded_chunks = chunk_counts(conn)
    finally:
        conn.close()

    return {
        "total_documents": total_docs,
        "total_chunks": embedded_chunks,
        "languages": sorted(languages) or ["fr"],
        "sources": [
            {"source": row[0], "documents": row[1], "chunks": row[2] or 0} for row in source_rows
        ],
        "last_updated": last_updated.isoformat() if last_updated else None,
    }


def _load_recent_documents() -> list[dict]:
    """The newest RECENT_DOCUMENTS_MAX_LIMIT documents; callers slice."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, source, url, title, category
                FROM documents
                WHERE status = 'active'
                ORDER BY collected_at DESC
                LIMIT %s
                """,
                (RECENT_DOCUMENTS_MAX_LIMIT,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [
        {"id": str(r[0]), "source": r[1] or "", "url": r[2], "title": r[3], "category": r[4]}
        for r in rows
    ]


def limit_public_reads(request: Request) -> None:
    """Per-IP cap shared by the three endpoints (fails open without Redis)."""
    if not within_limit("public_read", _get_client_ip(request), PUBLIC_READS_PER_IP_PER_MIN, 60):
        raise HTTPException(
            status_code=429,
            detail="Too many requests, slow down.",
            headers={"Retry-After": "60"},
        )


def _cacheable(response: Response, max_age_s: int) -> None:
    response.headers["Cache-Control"] = f"public, max-age={max_age_s}"


_limited = [Depends(limit_public_reads)]


@router.get("/categories", response_model=CategoryResponse, dependencies=_limited)
def list_categories(response: Response):
    """Return the categories that currently hold documents, so a filter on any
    of them returns results. ``counts`` covers every known category, zeros
    included, to show where coverage is thin. Cached for a few minutes."""
    counts = _cached_category_counts()
    categories = _non_empty(counts)
    _cacheable(response, STATS_MAX_AGE_S)
    return CategoryResponse(categories=categories, total=len(categories), counts=counts)


@router.get("/stats", response_model=StatsResponse, dependencies=_limited)
def corpus_stats(response: Response):
    """Return statistics about the corpus from PostgreSQL, at most a few
    minutes old."""
    stats = cached("corpus:stats", STATS_TTL_S, _load_stats)
    _cacheable(response, STATS_MAX_AGE_S)
    return StatsResponse(
        **stats,
        categories=_non_empty(_cached_category_counts()),
        model_version="togolm-embed-v1",
    )


@router.get("/documents/recent", response_model=RecentDocumentsResponse, dependencies=_limited)
def recent_documents(
    response: Response, limit: int = Query(6, ge=1, le=RECENT_DOCUMENTS_MAX_LIMIT)
):
    """Small, unauthenticated feed of recent documents for display (homepage,
    marketing surfaces), outside the plan quota and cached for a few minutes.
    Not paginated or filterable: use GET /v1/documents for browsing, which
    stays behind the rate limit."""
    documents = cached("corpus:recent_documents", RECENT_TTL_S, _load_recent_documents)
    _cacheable(response, RECENT_MAX_AGE_S)
    return RecentDocumentsResponse(documents=[RecentDocument(**d) for d in documents[:limit]])
