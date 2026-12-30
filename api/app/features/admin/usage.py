"""Usage per channel (site, API, Telegram, WhatsApp, demo) for the admin
"Utilisation" page: summary, question log, CSV export, channel health and
the alert sent when a channel goes down.

Health is checked every 10 minutes by corpus.tasks.check_channels:

- web: the site answers 200 and the API's own health is fine
- api: fewer than half of the last questions failed (at least 5 errors)
- telegram: the bot token works and Telegram reports no recent webhook error
- whatsapp: the number is CONNECTED and Meta did not refuse 3 sends lately

A channel that is not configured (no token) is "off", never "down". The alert
e-mail goes out once when a channel goes down and once when it is back; its
address is set from the admin (admin_settings.alert_email).
"""

import csv
import datetime
import io
import logging
import os
import time
from collections.abc import Iterator

import httpx

logger = logging.getLogger(__name__)

CHANNELS = ("web", "api", "telegram", "whatsapp", "demo")
MONITORED = ("web", "api", "telegram", "whatsapp")
WINDOW_MIN = 30  # errors counted over the last 30 minutes
ATTEMPTS = 3
RETRY_DELAY_S = 3
SITE_URL = os.getenv("SITE_URL", "https://togolm.com")
ALERT_EMAIL_KEY = "alert_email"

CSV_COLUMNS = (
    "created_at",
    "channel",
    "input_mode",
    "language",
    "category",
    "question",
    "is_off_topic",
    "chunks_found",
    "latency_ms",
    "status",
    "error",
    "user_hash",
)


# ── Filters ───────────────────────────────────────────────────────────────────


def _where(
    channel: str | None = None,
    language: str | None = None,
    status: str | None = None,
    input_mode: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
) -> tuple[str, list]:
    conditions, params = [], []
    for column, value in (
        ("channel", channel),
        ("language", language),
        ("status", status),
        ("input_mode", input_mode),
    ):
        if value:
            conditions.append(f"{column} = %s")
            params.append(value)
    if date_from:
        conditions.append("created_at >= %s")
        params.append(date_from)
    if date_to:
        conditions.append("created_at <= %s")
        params.append(date_to + " 23:59:59")
    if q:
        conditions.append("question ILIKE %s")
        params.append("%" + q.replace("%", r"\%").replace("_", r"\_") + "%")
    return ("WHERE " + " AND ".join(conditions)) if conditions else "", params


# ── Summary ───────────────────────────────────────────────────────────────────


