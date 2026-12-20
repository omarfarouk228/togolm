"""
LangChain chat model factory for the query feature.

Centralizes the provider key checks and the model configuration so every
generation path shares one place to tune the model, token budgets, and
thinking behaviour. Gemini is the primary provider; Claude
(rag.generation.claude) is the last fallback, when ANTHROPIC_API_KEY is set.
"""

import logging
import os
import time
from functools import lru_cache

import redis
from langchain_core.runnables import Runnable
from langchain_google_genai import ChatGoogleGenerativeAI
from redis.backoff import NoBackoff
from redis.retry import Retry

from rag.generation.claude import claude_available, get_claude_model

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_FALLBACK_MODEL = "gemini-3.5-flash"

# Models Google no longer serves to this project's API key, mapped to their
# replacement, so a stale GEMINI_MODEL in the deployment environment can't
# take generation down. On 2026-10-10 every answer fell back to raw extracts:
# "gemini-2.5-flash is no longer available to new users" (404).
RETIRED_MODELS = {
    "gemini-2.5-flash": "gemini-3.8-flash",
}


# Fast failover (prod 2026-12-09): gemini-3.8-flash answered 504
# DEADLINE_EXCEEDED after ~58 s or 503 "high demand" while the fallback model
# answered in under a second. With 30 s and one retry on the primary, routing
# alone took 29 s and the first answer token came after 64 s, past the
# showcase's 25 s stall timeout, so users got nothing. The primary now gets a
# short timeout and no retry; streaming keeps a longer one so a long answer is
# not cut. After an outage-like failure the primary is skipped for a while, so
# only the first request pays the timeout.
PRIMARY_TIMEOUT_S = float(os.getenv("GEMINI_PRIMARY_TIMEOUT_S", "10"))
PRIMARY_STREAM_TIMEOUT_S = float(os.getenv("GEMINI_PRIMARY_STREAM_TIMEOUT_S", "20"))
FALLBACK_TIMEOUT_S = 30
PRIMARY_COOLDOWN_S = float(os.getenv("GEMINI_PRIMARY_COOLDOWN_S", "300"))

# Failures that mean "the primary model is down or saturated", as opposed to a
# bad request or an unparsable structured output, which must not bench it.
_OUTAGE_MARKERS = (
    "DEADLINE_EXCEEDED",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "504",
    "503",
    "429",
    "Timeout",
    "timed out",
)

# The bench is shared between the uvicorn workers through Redis, so one
# worker's timeout spares the others; this variable is the per-process copy,
# and the only state when Redis is unreachable.
_primary_down_until = 0.0

_COOLDOWN_KEY = "togolm:gen:primary_down"
# The cooldown is read two or three times per question: Redis must never slow
# an answer down. Short socket timeouts, and after a failure Redis is left
# alone for a while (the in-process variable takes over).
_REDIS_TIMEOUT_S = 0.3
_REDIS_RETRY_S = 30.0
# How long a "not benched" answer from Redis is trusted before asking again.
_REDIS_RECHECK_S = 2.0
_redis_client: redis.Redis | None = None
_redis_skip_until = 0.0
_redis_checked_at = 0.0


def _redis() -> redis.Redis:
    """Redis client, same URL convention as rag.generation.health."""
    global _redis_client
    if _redis_client is None:
        url = os.getenv("REDIS_URL") or os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
        _redis_client = redis.from_url(
            url,
            decode_responses=True,
            socket_timeout=_REDIS_TIMEOUT_S,
            socket_connect_timeout=_REDIS_TIMEOUT_S,
            retry=Retry(NoBackoff(), 0),  # one attempt: the bench fails open
        )
    return _redis_client


def _shared_cooldown(call):
    """Run a Redis call for the shared bench; None when Redis is unreachable."""
    global _redis_skip_until
    if time.monotonic() < _redis_skip_until:
        return None
    try:
        return call(_redis())
    except Exception:
        _redis_skip_until = time.monotonic() + _REDIS_RETRY_S
        return None


