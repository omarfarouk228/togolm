"""Question retention: user totals stored, then old questions erased
(api/app/features/admin/retention.py)."""

import datetime
import uuid

import pytest
from fastapi.testclient import TestClient

from api.app.features.admin import retention, usage
from api.app.main import app
from db import get_conn

client = TestClient(app)
_ADMIN_KEY = "test-admin-secret"
TODAY = datetime.date.today()
THIS_MONTH = TODAY.replace(day=1)


def _month(back: int) -> datetime.date:
    index = THIS_MONTH.year * 12 + THIS_MONTH.month - 1 - back
    return datetime.date(index // 12, index % 12 + 1, 1)


def _ago(days: int) -> datetime.date:
    return TODAY - datetime.timedelta(days=days)


@pytest.fixture
def db(monkeypatch):
    """A connection and a channel of its own, both cleaned afterwards."""
    monkeypatch.delenv(retention.RETENTION_ENV, raising=False)
    conn = get_conn()
    channel = "rt" + uuid.uuid4().hex[:8]
    yield conn, channel
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_queries WHERE channel = %s", (channel,))
        cur.execute("DELETE FROM usage_users")
    conn.commit()
    conn.close()


def _ask(db, day: datetime.date, user: str | None = "u1", **columns) -> str:
    conn, channel = db
    row = {
        "id": str(uuid.uuid4()),
        "question": "Mon dossier médical ?",
        "user_hash": user,
        "error": "failed on: Mon dossier médical ?",
        "category": "sante",
        "latency_ms": 900,
        "api_key_prefix": "tlm_abc...",
        "channel": channel,
        "created_at": datetime.datetime.combine(day, datetime.time(12)),
        **columns,
    }
    names = ", ".join(row)
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO user_queries ({names}) VALUES ({', '.join(['%s'] * len(row))})",
            list(row.values()),
        )
    conn.commit()
    return row["id"]


def _row(conn, query_id: str) -> tuple:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT question, user_hash, error, anonymized_at, category, latency_ms, "
            "api_key_prefix FROM user_queries WHERE id = %s",
            (query_id,),
        )
        return cur.fetchone()


def _stored(db, period: str) -> dict:
    conn, channel = db
    with conn.cursor() as cur:
        cur.execute(
            "SELECT start, users, returning_users FROM usage_users "
            "WHERE period = %s AND channel = %s",
            (period, channel),
        )
        return {start: (users, back) for start, users, back in cur.fetchall()}