def summary(conn, days: int) -> dict:
    since = datetime.datetime.utcnow() - datetime.timedelta(days=days)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT channel,
                   COUNT(*),
                   COUNT(DISTINCT user_hash),
                   COUNT(*) FILTER (WHERE input_mode = 'voice'),
                   COUNT(*) FILTER (WHERE input_mode = 'image'),
                   COUNT(*) FILTER (WHERE is_off_topic),
                   COUNT(*) FILTER (WHERE status = 'error'),
                   COUNT(*) FILTER (WHERE chunks_found = 0 AND NOT is_off_topic),
                   PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY latency_ms)
                       FILTER (WHERE status = 'ok'),
                   PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms)
                       FILTER (WHERE status = 'ok'),
                   MAX(created_at)
            FROM user_queries WHERE created_at >= %s
            GROUP BY channel
            """,
            (since,),
        )
        rows = {r[0] or "api": r for r in cur.fetchall()}

        cur.execute(
            """
            SELECT CASE WHEN api_key_prefix LIKE 'bot:%%' THEN substr(api_key_prefix, 5, 16)
                        WHEN api_key_prefix IS NULL THEN 'web' ELSE 'api' END,
                   COUNT(*)
            FROM response_feedback WHERE created_at >= %s GROUP BY 1
            """,
            (since,),
        )
        reports = dict(cur.fetchall())

        cur.execute(
            """
            SELECT channel, kind, COUNT(*) FROM channel_events
            WHERE created_at >= %s
              AND kind IN ('error', 'send_refused', 'delivery_failed', 'useful', 'not_useful')
            GROUP BY channel, kind
            """,
            (since,),
        )
        incidents: dict[str, dict] = {}
        ratings: dict[str, dict] = {}  # taps on the bots' "Utile" / "Pas utile"
        for ch, kind, n in cur.fetchall():
            group = ratings if kind in RATINGS else incidents
            group.setdefault(ch, {})[kind] = n

        cur.execute(
            """
            SELECT DATE(created_at), channel, COUNT(*) FROM user_queries
            WHERE created_at >= %s GROUP BY 1, 2 ORDER BY 1
            """,
            (since,),
        )
        by_day: dict[str, dict] = {}
        for day, ch, n in cur.fetchall():
            by_day.setdefault(str(day), {"date": str(day)})[ch or "api"] = n

        cur.execute(
            """
            SELECT channel, COALESCE(language, 'fr'), COUNT(*) FROM user_queries
            WHERE created_at >= %s GROUP BY 1, 2
            """,
            (since,),
        )
        languages: dict[str, dict] = {}
        for ch, lang, n in cur.fetchall():
            languages.setdefault(lang, {"language": lang, "total": 0})
            languages[lang][ch or "api"] = n
            languages[lang]["total"] += n

        cur.execute(
            """
            SELECT COALESCE(category, 'aucune'), COUNT(*) FROM user_queries
            WHERE created_at >= %s AND NOT is_off_topic
            GROUP BY 1 ORDER BY 2 DESC LIMIT 12
            """,
            (since,),
        )
        categories = [{"category": c, "count": n} for c, n in cur.fetchall()]

        # Lome is UTC+0 all year: hours are local hours.
        cur.execute(
            """
            SELECT EXTRACT(HOUR FROM created_at)::int, COUNT(*) FROM user_queries
            WHERE created_at >= %s GROUP BY 1
            """,
            (since,),
        )
        hours_found = dict(cur.fetchall())

        cur.execute(
            """
            SELECT question, COUNT(*) FROM user_queries
            WHERE created_at >= %s AND status = 'ok' AND NOT is_off_topic
              AND question IS NOT NULL
            GROUP BY question ORDER BY 2 DESC LIMIT 10
            """,
            (since,),
        )
        top_questions = [{"question": q, "count": n} for q, n in cur.fetchall()]

    channels = []
    for ch in CHANNELS:
        r = rows.get(ch)
        total = r[1] if r else 0
        channels.append(
            {
                "channel": ch,
                "questions": total,
                "users": r[2] if r else 0,
                "voice": r[3] if r else 0,
                "image": r[4] if r else 0,
                "off_topic": r[5] if r else 0,
                "errors": r[6] if r else 0,
                "no_source": r[7] if r else 0,
                "latency_p50_ms": int(r[8]) if r and r[8] is not None else None,
                "latency_p95_ms": int(r[9]) if r and r[9] is not None else None,
                "last_question_at": r[10].isoformat() if r and r[10] else None,
                "reports": reports.get(ch, 0),
                "incidents": incidents.get(ch, {}),
                "useful": ratings.get(ch, {}).get("useful", 0),
                "not_useful": ratings.get(ch, {}).get("not_useful", 0),
            }
        )
    return {
        "period_days": days,
        "total": sum(c["questions"] for c in channels),
        "channels": channels,
        "by_day": list(by_day.values()),
        "languages": sorted(languages.values(), key=lambda x: -x["total"]),
        "categories": categories,
        "hours": [{"hour": h, "count": hours_found.get(h, 0)} for h in range(24)],
        "top_questions": top_questions,
    }


# ── Log and CSV ───────────────────────────────────────────────────────────────

_LOG_SELECT = """
    SELECT id::text, created_at, channel, input_mode, language, category, question,
           is_off_topic, chunks_found, latency_ms, status, error, user_hash
    FROM user_queries
"""


def _item(r) -> dict:
    return {
        "id": r[0],
        "created_at": r[1].isoformat() if r[1] else None,
        "channel": r[2],
        "input_mode": r[3],
        "language": r[4],
        "category": r[5],
        "question": r[6],
        "is_off_topic": r[7],
        "chunks_found": r[8],
        "latency_ms": r[9],
        "status": r[10],
        "error": r[11],
        "user_hash": r[12],
    }


def log(conn, page: int, page_size: int, **filters) -> dict:
    where, params = _where(**filters)
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM user_queries {where}", params)
        (total,) = cur.fetchone()
        cur.execute(
            f"{_LOG_SELECT} {where} ORDER BY created_at DESC LIMIT %s OFFSET %s",
            params + [page_size, (page - 1) * page_size],
        )
        items = [_item(r) for r in cur.fetchall()]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _csv_safe(value) -> str:
    """Spreadsheets run cells starting with = + - @ as formulas."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_rows(conn, limit: int = 100_000, **filters) -> Iterator[str]:
    where, params = _where(**filters)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_COLUMNS)
    yield "\ufeff" + buffer.getvalue()  # BOM: Excel reads the accents right
    with conn.cursor(name="usage_export") as cur:
        cur.itersize = 2000
        cur.execute(f"{_LOG_SELECT} {where} ORDER BY created_at DESC LIMIT %s", params + [limit])
        for r in cur:
            item = _item(r)
            buffer.seek(0)
            buffer.truncate()
            writer.writerow([_csv_safe(item[c]) for c in CSV_COLUMNS])
            yield buffer.getvalue()


