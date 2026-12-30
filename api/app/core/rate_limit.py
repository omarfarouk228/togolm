"""
Redis-based rate limiting for TogoLM API.

Quotas per 24-hour window:
    anonymous    :    20 req  per device (X-Client-Id header, sent by the
                              showcase), with at most 150 req per IP in total;
                              20 req per IP when no device id is sent
    free plan    :   200 req  (identified by key ID)
    dev plan     : 1 000 req  (identified by key ID)
    institution  : 100 000 req (identified by key ID — effectively unlimited)

A spoken question takes up to four requests: transcription, question, and the
answer read in two parts. Only the question counts toward the quota; the voice
requests have a separate allowance, VOICE_REQUESTS_PER_QUERY times as large, so
that they can never cost more than the questions they go with.

Uses Redis INCR + EXPIRE (atomic, safe across multiple Uvicorn workers).
Fails open: if Redis is unavailable, requests are allowed through.

Stats counters written on every request (35-day TTL):
    stats:req:{YYYY-MM-DD}          — total requests
    stats:req:{YYYY-MM-DD}:{plan}   — requests by plan
    stats:rl_hit:{YYYY-MM-DD}       — rate-limit 429s

Environment:
    REDIS_URL           — Redis connection URL (takes priority)
    CELERY_BROKER_URL   — reused as Redis URL if REDIS_URL is not set
    (see api.app.core.redis, the one place that builds the client)
"""

import datetime

import redis
from fastapi import Depends, HTTPException, Request

from api.app.core import redis as shared_redis
from api.app.core.auth import APIKeyRecord, get_api_key

# Limits: plan → (max_requests, window_in_seconds)
_LIMITS: dict[str, tuple[int, int]] = {
    "anon": (20, 86_400),
    "free": (200, 86_400),
    "dev": (1_000, 86_400),
    "institution": (100_000, 86_400),
}

PLAN_QUOTAS: dict[str, int] = {k: v[0] for k, v in _LIMITS.items()}

# Many Togolese mobile users share one public IP (carrier-grade NAT), so a
# per-IP anonymous quota made strangers exhaust each other's: in the week of
# 2026-10-03, 35% of requests were refused. Clients that send a stable,
# random device id get the anonymous quota per device instead. The id is
# client-chosen and can be forged, so a per-IP ceiling stays the real bound
# on what one address can consume.
ANON_SHARED_IP_LIMIT = 150
VOICE_REQUESTS_PER_QUERY = 3  # one transcription, two parts read aloud
_VOICE_PATHS = ("/transcribe", "/speech")
_CLIENT_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")


def _get_client_id(request: Request) -> str | None:
    """The X-Client-Id header if it looks like a random device id, else None."""
    value = (request.headers.get("X-Client-Id") or "").strip()
    if 16 <= len(value) <= 64 and set(value) <= _CLIENT_ID_CHARS:
        return value
    return None


_STATS_TTL = 35 * 86_400  # keep 35 days of stats


def _get_redis() -> redis.Redis:
    """The process-wide client (api.app.core.redis), with socket timeouts."""
    return shared_redis.get_redis()


def _get_client_ip(request: Request) -> str:
    # X-Real-IP is set by Nginx ($remote_addr) and cannot be forged by the client.
    # In production this is the authoritative source; prefer it over X-Forwarded-For.
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    # Fallback for dev/non-Nginx environments: use the leftmost X-Forwarded-For entry.
    # This is the original client IP as reported by the first proxy.
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(
    request: Request,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
) -> None:
    """
    FastAPI dependency — enforces per-plan rate limits via Redis.
    Also records daily stats counters for the /v1/admin/stats endpoint.

    A plain function on purpose: FastAPI runs it in the threadpool, so the
    Redis round-trips never hold the event loop.

    Raises:
        HTTPException 429 — rate limit exceeded
    """
    if isinstance(api_key, APIKeyRecord):
        plan = api_key.plan
        identifier = api_key.id
    elif isinstance(api_key, str):
        plan = "dev"
        identifier = api_key
    else:
        plan = "anon"
        identifier = _get_client_ip(request)

    max_req, window = _LIMITS.get(plan, _LIMITS["dev"])
    # (redis key, limit) pairs, checked in order; the request must fit within
    # every one, and the first one exceeded stops the others from being touched.
    buckets = [(f"rl:{plan}:{identifier}", max_req)]
    if plan == "anon":
        client_id = _get_client_id(request)
        if client_id:
            # The per-IP ceiling comes first: past it no per-device key is
            # created, so made-up X-Client-Id values cannot fill Redis with
            # one key each.
            buckets = [
                (f"rl:anon-ip:{identifier}", ANON_SHARED_IP_LIMIT),
                (f"rl:anon-device:{identifier}:{client_id}", max_req),
            ]
    if str(request.url.path).endswith(_VOICE_PATHS):
        buckets = [
            (key.replace("rl:", "rl:voice:", 1), limit * VOICE_REQUESTS_PER_QUERY)
            for key, limit in buckets
        ]
    today = datetime.date.today().isoformat()

    try:
        r = _get_redis()

        # Rate limit check
        exceeded_limit = None
        for redis_key, limit in buckets:
            count = r.incr(redis_key)
            # Every call, not only the first: if the EXPIRE after the first
            # INCR is lost (timeout), the counter would never expire and its
            # owner would stay refused forever. NX keeps the window fixed.
            r.expire(redis_key, window, nx=True)
            if count > limit:
                exceeded_limit = limit
                break

        # Stats counters — pipeline to keep it one round-trip
        pipe = r.pipeline()
        pipe.incr(f"stats:req:{today}")
        pipe.expire(f"stats:req:{today}", _STATS_TTL)
        pipe.incr(f"stats:req:{today}:{plan}")
        pipe.expire(f"stats:req:{today}:{plan}", _STATS_TTL)
        pipe.execute()

        if exceeded_limit is not None:
            # Record the 429 separately
            r.incr(f"stats:rl_hit:{today}")
            r.expire(f"stats:rl_hit:{today}", _STATS_TTL)
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({exceeded_limit} requests/24 h for plan '{plan}').",
                headers={"Retry-After": str(window)},
            )
    except HTTPException:
        raise
    except Exception:
        pass  # Redis down → fail open


def within_limit(name: str, identifier: str, limit: int, window_s: int) -> bool:
    """Fixed-window counter for one action (sign-ups, feedback, checkouts...).
    True while `identifier` stays within `limit` per `window_s`. Fails open when
    Redis is down, like the main limiter's callers expect."""
    key = f"togolm:limit:{name}:{identifier}"
    try:
        r = _get_redis()
        count = r.incr(key)
        r.expire(key, window_s, nx=True)  # see check_rate_limit
        return count <= limit
    except Exception:
        return True
