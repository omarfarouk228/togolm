"""Malformed bodies answer 422 with a readable detail, never a 500."""

from fastapi.testclient import TestClient

from api.app.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_multipart_body_on_json_route_is_422():
    resp = client.post(
        "/v1/transcribe",
        files={"audio": ("q.mp3", b"\xff\xfb\x90\x00" * 50, "audio/mpeg")},
        data={"language": "ee"},
    )
    assert resp.status_code == 422
    assert "bytes, not JSON" in resp.text


def test_invalid_json_field_is_still_422():
    resp = client.post("/v1/transcribe", json={"language": "ee"})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"][-1] == "audio"
