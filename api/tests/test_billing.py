"""Paid plans through PayGate Global."""

import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.app.features.billing import paygate, service
from api.app.main import app
from db import get_conn

client = TestClient(app)
ADMIN = "test-admin-secret"


@pytest.fixture
def priced(monkeypatch):
    """The dev plan for sale at 5,000 FCFA, set like the admin does."""
    monkeypatch.setenv("API_SECRET_KEY", ADMIN)
    monkeypatch.setenv("PAYGATE_API_KEY", "test")
    resp = client.put(
        "/v1/admin/billing/plans/dev",
        json={"label": "Développeur", "monthly_fcfa": 5000, "active": True},
        headers={"X-Admin-Key": ADMIN},
    )
    assert resp.status_code == 200
    yield
    client.put(
        "/v1/admin/billing/plans/dev",
        json={"label": "Développeur", "monthly_fcfa": None, "active": False},
        headers={"X-Admin-Key": ADMIN},
    )


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("API_KEYS", "")
    email = f"billing-{uuid.uuid4().hex[:8]}@example.com"
    api_key = client.post(
        "/v1/auth/register", json={"name": "Test", "email": email, "use_case": "tests"}
    ).json()["api_key"]
    yield api_key, email
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM api_keys WHERE owner_email = %s", (email,))
    conn.commit()
    conn.close()


def test_phone_numbers_are_normalized():
    assert service.normalize_phone("+228 90 12 34 56") == "90123456"
    assert service.normalize_phone("90-12-34-56") == "90123456"
    with pytest.raises(service.BillingError):
        service.normalize_phone("12345")


def test_plans_are_edited_from_the_admin(priced):
    data = client.get("/v1/billing/plans").json()
    assert data["available"] is True
    assert data["plans"]["dev"]["monthly_fcfa"] == 5000
    assert "institution" not in data["plans"]  # seeded inactive and unpriced
    admin = client.get("/v1/admin/billing/plans", headers={"X-Admin-Key": ADMIN}).json()
    assert {p["plan"] for p in admin["plans"]} >= {"dev", "institution"}
    bad = client.put(
        "/v1/admin/billing/plans/institution",
        json={"label": "Institution", "active": True},
        headers={"X-Admin-Key": ADMIN},
    )
    assert bad.status_code == 422  # for sale without a price
    assert client.get("/v1/admin/billing/plans").status_code == 401


def test_checkout_then_verified_payment_upgrades_the_key(priced, key):
    api_key, email = key
    headers = {"X-API-Key": api_key}

    with patch.object(
        paygate, "request_payment", return_value={"tx_reference": "T1", "status": 0}
    ) as pay:
        resp = client.post(
            "/v1/billing/checkout",
            json={"plan": "dev", "months": 2, "phone": "+228 90 12 34 56", "network": "tmoney"},
            headers=headers,
        )
    assert resp.status_code == 202
    identifier = resp.json()["identifier"]
    assert pay.call_args.args[:4] == ("90123456", 10000, identifier, "TMONEY")

    # The unsigned callback alone changes nothing: PayGate still says pending.
    with patch.object(paygate, "payment_status", return_value={"status": 2}):
        client.post(
            "/v1/billing/paygate/callback", json={"identifier": identifier, "amount": 10000}
        )
        assert (
            client.get(f"/v1/billing/payments/{identifier}", headers=headers).json()["status"]
            == "pending"
        )
    assert client.get("/v1/auth/me", headers=headers).json()["plan"] == "free"

    paid = {
        "status": 0,
        "payment_reference": "REF",
        "payment_method": "T-Money",
        "tx_reference": "T1",
    }
    with patch.object(paygate, "payment_status", return_value=paid):
        client.post("/v1/billing/paygate/callback", json={"identifier": identifier})
    assert client.get("/v1/auth/me", headers=headers).json()["plan"] == "dev"
    payments = client.get("/v1/admin/billing/payments", headers={"X-Admin-Key": ADMIN}).json()
    paid_row = next(p for p in payments["payments"] if p["identifier"] == identifier)
    assert (paid_row["status"], paid_row["amount"], paid_row["owner_email"]) == (
        "paid",
        10000,
        email,
    )

    conn = get_conn()
    with conn.cursor() as cur:  # past the paid period the key is free again
        cur.execute(
            "UPDATE api_keys SET plan_expires_at = NOW() - interval '1 day' WHERE owner_email = %s",
            (email,),
        )
    conn.commit()
    conn.close()
    assert client.get("/v1/auth/me", headers=headers).json()["plan"] == "free"


def test_checkout_unavailable_without_prices(key):
    resp = client.post(
        "/v1/billing/checkout",
        json={"plan": "dev", "phone": "90123456", "network": "FLOOZ"},
        headers={"X-API-Key": key[0]},
    )
    assert resp.status_code == 503


