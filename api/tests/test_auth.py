"""
Unit tests for API key authentication (api.app.auth).

These tests verify the X-API-Key header behaviour without hitting the DB.
Public endpoints (/v1/categories, /v1/stats) are exempt from auth — invalid
key tests use /v1/documents which is rate-limited and auth-gated. The 401 is
raised in the dependency before the handler runs, so no DB mock is needed.
"""

from unittest.mock import MagicMock, patch

import psycopg2
import psycopg2.pool
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api.app.core import auth
from api.app.main import app

client = TestClient(app)


class TestAuthAnonymous:
    def test_no_key_allowed_on_categories(self):
        """Anonymous access is permitted (rate-limited, but not blocked)."""
        resp = client.get("/v1/categories")
        # /categories doesn't hit DB, so no patch needed
        assert resp.status_code == 200

    def test_no_key_allowed_on_health(self):
        resp = client.get("/health")
        assert resp.status_code == 200


class TestAuthWithKeys:
    def test_valid_key_accepted(self, with_api_keys):
        resp = client.get("/v1/categories", headers={"X-API-Key": "valid-test-key"})
        assert resp.status_code == 200

    def test_another_valid_key_accepted(self, with_api_keys):
        resp = client.get("/v1/categories", headers={"X-API-Key": "another-key"})
        assert resp.status_code == 200

    def test_invalid_key_returns_401(self, with_api_keys):
        # /v1/categories is public; use /v1/documents which is auth-gated
        resp = client.get("/v1/documents", headers={"X-API-Key": "wrong-key"})
        assert resp.status_code == 401
        assert "Invalid API key" in resp.json()["detail"]

    def test_empty_key_returns_401(self, with_api_keys):
        resp = client.get("/v1/documents", headers={"X-API-Key": ""})
        assert resp.status_code == 401

    def test_dev_mode_accepts_any_key(self, no_api_keys):
        """When API_KEYS is empty, every key is accepted (dev mode)."""
        resp = client.get("/v1/categories", headers={"X-API-Key": "whatever"})
        assert resp.status_code == 200

    def test_production_never_accepts_made_up_keys(self, no_api_keys, monkeypatch):
        """Empty API_KEYS in production must not turn any key into a dev key."""
        monkeypatch.setenv("API_ENV", "production")
        resp = client.get("/v1/auth/me", headers={"X-API-Key": "tgolm_made_up"})
        assert resp.status_code == 401

    def test_dev_mode_accepts_no_key(self, no_api_keys):
        resp = client.get("/v1/categories")
        assert resp.status_code == 200


class TestAuthOnQueryEndpoint:
    def test_invalid_key_blocks_query(self, with_api_keys):
        resp = client.post(
            "/v1/query",
            json={"question": "Question test ?"},
            headers={"X-API-Key": "bad-key"},
        )
        assert resp.status_code == 401

    def test_valid_key_reaches_query(self, with_api_keys):
        with (
            patch("rag.retrieval.retrieve", return_value=[]),
            patch("rag.generation.build_answer", return_value="OK"),
        ):
            resp = client.post(
                "/v1/query",
                json={"question": "Question valide ?"},
                headers={"X-API-Key": "valid-test-key"},
            )
        assert resp.status_code == 200


def _conn_returning(row):
    """A fake pooled connection whose queries return `row`."""
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = row
    return conn


def _executed(conn) -> list[str]:
    cur = conn.cursor.return_value.__enter__.return_value
    return [c.args[0] for c in cur.execute.call_args_list]


class TestKeyStoreOutage:
    """A database outage must not tell integrators their key is invalid."""

    def test_database_outage_is_503_not_401(self, monkeypatch):
        monkeypatch.setenv("API_ENV", "production")
        monkeypatch.setenv("API_KEYS", "")
        with patch("api.app.core.auth.get_conn", side_effect=psycopg2.OperationalError("down")):
            resp = client.get("/v1/auth/me", headers={"X-API-Key": "tgolm_real_key"})
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"
        assert "Invalid API key" not in resp.text

    def test_pool_exhaustion_is_503_too(self, monkeypatch):
        monkeypatch.setenv("API_ENV", "production")
        monkeypatch.setenv("API_KEYS", "")
        with patch("api.app.core.auth.get_conn", side_effect=psycopg2.pool.PoolError("busy")):
            resp = client.get("/v1/auth/me", headers={"X-API-Key": "tgolm_real_key"})
        assert resp.status_code == 503

    def test_unknown_key_is_still_401_when_the_database_answers(self, monkeypatch):
        monkeypatch.setenv("API_ENV", "production")
        monkeypatch.setenv("API_KEYS", "")
        with patch("api.app.core.auth.get_conn", return_value=_conn_returning(None)):
            resp = client.get("/v1/auth/me", headers={"X-API-Key": "tgolm_made_up"})
        assert resp.status_code == 401

    def test_keys_from_the_environment_do_not_need_the_database(self, monkeypatch):
        monkeypatch.setenv("API_ENV", "production")
        monkeypatch.setenv("API_KEYS", "valid-test-key")
        with patch("api.app.core.auth.get_conn", side_effect=psycopg2.OperationalError("down")):
            assert auth.get_api_key("valid-test-key") == "valid-test-key"
            with pytest.raises(HTTPException) as exc:
                auth.get_api_key("some-other-key")
        assert exc.value.status_code == 503


