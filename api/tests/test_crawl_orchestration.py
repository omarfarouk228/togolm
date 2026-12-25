"""Crawl orchestration: spider locks, per-spider ingestion, ingestion markers,
beat schedule (corpus.tasks, corpus.celery_app)."""

import logging
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import redis

from corpus import tasks
from corpus.celery_app import app


class FakeRedis:
    """The few Redis commands the locks use, in memory."""

    def __init__(self):
        self.data = {}
        self.ttl = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        self.ttl[key] = ex
        return True

    def eval(self, _script, _numkeys, key, token):
        if self.data.get(key) == token:
            del self.data[key]
            return 1
        return 0

    def hset(self, *_args):
        return 1


class DownRedis:
    def set(self, *_args, **_kwargs):
        raise redis.ConnectionError("connection refused")

    eval = hset = set


@pytest.fixture
def fake_redis():
    client = FakeRedis()
    with patch.object(tasks, "_redis", return_value=client):
        yield client


@pytest.fixture
def datasets(tmp_path):
    with patch.object(tasks, "DATASETS_DIR", tmp_path):
        yield tmp_path


def _completed(returncode=0):
    return SimpleNamespace(returncode=returncode)


# ── Spider lock ──────────────────────────────────────────────────────────────


class TestSpiderLock:
    def test_spider_already_running_is_skipped_and_reported(self, fake_redis, datasets):
        fake_redis.data[tasks.SPIDER_LOCK_KEY.format("togofirst")] = "someone-else"
        with patch.object(tasks.subprocess, "run") as run:
            result = tasks.run_spider.run("togofirst")
        run.assert_not_called()
        assert result == {
            "spider": "togofirst",
            "success": False,
            "skipped": True,
            "reason": "already running",
        }
        # The other run's lock is left alone.
        assert fake_redis.data[tasks.SPIDER_LOCK_KEY.format("togofirst")] == "someone-else"

    def test_lock_is_held_during_the_crawl_and_released_after(self, fake_redis, datasets):
        key = tasks.SPIDER_LOCK_KEY.format("otr")
        held = []

        def crawl(*_args, **_kwargs):
            held.append(key in fake_redis.data)
            return _completed()

        with patch.object(tasks.subprocess, "run", side_effect=crawl):
            result = tasks.run_spider.run("otr")
        assert held == [True]
        assert key not in fake_redis.data
        assert result["success"] is True

    def test_lock_is_released_when_the_crawl_raises(self, fake_redis, datasets):
        with (
            patch.object(tasks.subprocess, "run", side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            tasks.run_spider.run("otr")
        assert fake_redis.data == {}

    def test_lock_outlives_the_hard_kill_time(self, fake_redis, datasets):
        ttls = {}

        def crawl(cmd, **_kwargs):
            ttls[cmd[4]] = fake_redis.ttl[tasks.SPIDER_LOCK_KEY.format(cmd[4])]
            return _completed()

        with patch.object(tasks.subprocess, "run", side_effect=crawl):
            tasks.run_spider.run("otr")
            tasks.run_spider.run("togofirst")
        assert ttls["otr"] > tasks.SPIDER_TIMEOUT_S
        assert ttls["togofirst"] > tasks.NEWS_SPIDER_TIMEOUT_S

    def test_expired_lock_taken_by_another_run_is_not_released(self, fake_redis, datasets):
        key = tasks.SPIDER_LOCK_KEY.format("otr")

        def crawl(*_args, **_kwargs):
            fake_redis.data[key] = "next-run"  # our TTL expired, someone took over
            return _completed()

        with patch.object(tasks.subprocess, "run", side_effect=crawl):
            tasks.run_spider.run("otr")
        assert fake_redis.data[key] == "next-run"

    def test_runs_without_lock_when_redis_is_unreachable(self, datasets):
        with (
            patch.object(tasks, "_redis", return_value=DownRedis()),
            patch.object(tasks.subprocess, "run", return_value=_completed()) as run,
        ):
            result = tasks.run_spider.run("otr")
        run.assert_called_once()
        assert result["success"] is True
        assert "skipped" not in result


# ── Spider budgets ───────────────────────────────────────────────────────────


class TestSpiderBudgets:
    def test_news_spiders_run_incrementally_with_a_short_budget(self, fake_redis, datasets):
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            tasks.run_spider.run("letogolais")
        cmd = run.call_args.args[0]
        assert "SKIP_KNOWN_URLS=1" in cmd
        assert f"CLOSESPIDER_TIMEOUT={tasks.NEWS_CLOSESPIDER_TIMEOUT_S}" in cmd
        assert run.call_args.kwargs["timeout"] == tasks.NEWS_SPIDER_TIMEOUT_S
        assert tasks.NEWS_CLOSESPIDER_TIMEOUT_S < tasks.NEWS_SPIDER_TIMEOUT_S <= 900

    def test_weekly_spiders_keep_the_long_budget_and_a_full_crawl(self, fake_redis, datasets):
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            tasks.run_spider.run("legal_pdf")
        cmd = run.call_args.args[0]
        assert not any("SKIP_KNOWN_URLS" in c or "CLOSESPIDER_TIMEOUT" in c for c in cmd)
        assert run.call_args.kwargs["timeout"] == tasks.SPIDER_TIMEOUT_S

    def test_task_time_limits_cover_the_worst_case(self):
        for task, spiders in (
            (tasks.run_all_spiders, tasks.WEEKLY_SPIDERS),
            (tasks.run_news_spiders, tasks.NEWS_SPIDERS),
        ):
            worst = sum(tasks.spider_timeout(s) + tasks.INGEST_FILE_TIMEOUT_S for s in spiders)
            assert task.time_limit > worst + tasks.INGEST_SWEEP_BUDGET_S
            assert task.soft_time_limit < task.time_limit
        assert tasks.run_spider.time_limit > tasks.SPIDER_TIMEOUT_S


# ── Spider lists ─────────────────────────────────────────────────────────────


class TestSpiderLists:
    def test_weekly_and_daily_runs_never_crawl_the_same_spider(self):
        assert not set(tasks.WEEKLY_SPIDERS) & set(tasks.NEWS_SPIDERS)

    def test_every_working_spider_is_still_scheduled(self):
        assert set(tasks.WEEKLY_SPIDERS) | set(tasks.NEWS_SPIDERS) == set(tasks.WORKING_SPIDERS)
        assert len(tasks.WORKING_SPIDERS) == len(set(tasks.WORKING_SPIDERS))

    def test_broken_regional_spiders_are_not_scheduled_but_kept(self):
        for name in ("bceao", "uemoa"):
            assert name not in tasks.WORKING_SPIDERS
            assert (tasks.SCRAPY_DIR / "scrapers" / "spiders" / f"{name}_spider.py").exists()

    def test_every_scheduled_spider_has_a_spider_file(self):
        spiders_dir = tasks.SCRAPY_DIR / "scrapers" / "spiders"
        sources = "".join(p.read_text() for p in spiders_dir.glob("*.py"))
        for name in tasks.WORKING_SPIDERS:
            assert f'name = "{name}"' in sources, name


# ── Crawl runs: ingest after each spider ─────────────────────────────────────


def _fake_subprocess(datasets, calls, crawl_output=None, ingest_returncode=0):
    """Record crawls and ingestions; each crawl publishes a new JSONL."""

    def run(cmd, **_kwargs):
        if "scrapy" in cmd:
            name = cmd[4]
            calls.append(("crawl", name))
            content = (crawl_output or {}).get(name, '{"url": "https://example.tg/a"}\n')
            (datasets / f"{name}.jsonl").write_text(content)
            return _completed()
        calls.append(("ingest", os.path.basename(cmd[3])))
        assert "--no-embed" in cmd
        return _completed(ingest_returncode)

    return run


class TestCrawlRuns:
    def test_each_spider_is_ingested_right_after_it_finishes(self, fake_redis, datasets):
        calls = []
        with (
            patch.object(tasks, "NEWS_SPIDERS", ["togofirst", "icilome"]),
            patch.object(tasks.subprocess, "run", side_effect=_fake_subprocess(datasets, calls)),
        ):
            result = tasks.run_news_spiders.run()
        assert calls == [
            ("crawl", "togofirst"),
            ("ingest", "togofirst.jsonl"),
            ("crawl", "icilome"),
            ("ingest", "icilome.jsonl"),
        ]
        assert result["success"] is True
        assert [s["spider"] for s in result["spiders"]] == ["togofirst", "icilome"]
        assert all(s["ingest"]["success"] for s in result["spiders"])
        # The catch-up pass finds both files already ingested.
        assert result["ingest"]["files_processed"] == 0
        assert result["ingest"]["files_skipped"] == 2

    def test_weekly_run_uses_the_weekly_list(self, fake_redis, datasets):
        calls = []
        with (
            patch.object(tasks, "WEEKLY_SPIDERS", ["otr"]),
            patch.object(tasks.subprocess, "run", side_effect=_fake_subprocess(datasets, calls)),
        ):
            result = tasks.run_all_spiders.run(embed=True)  # embed is ignored
        assert calls == [("crawl", "otr"), ("ingest", "otr.jsonl")]
        assert result["skipped"] == []

    def test_locked_spider_is_reported_and_the_run_goes_on(self, fake_redis, datasets):
        fake_redis.data[tasks.SPIDER_LOCK_KEY.format("togofirst")] = "someone-else"
        calls = []
        with (
            patch.object(tasks, "NEWS_SPIDERS", ["togofirst", "icilome"]),
            patch.object(tasks.subprocess, "run", side_effect=_fake_subprocess(datasets, calls)),
        ):
            result = tasks.run_news_spiders.run()
        assert calls == [("crawl", "icilome"), ("ingest", "icilome.jsonl")]
        assert result["skipped"] == ["togofirst"]
        assert result["spiders"][0]["reason"] == "already running"
        assert "ingest" not in result["spiders"][0]

    def test_spider_with_no_output_is_not_ingested(self, fake_redis, datasets):
        calls = []
        run = _fake_subprocess(datasets, calls, crawl_output={"lomeinfos": ""})
        with (
            patch.object(tasks, "NEWS_SPIDERS", ["lomeinfos"]),
            patch.object(tasks.subprocess, "run", side_effect=run),
        ):
            result = tasks.run_news_spiders.run()
        assert calls == [("crawl", "lomeinfos")]
        assert result["spiders"][0]["output_kb"] == 0
        assert result["spiders"][0]["ingest"]["reason"] == "no output"

    def test_failed_ingestion_fails_the_run_result(self, fake_redis, datasets):
        calls = []
        run = _fake_subprocess(datasets, calls, ingest_returncode=1)
        with (
            patch.object(tasks, "NEWS_SPIDERS", ["togofirst"]),
            patch.object(tasks.subprocess, "run", side_effect=run),
        ):
            result = tasks.run_news_spiders.run()
        assert result["success"] is False
        assert result["spiders"][0]["ingest"] == {
            "file": "togofirst.jsonl",
            "success": False,
            "timed_out": False,
            "returncode": 1,
        }
        # Tried again by the catch-up pass, since no marker was written.
        assert calls.count(("ingest", "togofirst.jsonl")) == 2

    def test_run_result_is_json_serializable(self, fake_redis, datasets):
        import json

        with (
            patch.object(tasks, "NEWS_SPIDERS", ["togofirst"]),
            patch.object(
                tasks.subprocess, "run", side_effect=subprocess.TimeoutExpired("scrapy", 1)
            ),
        ):
            result = tasks.run_news_spiders.run()
        json.dumps(result)
        assert result["spiders"][0]["timed_out"] is True


# ── Partial output of a killed spider ────────────────────────────────────────


class TestSalvage:
    def test_killed_spider_output_is_published_without_its_cut_last_line(
        self, fake_redis, datasets
    ):
        (datasets / "otr.jsonl").write_text('{"url": "old"}\n')
        (datasets / "otr.jsonl.tmp").write_text('{"url": "a"}\n{"url": "b"}\n{"url": "c", "ti')
        with patch.object(
            tasks.subprocess, "run", side_effect=subprocess.TimeoutExpired("scrapy", 1)
        ):
            result = tasks.run_spider.run("otr")
        assert (datasets / "otr.jsonl").read_text() == '{"url": "a"}\n{"url": "b"}\n'
        assert not (datasets / "otr.jsonl.tmp").exists()
        assert result["timed_out"] is True
        assert result["partial_output"] is True

    def test_killed_spider_with_nothing_usable_keeps_the_previous_output(
        self, fake_redis, datasets
    ):
        (datasets / "otr.jsonl").write_text('{"url": "old"}\n')
        (datasets / "otr.jsonl.tmp").write_text('{"url": "a", "ti')
        with patch.object(
            tasks.subprocess, "run", side_effect=subprocess.TimeoutExpired("scrapy", 1)
        ):
            result = tasks.run_spider.run("otr")
        assert (datasets / "otr.jsonl").read_text() == '{"url": "old"}\n'
        assert not (datasets / "otr.jsonl.tmp").exists()
        assert "partial_output" not in result


# ── Ingestion markers ────────────────────────────────────────────────────────


class TestIngestDatasets:
    def _ingested(self, run):
        return [os.path.basename(c.args[0][3]) for c in run.call_args_list]

    def test_only_files_modified_since_their_last_ingestion_are_read_again(
        self, fake_redis, datasets
    ):
        a, b = datasets / "a.jsonl", datasets / "b.jsonl"
        a.write_text('{"url": "1"}\n')
        b.write_text('{"url": "2"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            first = tasks.ingest_datasets.run()
            assert self._ingested(run) == ["a.jsonl", "b.jsonl"]
            assert first["files_processed"] == 2

            run.reset_mock()
            second = tasks.ingest_datasets.run()
            run.assert_not_called()
            assert second["success"] is True
            assert second["files_processed"] == 0
            assert {r["reason"] for r in second["results"]} == {"unchanged since last ingestion"}

            # A new crawl replaces b.jsonl: only b is ingested again.
            b.write_text('{"url": "2"}\n{"url": "3"}\n')
            third = tasks.ingest_datasets.run()
            assert self._ingested(run) == ["b.jsonl"]
            assert third["files_processed"] == 1 and third["files_skipped"] == 1

    def test_same_size_rewrite_is_detected(self, fake_redis, datasets):
        a = datasets / "a.jsonl"
        a.write_text('{"url": "1"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            tasks.ingest_datasets.run()
            a.write_text('{"url": "2"}\n')
            st = a.stat()
            os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            tasks.ingest_datasets.run()
        assert run.call_count == 2

    def test_marker_is_a_sidecar_file_that_the_dataset_glob_ignores(self, fake_redis, datasets):
        a = datasets / "a.jsonl"
        a.write_text('{"url": "1"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed()):
            result = tasks.ingest_datasets.run()
        assert (datasets / "a.jsonl.ingested").read_text() == tasks._signature(a)
        assert [r["file"] for r in result["results"]] == ["a.jsonl"]
        assert sorted(p.name for p in datasets.glob("*.jsonl")) == ["a.jsonl"]

    def test_non_zero_ingestor_exit_is_a_failure_and_is_retried(self, fake_redis, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed(1)) as run:
            result = tasks.ingest_datasets.run()
            assert result["success"] is False
            assert result["results"] == [
                {"file": "a.jsonl", "success": False, "timed_out": False, "returncode": 1}
            ]
            assert not (datasets / "a.jsonl.ingested").exists()
            tasks.ingest_datasets.run()
        assert run.call_count == 2

    def test_timeout_is_a_failure_and_is_retried(self, fake_redis, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        with patch.object(
            tasks.subprocess, "run", side_effect=subprocess.TimeoutExpired("ingestor", 1)
        ):
            result = tasks.ingest_datasets.run()
        assert result["success"] is False
        assert result["results"][0]["timed_out"] is True
        assert not (datasets / "a.jsonl.ingested").exists()

    def test_force_ingests_unchanged_files(self, fake_redis, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            tasks.ingest_datasets.run()
            tasks.ingest_datasets.run(force=True)
        assert run.call_count == 2

    def test_ingestion_never_embeds_even_when_asked(self, fake_redis, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        with patch.object(tasks.subprocess, "run", return_value=_completed()) as run:
            tasks.ingest_datasets.run(embed=True)
        assert "--no-embed" in run.call_args.args[0]

    def test_file_being_ingested_elsewhere_is_skipped(self, fake_redis, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        fake_redis.data[tasks.INGEST_LOCK_KEY.format("a.jsonl")] = "someone-else"
        with patch.object(tasks.subprocess, "run") as run:
            result = tasks.ingest_datasets.run()
        run.assert_not_called()
        assert result["results"][0]["reason"] == "already being ingested"
        assert not (datasets / "a.jsonl.ingested").exists()

    def test_ingests_without_lock_when_redis_is_unreachable(self, datasets):
        (datasets / "a.jsonl").write_text('{"url": "1"}\n')
        with (
            patch.object(tasks, "_redis", return_value=DownRedis()),
            patch.object(tasks.subprocess, "run", return_value=_completed()) as run,
        ):
            result = tasks.ingest_datasets.run()
        run.assert_called_once()
        assert result["success"] is True

    def test_no_files(self, fake_redis, datasets):
        assert tasks.ingest_datasets.run() == {"success": False, "reason": "no JSONL files found"}


# ── Beat schedule ────────────────────────────────────────────────────────────


class TestBeatSchedule:
    def test_every_periodic_task_expires_before_its_next_run(self):
        periods = {
            "weekly-full-scrape": 7 * 86400,
            "daily-news-scrape": 86400,
            "embed-pending-chunks": 15 * 60,
            "daily-split-journal-officiel": 86400,
            "send-alert-digests": 86400,
            "weekly-retrieval-eval": 7 * 86400,
            "check-channels": 10 * 60,
            "classify-questions": 86400,
            "apply-question-retention": 86400,
        }
        assert set(app.conf.beat_schedule) == set(periods)
        for name, entry in app.conf.beat_schedule.items():
            expires = entry.get("options", {}).get("expires")
            assert isinstance(expires, int) and 0 < expires < periods[name], name

    def test_embed_task_expires_a_few_minutes_under_its_period(self):
        expires = app.conf.beat_schedule["embed-pending-chunks"]["options"]["expires"]
        assert 10 * 60 <= expires < 15 * 60

    def test_no_schedule_entry_asks_for_embedding_during_ingestion(self):
        for name, entry in app.conf.beat_schedule.items():
            assert entry.get("kwargs", {}).get("embed") is not True, name

    def test_scheduled_tasks_exist(self):
        for entry in app.conf.beat_schedule.values():
            assert entry["task"] in app.tasks, entry["task"]

    def test_http_client_loggers_do_not_log_request_urls(self):
        # httpx logs "HTTP Request: POST https://api.telegram.org/bot<token>/..."
        # at INFO: the worker must not print it.
        for name in ("httpx", "httpcore"):
            assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING

    def test_http_client_loggers_stay_quiet_after_celery_sets_up_logging(self):
        from corpus.celery_app import quiet_http_loggers

        logging.getLogger("httpx").setLevel(logging.INFO)
        quiet_http_loggers(logger=logging.getLogger(), loglevel=logging.INFO)
        assert logging.getLogger("httpx").level == logging.WARNING