def test_key_rotation_keeps_the_account_and_kills_the_old_key(priced, key, monkeypatch):
    api_key, email = key
    # Non-empty, so an unknown key is refused instead of passing as a dev key.
    monkeypatch.setenv("API_KEYS", "only-this-env-key")
    with patch.object(paygate, "request_payment", return_value={"tx_reference": "T2", "status": 0}):
        identifier = client.post(
            "/v1/billing/checkout",
            json={"plan": "dev", "months": 1, "phone": "90123456", "network": "FLOOZ"},
            headers={"X-API-Key": api_key},
        ).json()["identifier"]

    rotated = client.post("/v1/auth/keys/rotate", headers={"X-API-Key": api_key})
    assert rotated.status_code == 200
    new_key = rotated.json()["api_key"]
    assert new_key != api_key

    assert client.get("/v1/auth/me", headers={"X-API-Key": api_key}).status_code == 401
    me = client.get("/v1/auth/me", headers={"X-API-Key": new_key}).json()
    assert me["email"] == email
    # Payments hang on the account, so the new key still sees them.
    mine = client.get("/v1/billing/payments", headers={"X-API-Key": new_key}).json()["items"]
    assert [p["identifier"] for p in mine] == [identifier]
    assert "owner_email" not in mine[0]


def test_payment_history_needs_a_key():
    assert client.get("/v1/billing/payments").status_code == 401


def test_website_can_claim_the_key_of_a_verified_email(key, monkeypatch):
    api_key, email = key
    monkeypatch.setenv("API_KEYS", "only-this-env-key")
    body = {"email": email.upper()}

    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    assert client.post("/v1/auth/keys/claim", json=body).status_code == 503

    monkeypatch.setenv("INTERNAL_API_TOKEN", "site-secret")
    assert client.post("/v1/auth/keys/claim", json=body).status_code == 403
    assert (
        client.post(
            "/v1/auth/keys/claim", json=body, headers={"X-Internal-Token": "wrong"}
        ).status_code
        == 403
    )

    claimed = client.post(
        "/v1/auth/keys/claim", json=body, headers={"X-Internal-Token": "site-secret"}
    )
    assert claimed.status_code == 200
    new_key = claimed.json()["api_key"]
    assert client.get("/v1/auth/me", headers={"X-API-Key": api_key}).status_code == 401
    assert client.get("/v1/auth/me", headers={"X-API-Key": new_key}).json()["email"] == email

    unknown = {"email": "nobody-here@example.com"}
    assert (
        client.post(
            "/v1/auth/keys/claim", json=unknown, headers={"X-Internal-Token": "site-secret"}
        ).status_code
        == 404
    )


# ── PayGate is called outside any transaction (no database needed) ───────────


class _Conns:
    """Fake pooled connections that record what runs on them, in order."""

    def __init__(self, rows):
        self.rows = list(rows)  # one fetchone() result per connection, in order
        self.open = 0
        self.log = []

    def get_conn(self):
        from unittest.mock import MagicMock

        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = self.rows.pop(0)
        cur.execute.side_effect = lambda sql, params=None: self.log.append(" ".join(sql.split()))
        conn.commit.side_effect = lambda: self.log.append("COMMIT")
        self.open += 1

        def close():
            self.open -= 1
            self.log.append("CLOSE")

        conn.close.side_effect = close
        return conn


_PENDING = ("key-1", "dev", 2, 10000, "pending")
_PAID = {"status": 0, "payment_reference": "REF", "payment_method": "T-Money", "tx_reference": "T1"}


def test_refresh_calls_paygate_with_no_connection_checked_out():
    conns = _Conns([_PENDING, _PENDING])

    def status(identifier):
        assert conns.open == 0, "PayGate called while a connection is held"
        conns.log.append("PAYGATE")
        return _PAID

    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status", side_effect=status),
    ):
        result = service.refresh("TLM-0123456789abcdef")

    assert result == {
        "identifier": "TLM-0123456789abcdef",
        "plan": "dev",
        "months": 2,
        "amount": 10000,
        "status": "paid",
        "api_key_id": "key-1",
    }
    kinds = [
        "PAYGATE"
        if e == "PAYGATE"
        else e.split(" ")[0] + (" FOR UPDATE" if "FOR UPDATE" in e else "")
        for e in conns.log
    ]
    assert kinds == [
        "SELECT",  # read, no lock
        "CLOSE",
        "PAYGATE",
        "SELECT FOR UPDATE",  # re-read under a lock
        "UPDATE",  # payments
        "UPDATE",  # api_keys
        "COMMIT",
        "CLOSE",
    ]
    assert conns.open == 0


def test_refresh_activates_once_when_another_request_settled_the_payment():
    """Between our read and our lock, a concurrent refresh marked it paid."""
    conns = _Conns([_PENDING, ("key-1", "dev", 2, 10000, "paid")])
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status", return_value=_PAID),
    ):
        result = service.refresh("TLM-0123456789abcdef")
    assert result["status"] == "paid"
    assert not any(e.startswith("UPDATE") for e in conns.log)  # the plan is not extended twice


