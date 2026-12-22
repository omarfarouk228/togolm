"""Admin "Utilisation": usage per channel, question log, CSV export, channel
health and the alert e-mail (api/app/features/admin/usage.py)."""

import csv
import io
import uuid
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from api.app.core.auth import APIKeyRecord
from api.app.features.admin import usage
from api.app.features.query import querylog
from api.app.main import app
from db import get_conn

client = TestClient(app)
_ADMIN_KEY = "test-admin-secret"


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", _ADMIN_KEY)
    return {"X-Admin-Key": _ADMIN_KEY}


@pytest.fixture
def marker():
    """A unique word in the questions of one test, removed afterwards."""
    word = "usagetest" + uuid.uuid4().hex[:8]
    yield word
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_queries WHERE question LIKE %s", (f"%{word}%",))
            cur.execute("DELETE FROM channel_events WHERE detail LIKE %s", (f"%{word}%",))
            cur.execute("DELETE FROM channel_health")
            cur.execute("DELETE FROM admin_settings")
        conn.commit()
    finally:
        conn.close()


def _log(marker: str, channel: str, **kwargs) -> None:
    querylog.log_query(
        f"{kwargs.pop('text', 'Question')} {marker}",
        kwargs.pop("language", "fr"),
        kwargs.pop("category", "sante"),
        kwargs.pop("is_off_topic", False),
        kwargs.pop("chunks_found", 4),
        kwargs.pop("latency_ms", 1200),
        kwargs.pop("api_key", None),
        channel=channel,
        **kwargs,
    )


# ── Channel and user of a question ───────────────────────────────────────────


def test_site_origin_is_web_other_anonymous_calls_are_api():
    assert querylog.http_channel({"origin": "https://togolm.com"}, None) == "web"
    assert querylog.http_channel({"referer": "https://www.togolm.com/chat"}, None) == "web"
    assert querylog.http_channel({"origin": "https://evil.example"}, None) == "api"
    assert querylog.http_channel({}, None) == "api"


def test_a_key_is_api_even_from_the_site():
    record = APIKeyRecord(
        id=str(uuid.uuid4()), owner_name=None, owner_email=None, plan="free", preview="tgolm_ab..."
    )
    assert querylog.http_channel({"origin": "https://togolm.com"}, record) == "api"


def test_user_hash_is_stable_short_and_hides_the_number():
    first = querylog.user_hash("whatsapp", "22899179270")
    assert first == querylog.user_hash("whatsapp", "22899179270")
    assert len(first) == 16 and "22899179270" not in first
    assert first != querylog.user_hash("telegram", "22899179270")
    assert querylog.user_hash("web", None) is None


def test_bot_prefix_gives_the_channel_when_none_is_passed(marker):
    querylog.log_query(f"Q {marker}", "ee", None, False, 1, 10, "bot:telegram")
    item = usage.log(_conn := get_conn(), 1, 10, q=marker)["items"][0]
    _conn.close()
    assert item["channel"] == "telegram" and item["language"] == "ee"


# ── Summary, log, CSV ────────────────────────────────────────────────────────


def test_summary_breaks_usage_down_by_channel(admin, marker):
    _log(marker, "whatsapp", user="u1", input_mode="voice", language="ee")
    _log(marker, "whatsapp", user="u1")
    _log(marker, "whatsapp", user="u2", status="error", error="boom")
    _log(marker, "web", user="w1", is_off_topic=True)

    data = client.get("/v1/admin/usage?days=1", headers=admin).json()
    channels = {c["channel"]: c for c in data["channels"]}
    assert set(channels) == {"web", "api", "telegram", "whatsapp", "demo"}
    whatsapp = channels["whatsapp"]
    assert whatsapp["questions"] >= 3
    assert whatsapp["users"] >= 2
    assert whatsapp["voice"] >= 1
    assert whatsapp["errors"] >= 1
    assert channels["web"]["off_topic"] >= 1
    assert len(data["hours"]) == 24
    ewe = next(lang for lang in data["languages"] if lang["language"] == "ee")
    assert ewe.get("whatsapp", 0) >= 1
    assert data["by_day"][-1]["whatsapp"] >= 3


def test_log_filters_by_channel_status_mode_and_text(admin, marker):
    _log(marker, "telegram", input_mode="voice")
    _log(marker, "telegram", status="error", error="timeout")
    _log(marker, "web")

    def items(**params):
        response = client.get("/v1/admin/usage/log", params={"q": marker, **params}, headers=admin)
        assert response.status_code == 200
        return response.json()["items"]

    assert len(items()) == 3
    assert len(items(channel="telegram")) == 2
    assert [i["error"] for i in items(status="error")] == ["timeout"]
    assert len(items(input_mode="voice")) == 1


def test_log_rejects_unknown_channel(admin):
    assert client.get("/v1/admin/usage/log?channel=fax", headers=admin).status_code == 422


