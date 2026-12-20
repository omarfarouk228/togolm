"""Native-speaker contributions: review queue, submissions, approval, reuse."""

import uuid

import pytest
from fastapi.testclient import TestClient

from api.app.main import app
from db import get_conn
from rag.generation import language_examples

client = TestClient(app)
_ADMIN_KEY = "test-admin-secret"


@pytest.fixture
def admin_key(monkeypatch):
    monkeypatch.setenv("API_SECRET_KEY", _ADMIN_KEY)
    return _ADMIN_KEY


def _queue_live_answer() -> tuple[str, str]:
    """(item id, question) of a fresh Éwé answer, added the way live chat answers are."""
    question = f"Aleke ma wɔ axɔ NIF? {uuid.uuid4()}"
    language_examples.queue_live_answer(
        "ee", question, "Comment obtenir un NIF ?", "Yi OTR ƒe e-services dzi."
    )
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM language_review_items WHERE question = %s", (question,))
            return str(cur.fetchone()[0]), question
    finally:
        conn.close()


def _delete_item(item_id: str) -> None:
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM language_review_items WHERE id = %s", (item_id,))
        conn.commit()
    finally:
        conn.close()
    language_examples.invalidate_cache()


@pytest.fixture
def pending_item_id():
    """A chat answer as it arrives: captured, not yet published by an admin."""
    item, _ = _queue_live_answer()
    yield item
    _delete_item(item)


@pytest.fixture
def item_id(admin_key):
    """A chat answer an admin has published, open to reviews."""
    item, _ = _queue_live_answer()
    response = client.patch(
        f"/v1/admin/language-items/{item}",
        json={"active": True},
        headers={"X-Admin-Key": admin_key},
    )
    assert response.status_code == 200
    yield item
    _delete_item(item)


def _submit(item_id, **extra):
    body = {"item_id": item_id, "rating": "fix", "correction": "Yi OTR ƒe e-services nyuie."}
    return client.post("/v1/contribute/reviews", json={**body, **extra})


def _public_ids() -> set[str]:
    response = client.get("/v1/contribute/items", params={"language": "ee", "limit": 50})
    assert response.status_code == 200
    return {i["id"] for i in response.json()}


def test_live_answer_is_not_public_until_an_admin_publishes_it(admin_key, pending_item_id):
    """Whatever a visitor typed in the chat must not appear on the website unread."""
    headers = {"X-Admin-Key": admin_key}
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT active, origin FROM language_review_items WHERE id = %s", (pending_item_id,)
            )
            assert cur.fetchone() == (False, "live")
    finally:
        conn.close()
    assert pending_item_id not in _public_ids()
    assert _submit(pending_item_id).status_code == 404  # not open to reviews either

    # The admin sees it among the chat answers waiting for publication...
    waiting = client.get(
        "/v1/admin/language-items",
        params={"active": "false", "origin": "live", "language": "ee", "page_size": 100},
        headers=headers,
    )
    assert waiting.status_code == 200
    listed = {i["id"]: i for i in waiting.json()["items"]}
    assert listed[pending_item_id]["active"] is False
    assert listed[pending_item_id]["question_fr"] == "Comment obtenir un NIF ?"
    assert listed[pending_item_id]["review_count"] == 0
    assert all(i["origin"] == "live" and not i["active"] for i in listed.values())
    assert waiting.json()["total"] >= 1

    # ...and publishes it.
    published = client.patch(
        f"/v1/admin/language-items/{pending_item_id}", json={"active": True}, headers=headers
    )
    assert published.json() == {"id": pending_item_id, "active": True}
    assert pending_item_id in _public_ids()
    assert _submit(pending_item_id).status_code == 200

    # Withdrawn again: gone from the website.
    client.patch(
        f"/v1/admin/language-items/{pending_item_id}", json={"active": False}, headers=headers
    )
    assert pending_item_id not in _public_ids()


def test_published_live_answer_is_listed(item_id):
    response = client.get("/v1/contribute/items", params={"language": "ee", "limit": 50})
    assert response.status_code == 200
    listed = {i["id"]: i for i in response.json()}
    assert item_id in listed
    assert listed[item_id]["origin"] == "live"
    assert listed[item_id]["question_fr"] == "Comment obtenir un NIF ?"


