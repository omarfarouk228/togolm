"""
API Key authentication for TogoLM API.

Flow:
    1. No key provided      → anonymous access (rate-limited by IP)
    2. Key provided         → SHA-256 hash → lookup in api_keys table
    3. Found in DB          → return APIKeyRecord (carries plan info)
    4. Not in DB            → check API_KEYS env var (dev/CI fallback; an
                              empty API_KEYS accepts any key only when API_ENV
                              is explicitly a development or test value)
    5. Not anywhere         → 401 Unauthorized
    6. DB cannot answer     → 503, unless the env fallback accepts the key:
                              an outage must not tell integrators their key
                              is invalid

The plain-text key is NEVER stored — only its SHA-256 hash.

Environment (fallback only):
    API_KEYS — comma-separated raw keys accepted without a DB record.
               Leave empty in production. Useful for local dev / CI.
    API_ENV  — "development", "dev", "local", "test", "testing" or "ci"
               turn on the accept-any-key shortcut when API_KEYS is empty.
               Anything else, including unset, keeps it off.
"""

import hashlib
import logging
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException

from api.app.core import redis as shared_redis
from db import get_conn

logger = logging.getLogger("togolm.auth")

# API_ENV values that allow the accept-any-key shortcut. Listed explicitly: the
# old rule ("anything but production") made a missing or misspelt API_ENV on a
# server hand a 1,000-a-day dev key to any made-up string.
_DEV_ENVS = frozenset({"development", "dev", "local", "test", "testing", "ci"})
# api_keys.last_used is written at most this often per key (was: every request).
_LAST_USED_EVERY_S = 60


class KeyStoreUnavailable(Exception):
    """The api_keys table could not be read (database down, pool exhausted)."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class APIKeyRecord:
    """Validated API key with owner metadata and plan."""

    id: str
    owner_name: str | None
    owner_email: str | None
    plan: str  # free | dev | institution
    preview: str  # first 8 chars + "..." for safe logging


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _should_touch(key_id: str) -> bool:
    """True at most once per _LAST_USED_EVERY_S for a key. Fails open (writes)
    when Redis cannot say, which is the behaviour from before the throttle."""
    try:
        return bool(
            shared_redis.get_redis().set(
                f"togolm:key_seen:{key_id}", 1, nx=True, ex=_LAST_USED_EVERY_S
            )
        )
    except Exception:
        return True


def _touch_last_used(key_id: str) -> None:
    """Best-effort last_used update: never fails a request."""
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE api_keys SET last_used = NOW() WHERE id = %s", (key_id,))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.warning("Could not update last_used for key %s", key_id, exc_info=True)


def _lookup_db(key: str) -> APIKeyRecord | None:
    """
    Look up key in api_keys table (by hash); last_used is refreshed at most
    once a minute per key.
    Returns None if the key is not there. Raises KeyStoreUnavailable when the
    database cannot answer: "unknown key" and "cannot tell" are different.
    """
    key_hash = _hash_key(key)
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id::text, owner_name, owner_email,
                        -- A paid plan past its end counts as free (payments, 010).
                        CASE WHEN plan_expires_at < NOW() THEN 'free' ELSE plan END
                    FROM api_keys
                    WHERE key_hash = %s AND is_active = TRUE
                    """,
                    (key_hash,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception as exc:
        logger.warning("API key lookup failed: %s", type(exc).__name__)
        raise KeyStoreUnavailable from exc

    if not row:
        return None
    if _should_touch(row[0]):
        _touch_last_used(row[0])
    return APIKeyRecord(
        id=row[0],
        owner_name=row[1],
        owner_email=row[2],
        plan=row[3],
        preview=key[:8] + "...",
    )


def dev_shortcut_enabled() -> bool:
    """Whether API_ENV explicitly names a development or test environment."""
    return os.getenv("API_ENV", "").strip().lower() in _DEV_ENVS


def _check_env_fallback(key: str) -> bool:
    """
    Dev/CI fallback: accept keys listed in API_KEYS env var.
    If API_KEYS is empty, accept any key, but only when API_ENV is explicitly
    a development or test value (see _DEV_ENVS). Everywhere else, production
    included, an empty API_KEYS used to let any made-up key through as a
    1,000-a-day "dev" key, one fresh quota per invented key.
    """
    raw = os.getenv("API_KEYS", "")
    valid_keys = {k.strip() for k in raw.split(",") if k.strip()}
    if valid_keys:
        return key in valid_keys
    return dev_shortcut_enabled()


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------


def get_api_key(
    x_api_key: str | None = Header(None),
) -> APIKeyRecord | str | None:
    """
    FastAPI dependency — extracts and validates X-API-Key header.

    A plain function on purpose: the lookup is synchronous (psycopg2), and
    FastAPI runs plain dependencies in the threadpool instead of on the event
    loop.

    Returns:
        APIKeyRecord  — key found in DB (full metadata + plan)
        str           — key accepted via env fallback (dev mode)
        None          — no key provided (anonymous)

    Raises:
        HTTPException 401 — key provided but not recognised anywhere
        HTTPException 503 — the key could not be checked (database unavailable)
    """
    if x_api_key is None:
        return None  # anonymous

    if not x_api_key.strip():
        raise HTTPException(status_code=401, detail="Invalid API key")

    # 1. DB lookup (production path)
    try:
        record = _lookup_db(x_api_key)
    except KeyStoreUnavailable:
        # Keys from the environment do not need the database.
        if _check_env_fallback(x_api_key):
            return x_api_key
        raise HTTPException(
            status_code=503,
            detail="API key verification is temporarily unavailable, retry shortly.",
            headers={"Retry-After": "5"},
        ) from None
    if record:
        return record

    # 2. Env fallback (dev / CI)
    if _check_env_fallback(x_api_key):
        return x_api_key  # plain string — rate limiter defaults to "dev" plan

    raise HTTPException(status_code=401, detail="Invalid API key")
