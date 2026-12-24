"""How long questions stay linked to a person, and the totals that outlive them.

Every day, corpus.tasks.apply_question_retention:

1. stores the distinct and returning users of each finished day and month in
   usage_users (always),
2. erases the question text, the user hash and the error detail (it may quote
   the question) of rows older than QUESTION_RETENTION_DAYS. Unset or 0, the
   default, erases nothing.

Date, channel, language, category, latency, status and API key stay on the row,
so question counts, topics and per-key usage are never affected.

"Returning" means also seen in the 30 days before (day) or in the previous
calendar month (month). A longer look-back would need hashes kept for longer.
A user hash includes the channel: one person on two channels counts twice.
"""

import logging
import os

logger = logging.getLogger(__name__)

RETENTION_ENV = "QUESTION_RETENTION_DAYS"
PROPOSED_DAYS = 90  # previewed in the admin while the erasure is off
# A month is counted once it is over, against the month before: up to 62 days
# of hashes. The margin covers a worker that was down for a few days.
MIN_DAYS = 70
BATCH = 5000

_LOOK_BACK = {"day": "30 days", "month": "1 month"}

# One row per user and period; LAG gives the previous period they were seen in.
# Periods are stored in order, so only the rows after the last stored one, plus
# its look-back, are read.
_USER_COUNTS = """
    SELECT start, channel, COUNT(*) AS users,
           COUNT(*) FILTER (WHERE previous >= start - %(look_back)s::interval) AS returning_users
    FROM (
        SELECT start, channel,
               LAG(start) OVER (PARTITION BY channel, user_hash ORDER BY start) AS previous
        FROM (
            SELECT DISTINCT DATE_TRUNC(%(period)s, created_at)::date AS start,
                   COALESCE(channel, 'api') AS channel, user_hash
            FROM user_queries
            WHERE user_hash IS NOT NULL
              AND created_at >= COALESCE(
                  (SELECT MAX(start) FROM usage_users WHERE period = %(period)s)
                      - %(look_back)s::interval,
                  '-infinity'
              )
        ) seen
    ) visits
    GROUP BY start, channel
"""


def retention_days() -> int:
    """Days before erasure, 0 when it is off. An invalid value never erases."""
    raw = os.getenv(RETENTION_ENV, "").strip()
    if not raw or raw == "0":
        return 0
    if not raw.isdigit() or int(raw) < MIN_DAYS:
        logger.error("%s must be 0 or at least %d: nothing is erased", RETENTION_ENV, MIN_DAYS)
        return 0
    return int(raw)


def store_user_counts(conn) -> int:
    """Store the finished days and months not stored yet. A stored period is
    never recomputed: its hashes may be gone."""
    stored = 0
    with conn.cursor() as cur:
        for period, look_back in _LOOK_BACK.items():
            cur.execute(
                f"""
                INSERT INTO usage_users (period, start, channel, users, returning_users)
                SELECT %(period)s, c.start, c.channel, c.users, c.returning_users
                FROM ({_USER_COUNTS}) c
                WHERE c.start < DATE_TRUNC(%(period)s, CURRENT_DATE)::date
                  AND c.start > COALESCE(
                      (SELECT MAX(start) FROM usage_users WHERE period = %(period)s), '-infinity'
                  )
                """,
                {"period": period, "look_back": look_back},
            )
            stored += cur.rowcount
    conn.commit()
    return stored


def count_due(conn, days: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM user_queries "
            "WHERE anonymized_at IS NULL AND created_at < CURRENT_DATE - %s",
            (days,),
        )
        return cur.fetchone()[0]


def erase_old_questions(conn, days: int) -> int:
    """Irreversible. In batches, so that new questions are never kept waiting."""
    if days < MIN_DAYS:
        raise ValueError(f"retention must be at least {MIN_DAYS} days")
    erased = 0
    while True:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE user_queries
                SET question = NULL, user_hash = NULL, error = NULL, anonymized_at = NOW()
                WHERE id IN (
                    SELECT id FROM user_queries
                    WHERE anonymized_at IS NULL AND created_at < CURRENT_DATE - %s
                    LIMIT %s
                )
                """,
                (days, BATCH),
            )
            count = cur.rowcount
        conn.commit()
        erased += count
        if count < BATCH:
            return erased


def apply(conn) -> dict:
    # Totals first: if they fail, the exception stops the erasure.
    stored = store_user_counts(conn)
    days = retention_days()
    erased = erase_old_questions(conn, days) if days else 0
    return {"periods_stored": stored, "retention_days": days, "erased": erased}


def history(conn, months: int) -> dict:
    """Users and questions per month, users per day, topics per month. Finished
    periods come from usage_users, the current one is counted live."""

    def user_counts(period: str, since_sql: str) -> dict[str, dict]:
        cur.execute(
            f"""
            SELECT start, SUM(users)::int, SUM(returning_users)::int FROM (
                SELECT start, users, returning_users FROM usage_users WHERE period = %(period)s
                UNION ALL
                SELECT c.start, c.users, c.returning_users FROM ({_USER_COUNTS}) c
                WHERE c.start > COALESCE(
                    (SELECT MAX(start) FROM usage_users WHERE period = %(period)s), '-infinity'
                )
            ) counts
            WHERE start >= {since_sql}
            GROUP BY start ORDER BY start
            """,
            {"period": period, "look_back": _LOOK_BACK[period], "months": months - 1},
        )
        return {
            str(start): {"users": users, "returning": back, "new": users - back}
            for start, users, back in cur.fetchall()
        }

    first_month = "(DATE_TRUNC('month', CURRENT_DATE) - %(months)s * INTERVAL '1 month')::date"
    with conn.cursor() as cur:
        by_month = user_counts("month", first_month)
        by_day = user_counts("day", "CURRENT_DATE - 89")

        cur.execute(
            f"""
            SELECT DATE_TRUNC('month', created_at)::date, COUNT(*) FROM user_queries
            WHERE created_at >= {first_month} GROUP BY 1 ORDER BY 1
            """,
            {"months": months - 1},
        )
        questions = cur.fetchall()

        cur.execute(
            f"""
            SELECT COALESCE(category, 'aucune'), DATE_TRUNC('month', created_at)::date, COUNT(*)
            FROM user_queries
            WHERE created_at >= {first_month} AND NOT is_off_topic
            GROUP BY 1, 2
            """,
            {"months": months - 1},
        )
        topics: dict[str, dict] = {}
        for category, month, count in cur.fetchall():
            topic = topics.setdefault(category, {"category": category, "total": 0, "months": {}})
            topic["total"] += count
            topic["months"][str(month)[:7]] = count

    days = retention_days()
    preview = days or PROPOSED_DAYS
    # No identified user in a month (before 21 December 2026): unknown, not zero.
    unknown = {"users": None, "returning": None, "new": None}
    return {
        "retention": {"enabled": bool(days), "days": preview, "due": count_due(conn, preview)},
        "months": [
            {"month": str(month)[:7], "questions": count, **by_month.get(str(month), unknown)}
            for month, count in questions
        ],
        "days": [{"date": day, **counts} for day, counts in by_day.items()],
        "topics": sorted(topics.values(), key=lambda t: -t["total"]),
    }
