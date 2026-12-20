"""
One Redis client for the whole API process.

Every module used to build its own client, most of them without a timeout:
with Redis slow or unreachable, a request then waited on the socket for as
long as the kernel allowed. The shared client fails after a couple of
seconds, and every caller already treats a Redis error as "carry on without".

Environment:
    REDIS_URL              Redis connection URL (takes priority)
    CELERY_BROKER_URL      reused as the Redis URL when REDIS_URL is not set
    REDIS_SOCKET_TIMEOUT   seconds allowed to connect and to answer (default 2)
"""

import os
import threading

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

_client: redis.Redis | None = None
_lock = threading.Lock()


def redis_url() -> str:
    return os.getenv("REDIS_URL") or os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")


def _timeout() -> float:
    try:
        return max(0.1, float(os.getenv("REDIS_SOCKET_TIMEOUT", "2")))
    except ValueError:
        return 2.0


def get_redis() -> redis.Redis:
    """The shared client (one connection pool per process, strings decoded)."""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                timeout = _timeout()
                _client = redis.from_url(
                    redis_url(),
                    decode_responses=True,
                    socket_timeout=timeout,
                    socket_connect_timeout=timeout,
                    # redis-py retries a failed command up to 10 times with
                    # backoff by default: with Redis down, every call would
                    # cost ten timeouts instead of one.
                    retry=Retry(NoBackoff(), 0),
                )
    return _client


def reset() -> None:
    """Forget the client (tests, or after the URL changed)."""
    global _client
    with _lock:
        _client = None
