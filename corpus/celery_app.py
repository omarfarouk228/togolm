"""
Celery application for TogoLM background tasks.

Configure brokers via .env:
    CELERY_BROKER_URL=redis://localhost:6379/0
    CELERY_RESULT_BACKEND=redis://localhost:6379/1

Start worker (from project root):
    celery -A corpus.celery_app worker --loglevel=info

Start beat scheduler (from project root):
    celery -A corpus.celery_app beat --loglevel=info

Or both together (dev only):
    celery -A corpus.celery_app worker --beat --loglevel=info
"""

import logging
import os
from pathlib import Path

from celery import Celery
from celery.schedules import crontab
from celery.signals import after_setup_logger, after_setup_task_logger
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

app = Celery(
    "togolm",
    broker=os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0"),
    backend=os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/1"),
    include=["corpus.tasks"],
)

# httpx logs every request URL at INFO, and the Telegram bot API carries its
# token in the URL path: with --loglevel=info the token ended up in worker
# logs. Request lines are not needed there, failures still log at WARNING.
QUIET_LOGGERS = ("httpx", "httpcore")


def quiet_http_loggers(**_kwargs) -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


quiet_http_loggers()
# Again once Celery has configured logging, in the worker and in each task.
after_setup_logger.connect(quiet_http_loggers, weak=False)
after_setup_task_logger.connect(quiet_http_loggers, weak=False)

MINUTE = 60
HOUR = 60 * MINUTE

# Every periodic task carries an "expires" (seconds): with two worker slots
# and crawls that hold one for hours, a message that waited longer than this
# is dropped by the worker instead of piling up and firing in bursts.
app.conf.update(
    # Serialization
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Timezone
    timezone="Africa/Lome",
    enable_utc=True,
    beat_schedule={
        # Institutional, legal and reference spiders, every Sunday at 2:00 AM
        # Lome time. The news spiders are left to the daily run below (see
        # corpus.tasks.WEEKLY_SPIDERS). Never embeds: re-ingesting with
        # embeddings on rebuilt chunks that were already embedded and burned
        # the daily embedding quota; embed-pending-chunks is the only writer
        # of vectors.
        "weekly-full-scrape": {
            "task": "corpus.tasks.run_all_spiders",
            "schedule": crontab(hour=2, minute=0, day_of_week="sunday"),
            "kwargs": {"embed": False},
            "options": {"expires": 12 * HOUR},
        },
        # News spiders daily at 6:00 AM (press sources update frequently)
        "daily-news-scrape": {
            "task": "corpus.tasks.run_news_spiders",
            "schedule": crontab(hour=6, minute=0),
            "kwargs": {"embed": False},  # Embeddings done by embed-pending-chunks
            "options": {"expires": 8 * HOUR},
        },
        # Drain the embedding backlog (new chunks, failed embeds, legacy vectors
        # from another model) every 15 minutes, in bounded batches.
        "embed-pending-chunks": {
            "task": "corpus.tasks.embed_pending_chunks",
            "schedule": crontab(minute="*/15"),
            "options": {"expires": 12 * MINUTE},
        },
        # One document per act for Journal officiel issues, after the morning ingest.
        "daily-split-journal-officiel": {
            "task": "corpus.tasks.split_journal_officiel",
            "schedule": crontab(hour=10, minute=0),
            "options": {"expires": 8 * HOUR},
        },
        # Alert digests, after the 06:00 news crawl (about 1.5 h at most).
        "send-alert-digests": {
            "task": "corpus.tasks.send_alert_digests",
            "schedule": crontab(hour=8, minute=0),
            "options": {"expires": 6 * HOUR},
        },
        # Channel health (site, API, Telegram, WhatsApp), alert e-mail on change.
        "check-channels": {
            "task": "corpus.tasks.check_channels",
            "schedule": crontab(minute="*/10"),
            "options": {"expires": 9 * MINUTE},
        },
        # Topics first: an erased question can no longer be classified.
        "classify-questions": {
            "task": "corpus.tasks.classify_questions",
            "schedule": crontab(hour=0, minute=30),
            "options": {"expires": 20 * HOUR},
        },
        # User totals, then erasure of old questions (off by default), at night.
        "apply-question-retention": {
            "task": "corpus.tasks.apply_question_retention",
            "schedule": crontab(hour=1, minute=0),
            "options": {"expires": 20 * HOUR},
        },
        # Retrieval quality check against the real corpus, Mondays 04:00.
        "weekly-retrieval-eval": {
            "task": "corpus.tasks.run_retrieval_eval",
            "schedule": crontab(hour=4, minute=0, day_of_week="monday"),
            "options": {"expires": 12 * HOUR},
        },
    },
    worker_prefetch_multiplier=1,
)
