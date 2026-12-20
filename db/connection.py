"""
Shared PostgreSQL connection factory with pooling.

Usage (unchanged from before — existing conn.close() calls work correctly):
    from db import get_conn

    conn = get_conn()           # standard connection
    conn = get_conn(vector=True)  # with pgvector registered (for RAG)
    conn.close()                # returns to pool instead of destroying the socket

All callers retain their existing try/finally conn.close() pattern.
For new code, the conn_ctx() context manager is more ergonomic.

Environment:
    POSTGRES_HOST / PORT / DB / USER / PASSWORD
    POSTGRES_CONNECT_TIMEOUT  seconds allowed to open a connection (default 5)
    DB_POOL_MAX               connections per process (default 10)
    DB_POOL_WAIT_S            seconds a caller waits for a free connection when
                              all are in use, before PoolError (default 10)
"""

import os
import threading
from contextlib import contextmanager

import psycopg2.pool
from pgvector.psycopg2 import register_vector

_pool: psycopg2.pool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()
# One permit per pooled connection. psycopg2's pool raises PoolError the
# instant it is exhausted; callers wait here for a bounded time instead, so a
# short burst queues rather than failing.
_slots: threading.BoundedSemaphore | None = None
# Connections that already have the pgvector adapters, as id(conn) -> backend
# pid: register_vector() asks the server for the type's OID, one extra
# round-trip that used to run on every checkout. The backend pid tells a new
# connection apart from a closed one whose id() was reused.
_vector_ready: dict[int, int] = {}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool, _slots
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            maxconn = _env_int("DB_POOL_MAX", 10, minimum=2)
            pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=2,
                maxconn=maxconn,
                host=os.getenv("POSTGRES_HOST", "localhost"),
                port=int(os.getenv("POSTGRES_PORT", "5432")),
                dbname=os.getenv("POSTGRES_DB", "togolm"),
                user=os.getenv("POSTGRES_USER"),
                password=os.getenv("POSTGRES_PASSWORD") or None,
                connect_timeout=_env_int("POSTGRES_CONNECT_TIMEOUT", 5),
            )
            _slots = threading.BoundedSemaphore(maxconn)
            _pool = pool
    return _pool


class _PooledConn:
    """Proxy that intercepts close() to return the connection to the pool."""

    def __init__(
        self, conn, pool: psycopg2.pool.ThreadedConnectionPool, slots: threading.BoundedSemaphore
    ) -> None:
        self._conn = conn
        self._pool = pool
        self._slots = slots
        self._returned = False

    def close(self) -> None:
        if self._returned:
            return  # a second close() must not free someone else's slot
        self._returned = True
        try:
            self._pool.putconn(self._conn)
        finally:
            if self._conn.closed:
                _forget_vector(self._conn)
            self._slots.release()

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _forget_vector(conn) -> None:
    _vector_ready.pop(id(conn), None)


def _ensure_vector(conn) -> None:
    pid = conn.info.backend_pid
    if _vector_ready.get(id(conn)) == pid:
        return
    register_vector(conn)
    _vector_ready[id(conn)] = pid


def get_conn(vector: bool = False, timeout: float | None = None) -> psycopg2.extensions.connection:
    """
    Borrow a connection from the pool.

    The returned object behaves like a standard psycopg2 connection.
    Calling .close() returns it to the pool; it does not close the socket.

    When every connection is in use, waits up to `timeout` seconds
    (DB_POOL_WAIT_S by default) for one to come back, then raises
    psycopg2.pool.PoolError.
    """
    pool = _get_pool()
    slots = _slots
    wait = _env_float("DB_POOL_WAIT_S", 10.0) if timeout is None else timeout
    if not slots.acquire(timeout=wait):
        raise psycopg2.pool.PoolError(f"no database connection available after {wait:g} s")
    try:
        conn = pool.getconn()
        if vector:
            try:
                _ensure_vector(conn)
            except Exception:
                pool.putconn(conn, close=True)
                raise
    except BaseException:
        slots.release()
        raise
    return _PooledConn(conn, pool, slots)  # type: ignore[return-value]


@contextmanager
def conn_ctx(vector: bool = False):
    """Context manager — borrows and automatically returns a pooled connection."""
    conn = get_conn(vector=vector)
    try:
        yield conn
    finally:
        conn.close()
