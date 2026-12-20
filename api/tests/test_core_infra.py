"""Shared plumbing: Redis client, read-through cache, connection pool, body
limit, readiness probes. No PostgreSQL or Redis needed: both are faked."""

import asyncio
import logging
import sys
import threading
import time
import types
from unittest.mock import MagicMock, patch

import psycopg2
import psycopg2.pool
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from api.app import main
from api.app.core import body_limit, cache
from api.app.core import redis as shared_redis
from api.app.core.body_limit import BodySizeLimitMiddleware
from api.app.main import app
from db import connection

client = TestClient(app)


# ── Redis client factory ─────────────────────────────────────────────────────


@pytest.fixture
def fresh_redis_factory():
    shared_redis.reset()
    yield
    shared_redis.reset()


def test_redis_client_has_timeouts_and_is_shared(fresh_redis_factory, monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://cache.internal:6379/3")
    monkeypatch.delenv("REDIS_SOCKET_TIMEOUT", raising=False)
    with patch.object(shared_redis.redis, "from_url") as from_url:
        first = shared_redis.get_redis()
        second = shared_redis.get_redis()
    assert first is second
    from_url.assert_called_once()
    args, kwargs = from_url.call_args
    assert args == ("redis://cache.internal:6379/3",)
    assert kwargs["decode_responses"] is True
    assert kwargs["socket_timeout"] == 2.0
    assert kwargs["socket_connect_timeout"] == 2.0
    # One attempt per command: with Redis down a call costs one timeout, not ten.
    assert kwargs["retry"].get_retries() == 0


def test_redis_url_falls_back_to_the_celery_broker(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://broker:6379/0")
    assert shared_redis.redis_url() == "redis://broker:6379/0"
    monkeypatch.setenv("REDIS_URL", "redis://primary:6379/1")
    assert shared_redis.redis_url() == "redis://primary:6379/1"
    monkeypatch.delenv("REDIS_URL")
    monkeypatch.delenv("CELERY_BROKER_URL")
    assert shared_redis.redis_url() == "redis://localhost:6379/0"


def test_every_module_uses_the_shared_client():
    import inspect

    from api.app.core import rate_limit
    from api.app.features.admin import service as admin_service
    from api.app.features.auth import router as auth_router
    from api.app.features.bots import core as bots
    from rag.generation import health

    sentinel = object()
    with patch.object(shared_redis, "get_redis", return_value=sentinel):
        assert admin_service.get_redis() is sentinel
        assert auth_router._get_redis() is sentinel
        assert bots._redis() is sentinel
        assert health._redis() is sentinel
    # rate_limit._get_redis is replaced by conftest for the whole session, so
    # it is checked by its source, like the absence of private clients.
    assert "shared_redis.get_redis()" in inspect.getsource(rate_limit)
    for module in (rate_limit, admin_service, auth_router, bots, health):
        assert "redis.from_url" not in inspect.getsource(module)


# ── Read-through cache ───────────────────────────────────────────────────────


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


def test_cache_computes_once_then_serves_from_memory():
    calls = []
    fake = FakeRedis()
    with patch.object(cache, "_redis", return_value=fake):
        for _ in range(3):
            assert cache.cached("t:one", 60, lambda: calls.append(1) or {"n": 1}) == {"n": 1}
    assert len(calls) == 1
    assert "togolm:cache:t:one" in fake.store


def test_cache_is_shared_between_workers_through_redis():
    """A second process (empty local cache) reads the value the first one stored."""
    fake = FakeRedis()
    with patch.object(cache, "_redis", return_value=fake):
        cache.cached("t:shared", 60, lambda: [1, 2, 3])
        cache._local.clear()  # "another worker"
        assert cache.cached("t:shared", 60, lambda: pytest.fail("recomputed")) == [1, 2, 3]


def test_cache_survives_a_redis_outage_without_recomputing_every_time():
    calls = []
    with patch.object(cache, "_redis", side_effect=ConnectionError("down")):
        for _ in range(5):
            cache.cached("t:outage", 60, lambda: calls.append(1) or "value")
    assert len(calls) == 1


def test_cache_recomputes_after_the_ttl(monkeypatch):
    calls = []
    now = [1_000.0]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    cache.cached("t:ttl", 60, lambda: calls.append(1) or len(calls))
    now[0] += 59
    assert cache.cached("t:ttl", 60, lambda: calls.append(1) or len(calls)) == 1
    now[0] += 2
    assert cache.cached("t:ttl", 60, lambda: calls.append(1) or len(calls)) == 2


def test_cache_serves_the_previous_value_when_a_refresh_fails(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    cache.cached("t:stale", 60, lambda: "old")
    now[0] += 120

    def broken():
        raise psycopg2.OperationalError("database down")

    assert cache.cached("t:stale", 60, broken) == "old"
    cache._local.clear()
    with pytest.raises(psycopg2.OperationalError):
        cache.cached("t:stale", 60, broken)  # nothing to fall back on


def test_cache_does_not_queue_readers_behind_a_refresh(monkeypatch):
    """While one thread recomputes an expired value, another gets the old one."""
    now = [1_000.0]
    monkeypatch.setattr(cache.time, "time", lambda: now[0])
    cache.cached("t:busy", 60, lambda: "old")
    now[0] += 120
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)
        return "new"

    worker = threading.Thread(target=lambda: cache.cached("t:busy", 60, slow))
    worker.start()
    assert started.wait(5)
    try:
        assert cache.cached("t:busy", 60, lambda: pytest.fail("second compute")) == "old"
    finally:
        release.set()
        worker.join(5)
    assert cache.cached("t:busy", 60, lambda: pytest.fail("recomputed")) == "new"


def test_cache_ignores_an_unreadable_redis_entry():
    fake = FakeRedis()
    fake.store["togolm:cache:t:junk"] = "not json"
    with patch.object(cache, "_redis", return_value=fake):
        assert cache.cached("t:junk", 60, lambda: "fresh") == "fresh"


# ── Connection pool ──────────────────────────────────────────────────────────


class FakeConn:
    _pids = iter(range(1000, 100_000))

    def __init__(self):
        self.closed = 0
        self.info = types.SimpleNamespace(backend_pid=next(self._pids))


class FakePool:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.free = [FakeConn() for _ in range(kwargs["maxconn"])]
        self.returned = []

    def getconn(self):
        if not self.free:
            raise psycopg2.pool.PoolError("connection pool exhausted")
        return self.free.pop()

    def putconn(self, conn, close=False):
        self.returned.append(conn)
        if close:
            conn.closed = 1
        else:
            self.free.append(conn)


@pytest.fixture
def fake_pool(monkeypatch):
    monkeypatch.setattr(connection, "_pool", None)
    monkeypatch.setattr(connection, "_slots", None)
    monkeypatch.setattr(connection, "_vector_ready", {})
    monkeypatch.setattr(connection.psycopg2.pool, "ThreadedConnectionPool", FakePool)
    monkeypatch.setenv("DB_POOL_MAX", "2")
    monkeypatch.setenv("DB_POOL_WAIT_S", "0.05")
    monkeypatch.delenv("POSTGRES_CONNECT_TIMEOUT", raising=False)
    return connection._get_pool()


def test_pool_connections_have_a_connect_timeout(fake_pool, monkeypatch):
    assert fake_pool.kwargs["connect_timeout"] == 5
    assert fake_pool.kwargs["maxconn"] == 2
    monkeypatch.setattr(connection, "_pool", None)
    monkeypatch.setenv("POSTGRES_CONNECT_TIMEOUT", "3")
    assert connection._get_pool().kwargs["connect_timeout"] == 3


def test_exhausted_pool_waits_then_fails_with_a_clear_error(fake_pool):
    a, b = connection.get_conn(), connection.get_conn()
    started = time.monotonic()
    with pytest.raises(psycopg2.pool.PoolError, match="no database connection available"):
        connection.get_conn()
    assert time.monotonic() - started >= 0.04  # waited, did not fail at once
    a.close()
    connection.get_conn().close()  # a returned connection is usable again
    b.close()


def test_a_caller_waiting_for_a_connection_gets_the_one_that_is_returned(fake_pool):
    a, b = connection.get_conn(), connection.get_conn()
    threading.Timer(0.1, a.close).start()
    started = time.monotonic()
    c = connection.get_conn(timeout=5)
    assert 0.05 <= time.monotonic() - started < 4
    c.close()
    b.close()


def test_closing_twice_does_not_free_a_second_slot(fake_pool):
    a, b = connection.get_conn(), connection.get_conn()
    a.close()
    a.close()
    assert len(fake_pool.returned) == 1
    c = connection.get_conn()
    with pytest.raises(psycopg2.pool.PoolError):
        connection.get_conn()  # still only two slots
    b.close()
    c.close()


def test_a_failed_checkout_gives_its_slot_back(fake_pool, monkeypatch):
    monkeypatch.setattr(
        fake_pool, "getconn", MagicMock(side_effect=psycopg2.OperationalError("down"))
    )
    for _ in range(5):  # more failures than slots
        with pytest.raises(psycopg2.OperationalError):
            connection.get_conn()
    assert connection._slots.acquire(blocking=False)
    connection._slots.release()


def test_pgvector_is_registered_once_per_connection(fake_pool):
    with patch.object(connection, "register_vector") as register:
        seen = set()
        for _ in range(6):
            conn = connection.get_conn(vector=True)
            seen.add(id(conn._conn))
            conn.close()
        connection.get_conn().close()  # plain checkouts never register
    assert register.call_count == len(seen)

    # A new connection that reuses a closed one's slot is registered again.
    with patch.object(connection, "register_vector") as register:
        conn = connection.get_conn(vector=True)
        conn._conn.info.backend_pid += 1  # same object id, another server session
        conn.close()
        connection.get_conn(vector=True).close()
    assert register.call_count == 1


def test_conn_ctx_returns_the_connection(fake_pool):
    with connection.conn_ctx() as conn:
        assert conn.info.backend_pid
    assert len(fake_pool.returned) == 1


# ── Request body limit ───────────────────────────────────────────────────────


def _echo_app(max_bytes: int) -> tuple[TestClient, list]:
    seen = []
    small = FastAPI()
    small.add_middleware(BodySizeLimitMiddleware, max_bytes=max_bytes)

    @small.post("/echo")
    async def echo(request: Request):
        body = await request.body()
        seen.append(len(body))
        return {"size": len(body)}

    return TestClient(small), seen


def test_body_with_a_declared_length_over_the_limit_is_refused_unread():
    echo, seen = _echo_app(100)
    response = echo.post("/echo", content=b"x" * 101)
    assert response.status_code == 413
    assert "too large" in response.json()["detail"]
    assert seen == []  # the handler never ran


def test_body_at_the_limit_passes_untouched():
    echo, seen = _echo_app(100)
    response = echo.post("/echo", content=b"x" * 100)
    assert response.status_code == 200
    assert response.json() == {"size": 100}
    assert echo.get("/docs").status_code == 200  # requests without a body too


def test_chunked_body_over_the_limit_is_cut_off():
    echo, seen = _echo_app(100)

    def chunks():
        for _ in range(50):
            yield b"x" * 10

    response = echo.post("/echo", content=chunks())
    assert response.status_code == 413
    assert seen == []


def test_streamed_body_stops_being_read_at_the_limit():
    """ASGI level: no Content-Length, body in pieces. The application must not
    be fed past the limit, and its own answer is replaced by the 413."""
    pieces = [b"x" * 60, b"x" * 60, b"x" * 60, b"x" * 60]
    delivered, sent, pulled = [], [], []

    async def inner(scope, receive, send):
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            delivered.append(len(message.get("body") or b""))
            if not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        pulled.append(1)
        body = pieces[len(pulled) - 1]
        return {"type": "http.request", "body": body, "more_body": len(pulled) < len(pieces)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    asyncio.run(BodySizeLimitMiddleware(inner, max_bytes=100)(scope, receive, send))

    assert delivered == [60]  # the second piece crossed the limit and was withheld
    assert len(pulled) == 2  # and the rest was never pulled from the socket
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[0]["status"] == 413


def test_non_http_scopes_pass_through():
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["type"])

    asyncio.run(BodySizeLimitMiddleware(inner, max_bytes=1)({"type": "lifespan"}, None, None))
    assert calls == ["lifespan"]


def test_default_limit_is_above_the_largest_legitimate_upload(monkeypatch):
    from api.app.features.query import schemas

    monkeypatch.delenv("MAX_REQUEST_BODY_BYTES", raising=False)
    limit = body_limit.max_body_bytes()
    assert limit == 8 * 1024 * 1024
    # An image question: the base64 image plus a full question and history.
    assert limit > schemas._MAX_IMAGE_B64_CHARS + 500_000
    assert limit > schemas._MAX_AUDIO_B64_CHARS + 500_000

    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "1024")
    assert body_limit.max_body_bytes() == 1024
    for bad in ("abc", "0", "-5"):
        monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", bad)
        assert body_limit.max_body_bytes() == 8 * 1024 * 1024


def test_api_refuses_an_oversized_request_before_parsing_it():
    huge = b'{"question": "' + b"x" * (8 * 1024 * 1024) + b'"}'
    response = client.post(
        "/v1/feedback",
        content=huge,
        headers={"Content-Type": "application/json", "Origin": "https://togolm.com"},
    )
    assert response.status_code == 413
    # Still a CORS-readable answer for the website.
    assert "access-control-allow-origin" in response.headers


# ── Probes and logging ───────────────────────────────────────────────────────


def test_health_stays_static():
    """The container healthcheck must not depend on PostgreSQL or Redis."""
    with (
        patch("db.get_conn", side_effect=AssertionError("database touched")),
        patch.object(shared_redis, "get_redis", side_effect=AssertionError("redis touched")),
    ):
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "postgres, redis_ok, status, body_status",
    [
        (True, True, 200, "ready"),
        (False, True, 503, "unavailable"),
        (True, False, 503, "unavailable"),
        (False, False, 503, "unavailable"),
    ],
)
def test_ready_reports_each_dependency(postgres, redis_ok, status, body_status):
    with (
        patch.object(main, "_postgres_ready", return_value=postgres),
        patch.object(main, "_redis_ready", return_value=redis_ok),
    ):
        response = client.get("/ready")
    assert response.status_code == status
    assert response.json() == {
        "status": body_status,
        "checks": {
            "postgres": "ok" if postgres else "error",
            "redis": "ok" if redis_ok else "error",
        },
    }