class TestDevShortcut:
    """Accept-any-key only when API_ENV explicitly names a dev or test environment."""

    @pytest.mark.parametrize("value", ["development", "dev", "local", "test", "ci", " Test "])
    def test_enabled_for_explicit_dev_values(self, monkeypatch, value):
        monkeypatch.setenv("API_KEYS", "")
        monkeypatch.setenv("API_ENV", value)
        assert auth._check_env_fallback("anything") is True

    @pytest.mark.parametrize("value", ["production", "prod", "staging", "preview", "", "live"])
    def test_disabled_for_everything_else(self, monkeypatch, value):
        monkeypatch.setenv("API_KEYS", "")
        monkeypatch.setenv("API_ENV", value)
        assert auth._check_env_fallback("anything") is False

    def test_disabled_when_api_env_is_not_set(self, monkeypatch):
        """The old default: a server without API_ENV accepted any made-up key."""
        monkeypatch.setenv("API_KEYS", "")
        monkeypatch.delenv("API_ENV", raising=False)
        assert auth._check_env_fallback("anything") is False
        with patch("api.app.core.auth.get_conn", return_value=_conn_returning(None)):
            resp = client.get("/v1/auth/me", headers={"X-API-Key": "tgolm_made_up"})
        assert resp.status_code == 401

    def test_listed_keys_work_in_any_environment(self, monkeypatch):
        monkeypatch.setenv("API_KEYS", "valid-test-key")
        monkeypatch.setenv("API_ENV", "production")
        assert auth._check_env_fallback("valid-test-key") is True
        assert auth._check_env_fallback("other") is False


class TestLastUsedThrottle:
    ROW = ("11111111-1111-1111-1111-111111111111", "Ama", "ama@example.com", "free")

    def test_last_used_is_written_once_per_window(self):
        flags = {}

        class FakeRedis:
            def set(self, key, value, nx=False, ex=None):
                if nx and key in flags:
                    return None
                flags[key] = ex
                return True

        conn = _conn_returning(self.ROW)
        with (
            patch("api.app.core.auth.get_conn", return_value=conn),
            patch("api.app.core.redis.get_redis", return_value=FakeRedis()),
        ):
            first = auth._lookup_db("tgolm_abcdefgh_rest")
            auth._lookup_db("tgolm_abcdefgh_rest")
            auth._lookup_db("tgolm_abcdefgh_rest")

        assert first.id == self.ROW[0]
        assert first.plan == "free"
        assert first.preview == "tgolm_ab..."
        statements = _executed(conn)
        assert sum("UPDATE api_keys" in sql for sql in statements) == 1
        assert sum("SELECT id::text" in sql for sql in statements) == 3
        assert flags == {f"togolm:key_seen:{self.ROW[0]}": 60}

    def test_without_redis_last_used_is_written_as_before(self):
        conn = _conn_returning(self.ROW)
        with (
            patch("api.app.core.auth.get_conn", return_value=conn),
            patch("api.app.core.redis.get_redis", side_effect=ConnectionError("down")),
        ):
            assert auth._lookup_db("tgolm_abcdefgh_rest") is not None
            assert auth._lookup_db("tgolm_abcdefgh_rest") is not None
        assert sum("UPDATE api_keys" in sql for sql in _executed(conn)) == 2

    def test_a_failed_last_used_write_does_not_fail_the_request(self):
        lookups = [_conn_returning(self.ROW), psycopg2.OperationalError("down")]
        with (
            patch("api.app.core.auth.get_conn", side_effect=lookups),
            patch("api.app.core.redis.get_redis", side_effect=ConnectionError("down")),
        ):
            assert auth._lookup_db("tgolm_abcdefgh_rest").owner_email == "ama@example.com"

    def test_unknown_key_writes_nothing(self):
        conn = _conn_returning(None)
        with patch("api.app.core.auth.get_conn", return_value=conn):
            assert auth._lookup_db("tgolm_unknown") is None
        assert not any("UPDATE" in sql for sql in _executed(conn))