def primary_in_cooldown() -> bool:
    """True while the primary model is benched after an outage-like failure.

    Benched by this process, or by another worker (Redis key with a TTL equal
    to the remaining bench). Without Redis only this process's own failures count.
    """
    global _primary_down_until, _redis_checked_at
    now = time.monotonic()
    if now < _primary_down_until:
        return True
    if now - _redis_checked_at < _REDIS_RECHECK_S:
        return False
    remaining_ms = _shared_cooldown(lambda r: r.pttl(_COOLDOWN_KEY))
    if remaining_ms is None:
        return False
    if remaining_ms > 0:
        # Remember it locally: no further Redis round trip until it expires.
        _primary_down_until = now + remaining_ms / 1000
        return True
    _redis_checked_at = now
    return False


def reset_primary_cooldown() -> None:
    global _primary_down_until, _redis_skip_until, _redis_checked_at
    _primary_down_until = 0.0
    _redis_skip_until = 0.0
    _redis_checked_at = 0.0
    _shared_cooldown(lambda r: r.delete(_COOLDOWN_KEY))


def _on_primary_error(run) -> None:
    global _primary_down_until
    error = str(getattr(run, "error", "") or "")
    if any(marker in error for marker in _OUTAGE_MARKERS):
        _primary_down_until = time.monotonic() + PRIMARY_COOLDOWN_S
        if PRIMARY_COOLDOWN_S > 0:
            _shared_cooldown(
                lambda r: r.set(_COOLDOWN_KEY, "1", px=max(int(PRIMARY_COOLDOWN_S * 1000), 1))
            )
        logger.warning(
            "Primary Gemini model failed (%s), using the fallback for %.0f s",
            error[:120],
            PRIMARY_COOLDOWN_S,
        )


def watch_primary(runnable: Runnable) -> Runnable:
    """Bench the primary model for PRIMARY_COOLDOWN_S when it times out or is saturated."""
    return runnable.with_listeners(on_error=_on_primary_error)


