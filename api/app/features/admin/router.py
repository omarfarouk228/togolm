"""
Admin endpoints — auth via POST /v1/admin/login (returns JWT).

Auth:
  POST /v1/admin/login           — validate admin key, get JWT token

Corpus:
  GET  /v1/admin/corpus/stats    — totals, by source / category / language
  GET  /v1/admin/corpus/sources  — per-source doc count and last scrape date
  GET  /v1/admin/corpus/recent   — recently ingested documents

API Keys:
  GET    /v1/admin/keys          — list keys (paginated)
  POST   /v1/admin/keys          — create a key with a given plan
  PATCH  /v1/admin/keys/{id}     — update plan or active status
  POST   /v1/admin/keys/{id}/reset: issue a new secret, old one stops working
  DELETE /v1/admin/keys/{id}     — hard-delete a key

Queries:
  GET  /v1/admin/queries         — paginated query history
  GET  /v1/admin/queries/stats   — off-topic rate, avg latency, totals

Feedback:
  GET   /v1/admin/feedback        — paginated user-reported answer issues
  PATCH /v1/admin/feedback/{id}   — mark reviewed / dismissed

Usage stats:
  GET  /v1/admin/stats           — request counts from Redis

System:
  GET  /v1/admin/health/detailed — DB, Redis, embedding coverage

Retrieval quality:
  GET  /v1/admin/eval/retrieval      — weekly eval history (latest first)
  POST /v1/admin/eval/retrieval/run  — queue a run now

Usage per channel (site, API, Telegram, WhatsApp, demo):
  GET  /v1/admin/usage               — summary: per channel, languages, days, hours
  GET  /v1/admin/usage/log           — question log with filters
  GET  /v1/admin/usage/export.csv    — the same log as CSV (100 000 rows at most)
  GET  /v1/admin/usage/history       — users and topics per month, question retention
  GET  /v1/admin/usage/events        — refused sends, failures, down/up
  GET  /v1/admin/usage/health        — last known state of each channel
  POST /v1/admin/usage/health/check  — run the checks now (no e-mail)
  GET  /v1/admin/usage/alerts        — alert e-mail address
  PUT  /v1/admin/usage/alerts        — set it (empty: no e-mail)
  POST /v1/admin/usage/alerts/test   — send a test e-mail
"""

import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from api.app.core.rate_limit import _get_client_ip
from api.app.features.admin import retention, service, usage
from api.app.features.admin.schemas import (
    AdminLoginRequest,
    AdminLoginResponse,
    ApiKeyItem,
    ApiKeyListResponse,
    CreateKeyRequest,
    CreateKeyResponse,
    FeedbackItem,
    FeedbackListResponse,
    PatchFeedbackRequest,
    PatchKeyRequest,
    QueryListResponse,
    RecentDocument,
    SourceStat,
)
from db import get_conn

router = APIRouter(tags=["Admin"])


def _auth(authorization: str | None, x_admin_key: str | None) -> None:
    service.require_admin(authorization, x_admin_key)


# ── Auth ──────────────────────────────────────────────────────────────────────


@router.post("/admin/login", response_model=AdminLoginResponse)
def login(req: AdminLoginRequest, request: Request):
    """Exchange the admin key for an 8-hour JWT token (10 failures per IP per 15 min)."""
    return service.login(req.key, _get_client_ip(request))


# ── Corpus ────────────────────────────────────────────────────────────────────


