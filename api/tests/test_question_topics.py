"""Topic of the questions without a category (api/app/features/admin/topics.py)."""

import uuid

import pytest

from api.app.features.admin import topics
from db import get_conn
from rag.retrieval.enrichment import enrich_query


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(topics, "gemini_available", lambda: True)
    conn = get_conn()
    channel = "tp" + uuid.uuid4().hex[:8]
    # Rows left by other tests are not this one's business.
    real = topics._pending

    def own_rows(c, limit):
        with c.cursor() as cur:
            cur.execute("SELECT id::text FROM user_queries WHERE channel = %s", (channel,))
            own = {r[0] for r in cur.fetchall()}
        return [(t, ids) for t, ids in real(c, limit) if own.issuperset(ids)]

    monkeypatch.setattr(topics, "_pending", own_rows)
    yield conn, channel
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM user_queries WHERE channel = %s", (channel,))
    conn.commit()
    conn.close()


def _ask(db, question: str | None, category: str | None = None, off_topic: bool = False) -> str:
    conn, channel = db
    query_id = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO user_queries (id, question, category, is_off_topic, channel) "
            "VALUES (%s, %s, %s, %s, %s)",
            (query_id, question, category, off_topic, channel),
        )
    conn.commit()
    return query_id


def _category(db, query_id: str) -> tuple:
    with db[0].cursor() as cur:
        cur.execute("SELECT category, category_source FROM user_queries WHERE id = %s", (query_id,))
        return cur.fetchone()


def test_fills_only_missing_categories(db, monkeypatch):
    tag = uuid.uuid4().hex
    first = _ask(db, f"Le prix du ciment {tag} ?")
    same = _ask(db, f"  le prix du CIMENT {tag} ?")
    labelled = _ask(db, f"Mon passeport {tag}", category="administrative")
    off_topic = _ask(db, f"Bonjour {tag}", off_topic=True)
    erased = _ask(db, None)
    asked = []

    def classify(questions):
        asked.extend(questions)
        return {i: "economy" for i in range(len(questions))}

    monkeypatch.setattr(topics, "classify", classify)
    result = topics.classify_pending(db[0])

    assert len(asked) == 1  # one text, two rows
    assert result == {"texts": 1, "questions": 2, "left": 0, "failed_batches": 0}
    assert _category(db, first) == _category(db, same) == ("economy", "model")
    assert _category(db, labelled) == ("administrative", None)
    assert _category(db, off_topic) == _category(db, erased) == (None, None)
    assert topics.classify_pending(db[0])["texts"] == 0


def test_a_refused_question_does_not_block_the_others(db, monkeypatch):
    ids = [_ask(db, f"question {i} {uuid.uuid4().hex}") for i in range(7)]
    refused = _ask(db, f"refused {uuid.uuid4().hex}")

    def classify(questions):
        if any("refused" in q for q in questions):
            raise ValueError("blocked")
        return {i: "health" for i in range(len(questions))}

    monkeypatch.setattr(topics, "classify", classify)
    result = topics.classify_pending(db[0])

    assert result["questions"] == 7 and result["left"] == 1
    assert all(_category(db, i) == ("health", "model") for i in ids)
    assert _category(db, refused) == (None, None)


def test_stops_when_the_model_is_down(db, monkeypatch, caplog):
    for i in range(topics.MAX_FAILURES * 2):
        _ask(db, f"secret {i} {uuid.uuid4().hex}")

    def classify(questions):
        raise RuntimeError(questions[0])

    monkeypatch.setattr(topics, "classify", classify)
    monkeypatch.setattr(topics, "BATCH", 1)
    result = topics.classify_pending(db[0])

    assert result["failed_batches"] == topics.MAX_FAILURES and result["questions"] == 0
    assert "secret" not in caplog.text  # no question text in the logs


def test_skipped_without_a_key(db, monkeypatch):
    monkeypatch.setattr(topics, "gemini_available", lambda: False)
    assert topics.classify_pending(db[0])["skipped"]


def test_classify_numbers_and_ignores_unknown_ones(monkeypatch):
    from langchain_core.runnables import RunnableLambda

    seen = {}

    class Model:
        def with_structured_output(self, schema):
            def answer(prompt):
                seen["text"] = prompt.to_messages()[-1].content
                return schema(
                    labels=[
                        {"number": 2, "topic": "legal"},
                        {"number": 9, "topic": "health"},
                        {"number": 0, "topic": "health"},
                    ]
                )

            return RunnableLambda(answer)

    monkeypatch.setattr(topics, "get_chat_model", lambda **_: Model())
    assert topics.classify(["Un\nprix {x}", "Une loi " + "a" * 999]) == {1: "legal"}
    lines = seen["text"].splitlines()
    assert lines[0] == "1. Un prix {x}" and len(lines) == 2
    assert len(lines[1]) == len("2. ") + topics.MAX_CHARS


def test_mais_the_conjunction_is_not_maize():
    assert enrich_query("Oui mais pourquoi ?").category is None