def test_ready_checks_fail_closed_and_leak_nothing():
    secret = "password=hunter2 host=10.0.0.5"
    with (
        patch("db.get_conn", side_effect=psycopg2.OperationalError(secret)),
        patch.object(shared_redis, "get_redis", side_effect=ConnectionError(secret)),
    ):
        response = client.get("/ready")
    assert response.status_code == 503
    assert "hunter2" not in response.text
    assert "10.0.0.5" not in response.text


def test_ready_uses_a_short_wait_for_its_connection():
    conn = MagicMock()
    fake_redis = MagicMock()
    fake_redis.ping.return_value = True
    with (
        patch("db.get_conn", return_value=conn) as get_conn,
        patch.object(shared_redis, "get_redis", return_value=fake_redis),
    ):
        response = client.get("/ready")
    assert response.status_code == 200
    assert get_conn.call_args.kwargs == {"timeout": main.READY_TIMEOUT_S}
    conn.close.assert_called_once()


def test_retrieval_health_is_unknown_without_the_module():
    with patch.dict(sys.modules, {"rag.retrieval.health": None}):
        assert client.get("/health/retrieval").json() == {"status": "unknown"}


def test_retrieval_health_returns_the_snapshot():
    module = types.ModuleType("rag.retrieval.health")
    module.snapshot = lambda: {"status": "ok", "embedder": "gemini"}
    with patch.dict(sys.modules, {"rag.retrieval.health": module}):
        assert client.get("/health/retrieval").json() == {"status": "ok", "embedder": "gemini"}

    def broken():
        raise RuntimeError("boom")

    module.snapshot = broken
    with patch.dict(sys.modules, {"rag.retrieval.health": module}):
        response = client.get("/health/retrieval")
    assert response.status_code == 200
    assert response.json() == {"status": "unknown"}


def test_http_client_loggers_do_not_log_request_urls():
    """httpx logs each URL at INFO; Telegram's contain the bot token."""
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_database_outage_in_a_handler_is_a_503():
    with patch(
        "api.app.features.procedures.router.get_conn",
        side_effect=psycopg2.OperationalError("connection refused"),
    ):
        response = client.get("/v1/procedures")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert "connection refused" not in response.text