# ── Events and health ─────────────────────────────────────────────────────────


RATINGS = ("useful", "not_useful")


def events(conn, limit: int, channel: str | None = None) -> list[dict]:
    """Incidents and outages; ratings are only counted (see the channel stats)."""
    where, params = "WHERE kind <> ALL(%s)", [list(RATINGS)]
    if channel:
        where, params = where + " AND channel = %s", params + [channel]
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT id, channel, kind, detail, created_at FROM channel_events {where} "
            "ORDER BY created_at DESC LIMIT %s",
            params + [limit],
        )
        return [
            {
                "id": r[0],
                "channel": r[1],
                "kind": r[2],
                "detail": r[3],
                "created_at": r[4].isoformat(),
            }
            for r in cur.fetchall()
        ]


def health(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT channel, status, reason, since, checked_at FROM channel_health")
        found = {r[0]: r for r in cur.fetchall()}
    return [
        {
            "channel": ch,
            "status": found[ch][1] if ch in found else "unknown",
            "reason": found[ch][2] if ch in found else None,
            "since": found[ch][3].isoformat() if ch in found else None,
            "checked_at": found[ch][4].isoformat() if ch in found else None,
        }
        for ch in MONITORED
    ]


def get_setting(conn, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM admin_settings WHERE key = %s", (key,))
        row = cur.fetchone()
    return row[0] if row else None


def set_setting(conn, key: str, value: str | None) -> None:
    with conn.cursor() as cur:
        if value:
            cur.execute(
                """
                INSERT INTO admin_settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (key, value),
            )
        else:
            cur.execute("DELETE FROM admin_settings WHERE key = %s", (key,))
    conn.commit()


# ── Checks ────────────────────────────────────────────────────────────────────


def _recent(conn, sql: str, params: tuple) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0] or 0


def _get(url: str, **kwargs) -> httpx.Response:
    """GET, tried 3 times: one dropped connection is not an outage."""
    for attempt in range(ATTEMPTS):
        try:
            return httpx.get(url, timeout=10, **kwargs)
        except httpx.TransportError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(RETRY_DELAY_S)


def _check_web(conn, since) -> tuple[str, str | None]:
    try:
        response = _get(SITE_URL, follow_redirects=True)
    except httpx.HTTPError as exc:
        return "down", f"site injoignable ({type(exc).__name__})"
    if response.status_code >= 500:
        return "down", f"site en erreur {response.status_code}"
    return _check_errors(conn, "web", since)


def _check_errors(conn, channel: str, since) -> tuple[str, str | None]:
    errors = _recent(
        conn,
        "SELECT COUNT(*) FROM user_queries WHERE channel = %s AND created_at >= %s "
        "AND status = 'error'",
        (channel, since),
    )
    total = _recent(
        conn,
        "SELECT COUNT(*) FROM user_queries WHERE channel = %s AND created_at >= %s",
        (channel, since),
    )
    if errors >= 5 and errors * 2 >= total:
        return "down", f"{errors} questions sur {total} en erreur en {WINDOW_MIN} min"
    return "ok", None


def _check_telegram(conn, since) -> tuple[str, str | None]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return "off", "TELEGRAM_BOT_TOKEN absent"
    try:
        info = _get(f"https://api.telegram.org/bot{token}/getWebhookInfo").json()
    except (httpx.HTTPError, ValueError) as exc:
        return "down", f"Telegram injoignable ({type(exc).__name__})"
    if not info.get("ok"):
        return "down", f"token refusé : {info.get('description', '')[:200]}"
    result = info.get("result", {})
    if not result.get("url"):
        return "down", "aucun webhook déclaré chez Telegram"
    last_error = result.get("last_error_date")
    if last_error and last_error >= since.replace(tzinfo=datetime.UTC).timestamp():
        return "down", f"webhook en erreur : {result.get('last_error_message', '')[:200]}"
    return _check_errors(conn, "telegram", since)


def _check_whatsapp(conn, since) -> tuple[str, str | None]:
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    if not token or not phone_id:
        return "off", "WHATSAPP_TOKEN ou WHATSAPP_PHONE_NUMBER_ID absent"
    version = os.getenv("WHATSAPP_GRAPH_VERSION", "v27.0")
    try:
        response = _get(
            f"https://graph.facebook.com/{version}/{phone_id}",
            params={"fields": "status,display_phone_number"},
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.HTTPError as exc:
        return "down", f"Meta injoignable ({type(exc).__name__})"
    if response.status_code >= 400:
        try:
            message = response.json().get("error", {}).get("message", "")
        except ValueError:
            message = response.text
        return "down", f"token refusé par Meta ({response.status_code}) : {message[:200]}"
    status = response.json().get("status")
    if status and status != "CONNECTED":
        return "down", f"numéro {status}"
    refused = _recent(
        conn,
        "SELECT COUNT(*) FROM channel_events WHERE channel = 'whatsapp' AND created_at >= %s "
        "AND kind IN ('send_refused', 'delivery_failed')",
        (since,),
    )
    if refused >= 3:
        return "down", f"{refused} envois refusés par Meta en {WINDOW_MIN} min"
    return _check_errors(conn, "whatsapp", since)


def _check_api(conn, since) -> tuple[str, str | None]:
    return _check_errors(conn, "api", since)


CHECKS = {
    "web": _check_web,
    "api": _check_api,
    "telegram": _check_telegram,
    "whatsapp": _check_whatsapp,
}

CHANNEL_NAMES = {"web": "Site web", "api": "API", "telegram": "Telegram", "whatsapp": "WhatsApp"}


def _notify(conn, channel: str, status: str, reason: str | None) -> None:
    from api.app.features.alerts.mail import email_configured, send_email

    to = get_setting(conn, ALERT_EMAIL_KEY)
    if not to or not email_configured():
        return
    name = CHANNEL_NAMES[channel]
    if status == "down":
        subject = f"TogoLM : {name} en panne"
        text = f"Le canal {name} ne fonctionne plus.\n\nCause : {reason}\n"
    else:
        subject = f"TogoLM : {name} rétabli"
        text = f"Le canal {name} fonctionne de nouveau.\n"
    text += "\nDétails : https://admin.togolm.com/usage\n"
    try:
        send_email(to, subject, text)
    except Exception:
        logger.exception("channel alert e-mail failed")


def check_channels(conn, notify: bool = True) -> list[dict]:
    """Run every check, store the state, alert on transitions."""
    since = datetime.datetime.utcnow() - datetime.timedelta(minutes=WINDOW_MIN)
    with conn.cursor() as cur:
        cur.execute("SELECT channel, status FROM channel_health")
        previous = dict(cur.fetchall())
    for channel, check in CHECKS.items():
        try:
            status, reason = check(conn, since)
        except Exception as exc:
            logger.exception("channel check failed (%s)", channel)
            status, reason = "down", f"vérification impossible ({type(exc).__name__})"
        before = previous.get(channel)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO channel_health (channel, status, reason) VALUES (%s, %s, %s)
                ON CONFLICT (channel) DO UPDATE SET
                    reason = EXCLUDED.reason,
                    checked_at = NOW(),
                    since = CASE WHEN channel_health.status = EXCLUDED.status
                                 THEN channel_health.since ELSE NOW() END,
                    status = EXCLUDED.status
                """,
                (channel, status, reason),
            )
            changed_to_down = status == "down" and before != "down"
            back_up = before == "down" and status in ("ok", "off")
            if changed_to_down or back_up:
                cur.execute(
                    "INSERT INTO channel_events (channel, kind, detail) VALUES (%s, %s, %s)",
                    (channel, "down" if changed_to_down else "up", reason),
                )
        conn.commit()
        if notify and (changed_to_down or back_up):
            _notify(conn, channel, status, reason)
    return health(conn)


def send_test_alert(conn) -> bool:
    from api.app.features.alerts.mail import email_configured, send_email

    to = get_setting(conn, ALERT_EMAIL_KEY)
    if not to or not email_configured():
        return False
    send_email(
        to,
        "TogoLM : test des alertes",
        "Les alertes de panne des canaux arriveront à cette adresse.\n"
        "Détails : https://admin.togolm.com/usage\n",
    )
    return True
