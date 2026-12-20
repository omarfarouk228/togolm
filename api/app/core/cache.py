"""
Small read-through cache for public, expensive, slowly-changing reads.

GET /v1/stats counted the whole chunks table on every call. Values are kept in
Redis (shared by the Uvicorn workers) and in the process itself, so that a
Redis outage does not bring the per-request scans back: without Redis each
worker still computes a value at most once per TTL.

Values must be JSON-serialisable. Nothing here is per-user: never cache a
response that depends on who is asking.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from api.app.core import redis as shared_redis

logger = logging.getLogger("togolm.cache")

_PREFIX = "togolm:cache:"
# name -> (computed at, epoch seconds; value)
_local: dict[str, tuple[float, Any]] = {}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _redis():
    return shared_redis.get_redis()


def _lock_for(name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(name, threading.Lock())


def _from_redis(name: str) -> tuple[float, Any] | None:
    try:
        raw = _redis().get(_PREFIX + name)
        if not raw:
            return None
        entry = json.loads(raw)
        return float(entry["at"]), entry["value"]
    except Exception:
        return None  # Redis down or unreadable entry: same as a miss


def _to_redis(name: str, at: float, value: Any, ttl_s: int) -> None:
    try:
        _redis().set(_PREFIX + name, json.dumps({"at": at, "value": value}), ex=ttl_s)
    except Exception:
        pass


def cached(name: str, ttl_s: int, compute: Callable[[], Any]) -> Any:
    """The value for `name`, computed at most once per `ttl_s` per process
    (once for all processes while Redis is up).

    While one thread recomputes an expired value, the others get the previous
    one instead of queueing behind it. If computing fails and a previous value
    exists, that one is served; with nothing to serve the error propagates.
    """
    now = time.time()
    entry = _local.get(name)
    if entry and now - entry[0] < ttl_s:
        return entry[1]

    shared = _from_redis(name)
    if shared and now - shared[0] < ttl_s:
        _local[name] = shared
        return shared[1]

    lock = _lock_for(name)
    if not lock.acquire(blocking=entry is None):
        return entry[1]  # someone else is refreshing: serve the previous value
    try:
        fresh = _local.get(name)
        if fresh and time.time() - fresh[0] < ttl_s:
            return fresh[1]  # refreshed while this thread waited for the lock
        try:
            value = compute()
        except Exception:
            if fresh is None:
                raise
            logger.warning("Refreshing %s failed, serving the previous value", name, exc_info=True)
            return fresh[1]
        at = time.time()
        _local[name] = (at, value)
        _to_redis(name, at, value, ttl_s)
        return value
    finally:
        lock.release()


def invalidate(name: str | None = None) -> None:
    """Drop one cached value, or all of them, here and in Redis (best-effort)."""
    names = [name] if name else list(_local)
    for n in names:
        _local.pop(n, None)
        try:
            _redis().delete(_PREFIX + n)
        except Exception:
            pass