def test_csv_export_has_a_header_and_neutralises_formulas(admin, marker):
    _log(marker, "web", text="=HYPERLINK(1)")
    response = client.get(f"/v1/admin/usage/export.csv?q={marker}", headers=admin)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == list(usage.CSV_COLUMNS)
    assert len(rows) == 2
    assert rows[1][rows[0].index("question")].startswith("'=")


def test_usage_routes_need_the_admin():
    for path in ("/v1/admin/usage", "/v1/admin/usage/log", "/v1/admin/usage/export.csv"):
        assert client.get(path).status_code in (401, 403)


# ── Health and alerts ────────────────────────────────────────────────────────


def _response(status: int, payload: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=payload or {}, request=httpx.Request("GET", "http://x"))


def test_whatsapp_down_then_up_sends_one_mail_each(monkeypatch, marker):
    monkeypatch.setenv("WHATSAPP_TOKEN", "t")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    conn = get_conn()
    usage.set_setting(conn, usage.ALERT_EMAIL_KEY, "ops@example.com")
    meta = {"value": _response(401, {"error": {"message": "Session expired"}})}

    def fake_get(url, **kwargs):
        return meta["value"] if "graph.facebook.com" in url else _response(200)

    sent = MagicMock()
    with (
        # Only Meta's answer decides here: other tests leave refused sends and
        # failed questions in the database (counted in the next two tests).
        patch.object(usage, "_recent", return_value=0),
        patch.object(usage.httpx, "get", side_effect=fake_get),
        patch("api.app.features.alerts.mail.email_configured", return_value=True),
        patch("api.app.features.alerts.mail.send_email", sent),
    ):
        states = {s["channel"]: s for s in usage.check_channels(conn)}
        assert states["whatsapp"]["status"] == "down"
        assert "Session expired" in states["whatsapp"]["reason"]
        assert states["telegram"]["status"] == "off"
        assert sent.call_count == 1
        assert "WhatsApp en panne" in sent.call_args.args[1]

        usage.check_channels(conn)  # still down: no second mail
        assert sent.call_count == 1

        meta["value"] = _response(200, {"status": "CONNECTED"})
        states = {s["channel"]: s for s in usage.check_channels(conn)}
        assert states["whatsapp"]["status"] == "ok"
        assert sent.call_count == 2
        assert "rétabli" in sent.call_args.args[1]

    kinds = [e["kind"] for e in usage.events(conn, 10, "whatsapp")]
    assert kinds[:2] == ["up", "down"]
    conn.close()


@pytest.mark.parametrize(
    ("resets", "expected", "calls"), [(1, "ok", 2), (2, "ok", 3), (3, "down", 3)]
)
def test_dropped_connections_are_retried_before_telegram_is_down(
    monkeypatch, resets, expected, calls
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setattr(usage, "RETRY_DELAY_S", 0)
    answer = _response(200, {"ok": True, "result": {"url": "https://api.togolm.com/x"}})
    reset = httpx.ConnectError("[Errno 104] Connection reset by peer")
    since = usage.datetime.datetime(2000, 1, 1)
    with (
        patch.object(usage, "_recent", return_value=0),
        patch.object(usage.httpx, "get", side_effect=[reset] * resets + [answer]) as get,
    ):
        assert usage._check_telegram(None, since)[0] == expected
    assert get.call_count == calls


def test_refused_sends_put_whatsapp_down(monkeypatch, marker):
    monkeypatch.setenv("WHATSAPP_TOKEN", "t")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1")
    for _ in range(3):
        querylog.log_event("whatsapp", "send_refused", f"131047 {marker}")
    conn = get_conn()
    with patch.object(usage.httpx, "get", return_value=_response(200, {"status": "CONNECTED"})):
        status, reason = usage._check_whatsapp(conn, usage.datetime.datetime(2000, 1, 1))
    conn.close()
    assert status == "down" and "refusés" in reason


def test_many_failed_questions_put_a_channel_down(marker):
    # "demo": no other test logs there, so these are the only questions counted.
    for _ in range(6):
        _log(marker, "demo", status="error", error="x")
    conn = get_conn()
    status, _ = usage._check_errors(conn, "demo", usage.datetime.datetime(2000, 1, 1))
    conn.close()
    assert status == "down"


def test_alert_email_setting_round_trip(admin, marker):
    assert (
        client.put(
            "/v1/admin/usage/alerts", json={"email": "pas-un-mail"}, headers=admin
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/v1/admin/usage/alerts", json={"email": "ops@example.com"}, headers=admin
        ).status_code
        == 200
    )
    data = client.get("/v1/admin/usage/alerts", headers=admin).json()
    assert data["email"] == "ops@example.com"
    assert "smtp_configured" in data


def test_manual_check_sends_no_mail(admin, marker, monkeypatch):
    monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    sent = MagicMock()
    with (
        patch.object(usage.httpx, "get", return_value=_response(503)),
        patch("api.app.features.alerts.mail.send_email", sent),
    ):
        response = client.post("/v1/admin/usage/health/check", headers=admin)
    assert response.status_code == 200
    states = {s["channel"]: s["status"] for s in response.json()["channels"]}
    assert states["web"] == "down" and states["whatsapp"] == "off"
    sent.assert_not_called()