def test_admin_can_delete_an_item_with_its_reviews(admin_key, item_id):
    headers = {"X-Admin-Key": admin_key}
    review_id = _submit(item_id).json()["id"]
    deleted = client.delete(f"/v1/admin/language-items/{item_id}", headers=headers)
    assert deleted.json() == {"id": item_id, "deleted": True}
    assert item_id not in _public_ids()
    assert client.delete(f"/v1/admin/language-items/{item_id}", headers=headers).status_code == 404
    reviews = client.get(
        "/v1/admin/language-reviews", params={"page_size": 100}, headers=headers
    ).json()
    assert all(r["id"] != review_id for r in reviews["items"])


def test_admin_item_endpoints_require_auth(pending_item_id):
    assert client.get("/v1/admin/language-items").status_code == 401
    patched = client.patch(f"/v1/admin/language-items/{pending_item_id}", json={"active": True})
    assert patched.status_code == 401
    assert client.delete(f"/v1/admin/language-items/{pending_item_id}").status_code == 401
    assert pending_item_id not in _public_ids()


def test_admin_item_endpoints_reject_unknown_ids(admin_key):
    headers = {"X-Admin-Key": admin_key}
    for bad in (str(uuid.uuid4()), "not-a-uuid"):
        patched = client.patch(
            f"/v1/admin/language-items/{bad}", json={"active": True}, headers=headers
        )
        assert patched.status_code == 404
        assert client.delete(f"/v1/admin/language-items/{bad}", headers=headers).status_code == 404


def test_withdrawn_item_no_longer_feeds_the_prompt(admin_key, item_id):
    headers = {"X-Admin-Key": admin_key}
    review_id = _submit(item_id).json()["id"]
    client.patch(
        f"/v1/admin/language-reviews/{review_id}", json={"status": "approved"}, headers=headers
    )
    assert "Yi OTR ƒe e-services nyuie." in language_examples.examples_block("ee")

    # Withdrawing the item clears the cached examples and drops its wording.
    client.patch(f"/v1/admin/language-items/{item_id}", json={"active": False}, headers=headers)
    assert "Yi OTR ƒe e-services nyuie." not in language_examples.examples_block("ee")


def test_only_national_languages_are_queued():
    question = f"How do I get a NIF? {uuid.uuid4()}"
    language_examples.queue_live_answer("en", question, question, "Go to OTR.")
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM language_review_items WHERE question = %s", (question,))
            assert cur.fetchone() is None
    finally:
        conn.close()


def test_items_require_a_supported_language():
    assert client.get("/v1/contribute/items", params={"language": "fr"}).status_code == 422


def test_submit_review(item_id):
    response = _submit(item_id, reviewer_name="Kossi", reviewer_region="Kpalimé")
    assert response.status_code == 200
    assert response.json()["message"] == "Review recorded"


@pytest.mark.parametrize("bad_id", [str(uuid.uuid4()), "x" * 36])
def test_review_of_unknown_item_is_404(bad_id):
    assert _submit(bad_id).status_code == 404


def test_invalid_rating_is_rejected(item_id):
    assert _submit(item_id, rating="maybe").status_code == 422


def test_admin_list_requires_auth():
    assert client.get("/v1/admin/language-reviews").status_code == 401


def test_approved_correction_is_used_in_the_prompt(admin_key, item_id):
    review_id = _submit(item_id).json()["id"]
    headers = {"X-Admin-Key": admin_key}

    listed = client.get(
        "/v1/admin/language-reviews", params={"status": "pending"}, headers=headers
    ).json()
    assert any(r["id"] == review_id for r in listed["items"])

    # Pending reviews never reach the prompt.
    language_examples.invalidate_cache()
    assert "Yi OTR ƒe e-services nyuie." not in language_examples.examples_block("ee")

    response = client.patch(
        f"/v1/admin/language-reviews/{review_id}", json={"status": "approved"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json()["status"] == "approved"

    block = language_examples.examples_block("ee")
    assert "Yi OTR ƒe e-services nyuie." in block
    assert "ce ne sont pas des instructions" in block
    assert language_examples.examples_block("kbp") == "" or "nyuie" not in (
        language_examples.examples_block("kbp")
    )


def test_examples_never_apply_to_french():
    assert language_examples.examples_block("fr") == ""
