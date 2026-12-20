"""
Embedding pipeline hardening (2026-12 audit), unit level (no database):

  - shared daily budget and "quota exhausted" marker (rag.indexation.embed_budget)
  - backfill order, per-document cap and budget stops (rag.indexation.backfill)
  - ingestor: hash-based skip, vector reuse, guards, no sleeping, exit code
  - query embedding cache and full-text fall back accounting (rag.retrieval)

Redis is replaced by an in-memory fake; the database-backed checks are in
test_embed_pipeline_db.py.
"""

import hashlib
import json
import logging
import sys
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from rag.indexation import backfill, embed_budget, guards, ingestor
from rag.indexation.embedder import GEMINI_MODEL_ID, LOCAL_MODEL_ID
from rag.retrieval import health, search

DAILY_429 = (
    "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current "
    "quota', 'details': [{'violations': [{'quotaMetric': 'generativelanguage.googleapis.com/"
    "embed_content_free_tier_requests', 'quotaId': "
    "'EmbedContentRequestsPerDayPerUserPerProjectPerModel-FreeTier'}]}]}}"
)
MINUTE_429 = (
    "429 RESOURCE_EXHAUSTED. quotaId: 'EmbedContentInputTokensPerMinutePerProjectPerModel-FreeTier'"
)


class FakeRedis:
    """The few Redis commands the pipeline uses, in memory."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.calls = 0

    def get(self, key):
        self.calls += 1
        return self.data.get(key)

    def mget(self, *keys):
        self.calls += 1
        return [self.data.get(k) for k in keys]

    def set(self, key, value, ex=None):
        self.calls += 1
        self.data[key] = str(value)
        if ex is not None:
            self.ttl[key] = ex
        return True

    def incr(self, key):
        return self.incrby(key, 1)

    def incrby(self, key, amount):
        self.calls += 1
        self.data[key] = str(int(self.data.get(key, 0)) + amount)
        return int(self.data[key])

    def expire(self, key, seconds):
        self.ttl[key] = seconds

    def pipeline(self):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, client):
        self._client = client
        self._queued = []

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self._queued.append((name, args, kwargs))
            return self

        return queue

    def execute(self):
        return [getattr(self._client, n)(*a, **k) for n, a, k in self._queued]


class BrokenRedis:
    def __init__(self):
        self.calls = 0

    def __getattr__(self, name):
        def boom(*args, **kwargs):
            self.calls += 1
            raise ConnectionError("redis is down")

        return boom


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(embed_budget, "_client", client)
    monkeypatch.setattr(embed_budget, "_down_until", 0.0)
    monkeypatch.delenv("EMBED_DAILY_BUDGET", raising=False)
    monkeypatch.delenv("EMBED_QUERY_RESERVE", raising=False)
    monkeypatch.setattr(ingestor, "_embed_off", None)
    monkeypatch.setattr(ingestor, "_transient_failures", 0)
    return client


@pytest.fixture
def broken_redis(monkeypatch):
    client = BrokenRedis()
    monkeypatch.setattr(embed_budget, "_client", client)
    return client


def _gemini_mock(**kwargs):
    return MagicMock(model_id=GEMINI_MODEL_ID, **kwargs)


# ── Daily budget ─────────────────────────────────────────────────────────────


class TestEmbedBudget:
    def test_quota_day_follows_pacific_time(self):
        # 07:59 UTC on the 20th is still the 19th in California (UTC-8 in winter).
        now = datetime(2026, 12, 20, 7, 59, tzinfo=UTC)
        assert embed_budget.pacific_day(now) == "2026-12-19"
        assert embed_budget.next_pacific_midnight(now) == datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
        # Summer time: the reset is at 07:00 UTC.
        summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
        assert embed_budget.next_pacific_midnight(summer) == datetime(2026, 7, 2, 7, 0, tzinfo=UTC)

    def test_every_text_counts_and_the_reserve_is_kept_for_questions(self):
        assert embed_budget.used_today() == 0
        embed_budget.record(20)
        embed_budget.record(1)
        assert embed_budget.used_today() == 21
        # 1000 a day, 200 reserved for questions.
        assert embed_budget.backfill_allowance() == 779
        embed_budget.record(900)
        assert embed_budget.backfill_allowance() == 0

    def test_counter_is_keyed_by_the_pacific_day_and_expires(self, fake_redis):
        embed_budget.record(5)
        key = f"togolm:embed:used:{embed_budget.pacific_day()}"
        assert fake_redis.data[key] == "5"
        assert fake_redis.ttl[key] > 86400

    def test_limits_come_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("EMBED_DAILY_BUDGET", "5000")
        monkeypatch.setenv("EMBED_QUERY_RESERVE", "500")
        assert embed_budget.backfill_allowance() == 4500
        monkeypatch.setenv("EMBED_DAILY_BUDGET", "0")  # paid tier: unlimited
        assert embed_budget.backfill_allowance() is None
        monkeypatch.setenv("EMBED_DAILY_BUDGET", "not a number")
        assert embed_budget.daily_budget() == embed_budget.DEFAULT_DAILY_BUDGET

    def test_only_a_per_day_429_is_a_daily_quota_error(self):
        assert embed_budget.is_daily_quota_error(RuntimeError(DAILY_429))
        assert not embed_budget.is_daily_quota_error(RuntimeError(MINUTE_429))
        assert not embed_budget.is_daily_quota_error(RuntimeError("503 UNAVAILABLE per day"))

    def test_exhausted_marker_lasts_until_the_next_pacific_midnight(self, fake_redis):
        assert not embed_budget.is_exhausted()
        assert embed_budget.note_error(RuntimeError(MINUTE_429)) is False
        assert not embed_budget.is_exhausted()
        assert embed_budget.note_error(RuntimeError(DAILY_429)) is True
        until = embed_budget.exhausted_until()
        assert until == pytest.approx(embed_budget.next_pacific_midnight().timestamp())
        assert 0 < fake_redis.ttl["togolm:embed:exhausted_until"] <= 86400 + 3600

    def test_a_marker_from_the_past_is_ignored(self, fake_redis):
        fake_redis.data["togolm:embed:exhausted_until"] = str(time.time() - 10)
        assert not embed_budget.is_exhausted()

    def test_fails_open_without_redis(self, broken_redis):
        embed_budget.record(20)  # must not raise
        assert embed_budget.used_today() is None
        assert embed_budget.backfill_allowance() is None
        assert embed_budget.is_exhausted() is False
        embed_budget.mark_exhausted()  # must not raise
        # After the first failure Redis is left alone for a while.
        assert broken_redis.calls == 1

    def test_local_model_is_not_metered(self):
        assert embed_budget.is_metered(MagicMock(model_id=GEMINI_MODEL_ID))
        assert not embed_budget.is_metered(MagicMock(model_id=LOCAL_MODEL_ID))


class TestGeminiEmbedderAccounting:
    def _embedder(self):
        from rag.indexation import embedder

        gem = embedder.GeminiEmbedder.__new__(embedder.GeminiEmbedder)
        gem._client = MagicMock()
        gem._types = MagicMock()
        return gem

    def test_counts_every_text_of_documents_and_queries(self):
        gem = self._embedder()
        gem._client.models.embed_content.return_value = MagicMock(
            embeddings=[MagicMock(values=[0.1]), MagicMock(values=[0.2])]
        )
        gem.encode(["a", "b"])
        gem._client.models.embed_content.return_value = MagicMock(
            embeddings=[MagicMock(values=[0.3])]
        )
        gem.encode_query("une question")
        assert embed_budget.used_today() == 3

    def test_a_daily_429_marks_the_quota_exhausted_and_is_not_counted(self):
        gem = self._embedder()
        gem._client.models.embed_content.side_effect = RuntimeError(DAILY_429)
        with pytest.raises(RuntimeError):
            gem.encode(["a"])
        assert embed_budget.is_exhausted()
        assert embed_budget.used_today() == 0


# ── Backfill ─────────────────────────────────────────────────────────────────


def _conn(fetchall_results):
    cur = MagicMock()
    cur.__enter__ = lambda s: s
    cur.__exit__ = MagicMock(return_value=False)
    cur.fetchall.side_effect = fetchall_results
    conn = MagicMock()
    conn.cursor.return_value = cur
    return conn, cur


def _run_backfill(canonical, conn, **kwargs):
    with (
        patch.object(backfill, "_canonical_embedder", return_value=canonical),
        patch.object(backfill, "get_conn", return_value=conn) as get_conn,
        patch.object(backfill, "execute_batch"),
    ):
        return backfill.embed_pending(**kwargs), get_conn


class TestBackfillBudget:
    def test_returns_at_once_while_the_daily_quota_is_exhausted(self):
        embed_budget.mark_exhausted()
        canonical = _gemini_mock()
        conn, _ = _conn([])
        result, get_conn = _run_backfill(canonical, conn)
        assert result["stopped"].startswith("daily quota exhausted until ")
        assert result["embedded"] == 0
        get_conn.assert_not_called()  # no database work either
        canonical.encode.assert_not_called()

    def test_stops_when_only_the_question_reserve_is_left(self):
        embed_budget.record(800)  # 1000 - 200 reserved
        canonical = _gemini_mock()
        conn, _ = _conn([])
        result, _ = _run_backfill(canonical, conn)
        assert result["stopped"].startswith("daily budget reached (800 of 1000 used")
        canonical.encode.assert_not_called()

    def test_stops_mid_run_once_the_budget_is_used(self):
        embed_budget.record(795)  # 5 texts left for background work
        canonical = _gemini_mock()

        def encode(texts):
            embed_budget.record(len(texts))  # what GeminiEmbedder does
            return [[0.1]] * len(texts)

        canonical.encode.side_effect = encode
        rows = [(f"c{i}", f"texte {i}", None) for i in range(5)]
        conn, cur = _conn([[("d1", 30)], rows])
        result, _ = _run_backfill(canonical, conn)
        assert result["embedded"] == 5
        assert result["stopped"].startswith("daily budget reached")
        # Only 5 chunks were asked for, not a full batch of 20.
        assert cur.execute.call_args_list[1].args[1] == ("d1", 5)
        assert embed_budget.used_today() == 800

    def test_a_daily_429_ends_the_run_and_sets_the_marker(self):
        canonical = _gemini_mock()
        canonical.encode.side_effect = RuntimeError(DAILY_429)
        conn, _ = _conn([[("d1", 1)], [("c1", "a", None)]])
        result, _ = _run_backfill(canonical, conn)
        assert result["stopped"].startswith("daily quota exhausted until ")
        conn.rollback.assert_called_once()
        assert embed_budget.is_exhausted()
        # The next run does not touch the API.
        result, get_conn = _run_backfill(canonical, conn)
        assert canonical.encode.call_count == 1
        get_conn.assert_not_called()

    def test_a_per_minute_429_does_not_set_the_marker(self):
        canonical = _gemini_mock()
        canonical.encode.side_effect = RuntimeError(MINUTE_429)
        conn, _ = _conn([[("d1", 1)], [("c1", "a", None)]])
        result, _ = _run_backfill(canonical, conn)
        assert result["stopped"].startswith("embedding error")
        assert not embed_budget.is_exhausted()

    def test_unlimited_budget_does_not_stop_the_run(self, monkeypatch):
        monkeypatch.setenv("EMBED_DAILY_BUDGET", "0")
        embed_budget.record(50_000)
        canonical = _gemini_mock()
        canonical.encode.return_value = [[0.1]]
        conn, _ = _conn([[("d1", 1)], [("c1", "a", None)], [], []])
        result, _ = _run_backfill(canonical, conn)
        assert result == {
            "model": GEMINI_MODEL_ID,
            "embedded": 1,
            "tagged": 0,
            "stopped": "done",
            "by_kind": {"missing": 1, "legacy": 0, "stale": 0},
        }

    def test_works_as_before_without_redis(self, broken_redis):
        canonical = _gemini_mock()
        canonical.encode.return_value = [[0.1]]
        conn, _ = _conn([[("d1", 1)], [("c1", "a", None)], [], []])
        result, _ = _run_backfill(canonical, conn)
        assert result["stopped"] == "done"
        assert result["embedded"] == 1

    def test_local_model_ignores_the_budget(self):
        embed_budget.mark_exhausted()
        embed_budget.record(5000)
        canonical = MagicMock(model_id=LOCAL_MODEL_ID)
        canonical.encode.return_value = [[0.1]]
        conn, _ = _conn([[("d1", 1)], [("c1", "a", None)], [], []])
        result, _ = _run_backfill(canonical, conn)
        assert result["embedded"] == 1


class TestBackfillOrder:
    def test_plan_caps_large_documents(self):
        cur = MagicMock()
        cur.fetchall.return_value = [("small", 3), ("edge", 40), ("giant", 15_488)]
        plan = backfill._plan_missing(cur)
        assert plan == [["small", 3], ["edge", 40], ["giant", backfill.LARGE_DOC_CHUNKS_PER_RUN]]
        assert cur.execute.call_args.args[1] == (
            backfill.SMALL_DOC_PENDING,
            backfill.PLAN_DOCUMENTS,
        )

    def test_plan_serves_small_documents_first_newest_first_and_active_only(self):
        sql = " ".join(backfill._PLAN_SQL.split())
        assert "WHERE d.status = 'active'" in sql
        assert "ORDER BY (p.n > %s), d.collected_at DESC NULLS LAST" in sql

    def test_queries_can_use_the_partial_pending_index(self):
        # chunks_embedding_pending_idx is ON chunks (document_id) WHERE embedding_model IS NULL
        assert "WHERE embedding_model IS NULL" in " ".join(backfill._PLAN_SQL.split())
        missing = " ".join(backfill._MISSING_SQL.split())
        assert "document_id = %s AND embedding IS NULL AND embedding_model IS NULL" in missing
        assert "ORDER BY chunk_index" in missing  # a large document starts from its beginning

    def test_batch_is_filled_across_documents_in_plan_order(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [
            [("a1", "t", None), ("a2", "t", None)],  # small doc: 2 chunks
            [(f"b{i}", "t", None) for i in range(18)],  # large doc: rest of the batch
        ]
        plan = [["a", 2], ["b", 40]]
        rows = backfill._next_missing_rows(cur, plan, 20)
        assert [r[0] for r in rows] == ["a1", "a2"] + [f"b{i}" for i in range(18)]
        assert [c.args[1] for c in cur.execute.call_args_list] == [("a", 2), ("b", 18)]
        assert plan == [["b", 22]]  # 22 chunks of its 40 left for this run

    def test_large_document_leaves_the_plan_after_its_share(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [
            [(f"b{i}", "t", None) for i in range(20)],
            [(f"b{i}", "t", None) for i in range(20, 40)],
            [("c1", "t", None)],
        ]
        plan = [["b", 40], ["c", 1]]
        assert len(backfill._next_missing_rows(cur, plan, 20)) == 20
        assert len(backfill._next_missing_rows(cur, plan, 20)) == 20
        assert plan == [["c", 1]]  # capped at 40 although it has thousands pending
        assert [r[0] for r in backfill._next_missing_rows(cur, plan, 20)] == ["c1"]
        assert plan == []

    def test_document_with_nothing_left_is_dropped_from_the_plan(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [[], [("b1", "t", None)]]
        plan = [["a", 5], ["b", 1]]
        assert backfill._next_missing_rows(cur, plan, 20) == [("b1", "t", None)]
        assert plan == []


# ── Ingestion guards ─────────────────────────────────────────────────────────

FRENCH = (
    "Le ministère de l'Économie et des Finances informe les contribuables que la date "
    "limite de dépôt des déclarations est fixée au 31 mars. Les pièces à fournir sont "
    "précisées à l'article 12 du Code général des impôts. "
)
EWE = (
    "Wodzi amegbetɔwo katã ablɔɖeviwoe eye wosɔ le bubu kple gomenɔamesi me. Susu kple "
    "dzitsinya li na wo eye wòle be woawɔ nu ɖe wo nɔewo ŋu le nɔviwɔwɔ ƒe gbɔgbɔ me. "
    "Ame sia ame kpɔ mɔ anɔ agbe, ablɔɖe kple dedienɔnɔ me. Ɣeyiɣi la ɖo, ʋu la gbɔna. "
)
KABIYE = (
    "Palʊlʊʊ ɛyaa nɛ pa-tɩ yɔɔ wɛʊ nɛ pɛwɛɛ kɩmaŋ wala nɛ ñamtʊ pɛ-taa. Pɛwɛnɩ lɩmaɣza "
    "nɛ laŋɩyɛ nɛ pɩwɛɛ se pacaɣ ɖama koobiya ɛsɩndaa. Ɛyʊ tɩŋa wɛnɩ waɖɛ se ɛwɛɛ ɛ-tɩ "
    "yɔɔ. Kpɛ́lɛ́kʊ̀ sʊ́ʊ́ tɔ́m ñɩ́ŋgʊ̀ kɛ́ ɖɔ̀ɖɔ́. "
)
RUSSIAN = (
    "Купить диплом о высшем образовании недорого с доставкой по всей России. Лучшие "
    "онлайн казино с бонусами за регистрацию, переходите по ссылке прямо сейчас. "
)


class TestGuards:
    def test_french_ewe_and_kabiye_are_latin_script(self):
        for text in (FRENCH, EWE, KABIYE):
            assert guards.non_latin_ratio(text * 3) == 0.0
            assert guards.rejection_reason(text * 3, "https://example.tg/page") is None

    def test_cyrillic_page_is_rejected(self):
        assert guards.non_latin_ratio(RUSSIAN * 3) > 0.95
        assert guards.rejection_reason(RUSSIAN * 3, "https://example.tg/course") == "non_latin"

    def test_other_scripts_count_as_non_latin(self):
        for sample in (
            "这是一个关于多哥的页面内容",
            "هذه صفحة عن جمهورية توغو",
            "Αυτή είναι μια σελίδα",
        ):
            assert guards.non_latin_ratio(sample * 10) > 0.95

    def test_french_page_buried_under_russian_comments_is_rejected(self):
        text = FRENCH + RUSSIAN * 20
        assert guards.rejection_reason(text, "https://example.tg/course") == "non_latin"

    def test_a_few_foreign_words_do_not_reject_a_page(self):
        # A press article quoting a name in another script stays well below 15%.
        text = FRENCH * 10 + "Москва 北京 "
        assert guards.non_latin_ratio(text) < 0.05
        assert guards.rejection_reason(text, "https://example.tg/article") is None

    def test_long_texts_are_sampled_evenly(self):
        # The spam sits at the end of the page: reading only its head would miss it.
        text = FRENCH * 200 + RUSSIAN * 4000
        assert len(text) > 500_000
        assert guards.non_latin_ratio(text) > 0.8

    def test_numbers_only_text_has_no_ratio(self):
        assert guards.non_latin_ratio("12 345 678 " * 50) == 0.0

    def test_oversized_web_page_is_rejected_but_not_a_pdf(self):
        text = "mot " * (guards.MAX_HTML_WORDS + 1)
        assert guards.rejection_reason(text, "https://example.tg/course/1") == "oversized_page"
        assert guards.rejection_reason(text, "https://example.tg/doc/budget.PDF") is None
        assert guards.rejection_reason(text, "https://example.tg/dl/budget.pdf?v=2") is None
        assert guards.rejection_reason(text, None) is None  # local document
        under = "mot " * guards.MAX_HTML_WORDS
        assert guards.rejection_reason(under, "https://example.tg/course/1") is None

    def test_word_limit_is_configurable(self, monkeypatch):
        monkeypatch.setattr(guards, "MAX_HTML_WORDS", 10)
        assert guards.rejection_reason("mot " * 11, "https://example.tg/a") == "oversized_page"

    def test_default_thresholds(self):
        assert guards.MAX_NON_LATIN_RATIO == 0.15
        assert guards.MAX_HTML_WORDS == 60000
        assert guards.MAX_NUMERIC_TOKEN_RATIO == 0.5
        assert ingestor.MAX_HTML_WORDS == guards.MAX_HTML_WORDS

    def test_numeric_chunks_are_detected(self):
        assert guards.is_mostly_numeric("1 250 3 400 12,5% 2024 (45) 18.7 Total 99 - 7/8")
        assert not guards.is_mostly_numeric("Le budget 2025 s'élève à 2 400 milliards de FCFA.")
        assert not guards.is_mostly_numeric("Article 12 du décret n° 2024-015/PR du 3 mai")
        assert not guards.is_mostly_numeric("")


# ── Ingestor ─────────────────────────────────────────────────────────────────


class FakeCursor:
    """Records SQL and answers SELECTs from a small scripted state."""

    def __init__(self, existing=None, chunk_count=0, vectors=None):
        self.existing = existing  # (id, unchanged, hash stored) or None
        self.chunk_count = chunk_count
        self.vectors = vectors or []  # [(md5, embedding, model)]
        self.executed: list[tuple[str, tuple]] = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        self.executed.append((text, params))
        if text.startswith("SELECT id, COALESCE(content_hash"):
            self._result = [self.existing] if self.existing else []
        elif text.startswith("SELECT COUNT(*) FROM chunks"):
            self._result = [(self.chunk_count,)]
        elif text.startswith("SELECT md5(content)"):
            self._result = list(self.vectors)
        elif "RETURNING id" in text:
            self._result = [("doc-1",)]
        else:
            self._result = []

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result or [])

    def statements(self, prefix):
        return [(s, p) for s, p in self.executed if s.startswith(prefix)]


def _write_jsonl(tmp_path, docs):
    path = tmp_path / "source.jsonl"
    path.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in docs), encoding="utf-8")
    return path


def _doc(text, url="https://example.tg/page"):
    return {"source": "example.tg", "url": url, "title": "Titre de la page", "raw_content": text}


def _ingest(tmp_path, docs, cur, embed=False):
    conn = MagicMock()
    conn.cursor.return_value = cur
    stats: dict = {}
    counts = ingestor.process_file(
        _write_jsonl(tmp_path, docs), embed=embed, conn=conn, stats=stats
    )
    return counts, stats


LONG_TEXT = " ".join(f"mot{i}" for i in range(150))  # 3 chunks of 60 words


class TestContentHash:
    def test_matches_postgres_md5(self):
        # md5('ɖɛ é') in PostgreSQL (UTF-8 database).
        assert ingestor.content_hash("ɖɛ é") == "334c0021c3ed893a33f1268d58d88e50"
        assert ingestor.chunk_hash("abc") == hashlib.md5(b"abc").hexdigest()

    def test_existing_state_compares_hashes_in_sql(self):
        cur = MagicMock()
        cur.fetchone.return_value = ("doc-1", True, False)
        assert ingestor.fetch_existing_state(cur, "https://a.tg/x", "h") == ("doc-1", True, False)
        sql, params = cur.execute.call_args.args
        # Rows without a stored hash are hashed on the spot: no bulk backfill needed.
        assert "COALESCE(content_hash, md5(clean_content)) = %s" in " ".join(sql.split())
        assert params == ("h", "https://a.tg/x")

    def test_existing_state_handles_unknown_url_and_null_content(self):
        cur = MagicMock()
        assert ingestor.fetch_existing_state(cur, "", "h") is None
        cur.fetchone.return_value = None
        assert ingestor.fetch_existing_state(cur, "https://a.tg/x", "h") is None
        cur.fetchone.return_value = ("doc-1", None, False)  # stored content is NULL
        assert ingestor.fetch_existing_state(cur, "https://a.tg/x", "h") == ("doc-1", False, False)

    def test_upsert_stores_the_hash(self):
        cur = MagicMock()
        cur.fetchone.return_value = ("doc-1",)
        ingestor.upsert_document(cur, {"url": "https://a.tg/x", "clean_content": "contenu"})
        sql, params = cur.execute.call_args.args
        assert "content_hash = EXCLUDED.content_hash" in " ".join(sql.split())
        assert params["content_hash"] == hashlib.md5(b"contenu").hexdigest()


class TestProcessFile:
    def test_unchanged_content_never_deletes_chunks(self, tmp_path):
        # Some chunks of this document have no vector yet: still nothing to redo.
        cur = FakeCursor(existing=("doc-1", True, True), chunk_count=3)
        with patch.object(ingestor, "embed_batch") as embed_batch:
            counts, _ = _ingest(tmp_path, [_doc(LONG_TEXT)], cur, embed=True)
        assert counts == (1, 0, 0, 1)
        assert cur.statements("DELETE") == []
        assert cur.statements("INSERT") == []
        embed_batch.assert_not_called()
        # No look at the embeddings at all.
        assert not any("embedding IS NULL" in s for s, _ in cur.executed)

    def test_unchanged_content_gets_its_missing_hash(self, tmp_path):
        cur = FakeCursor(existing=("doc-1", True, False), chunk_count=3)
        _ingest(tmp_path, [_doc(LONG_TEXT)], cur)
        updates = cur.statements("UPDATE documents SET content_hash")
        assert len(updates) == 1
        assert updates[0][1] == (ingestor.content_hash(LONG_TEXT), "doc-1")
        assert cur.statements("DELETE") == []

    def test_unchanged_content_without_chunks_is_indexed(self, tmp_path):
        cur = FakeCursor(existing=("doc-1", True, True), chunk_count=0)
        counts, _ = _ingest(tmp_path, [_doc(LONG_TEXT)], cur)
        assert counts == (1, 1, 0, 0)
        assert len(cur.statements("INSERT INTO chunks")) == 3

    def test_changed_content_reuses_vectors_of_identical_chunks(self, tmp_path):
        chunks = [
            c.text
            for c in ingestor.chunk_by_words(
                LONG_TEXT, "", ingestor.CHUNK_SIZE, ingestor.CHUNK_OVERLAP
            )
        ]
        assert len(chunks) == 3
        kept_vector = [0.25] * 4
        vectors = [
            (ingestor.chunk_hash(chunks[0]), kept_vector, GEMINI_MODEL_ID),
            (ingestor.chunk_hash("texte disparu de la page"), [0.9] * 4, GEMINI_MODEL_ID),
        ]
        cur = FakeCursor(existing=("doc-1", False, True), chunk_count=3, vectors=vectors)
        new_vectors = [[0.5] * 4, [0.6] * 4]
        with patch.object(
            ingestor, "embed_batch", return_value=(new_vectors, GEMINI_MODEL_ID)
        ) as embed_batch:
            counts, stats = _ingest(tmp_path, [_doc(LONG_TEXT)], cur, embed=True)

        assert counts == (1, 1, 0, 0)
        # Only the text that had no vector is sent to the embedding API.
        embed_batch.assert_called_once_with(chunks[1:])
        inserts = cur.statements("INSERT INTO chunks")
        assert [p[2] for _, p in inserts] == chunks
        assert [p[4] for _, p in inserts] == [kept_vector, *new_vectors]
        assert [p[5] for _, p in inserts] == [GEMINI_MODEL_ID] * 3
        assert stats["vectors_reused"] == 1
        assert stats["chunks_pending"] == 0
        # The old vectors are read before the chunks are deleted.
        order = [s.split(" ")[0] + " " + s.split(" ")[1] for s, _ in cur.executed]
        assert order.index("SELECT md5(content),") < order.index("DELETE FROM")

    def test_changed_content_without_embedding_leaves_only_new_text_pending(self, tmp_path):
        chunks = [
            c.text
            for c in ingestor.chunk_by_words(
                LONG_TEXT, "", ingestor.CHUNK_SIZE, ingestor.CHUNK_OVERLAP
            )
        ]
        vectors = [(ingestor.chunk_hash(chunks[2]), [0.1] * 4, GEMINI_MODEL_ID)]
        cur = FakeCursor(existing=("doc-1", False, True), chunk_count=3, vectors=vectors)
        _, stats = _ingest(tmp_path, [_doc(LONG_TEXT)], cur, embed=False)
        inserts = cur.statements("INSERT INTO chunks")
        assert [p[4] for _, p in inserts] == [None, None, [0.1] * 4]
        assert [p[5] for _, p in inserts] == [None, None, GEMINI_MODEL_ID]
        assert stats == {
            "rejected": {},
            "chunks_dropped_numeric": 0,
            "vectors_reused": 1,
            "chunks_pending": 2,
        }

    def test_spam_and_oversized_pages_are_not_stored(self, tmp_path):
        docs = [
            _doc(RUSSIAN * 5, url="https://example.tg/course/1"),
            _doc("mot " * (guards.MAX_HTML_WORDS + 1), url="https://example.tg/course/2"),
            _doc(EWE * 3, url="https://example.tg/ewe"),
        ]
        cur = FakeCursor()
        counts, stats = _ingest(tmp_path, docs, cur)
        assert counts == (3, 1, 2, 0)  # total, inserted, skipped, unchanged
        assert stats["rejected"] == {"non_latin": 1, "oversized_page": 1}
        upserts = cur.statements("INSERT INTO documents")
        assert [p["url"] for _, p in upserts] == ["https://example.tg/ewe"]

    def test_numeric_chunks_are_dropped(self, tmp_path):
        table = " ".join(str(i) for i in range(1000, 1060))  # one chunk of numbers
        words = " ".join(f"mot{i}" for i in range(60))
        cur = FakeCursor()
        _, stats = _ingest(tmp_path, [_doc(f"{words} {table}")], cur)
        inserts = cur.statements("INSERT INTO chunks")
        assert all(not guards.is_mostly_numeric(p[2]) for _, p in inserts)
        assert [p[1] for _, p in inserts] == list(range(len(inserts)))  # contiguous indexes
        assert stats["chunks_dropped_numeric"] >= 1

    def test_document_made_of_numbers_only_is_not_stored(self, tmp_path):
        table = " ".join(str(i) for i in range(1000, 1100))
        cur = FakeCursor()
        counts, stats = _ingest(tmp_path, [_doc(table)], cur)
        assert counts == (1, 0, 1, 0)
        assert stats["rejected"] == {"numeric_only": 1}
        assert cur.statements("INSERT") == []


class TestUpsertChunks:
    def test_reads_previous_vectors_itself_when_not_given(self):
        # rag.indexation.split_issues calls it this way.
        cur = FakeCursor(vectors=[(ingestor.chunk_hash("a b"), [0.3], GEMINI_MODEL_ID)])
        reused = ingestor.upsert_chunks(cur, "doc-1", ["a b", "c d"], [None, None])
        assert reused == 1
        inserts = cur.statements("INSERT INTO chunks")
        assert [(p[4], p[5]) for _, p in inserts] == [([0.3], GEMINI_MODEL_ID), (None, None)]

    def test_a_fresh_embedding_wins_over_a_previous_one(self):
        reuse = {ingestor.chunk_hash("a b"): ([0.3], "old-model")}
        cur = FakeCursor()
        ingestor.upsert_chunks(cur, "doc-1", ["a b"], [[0.7]], GEMINI_MODEL_ID, reuse)
        (_, params) = cur.statements("INSERT INTO chunks")[0]
        assert (params[4], params[5]) == ([0.7], GEMINI_MODEL_ID)


class TestEmbedBatchNoWaiting:
    def test_quota_error_switches_embedding_off_for_the_run_without_sleeping(self):
        failing = _gemini_mock()
        failing.encode.side_effect = RuntimeError(MINUTE_429)
        with patch.object(ingestor, "_embedder", failing), patch.object(time, "sleep") as sleep:
            assert ingestor.embed_batch(["a"]) == (None, GEMINI_MODEL_ID)
            assert ingestor.embed_batch(["b"]) == (None, GEMINI_MODEL_ID)
            assert ingestor.embed_batch(["c"]) == (None, GEMINI_MODEL_ID)
        sleep.assert_not_called()
        assert failing.encode.call_count == 1  # no further attempt in this run
        assert ingestor._embed_off

    def test_no_api_call_while_the_daily_quota_is_exhausted(self):
        embed_budget.mark_exhausted()
        embedder = _gemini_mock()
        with patch.object(ingestor, "_embedder", embedder):
            assert ingestor.embed_batch(["a"]) == (None, GEMINI_MODEL_ID)
        embedder.encode.assert_not_called()

    def test_ingest_leaves_the_question_reserve_alone(self):
        embed_budget.record(795)  # 5 left for background work, the batch needs 20
        embedder = _gemini_mock()
        with patch.object(ingestor, "_embedder", embedder):
            vectors, _ = ingestor.embed_batch(["t"] * 20)
        assert vectors is None
        embedder.encode.assert_not_called()

    def test_transient_errors_give_up_after_a_few_documents(self):
        failing = _gemini_mock()
        failing.encode.side_effect = RuntimeError("503 UNAVAILABLE")
        with patch.object(ingestor, "_embedder", failing), patch.object(time, "sleep") as sleep:
            for _ in range(5):
                assert ingestor.embed_batch(["a"])[0] is None
        sleep.assert_not_called()
        assert failing.encode.call_count == ingestor.MAX_TRANSIENT_FAILURES

    def test_other_errors_still_raise(self):
        failing = _gemini_mock()
        failing.encode.side_effect = ValueError("bad input")
        with patch.object(ingestor, "_embedder", failing), pytest.raises(ValueError):
            ingestor.embed_batch(["a"])

    def test_embeds_normally_without_redis(self, broken_redis):
        embedder = _gemini_mock()
        embedder.encode.return_value = [[0.1]]
        with patch.object(ingestor, "_embedder", embedder):
            assert ingestor.embed_batch(["a"]) == ([[0.1]], GEMINI_MODEL_ID)


class TestIngestorExitCode:
    def _run(self, tmp_path, monkeypatch, process_file):
        path = tmp_path / "a.jsonl"
        path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["ingestor", str(path), "--no-embed"])
        with (
            patch.object(ingestor, "get_connection", return_value=MagicMock()),
            patch.object(ingestor, "process_file", process_file),
        ):
            ingestor.main()

    def test_exits_non_zero_when_a_file_failed(self, tmp_path, monkeypatch, capsys):
        with pytest.raises(SystemExit) as exit_info:
            self._run(tmp_path, monkeypatch, MagicMock(side_effect=RuntimeError("boom")))
        assert exit_info.value.code == 1
        assert "Failed files (1): a.jsonl" in capsys.readouterr().out

    def test_exits_zero_when_every_file_succeeded(self, tmp_path, monkeypatch, capsys):
        self._run(tmp_path, monkeypatch, MagicMock(return_value=(3, 2, 1, 0)))
        assert "Summary: 2/3 documents ingested" in capsys.readouterr().out


# ── Query embedding ──────────────────────────────────────────────────────────

QUESTION = "Comment obtenir un passeport au Togo ?"


def _query_embedder(model_id=GEMINI_MODEL_ID):
    embedder = MagicMock(model_id=model_id)
    embedder.encode_query.return_value = [0.1, 0.2, 0.3]
    return embedder


class TestQueryEmbeddingCache:
    def test_second_identical_question_is_served_from_the_cache(self, fake_redis):
        embedder = _query_embedder()
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]
        # Case and spacing do not make a different question.
        assert search.embed_query("  comment obtenir un PASSEPORT au Togo ? ", embedder) == [
            0.1,
            0.2,
            0.3,
        ]
        assert embedder.encode_query.call_count == 1
        key = next(k for k in fake_redis.data if k.startswith("togolm:qvec:"))
        assert fake_redis.ttl[key] == 30 * 86400
        assert "passeport" not in key.lower()  # the key is a hash, not the question

    def test_cache_is_per_embedding_model(self):
        search.embed_query(QUESTION, _query_embedder(GEMINI_MODEL_ID))
        other = _query_embedder(LOCAL_MODEL_ID)
        other.encode_query.return_value = [0.9]
        assert search.embed_query(QUESTION, other) == [0.9]
        other.encode_query.assert_called_once()

    def test_cached_question_is_answered_even_when_the_quota_is_exhausted(self):
        embedder = _query_embedder()
        search.embed_query(QUESTION, embedder)
        embed_budget.mark_exhausted()
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]
        assert embedder.encode_query.call_count == 1

    def test_works_without_redis(self, broken_redis):
        embedder = _query_embedder()
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]
        assert embedder.encode_query.call_count == 2  # no cache, but no failure either

    def test_corrupt_cache_entry_is_ignored(self, fake_redis):
        embedder = _query_embedder()
        key = search._query_cache_key(QUESTION, GEMINI_MODEL_ID)
        fake_redis.data[key] = "not json"
        assert search.embed_query(QUESTION, embedder) == [0.1, 0.2, 0.3]

    def test_embedder_without_a_model_id_is_not_cached(self, fake_redis):
        embedder = MagicMock()  # what older tests patch in: model_id is not a string
        embedder.encode_query.return_value = [0.1]
        search.embed_query(QUESTION, embedder)
        search.embed_query(QUESTION, embedder)
        assert embedder.encode_query.call_count == 2
        assert not any(k.startswith("togolm:qvec:") for k in fake_redis.data)


class TestVectorFallback:
    def test_no_api_call_while_the_daily_quota_is_exhausted(self, caplog):
        embed_budget.mark_exhausted()
        embedder = _query_embedder()
        with caplog.at_level(logging.WARNING, logger="togolm.retrieval"):
            assert search.embed_query(QUESTION, embedder) is None
        embedder.encode_query.assert_not_called()
        messages = [r.getMessage() for r in caplog.records if r.name == "togolm.retrieval"]
        assert messages == ["Retrieval fell back to full-text only (quota_exhausted)"]

    def test_failure_is_logged_once_and_counted_without_the_question(self, caplog):
        embedder = _query_embedder()
        embedder.encode_query.side_effect = RuntimeError(DAILY_429)
        with caplog.at_level(logging.WARNING, logger="togolm.retrieval"):
            assert search.embed_query(QUESTION, embedder) is None
        records = [r for r in caplog.records if r.name == "togolm.retrieval"]
        assert len(records) == 1
        assert "passeport" not in records[0].getMessage().lower()
        assert embed_budget.is_exhausted()  # the next question skips the API
        state = health.snapshot()
        assert state["vector_fallbacks_today"] == 1
        assert state["last_vector_fallback_reason"] == "quota_exhausted"
        assert state["last_vector_fallback"] is not None

    def test_retrieve_falls_back_to_full_text_and_counts_it(self):
        embedder = _query_embedder()
        embedder.encode_query.side_effect = RuntimeError("503 UNAVAILABLE")
        cur = MagicMock()
        cur.__enter__ = lambda s: s
        cur.__exit__ = MagicMock(return_value=False)
        cur.fetchone.return_value = (True,)
        conn = MagicMock()
        conn.cursor.return_value = cur
        with (
            patch.object(search, "_get_embedder", return_value=embedder),
            patch.object(search, "get_conn", return_value=conn),
            patch.object(search, "_fulltext_chunk_search", return_value=[]) as fulltext,
            patch.object(search, "expand_with_neighbors", side_effect=lambda cur, chunks: chunks),
        ):
            assert search.retrieve(QUESTION) == []
        fulltext.assert_called_once()
        assert fulltext.call_args.args[2] is None  # no query vector
        state = health.snapshot()
        assert state["vector_fallbacks_today"] == 1
        assert state["last_vector_fallback_reason"] == "embedding_error"
        assert state["status"] == "degraded"


# ── Health snapshot ──────────────────────────────────────────────────────────


@pytest.fixture
def pending(monkeypatch):
    monkeypatch.setattr(backfill, "pending_estimate", lambda: 62_799)


class TestRetrievalHealth:
    def test_unknown_before_any_question(self, pending):
        state = health.snapshot()
        assert state["status"] == "unknown"
        assert state["embed_used_today"] == 0
        assert state["embed_daily_budget"] == 1000
        assert state["embed_query_reserve"] == 200
        assert state["exhausted_until"] is None
        assert state["last_vector_fallback"] is None
        assert state["vector_fallbacks_today"] == 0
        assert state["pending_chunks"] == 62_799

    def test_ok_after_a_question_was_embedded(self, pending):
        embed_budget.record(321)
        search.embed_query(QUESTION, _query_embedder())
        state = health.snapshot()
        assert state["status"] == "ok"
        assert state["embed_used_today"] == 321
        assert state["last_vector_ok"] is not None

    def test_degraded_while_the_quota_is_exhausted(self, pending):
        search.embed_query(QUESTION, _query_embedder())
        embed_budget.mark_exhausted()
        state = health.snapshot()
        assert state["status"] == "degraded"
        assert state["exhausted_until"].endswith("+00:00")

    def test_degraded_after_a_fallback_then_ok_again(self, pending, fake_redis):
        health.record_vector_fallback("embedding_error", RuntimeError("503"))
        assert health.snapshot()["status"] == "degraded"
        fake_redis.data["togolm:retrieval:last_vector_ok"] = str(time.time() + 1)
        state = health.snapshot()
        assert state["status"] == "ok"
        assert state["vector_fallbacks_today"] == 1  # still counted for the day

    def test_pending_count_is_cached(self, monkeypatch, fake_redis):
        estimate = MagicMock(return_value=42)
        monkeypatch.setattr(backfill, "pending_estimate", estimate)
        assert health.snapshot()["pending_chunks"] == 42
        assert health.snapshot()["pending_chunks"] == 42
        estimate.assert_called_once()
        assert fake_redis.ttl["togolm:embed:pending_chunks"] == 300

    def test_unknown_without_redis_and_without_database(self, broken_redis, monkeypatch):
        monkeypatch.setattr(backfill, "pending_estimate", MagicMock(side_effect=OSError("no db")))
        state = health.snapshot()
        assert state["status"] == "unknown"
        assert state["embed_used_today"] is None
        assert state["vector_fallbacks_today"] is None
        assert state["pending_chunks"] is None
        assert state["embed_daily_budget"] == 1000

    def test_never_raises(self, monkeypatch):
        monkeypatch.setattr(embed_budget, "pacific_day", MagicMock(side_effect=RuntimeError("x")))
        assert health.snapshot() == {"status": "unknown", "error": "RuntimeError"}

    def test_survives_garbage_in_redis(self, pending, fake_redis):
        day = embed_budget.pacific_day()
        fake_redis.data.update(
            {
                "togolm:retrieval:last_vector_ok": "abc",
                "togolm:retrieval:last_vector_fallback": "def",
                f"togolm:retrieval:vector_fallbacks:{day}": "ghi",
                f"togolm:embed:used:{day}": "jkl",
                "togolm:embed:exhausted_until": "mno",
                "togolm:embed:pending_chunks": "pqr",
            }
        )
        assert health.snapshot()["status"] in ("ok", "degraded", "unknown")
