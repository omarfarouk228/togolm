"""Background persistence of query logs and channel events. Best-effort: never raises."""

import hashlib
import hmac
import logging
import os
from urllib.parse import urlparse

from api.app.core.auth import APIKeyRecord
from db import get_conn

logger = logging.getLogger(__name__)

CHANNELS = ("web", "api", "telegram", "whatsapp", "demo")
# Browsers on these hosts are the site's chat; anything else without a key is
# an anonymous API call (curl, a script, another site).
SITE_HOSTS = ("togolm.com", "www.togolm.com", "localhost", "127.0.0.1")


def user_hash(channel: str, user_id: str | None) -> str | None:
    """Keyed hash of a user identifier (chat id, phone number, IP), only used to
    count distinct users: the identifier itself is never stored."""
    if not user_id:
        return None
    key = (os.getenv("USAGE_HASH_SECRET") or os.getenv("ADMIN_JWT_SECRET") or "togolm").encode()
    return hmac.new(key, f"{channel}:{user_id}".encode(), hashlib.sha256).hexdigest()[:16]


def http_channel(headers, api_key: APIKeyRecord | str | None) -> str:
    """web for the site's own chat, api for everything else over HTTP."""
    if isinstance(api_key, APIKeyRecord):
        return "api"
    for name in ("origin", "referer"):
        host = urlparse(headers.get(name) or "").hostname or ""
        if host in SITE_HOSTS:
            return "web"
    return "api"


def _channel_of(api_key: APIKeyRecord | str | None) -> str | None:
    if isinstance(api_key, str) and api_key.startswith("bot:"):
        return api_key[4:]
    if isinstance(api_key, APIKeyRecord):
        return "api"
    return None


def log_query(
    question: str,
    language: str,
    category: str | None,
    is_off_topic: bool,
    chunks_found: int,
    latency_ms: int,
    api_key: APIKeyRecord | str | None,
    *,
    channel: str | None = None,
    input_mode: str = "text",
    user: str | None = None,
    status: str = "ok",
    error: str | None = None,
) -> None:
    """Persist a query log record — called in background, never raises.
    `user`: already hashed (user_hash)."""
    key_id = None
    if isinstance(api_key, APIKeyRecord):
        prefix = api_key.preview
        key_id = api_key.id
    elif isinstance(api_key, str) and api_key.startswith("bot:"):
        prefix = api_key  # "bot:telegram", "bot:whatsapp": usage per channel
    elif isinstance(api_key, str):
        prefix = api_key[:8] + "..." if len(api_key) > 8 else api_key
    else:
        prefix = None
    channel = channel or _channel_of(api_key) or "api"

    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_queries
                        (question, language, category, is_off_topic, chunks_found, latency_ms,
                         api_key_prefix, api_key_id, channel, input_mode, user_hash, status, error)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        question,
                        language,
                        category,
                        is_off_topic,
                        chunks_found,
                        latency_ms,
                        prefix,
                        key_id,
                        channel,
                        input_mode,
                        user,
                        status,
                        (error or "")[:500] or None,
                    ),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass  # logging must never break the main flow


def log_event(channel: str, kind: str, detail: str | None = None) -> None:
    """A channel event that is not a question: send_refused, delivery_failed,
    error, check_failed, down, up. Never raises."""
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO channel_events (channel, kind, detail) VALUES (%s, %s, %s)",
                    (channel, kind, (detail or "")[:1000] or None),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.debug("channel event not stored", exc_info=True)
