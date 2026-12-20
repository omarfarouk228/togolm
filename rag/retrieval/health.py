"""
Retrieval health: are questions still searched by meaning?

When a question can't be embedded (embedding quota spent, API down),
retrieval falls back to full-text search only. Answers keep coming, only
worse, so nothing looks down: in 2026-12 this was the case for most of every
day and went unnoticed. Each fall back is logged and counted here (Redis,
best-effort), next to the state of the daily embedding budget
(rag.indexation.embed_budget). ``snapshot()`` is what GET /health/retrieval
serves; it never raises.
"""

import logging
import time
from datetime import UTC, datetime

from rag.indexation import embed_budget

logger = logging.getLogger("togolm.retrieval")

_LAST_OK = "togolm:retrieval:last_vector_ok"
_LAST_FALLBACK = "togolm:retrieval:last_vector_fallback"
_LAST_FALLBACK_REASON = "togolm:retrieval:last_vector_fallback_reason"
_FALLBACK_COUNT_PREFIX = "togolm:retrieval:vector_fallbacks:"
_PENDING_CACHE = "togolm:embed:pending_chunks"
_COUNT_TTL_S = 3 * 86400
_PENDING_TTL_S = 300


def record_vector_ok() -> None:
    """A question got its vector (from the API or from the cache)."""
    embed_budget.redis_call(lambda client: client.set(_LAST_OK, time.time()))


def record_vector_fallback(reason: str, exc: BaseException | None = None) -> None:
    """A question is being answered from full-text search only.

    Called once per request. The question itself is never logged.
    """
    detail = f": {type(exc).__name__}: {str(exc)[:200]}" if exc is not None else ""
    logger.warning("Retrieval fell back to full-text only (%s)%s", reason, detail)
    key = _FALLBACK_COUNT_PREFIX + embed_budget.pacific_day()

    def _record(client):
        pipe = client.pipeline()
        pipe.set(_LAST_FALLBACK, time.time())
        pipe.set(_LAST_FALLBACK_REASON, reason)
        pipe.incr(key)
        pipe.expire(key, _COUNT_TTL_S)
        pipe.execute()

    embed_budget.redis_call(_record)


def _iso(epoch) -> str | None:
    try:
        return datetime.fromtimestamp(float(epoch), UTC).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pending_chunks() -> int | None:
    """Chunks waiting for a vector, cached five minutes (uptime probes poll this)."""
    cached = embed_budget.redis_call(lambda client: client.get(_PENDING_CACHE))
    if cached is not None:
        try:
            return int(cached)
        except (TypeError, ValueError):
            pass
    try:
        from rag.indexation.backfill import pending_estimate

        count = int(pending_estimate())
    except Exception:
        return None
    embed_budget.redis_call(lambda client: client.set(_PENDING_CACHE, count, ex=_PENDING_TTL_S))
    return count


def _snapshot() -> dict:
    day = embed_budget.pacific_day()
    values = embed_budget.redis_call(
        lambda client: client.mget(
            _LAST_OK, _LAST_FALLBACK, _LAST_FALLBACK_REASON, _FALLBACK_COUNT_PREFIX + day
        )
    )
    redis_ok = values is not None
    last_ok, last_fallback, reason, fallbacks = values if redis_ok else (None, None, None, None)
    last_ok, last_fallback = _to_float(last_ok), _to_float(last_fallback)
    exhausted = embed_budget.exhausted_until()

    if not redis_ok:
        status = "unknown"
    elif exhausted is not None or (last_fallback and last_fallback > (last_ok or 0)):
        status = "degraded"
    elif last_ok or last_fallback:
        status = "ok"
    else:
        status = "unknown"  # no question since the counters were created

    return {
        "status": status,
        # Day of the embedding quota (Pacific time): counters below reset with it.
        "quota_day": day,
        "embed_used_today": embed_budget.used_today(),
        "embed_daily_budget": embed_budget.daily_budget(),  # 0 = unlimited
        "embed_query_reserve": embed_budget.query_reserve(),
        "exhausted_until": _iso(exhausted) if exhausted is not None else None,
        "last_vector_ok": _iso(last_ok) if last_ok else None,
        "last_vector_fallback": _iso(last_fallback) if last_fallback else None,
        "last_vector_fallback_reason": reason if last_fallback else None,
        "vector_fallbacks_today": int(_to_float(fallbacks) or 0) if redis_ok else None,
        "pending_chunks": _pending_chunks(),
    }


def snapshot() -> dict:
    """State of vector retrieval and of the embedding budget. Never raises."""
    try:
        return _snapshot()
    except Exception as exc:
        return {"status": "unknown", "error": type(exc).__name__}