@router.get("/admin/corpus/stats")
def corpus_stats(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_corpus_stats(conn)
    finally:
        conn.close()


@router.get("/admin/corpus/sources", response_model=list[SourceStat])
def corpus_sources(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_corpus_sources(conn)
    finally:
        conn.close()


@router.get("/admin/corpus/recent", response_model=list[RecentDocument])
def corpus_recent(
    limit: int = Query(20, ge=1, le=100),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_recent_documents(conn, limit)
    finally:
        conn.close()


# ── API Keys ──────────────────────────────────────────────────────────────────


@router.get("/admin/keys", response_model=ApiKeyListResponse)
def list_keys(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    plan: str | None = Query(None),
    active_only: bool = Query(False),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.list_api_keys(conn, page, page_size, plan, active_only)
    finally:
        conn.close()


@router.post("/admin/keys", response_model=CreateKeyResponse, status_code=201)
def create_key(
    req: CreateKeyRequest,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.create_api_key(conn, req)
    finally:
        conn.close()


@router.patch("/admin/keys/{key_id}", response_model=ApiKeyItem)
def update_key(
    key_id: str,
    req: PatchKeyRequest,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.update_api_key(conn, key_id, req)
    finally:
        conn.close()


@router.post("/admin/keys/{key_id}/reset", response_model=CreateKeyResponse)
def reset_key(
    key_id: str,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.reset_api_key(conn, key_id)
    finally:
        conn.close()


@router.delete("/admin/keys/{key_id}", status_code=204)
def delete_key(
    key_id: str,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        service.delete_api_key(conn, key_id)
    finally:
        conn.close()


# ── Queries ───────────────────────────────────────────────────────────────────


@router.get("/admin/queries", response_model=QueryListResponse)
def list_queries(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    off_topic_only: bool = Query(False),
    category: str | None = Query(None),
    language: str | None = Query(None),
    latency_min: int | None = Query(None),
    latency_max: int | None = Query(None),
    chunks_min: int | None = Query(None),
    chunks_max: int | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.list_queries(
            conn,
            page,
            page_size,
            off_topic_only,
            category,
            language,
            latency_min,
            latency_max,
            chunks_min,
            chunks_max,
            date_from,
            date_to,
        )
    finally:
        conn.close()


@router.get("/admin/queries/stats")
def query_stats(
    days: int = Query(7, ge=1, le=90),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_query_stats(conn, days)
    finally:
        conn.close()


# ── Feedback ──────────────────────────────────────────────────────────────────


@router.get("/admin/feedback", response_model=FeedbackListResponse)
def list_feedback(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    category: str | None = Query(None),
    channel: Literal["web", "api", "telegram", "whatsapp"] | None = Query(None),
    commented: bool = Query(False, description="Only reports with a remark"),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.list_feedback(conn, page, page_size, status, category, channel, commented)
    finally:
        conn.close()


@router.patch("/admin/feedback/{feedback_id}", response_model=FeedbackItem)
def update_feedback(
    feedback_id: str,
    req: PatchFeedbackRequest,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.update_feedback_status(conn, feedback_id, req)
    finally:
        conn.close()


# ── Usage stats ───────────────────────────────────────────────────────────────


@router.get("/admin/stats")
def get_admin_stats(
    days: int = Query(default=7, ge=1, le=90),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_usage_stats(conn, service.get_redis(), days)
    finally:
        conn.close()


# ── Overview ──────────────────────────────────────────────────────────────────


@router.get("/admin/overview")
def overview(
    days: int = Query(14, ge=1, le=90),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    """Admin home page: what needs attention, traffic and latency per day,
    freshness of every source, last crawl of every spider."""
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_overview(conn, service.get_redis(), days)
    finally:
        conn.close()


# ── Health ────────────────────────────────────────────────────────────────────


@router.get("/admin/health/detailed")
def health_detailed(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return service.get_health(conn, service.get_redis())
    finally:
        conn.close()


# ── Retrieval quality ────────────────────────────────────────────────────────


@router.get("/admin/eval/retrieval")
def get_retrieval_eval(
    limit: int = Query(12, ge=1, le=26),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    """History of corpus.tasks.run_retrieval_eval runs, latest first."""
    _auth(authorization, x_admin_key)
    import json

    from corpus.tasks import EVAL_HISTORY_KEY

    raw = service.get_redis().lrange(EVAL_HISTORY_KEY, 0, limit - 1)
    return {"runs": [json.loads(r) for r in raw]}


@router.post("/admin/eval/retrieval/run")
def run_retrieval_eval_now(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    """Queue a retrieval eval now (takes about a minute; refresh the history)."""
    _auth(authorization, x_admin_key)
    from corpus.celery_app import app as celery_app

    task = celery_app.send_task("corpus.tasks.run_retrieval_eval")
    return {"queued": True, "task_id": task.id}


# ── Usage per channel ────────────────────────────────────────────────────────

_CHANNEL = "^(web|api|telegram|whatsapp|demo)$"
_DATE = r"^\d{4}-\d{2}-\d{2}$"


def _filters(
    channel: str | None = Query(None, pattern=_CHANNEL),
    language: str | None = Query(None, max_length=10),
    status: str | None = Query(None, pattern="^(ok|error)$"),
    input_mode: str | None = Query(None, pattern="^(text|voice|image)$"),
    date_from: str | None = Query(None, pattern=_DATE),
    date_to: str | None = Query(None, pattern=_DATE),
    q: str | None = Query(None, max_length=200),
) -> dict:
    return {
        "channel": channel,
        "language": language,
        "status": status,
        "input_mode": input_mode,
        "date_from": date_from,
        "date_to": date_to,
        "q": q,
    }


@router.get("/admin/usage")
def usage_summary(
    days: int = Query(30, ge=1, le=365),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return usage.summary(conn, days)
    finally:
        conn.close()


@router.get("/admin/usage/log")
def usage_log(
    filters: dict = Depends(_filters),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return usage.log(conn, page, page_size, **filters)
    finally:
        conn.close()


@router.get("/admin/usage/export.csv")
def usage_export(
    filters: dict = Depends(_filters),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()

    def rows():
        try:
            yield from usage.csv_rows(conn, **filters)
        finally:
            conn.close()

    name = f"togolm-utilisation-{datetime.date.today().isoformat()}.csv"
    return StreamingResponse(
        rows(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/admin/usage/history")
def usage_history(
    months: int = Query(12, ge=1, le=36),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return retention.history(conn, months)
    finally:
        conn.close()


@router.get("/admin/usage/events")
def usage_events(
    limit: int = Query(100, ge=1, le=500),
    channel: str | None = Query(None, pattern=_CHANNEL),
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return {"events": usage.events(conn, limit, channel)}
    finally:
        conn.close()


@router.get("/admin/usage/health")
def usage_health(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return {"channels": usage.health(conn)}
    finally:
        conn.close()


@router.post("/admin/usage/health/check")
def usage_health_check(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    """Run the checks now. Stores the state, but sends no e-mail: the scheduled
    check (every 10 minutes) does."""
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        return {"channels": usage.check_channels(conn, notify=False)}
    finally:
        conn.close()


class AlertSettings(BaseModel):
    email: str = Field("", max_length=254, pattern=r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$")


@router.get("/admin/usage/alerts")
def usage_alerts(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    from api.app.features.alerts.mail import email_configured

    conn = get_conn()
    try:
        email = usage.get_setting(conn, usage.ALERT_EMAIL_KEY) or ""
    finally:
        conn.close()
    return {"email": email, "smtp_configured": email_configured()}


@router.put("/admin/usage/alerts")
def set_usage_alerts(
    body: AlertSettings,
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        usage.set_setting(conn, usage.ALERT_EMAIL_KEY, body.email.strip())
    finally:
        conn.close()
    return {"email": body.email.strip()}


@router.post("/admin/usage/alerts/test")
def test_usage_alerts(
    authorization: str | None = Header(default=None),
    x_admin_key: str | None = Header(default=None),
):
    _auth(authorization, x_admin_key)
    conn = get_conn()
    try:
        sent = usage.send_test_alert(conn)
    finally:
        conn.close()
    if not sent:
        raise HTTPException(status_code=400, detail="No alert e-mail set, or SMTP not configured")
    return {"sent": True}
