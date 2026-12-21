"""
TogoLM Public API — v1

Endpoints:
  POST /v1/query            — RAG query over the Togolese corpus
  POST /v1/embed            — Generate embeddings via TogoLM
  GET  /v1/categories       — List available corpus categories
  GET  /v1/stats            : Public corpus statistics (cached)
  GET  /v1/documents/recent : Small fixed-size recent-documents feed (cached)
  GET  /v1/documents        — Paginated document list
  GET  /v1/documents/{id}   — Single document with chunks
  GET  /v1/search           — Full-text keyword search
  POST /v1/feedback         — Report an issue with a generated answer
  GET  /v1/contribute/items — Éwé/Kabiyè answers waiting for native-speaker review
  POST /v1/contribute/reviews — Submit a native-speaker review
  POST /v1/bots/telegram/webhook, GET|POST /v1/bots/whatsapp/webhook — messaging bots

Probes (not under /v1):
  GET /health            : static liveness answer, for the container healthcheck
  GET /ready             : can this process reach PostgreSQL and Redis?
  GET /health/generation : did the last answer generation succeed?
  GET /health/retrieval  : state of the retrieval layer (embeddings, search)
"""

import logging
import os

from dotenv import load_dotenv

load_dotenv()  # must run before any module that reads os.getenv()

import psycopg2  # noqa: E402
import psycopg2.pool  # noqa: E402
from fastapi import Depends, FastAPI, Request  # noqa: E402
from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from api.app.core import redis as shared_redis  # noqa: E402
from api.app.core.body_limit import BodySizeLimitMiddleware  # noqa: E402
from api.app.core.rate_limit import check_rate_limit  # noqa: E402
from api.app.features.admin.router import router as admin_router  # noqa: E402
from api.app.features.alerts.router import router as alerts_router  # noqa: E402
from api.app.features.auth.router import router as auth_router  # noqa: E402
from api.app.features.billing.router import router as billing_router  # noqa: E402
from api.app.features.bots.telegram import router as telegram_router  # noqa: E402
from api.app.features.bots.whatsapp import router as whatsapp_router  # noqa: E402
from api.app.features.contribute.router import router as contribute_router  # noqa: E402
from api.app.features.corpus.router import router as corpus_router  # noqa: E402
from api.app.features.documents.router import (  # noqa: E402
    preview_router as documents_preview_router,
)
from api.app.features.documents.router import router as documents_router  # noqa: E402
from api.app.features.feedback.router import router as feedback_router  # noqa: E402
from api.app.features.procedures.router import router as procedures_router  # noqa: E402
from api.app.features.query.router import router as query_router  # noqa: E402

logger = logging.getLogger("togolm.api")

# httpx logs every request URL at INFO, and the Telegram bot token is part of
# its URLs (api.telegram.org/bot<token>/...): keep those lines out of the logs.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

app = FastAPI(
    title="TogoLM API",
    description="The first open-source AI API for Togo",
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

_cors_origins_raw = os.getenv("CORS_ORIGINS", "")
_allowed_origins = [o.strip() for o in _cors_origins_raw.split(",") if o.strip()] or ["*"]

# Added before CORS, so CORS wraps it: a 413 still carries the CORS headers
# and a browser shows the real error instead of a CORS failure.
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(psycopg2.OperationalError)
@app.exception_handler(psycopg2.pool.PoolError)
def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """PostgreSQL down, or no pooled connection free in time: a 503 the caller
    can retry, not a bare 500."""
    logger.error("Database unavailable on %s: %s", request.url.path, type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={"detail": "Service temporarily unavailable, retry shortly."},
        headers={"Retry-After": "5"},
    )


def _printable(value):
    """Validation errors echo the rejected input. A body that is not JSON
    (a file sent as multipart, for instance) comes back as bytes, which the
    default handler cannot encode: the client got a 500 instead of a 422."""
    if isinstance(value, bytes):
        return f"<{len(value)} bytes, not JSON>"
    if isinstance(value, dict):
        return {k: _printable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_printable(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_printable(list(exc.errors())))},
    )


_security = [Depends(check_rate_limit)]

app.include_router(admin_router, prefix="/v1")  # protected by X-Admin-Key, no rate limit
app.include_router(auth_router, prefix="/v1")  # no rate limit on register/me
app.include_router(corpus_router, prefix="/v1")  # public read-only stats, cached, per-IP cap
app.include_router(procedures_router, prefix="/v1")  # public read-only procedure cards
app.include_router(query_router, prefix="/v1", dependencies=_security)
# Registered before documents_router so /documents/preview isn't read as /documents/{id}.
app.include_router(documents_preview_router, prefix="/v1")  # own per-IP cap, no plan quota
app.include_router(documents_router, prefix="/v1", dependencies=_security)
app.include_router(feedback_router, prefix="/v1")  # bounded write, no rate limit
app.include_router(contribute_router, prefix="/v1")  # per-IP daily cap on reviews
app.include_router(alerts_router, prefix="/v1")  # double opt-in, per-IP daily cap
app.include_router(billing_router, prefix="/v1")  # PayGate Global, payments re-checked
app.include_router(telegram_router, prefix="/v1")  # signed by Telegram, per-user daily quota
app.include_router(whatsapp_router, prefix="/v1")  # signed by Meta, per-user daily quota


@app.get("/", include_in_schema=False)
def root():
    return {
        "name": "TogoLM API",
        "version": "0.1.0",
        "docs": "/docs",
        "status": "ok",
    }


@app.get("/health/generation", include_in_schema=False)
def health_generation():
    """Whether the latest answer generation succeeded. "degraded" means answers
    are falling back to raw extracts (LLM credits, retired model, outage);
    the uptime workflow alerts on it."""
    from rag.generation.health import status

    return status()


@app.get("/health/retrieval", include_in_schema=False)
def health_retrieval():
    """State of the retrieval layer, as rag.retrieval.health reports it.
    "unknown" when that module is missing or cannot answer."""
    try:
        from rag.retrieval.health import snapshot

        return snapshot()
    except Exception:
        return {"status": "unknown"}


@app.get("/health", include_in_schema=False)
def health():
    """Static on purpose: the container healthcheck must not depend on
    PostgreSQL or Redis, or an outage there restarts a healthy API."""
    return {"status": "ok"}


READY_TIMEOUT_S = 2


def _postgres_ready() -> bool:
    from db import get_conn

    try:
        conn = get_conn(timeout=READY_TIMEOUT_S)
        try:
            with conn.cursor() as cur:
                cur.execute(f"SET LOCAL statement_timeout = {READY_TIMEOUT_S * 1000}")
                cur.execute("SELECT 1")
                cur.fetchone()
        finally:
            conn.close()  # back to the pool, which rolls the transaction back
        return True
    except Exception as exc:
        logger.warning("Readiness: PostgreSQL check failed (%s)", type(exc).__name__)
        return False


def _redis_ready() -> bool:
    try:
        return bool(shared_redis.get_redis().ping())
    except Exception as exc:
        logger.warning("Readiness: Redis check failed (%s)", type(exc).__name__)
        return False


@app.get("/ready", include_in_schema=False)
def ready():
    """200 when this process can reach PostgreSQL and Redis, 503 otherwise.
    Only "ok" / "error" per dependency: no host, no error text."""
    checks = {
        "postgres": "ok" if _postgres_ready() else "error",
        "redis": "ok" if _redis_ready() else "error",
    }
    is_ready = all(v == "ok" for v in checks.values())
    return JSONResponse(
        status_code=200 if is_ready else 503,
        content={"status": "ready" if is_ready else "unavailable", "checks": checks},
    )
