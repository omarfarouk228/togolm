"""
Daily embedding budget, shared by every caller of the embedding API.

The Gemini embedding quota is counted per day and per text (a batch of 20
texts costs 20), and resets at midnight Pacific time. On the free tier that is
1000 texts a day: the backlog (rag.indexation.backfill) used to burn all of it
within minutes of the reset, after which every user question failed to embed
and retrieval silently fell back to full-text only until the next day.

Two pieces of shared state live in Redis:
  - a counter of texts embedded during the current Pacific day, incremented by
    the backfill, the ingestor and query embedding alike;
  - an "exhausted until" marker, set when the API answers 429 for a per-day
    quota. While it is set nobody calls the API: the answer is already known.

Settings (read at call time, so they can be changed without a code change):
  EMBED_DAILY_BUDGET   texts per day, default 1000, 0 = unlimited (paid tier)
  EMBED_QUERY_RESERVE  part of the budget kept for user questions, default 200

Everything here fails open: when Redis is unreachable the callers behave as
if there were no budget at all, exactly as before this module existed.
To clear the marker by hand (after moving to a paid tier for instance):
    redis-cli DEL togolm:embed:exhausted_until
"""

import logging
import os
import time
from datetime import UTC, datetime, timedelta, timezone

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from rag.indexation.embedder import LOCAL_MODEL_ID

logger = logging.getLogger("togolm.embeddings")

DEFAULT_DAILY_BUDGET = 1000
DEFAULT_QUERY_RESERVE = 200

_USED_PREFIX = "togolm:embed:used:"
_EXHAUSTED_KEY = "togolm:embed:exhausted_until"
_USED_TTL_S = 3 * 86400

# After a Redis failure, leave it alone for a while: a question must not pay a
# connection timeout on each of its Redis calls while Redis is down.
_RETRY_AFTER_S = 30.0
_client: redis.Redis | None = None
_down_until = 0.0


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        url = os.getenv("REDIS_URL") or os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
        _client = redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=1,
            socket_connect_timeout=1,
            retry=Retry(NoBackoff(), 0),  # one attempt: callers fail open
        )
    return _client


def redis_call(operation, default=None):
    """Run ``operation(client)``; return ``default`` when Redis is unavailable."""
    global _down_until
    if time.monotonic() < _down_until:
        return default
    try:
        return operation(_redis())
    except Exception:
        _down_until = time.monotonic() + _RETRY_AFTER_S
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, "") or default))
    except ValueError:
        return default


def daily_budget() -> int:
    """Texts the embedding API accepts per day; 0 means unlimited."""
    return _env_int("EMBED_DAILY_BUDGET", DEFAULT_DAILY_BUDGET)


def query_reserve() -> int:
    """Part of the daily budget that the backfill and the ingestor leave alone."""
    return _env_int("EMBED_QUERY_RESERVE", DEFAULT_QUERY_RESERVE)


def _pacific_tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Los_Angeles")
    except Exception:  # no tz database in the image: winter offset, one hour off in summer
        return timezone(timedelta(hours=-8))


def _pacific_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(_pacific_tz())


def pacific_day(now: datetime | None = None) -> str:
    """The quota day, e.g. '2026-12-20'."""
    return _pacific_now(now).strftime("%Y-%m-%d")


def next_pacific_midnight(now: datetime | None = None) -> datetime:
    """When the daily quota resets next, as an aware UTC datetime."""
    local = _pacific_now(now)
    tomorrow = (local + timedelta(days=1)).date()
    midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=local.tzinfo)
    return midnight.astimezone(UTC)


def is_metered(embedder) -> bool:
    """The local model has no quota; everything else is counted."""
    return getattr(embedder, "model_id", None) != LOCAL_MODEL_ID


def record(texts: int) -> None:
    """Count ``texts`` embedded texts against today's budget."""
    if texts <= 0:
        return
    key = _USED_PREFIX + pacific_day()

    def _incr(client):
        pipe = client.pipeline()
        pipe.incrby(key, texts)
        pipe.expire(key, _USED_TTL_S)
        pipe.execute()

    redis_call(_incr)


def used_today() -> int | None:
    """Texts embedded today, or None when Redis can't tell."""
    key = _USED_PREFIX + pacific_day()
    try:
        value = redis_call(lambda client: client.get(key) or 0)
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def backfill_allowance() -> int | None:
    """How many more texts background work (backfill, ingest) may embed today.

    None means "no limit known": unlimited budget, or Redis unreachable.
    """
    budget = daily_budget()
    if budget == 0:
        return None
    used = used_today()
    if used is None:
        return None
    return max(0, budget - query_reserve() - used)


def exhausted_until() -> float | None:
    """Epoch seconds until which the daily quota is known to be exhausted."""
    try:
        value = redis_call(lambda client: client.get(_EXHAUSTED_KEY))
        until = float(value) if value else None
    except (TypeError, ValueError):
        return None
    return until if until and until > time.time() else None


def is_exhausted() -> bool:
    return exhausted_until() is not None


def mark_exhausted() -> float:
    """Remember that the daily quota is gone until the next Pacific midnight."""
    until = next_pacific_midnight().timestamp()
    ttl = max(60, int(until - time.time()))
    redis_call(lambda client: client.set(_EXHAUSTED_KEY, until, ex=ttl))
    logger.warning(
        "Embedding daily quota exhausted: no embedding call until %s",
        datetime.fromtimestamp(until, UTC).isoformat(timespec="seconds"),
    )
    return until


def is_quota_error(exc: BaseException) -> bool:
    text = str(exc)
    return "429" in text or "RESOURCE_EXHAUSTED" in text


def is_daily_quota_error(exc: BaseException) -> bool:
    """True for a 429 about a per-day quota (as opposed to per-minute ones).

    Gemini names the violated quota in the message, e.g. quotaId
    'EmbedContentRequestsPerDayPerUserPerProjectPerModel-FreeTier'.
    """
    if not is_quota_error(exc):
        return False
    text = str(exc).lower().replace("_", "").replace(" ", "")
    return "perday" in text or "daily" in text


def note_error(exc: BaseException) -> bool:
    """Mark the quota exhausted when ``exc`` says so. Returns whether it did."""
    if not is_daily_quota_error(exc):
        return False
    if not is_exhausted():  # the embedder and its caller may both report the same error
        mark_exhausted()
    return True


def describe_exhausted(until: float | None = None) -> str:
    """Human-readable stop reason shared by the backfill and the ingestor."""
    until = until if until is not None else exhausted_until()
    if until is None:
        return "daily quota exhausted"
    stamp = datetime.fromtimestamp(until, UTC).isoformat(timespec="seconds")
    return f"daily quota exhausted until {stamp}"