def test_refresh_of_a_settled_payment_does_not_call_paygate():
    conns = _Conns([("key-1", "dev", 2, 10000, "paid")])
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status") as status,
    ):
        assert service.refresh("TLM-0123456789abcdef")["status"] == "paid"
    status.assert_not_called()
    assert len(conns.log) == 2 and conns.log[1] == "CLOSE"  # one read, nothing else


def test_refresh_still_pending_writes_nothing():
    conns = _Conns([_PENDING])
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status", return_value={"status": 2}),
    ):
        assert service.refresh("TLM-0123456789abcdef")["status"] == "pending"
    assert len(conns.rows) == 0 and conns.open == 0
    assert not any(e.startswith("UPDATE") for e in conns.log)


def test_refresh_records_an_expired_payment_and_unknown_ones_are_none():
    conns = _Conns([_PENDING, _PENDING, None])
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status", return_value={"status": 4}),
    ):
        assert service.refresh("TLM-0123456789abcdef")["status"] == "expired"
        assert service.refresh("TLM-ffffffffffffffff") is None
    updates = [e for e in conns.log if e.startswith("UPDATE")]
    assert updates == ["UPDATE payments SET status = %s WHERE identifier = %s"]


def test_a_paygate_error_leaves_no_connection_behind():
    conns = _Conns([_PENDING])
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(paygate, "payment_status", side_effect=RuntimeError("timeout")),
        pytest.raises(RuntimeError),
    ):
        service.refresh("TLM-0123456789abcdef")
    assert conns.open == 0


def test_checkout_calls_paygate_with_no_connection_checked_out():
    conns = _Conns([None, None])  # no pending payment; then the result update

    def pay(*args):
        assert conns.open == 0, "PayGate called while a connection is held"
        return {"tx_reference": "T9", "status": 0}

    offer = {"dev": {"label": "Développeur", "monthly_fcfa": 5000, "quota_per_day": 1000}}
    with (
        patch.object(service, "get_conn", side_effect=conns.get_conn),
        patch.object(service, "plans", return_value=offer),
        patch.object(paygate, "configured", return_value=True),
        patch.object(paygate, "request_payment", side_effect=pay) as request_payment,
    ):
        result = service.checkout("key-1", "dev", 3, "90 12 34 56", "FLOOZ")
    assert result["amount"] == 15000
    assert result["status"] == "pending"
    request_payment.assert_called_once()
    assert conns.open == 0
    assert conns.log[-3].startswith("UPDATE payments SET tx_reference")


# ── The unsigned callback ────────────────────────────────────────────────────


def test_callback_is_not_a_coroutine():
    """It does synchronous database and HTTP work: it must run in the threadpool."""
    import inspect

    from api.app.features.billing import router as billing

    assert not inspect.iscoroutinefunction(billing.paygate_callback)


def test_callback_only_checks_identifiers_that_look_like_ours():
    with patch.object(service, "refresh") as refresh:
        for body in (
            {"identifier": "TLM-0123456789abcdef", "amount": 1},
            {"identifier": "x' OR 1=1 --"},
            {"identifier": "TLM-short"},
            {"identifier": 12345},
            {},
            ["not", "an", "object"],
        ):
            assert client.post("/v1/billing/paygate/callback", json=body).json() == {"ok": True}
        raw = client.post("/v1/billing/paygate/callback", content=b"identifier=TLM-0")
        assert raw.status_code == 200
    refresh.assert_called_once_with("TLM-0123456789abcdef")


def test_callback_swallows_a_failed_check():
    with patch.object(service, "refresh", side_effect=RuntimeError("PayGate down")):
        response = client.post(
            "/v1/billing/paygate/callback", json={"identifier": "TLM-0123456789abcdef"}
        )
    assert response.status_code == 200


def test_callback_is_limited_per_ip_and_per_payment(monkeypatch):
    from api.app.features.billing import router as billing

    body = {"identifier": "TLM-0123456789abcdef"}
    headers = {"X-Real-IP": "196.168.1.1"}
    calls = []

    def limiter(refused):
        def within(name, identifier, limit, window_s):
            calls.append((name, identifier, limit, window_s))
            return name != refused

        return within

    with patch.object(service, "refresh") as refresh:
        monkeypatch.setattr(billing, "within_limit", limiter("paygate_cb_ip"))
        assert (
            client.post("/v1/billing/paygate/callback", json=body, headers=headers).status_code
            == 429
        )
        monkeypatch.setattr(billing, "within_limit", limiter("paygate_cb_id"))
        assert (
            client.post("/v1/billing/paygate/callback", json=body, headers=headers).status_code
            == 429
        )
        refresh.assert_not_called()
        monkeypatch.setattr(billing, "within_limit", limiter(None))
        assert (
            client.post("/v1/billing/paygate/callback", json=body, headers=headers).status_code
            == 200
        )
        refresh.assert_called_once()

    assert ("paygate_cb_ip", "196.168.1.1", billing.CALLBACKS_PER_IP_PER_MIN, 60) in calls
    assert (
        "paygate_cb_id",
        "TLM-0123456789abcdef",
        billing.CALLBACKS_PER_PAYMENT_PER_10_MIN,
        600,
    ) in calls