# ── Setting ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0), ("", 0), ("0", 0), ("90", 90), ("70", 70), ("69", 0), ("-90", 0), ("90j", 0)],
)
def test_only_a_valid_setting_turns_the_erasure_on(monkeypatch, value, expected):
    monkeypatch.delenv(retention.RETENTION_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(retention.RETENTION_ENV, value)
    assert retention.retention_days() == expected


# ── Totals ───────────────────────────────────────────────────────────────────


def test_days_count_distinct_and_returning_users(db):
    _ask(db, _ago(50), "far")
    _ask(db, _ago(10), "back")
    _ask(db, _ago(5), "back")
    _ask(db, _ago(5), "back")
    _ask(db, _ago(5), "far")  # last seen 45 days before: new again
    _ask(db, _ago(5), None)  # nobody to count
    _ask(db, TODAY, "back")
    retention.store_user_counts(db[0])
    days = _stored(db, "day")
    assert days[_ago(5)] == (2, 1)
    assert days[_ago(10)] == (1, 0)
    assert TODAY not in days  # not over yet


def test_months_compare_with_the_previous_calendar_month(db):
    _ask(db, _month(3), "gap")
    _ask(db, _month(2), "loyal")
    _ask(db, _month(1), "loyal")
    _ask(db, _month(1), "gap")
    _ask(db, _month(1), "new")
    _ask(db, THIS_MONTH, "loyal")
    retention.store_user_counts(db[0])
    months = _stored(db, "month")
    assert months[_month(1)] == (3, 1)
    assert THIS_MONTH not in months


def test_totals_survive_the_erasure_and_later_runs(db, monkeypatch):
    _ask(db, _ago(100), "u1")
    _ask(db, _ago(100), "u2")
    monkeypatch.setenv(retention.RETENTION_ENV, "90")
    assert retention.apply(db[0])["erased"] >= 2
    before = _stored(db, "day")
    assert before[_ago(100)] == (2, 0)
    assert retention.apply(db[0]) == {"periods_stored": 0, "retention_days": 90, "erased": 0}
    assert _stored(db, "day") == before


# ── Erasure ──────────────────────────────────────────────────────────────────


def test_nothing_is_erased_by_default(db):
    query_id = _ask(db, _ago(400))
    assert retention.apply(db[0])["erased"] == 0
    assert _row(db[0], query_id)[0] == "Mon dossier médical ?"


def test_only_old_rows_lose_text_user_and_error(db, monkeypatch):
    old, limit = _ask(db, _ago(91)), _ask(db, _ago(90))
    monkeypatch.setenv(retention.RETENTION_ENV, "90")
    retention.apply(db[0])
    question, user, error, erased_at, *kept = _row(db[0], old)
    assert (question, user, error) == (None, None, None) and erased_at
    assert kept == ["sante", 900, "tlm_abc..."]
    assert _row(db[0], limit)[0] and _row(db[0], limit)[3] is None


def test_erasure_goes_through_every_batch(db, monkeypatch):
    monkeypatch.setattr(retention, "BATCH", 2)
    ids = [_ask(db, _ago(120)) for _ in range(5)]
    assert retention.erase_old_questions(db[0], 90) >= 5
    assert all(_row(db[0], i)[0] is None for i in ids)


def test_a_short_retention_is_refused(db):
    with pytest.raises(ValueError):
        retention.erase_old_questions(db[0], 30)


def test_no_erasure_when_the_totals_fail(db, monkeypatch):
    query_id = _ask(db, _ago(100))
    monkeypatch.setenv(retention.RETENTION_ENV, "90")

    def broken(conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(retention, "store_user_counts", broken)
    with pytest.raises(RuntimeError):
        retention.apply(db[0])
    assert _row(db[0], query_id)[0]


# ── Admin ────────────────────────────────────────────────────────────────────


def test_history_is_the_same_before_and_after_the_erasure(db, monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", _ADMIN_KEY)
    headers = {"X-Admin-Key": _ADMIN_KEY}
    _ask(db, _month(5), "u1")
    _ask(db, _month(4), "u1", category="justice-test")
    _ask(db, _month(4), "u2", category="justice-test")

    def history():
        response = client.get("/v1/admin/usage/history?months=12", headers=headers)
        assert response.status_code == 200
        return response.json()

    before = history()
    assert before["retention"]["enabled"] is False and before["retention"]["days"] == 90
    assert before["retention"]["due"] >= 3
    month = next(m for m in before["months"] if m["month"] == str(_month(4))[:7])
    assert (month["users"], month["returning"], month["new"]) == (2, 1, 1)
    topic = next(t for t in before["topics"] if t["category"] == "justice-test")
    assert topic["total"] == 2 and topic["months"] == {str(_month(4))[:7]: 2}

    monkeypatch.setenv(retention.RETENTION_ENV, "90")
    retention.apply(db[0])
    after = history()
    assert after["retention"] == {"enabled": True, "days": 90, "due": 0}
    assert after["months"] == before["months"] and after["topics"] == before["topics"]


def test_history_needs_the_admin():
    assert client.get("/v1/admin/usage/history").status_code in (401, 403)


def test_admin_screens_accept_erased_questions(db, monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", _ADMIN_KEY)
    headers = {"X-Admin-Key": _ADMIN_KEY}
    conn, channel = db
    _ask(db, _ago(80), is_off_topic=False, status="ok")
    retention.erase_old_questions(conn, retention.MIN_DAYS)

    assert usage.log(conn, 1, 10, channel=channel)["items"][0]["question"] is None
    assert len(list(usage.csv_rows(conn, channel=channel))) == 2
    assert all(q["question"] is not None for q in usage.summary(conn, 365)["top_questions"])
    day = str(_ago(80))
    listed = client.get(
        "/v1/admin/queries", params={"date_from": day, "date_to": day}, headers=headers
    )
    assert listed.status_code == 200
    assert None in [i["question"] for i in listed.json()["items"]]
    stats = client.get("/v1/admin/queries/stats?days=90", headers=headers).json()
    assert all(q["question"] is not None for q in stats["top_questions"])