def gemini_available() -> bool:
    """Return True when a usable Gemini API key is configured."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    return len(key) > 10


def llm_available() -> bool:
    """Return True when at least one chat provider (Gemini or Claude) is configured."""
    return gemini_available() or claude_available()


def _resolve(name: str) -> str:
    replacement = RETIRED_MODELS.get(name)
    if replacement:
        logger.warning("Gemini model %s is retired, using %s instead", name, replacement)
        return replacement
    return name


def _primary_model_name() -> str:
    return _resolve(os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL)


def _fallback_model_name() -> str:
    return _resolve(os.getenv("GEMINI_FALLBACK_MODEL", "").strip() or DEFAULT_FALLBACK_MODEL)


def thinking_settings(model_name: str, thinking_budget: int = 0) -> dict:
    """Thinking parameters for ChatGoogleGenerativeAI, per model generation.

    A zero budget turns thinking off. Left unset the model thinks dynamically
    and can eat the visible answer's token budget. Gemini 3.x also accepts a
    level, but gemini-3.8-flash rejects "minimal" with a 400 (seen in prod on
    2026-11-03: every router/rewrite call failed on the primary model and ran
    on the fallback), while both 3.x models tested accept a zero budget. When
    the caller wants reasoning streamed, 3.x takes the "low" level.
    """
    if model_name.startswith("gemini-2") or thinking_budget <= 0:
        settings: dict = {"thinking_budget": max(thinking_budget, 0)}
        if thinking_budget > 0:
            settings["include_thoughts"] = True
        return settings
    return {"thinking_config": {"thinking_level": "LOW", "include_thoughts": True}}


def has_distinct_fallback_model() -> bool:
    """True when the configured fallback model differs from the primary one.

    Callers that can't use get_chat_model_with_fallback directly (e.g. because
    they need with_structured_output, unavailable on the wrapped Runnable) use
    this to decide whether building a second model + .with_fallbacks() is
    worthwhile, rather than retrying against an identical model.
    """
    return _fallback_model_name() != _primary_model_name()


def _timeout_s(use_fallback_model: bool, streaming: bool) -> float:
    if use_fallback_model:
        return FALLBACK_TIMEOUT_S
    return PRIMARY_STREAM_TIMEOUT_S if streaming else PRIMARY_TIMEOUT_S


def use_primary_model() -> bool:
    """False when the primary is benched and a distinct fallback model can take over."""
    return not (primary_in_cooldown() and has_distinct_fallback_model())


# One client per configuration instead of one per call (two or three calls per
# question). The key carries every setting that differs between the primary,
# the fallback and their streaming variants, plus the model name and the API
# key, so a change in the environment builds a new client. max_output_tokens
# comes from the request, hence the bound.
@lru_cache(maxsize=64)
def _build_chat_model(
    model_name: str,
    api_key: str,
    max_output_tokens: int,
    thinking_budget: int,
    streaming: bool,
    max_retries: int,
    timeout: float,
) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        max_output_tokens=max_output_tokens,
        streaming=streaming,
        max_retries=max_retries,
        timeout=timeout,
        # Thinking left on draws from the same max_output_tokens ceiling as the
        # visible answer and can cut it off mid-sentence on context-heavy
        # requests, so it is kept off by default.
        **thinking_settings(model_name, thinking_budget),
    )


def get_chat_model(
    *,
    max_output_tokens: int,
    thinking_budget: int = 0,
    streaming: bool = False,
    use_fallback_model: bool = False,
) -> ChatGoogleGenerativeAI:
    """Return a configured Gemini chat model (no automatic fallback).

    The model name is read from GEMINI_MODEL (or GEMINI_FALLBACK_MODEL when
    use_fallback_model=True) on every call, not frozen at import time, so
    ops can swap either via the environment without a redeploy, and tests can
    monkeypatch per-case. The client itself is memoized per configuration (see
    _build_chat_model). Most callers should use get_chat_model_with_fallback
    instead; this one exists for call sites that need chat-model-specific
    methods (e.g. with_structured_output) and build their own fallback chain
    manually (see route_query).

    When thinking_budget > 0 the model emits reasoning tokens, surfaced by
    LangChain as ``thinking`` content blocks so callers can stream them apart
    from the answer.
    """
    model_name = _fallback_model_name() if use_fallback_model else _primary_model_name()
    return _build_chat_model(
        model_name,
        os.environ["GEMINI_API_KEY"],
        max_output_tokens,
        thinking_budget,
        streaming,
        # The client retried 6 times by default: during the credit outages a
        # failing call took 40-60 s before any fallback ran, past the
        # frontend's 25 s stall timeout. Fail fast and let the chain move on.
        # The primary gets no retry and a shorter timeout (see PRIMARY_TIMEOUT_S).
        1 if use_fallback_model else 0,
        _timeout_s(use_fallback_model, streaming),
    )


def get_chat_model_with_fallback(
    *,
    max_output_tokens: int,
    thinking_budget: int = 0,
    streaming: bool = False,
) -> Runnable:
    """Build the chat model chain most call sites should use.

    Order: GEMINI_MODEL (default gemini-3.8-flash), then GEMINI_FALLBACK_MODEL
    (default gemini-3.5-flash), then Claude (CLAUDE_MODEL, default
    claude-opus-5-5) when ANTHROPIC_API_KEY is set. Each link is tried when the
    previous one raises (quota exhausted, credits depleted, model retired,
    outage). While the primary is benched (primary_in_cooldown), the chain
    starts at the fallback model. Without a Gemini key, Claude alone. Note: for streaming, a
    fallback only kicks in if the failure happens before any token has been
    yielded: a mid-stream failure can't be retried without duplicating output.
    """
    chain: list = []
    if gemini_available():
        if use_primary_model():
            chain.append(
                watch_primary(
                    get_chat_model(
                        max_output_tokens=max_output_tokens,
                        thinking_budget=thinking_budget,
                        streaming=streaming,
                    )
                )
            )
        if has_distinct_fallback_model():
            chain.append(
                get_chat_model(
                    max_output_tokens=max_output_tokens,
                    thinking_budget=thinking_budget,
                    streaming=streaming,
                    use_fallback_model=True,
                )
            )
    if claude_available():
        chain.append(get_claude_model(max_output_tokens=max_output_tokens))
    if not chain:
        raise RuntimeError("No LLM provider configured (GEMINI_API_KEY, ANTHROPIC_API_KEY)")
    first, *rest = chain
    return first.with_fallbacks(rest) if rest else first
