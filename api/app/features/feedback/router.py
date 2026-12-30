"""
POST /v1/feedback — Report an issue with a generated answer

Unauthenticated and not gated behind the query rate limit: reporting a bad
answer shouldn't cost the visitor part of their daily query quota, and the
payload is a single bounded DB insert (no LLM call), so the abuse surface
is small. Field lengths are capped instead.
"""

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from api.app.core.auth import APIKeyRecord, get_api_key
from api.app.core.rate_limit import _get_client_ip, within_limit
from db import get_conn

router = APIRouter(tags=["Feedback"])

_CATEGORIES = ("incorrect", "broken_source", "harmful", "other")
# Reports per IP per hour: no quota cost, but no unbounded inserts either.
FEEDBACK_PER_IP_PER_HOUR = 20


class FeedbackSource(BaseModel):
    title: str | None = Field(None, max_length=500)
    # http(s) only: the admin shows these as links.
    url: str | None = Field(None, max_length=2000, pattern=r"^https?://")


class FeedbackRequest(BaseModel):
    category: str = Field(..., description="One of: incorrect, broken_source, harmful, other")
    question: str = Field(..., min_length=1, max_length=2000)
    answer: str = Field(..., min_length=1, max_length=8000)
    comment: str | None = Field(None, max_length=2000)
    sources: list[FeedbackSource] | None = Field(None, max_length=10)
    language: str = Field("fr", max_length=10)


class FeedbackResponse(BaseModel):
    id: str
    message: str


@router.post("/feedback", response_model=FeedbackResponse)
def submit_feedback(
    body: FeedbackRequest,
    request: Request,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
):
    if not within_limit("feedback", _get_client_ip(request), FEEDBACK_PER_IP_PER_HOUR, 3_600):
        raise HTTPException(status_code=429, detail="Too many reports, try again later.")
    category = body.category if body.category in _CATEGORIES else "other"

    if isinstance(api_key, APIKeyRecord):
        prefix = api_key.preview
    elif isinstance(api_key, str):
        prefix = api_key[:8] + "..." if len(api_key) > 8 else api_key
    else:
        prefix = None

    feedback_id = record_feedback(body, category, prefix)
    return FeedbackResponse(id=feedback_id, message="Feedback recorded")


def record_feedback(body: FeedbackRequest, category: str, prefix: str | None) -> str:
    """Store a report. Also called by the bots (prefix "bot:<channel>")."""
    sources_json = [s.model_dump() for s in body.sources] if body.sources else None

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO response_feedback
                    (category, comment, question, answer, sources, language, api_key_prefix)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    category,
                    body.comment,
                    body.question,
                    body.answer,
                    json.dumps(sources_json) if sources_json else None,
                    body.language,
                    prefix,
                ),
            )
            feedback_id = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()

    return str(feedback_id)


def complete_feedback(feedback_id: str, comment: str) -> None:
    """Add what was wrong to a report made with one tap (the bots' "Pas utile")."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE response_feedback SET comment = %s, category = 'incorrect' WHERE id = %s",
                (comment, feedback_id),
            )
        conn.commit()
    finally:
        conn.close()
