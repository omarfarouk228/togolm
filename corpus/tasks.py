"""
Celery tasks for TogoLM scraping pipeline.

Tasks:
  - run_spider(name)           : Run a single Scrapy spider
  - run_all_spiders()          : Weekly run: every working non-news spider,
                                 each one ingested as soon as it finishes
  - run_news_spiders()         : Daily run: news/press spiders, same pattern
  - ingest_datasets()          : Ingest the JSONL files of corpus/datasets/
                                 modified since their last successful ingestion
  - embed_pending_chunks()     : Embed chunks missing a vector (DB-driven backlog)
  - run_retrieval_eval()       : Weekly retrieval quality check (results in Redis)
  - split_journal_officiel()   : One document per act for Journal officiel issues

Ingestion never embeds: embed_pending_chunks is the only writer of vectors.
"""

import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from celery.exceptions import SoftTimeLimitExceeded

from corpus.celery_app import app

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent


def _ensure_project_on_path() -> None:
    """Put the project root on sys.path before an in-process project import.

    `celery -A corpus.celery_app` only adds the working directory (the project
    root) to sys.path while it loads the app, and removes it afterwards. Doing
    this at import time therefore doesn't stick: the check sees the temporary
    entry, and celery then removes it. It has to happen when the task runs.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


SCRAPY_DIR = ROOT / "corpus"
DATASETS_DIR = ROOT / "corpus" / "datasets"

# Use project venv Python if available
_venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
if not _venv_python.exists():
    _venv_python = ROOT / ".venv" / "bin" / "python"
PYTHON = str(_venv_python) if _venv_python.exists() else sys.executable

# Working spiders (broken ones excluded)
WORKING_SPIDERS = [
    "service_public",
    "presidence",
    "primature",  # presidenceduconseil.gouv.tg — full crawl, plus complet que sitemap
    "inseed",
    "gouv_ministry",
    "sante",  # sante-assurances.gouv.tg, via its WordPress REST API
    "gouv_platform",  # ministries on the React platform (numerique, diplomatie...)
    "wikipedia_local",  # Éwé and Kabiyè Wikipedias (wording references only)
    "eregulations",  # investirautogo.tg, business procedures step by step
    "public_bodies",  # ministries and agencies listed on togo.gouv.tg
    "culture_sites",  # culture, tourism, recipes
    "open_data",  # public figures, food prices, World Bank, donor projects, communes
    "theses",  # theses.fr, doctoral theses about Togo
    "web_sources",  # togo.gouv.tg, Grand Lomé, health and farming magazines, Wikivoyage
    "dnccp",  # dnccp.gouv.tg, public procurement plans, JMP extracts, decrees
    # "journal_officiel": jo.gouv.tg forbids all robots since December 2026
    # (robots.txt "Disallow: /"). Its documents stay in the corpus.
    "otr",
    "legal_pdf",
    "droit_afrique",  # droit-afrique.com — textes juridiques Togo
    "international",
    "beta_sources",
    "togofirst",
    "icilome",
    "republicoftogo",
    "letogolais",
    "savoirnews",
    "wikipedia",
    "lomeinfos",
    "togoactualite",
    "atop",  # Agence Togolaise de Presse, via its WordPress REST API
    "republiquetogolaise",  # official portal republiquetogolaise.tg
    "wp_press",  # football, fact-checking, civil society, environment, arts
    # Nouvelles sources — actualités & institutions
    "togo24",
    "anpe",
    "yas",
    "moov_africa",
    # "edusup": edusup.net forbids all crawlers since 2026 (robots.txt "Disallow: /",
    # 403 for our server). Its 1,801 documents stay in the corpus.
    # Éducation supérieure
    "univ_lome",
    "campus_togo",
    # Organisations régionales (OHADA)
    "ohada",
    # "bceao", "uemoa": unscheduled on 2026-12-20. Their selectors no longer
    # match the sites: each crawled breadth-first until the timeout (818 s and
    # 2708 s on prod) and wrote 0 KB, holding a worker slot for nothing. The
    # spider files are kept; put them back here once the selectors are fixed.
    # Their existing documents stay in the corpus.
]

NEWS_SPIDERS = [
    "togofirst",
    "icilome",
    "atop",
    "republiquetogolaise",
    "wp_press",
    "republicoftogo",
    "letogolais",
    "savoirnews",
    "lomeinfos",
    "togoactualite",
    "presidence",
]

# The weekly run leaves the news spiders to the daily run. run_spider always
# crawls them incrementally (SKIP_KNOWN_URLS), whichever run asks, so the
# weekly pass did exactly what the 06:00 run does every day, Sunday included:
# dropping them loses no coverage and stops both runs from crawling the same
# site (and rewriting the same JSONL) at the same time on Sundays.
WEEKLY_SPIDERS = [s for s in WORKING_SPIDERS if s not in NEWS_SPIDERS]


# Spider subprocess budget (hard kill). The corpus has grown enough (68k+
# docs) that the heavy weekly spiders need close to 50 minutes. Scrapy closes
# the spider gracefully before that: CLOSESPIDER_TIMEOUT (2700 s) in
# scrapers/settings.py.
SPIDER_TIMEOUT_S = 2990

# News spiders are incremental: known articles are not downloaded again and
# pagination stops at the first listing page with nothing new, so a run takes
# a few minutes. A short budget keeps a site that hangs or changes its markup
# from holding a worker slot for 45 minutes every day (letogolais and
# togofirst did). Graceful close at 600 s, hard kill three minutes later.
NEWS_CLOSESPIDER_TIMEOUT_S = 600
NEWS_SPIDER_TIMEOUT_S = 780


def spider_timeout(spider_name: str) -> int:
    """Seconds after which the spider subprocess is killed."""
    return NEWS_SPIDER_TIMEOUT_S if spider_name in NEWS_SPIDERS else SPIDER_TIMEOUT_S


# ── Redis locks ──────────────────────────────────────────────────────────────

SPIDER_LOCK_KEY = "togolm:lock:spider:{}"
INGEST_LOCK_KEY = "togolm:lock:ingest:{}"
LOCK_TTL_MARGIN_S = 120

# Delete the lock only if it is still ours: after a TTL expiry another run may
# hold it.
_RELEASE_LOCK_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)


def _redis():
    import redis

    return redis.Redis.from_url(app.conf.broker_url, socket_connect_timeout=5, socket_timeout=5)


def _acquire_lock(key: str, ttl_s: int):
    """Try to take a Redis lock (SET NX with a TTL).

    Returns ``(acquired, release)``. ``acquired`` is False only when another
    run holds the lock. Fails open: when Redis is unreachable the work goes
    ahead without a lock, as it did before locks existed. The TTL frees the
    lock if the worker is killed (a deploy) before ``release`` runs.
    """
    token = uuid.uuid4().hex
    try:
        client = _redis()
        if not client.set(key, token, nx=True, ex=ttl_s):
            return False, lambda: None
    except Exception as exc:
        logger.warning("Lock %s unavailable (%s), running without it", key, exc)
        return True, lambda: None

    def release() -> None:
        try:
            client.eval(_RELEASE_LOCK_LUA, 1, key, token)
        except Exception:
            pass  # the TTL will free it

    return True, release


# ── Crawl ────────────────────────────────────────────────────────────────────


def _is_being_written(path: Path) -> bool:
    """True when a live spider holds the write lock on its temporary output."""
    try:
        import fcntl
    except ImportError:  # Windows: no advisory locks, assume no writer
        return False
    with open(path, "rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


def _salvage_partial_output(spider_name: str) -> bool:
    """Publish what a killed spider wrote before dying.

    The JSONL pipeline writes to ``<name>.jsonl.tmp`` and renames it when the
    spider closes. A spider killed at its timeout never renames, and its work
    would be lost: keep the complete lines of the temporary file and move it
    into place. Returns True when a partial file was published.
    """
    tmp = DATASETS_DIR / f"{spider_name}.jsonl.tmp"
    if not tmp.exists() or _is_being_written(tmp):
        return False
    with open(tmp, "rb+") as f:
        pos = f.seek(0, os.SEEK_END)
        end = 0
        while pos > 0:  # offset just after the last newline
            step = min(65536, pos)
            f.seek(pos - step)
            i = f.read(step).rfind(b"\n")
            if i != -1:
                end = pos - step + i + 1
                break
            pos -= step
        f.truncate(end)
    if end == 0:
        tmp.unlink()  # nothing usable: keep the previous output
        return False
    os.replace(tmp, DATASETS_DIR / f"{spider_name}.jsonl")
    return True


def _crawl(spider_name: str) -> dict:
    """Run one spider in a subprocess, under its Redis lock. Never raises."""
    timeout_s = spider_timeout(spider_name)
    acquired, release = _acquire_lock(
        SPIDER_LOCK_KEY.format(spider_name), timeout_s + LOCK_TTL_MARGIN_S
    )
    if not acquired:
        return {
            "spider": spider_name,
            "success": False,
            "skipped": True,
            "reason": "already running",
        }
    try:
        return _crawl_locked(spider_name, timeout_s)
    finally:
        release()


def _crawl_locked(spider_name: str, timeout_s: int) -> dict:
    output_file = DATASETS_DIR / f"{spider_name}.jsonl"
    DATASETS_DIR.mkdir(exist_ok=True)

    cmd = [
        PYTHON,
        "-m",
        "scrapy",
        "crawl",
        spider_name,
        "--logfile",
        str(DATASETS_DIR / f"{spider_name}.log"),
        "-L",
        "WARNING",
    ]
    if spider_name in NEWS_SPIDERS:
        # Incremental: skip articles already in the database (see
        # scrapers.middlewares.SkipKnownUrlsMiddleware) and close early.
        cmd += ["-s", "SKIP_KNOWN_URLS=1"]
        cmd += ["-s", f"CLOSESPIDER_TIMEOUT={NEWS_CLOSESPIDER_TIMEOUT_S}"]

    # A spider that overruns its budget must not raise: the TimeoutExpired
    # exception isn't JSON-serializable, so letting it escape made Celery fail
    # the parent run_news_spiders/run_all_spiders task with an EncodeError
    # every day. Whatever the spider wrote before being killed is still ingested.
    timed_out = False
    error = None
    started = time.monotonic()
    try:
        result = subprocess.run(cmd, cwd=str(SCRAPY_DIR), timeout=timeout_s)
        returncode = result.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = None
    except OSError as exc:
        error = str(exc)
        returncode = None
    try:
        salvaged = _salvage_partial_output(spider_name)
    except OSError:
        salvaged = False
    size_kb = output_file.stat().st_size / 1024 if output_file.exists() else 0

    summary = {
        "spider": spider_name,
        "success": returncode == 0,
        "timed_out": timed_out,
        "output_kb": round(size_kb, 1),
    }
    if salvaged:
        summary["partial_output"] = True
    if error:
        summary["error"] = error
    _record_crawl(summary, time.monotonic() - started)
    return summary


@app.task(bind=True, max_retries=0, soft_time_limit=3000, time_limit=3060)
def run_spider(self, spider_name: str) -> dict:
    """
    Run a single Scrapy spider. Returns {spider, success, timed_out, output_kb},
    or {spider, success: False, skipped: True, reason} when the same spider is
    already running elsewhere. Soft limit = 50 min, hard limit = 51 min.
    """
    return _crawl(spider_name)


# Last run of each spider, shown on the admin home page. A spider that keeps
# finishing with 0 KB (icilome from 2026-09-24 to 2026-10-24) only showed up
# in worker logs before.
CRAWL_RESULTS_KEY = "togolm:crawl:spiders"


def _record_crawl(summary: dict, duration_s: float) -> None:
    import json
    from datetime import UTC, datetime

    try:
        record = {
            **summary,
            "duration_s": round(duration_s),
            "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        _redis().hset(CRAWL_RESULTS_KEY, summary["spider"], json.dumps(record))
    except Exception:
        pass


# ── Ingestion ────────────────────────────────────────────────────────────────

# Per-file ingest budget. Previously all ~26 dataset files were ingested in a
# single subprocess call with one global timeout: on a corpus this size that
# call reliably ran past the limit and got killed mid-file. Ingesting one file
# per subprocess means a slow/stuck source (e.g. icilome.jsonl, ~22k docs) can
# time out without blocking the others.
INGEST_FILE_TIMEOUT_S = 1800

# Budget of the catch-up pass at the end of a crawl run (files not ingested
# right after their spider: manual datasets, earlier failures).
INGEST_SWEEP_BUDGET_S = 3600

# Last successful ingestion of a dataset: a sidecar file next to it holding
# the "<mtime_ns>:<size>" of the version that was ingested. A file on the
# datasets volume rather than a Redis key, so the marker lives and dies with
# the data it describes: it survives deploys and Redis flushes, and a wiped
# or restored volume cannot leave a marker claiming that a file it has never
# seen is ingested. Delete the sidecar (or pass force=True) to re-ingest.
INGEST_MARKER_SUFFIX = ".ingested"


def _signature(path: Path) -> str:
    st = path.stat()
    return f"{st.st_mtime_ns}:{st.st_size}"


def _marker(path: Path) -> Path:
    return path.with_name(path.name + INGEST_MARKER_SUFFIX)


def _ingested_signature(path: Path) -> str | None:
    try:
        return _marker(path).read_text().strip()
    except OSError:
        return None


def _mark_ingested(path: Path, signature: str) -> None:
    marker = _marker(path)
    tmp = marker.with_name(marker.name + ".tmp")
    tmp.write_text(signature)
    os.replace(tmp, marker)


def _ingest_file(path: Path, force: bool = False) -> dict:
    """Ingest one JSONL file (text only, never embeddings). Never raises.

    Skipped when the file is missing, empty or unchanged since its last
    successful ingestion. A non-zero ingestor exit is a failure and leaves the
    marker untouched, so the next run tries the file again.
    """
    entry = {"file": path.name, "success": True, "timed_out": False}
    if not path.exists() or path.stat().st_size == 0:
        return {**entry, "skipped": True, "reason": "no output"}
    # Read before ingesting: a file replaced by a crawl while the ingestor
    # runs keeps a different signature and is ingested again next time.
    signature = _signature(path)
    if not force and _ingested_signature(path) == signature:
        return {**entry, "skipped": True, "reason": "unchanged since last ingestion"}

    acquired, release = _acquire_lock(
        INGEST_LOCK_KEY.format(path.name), INGEST_FILE_TIMEOUT_S + LOCK_TTL_MARGIN_S
    )
    if not acquired:
        return {**entry, "skipped": True, "reason": "already being ingested"}
    try:
        cmd = [PYTHON, "-m", "rag.indexation.ingestor", str(path), "--no-embed"]
        try:
            result = subprocess.run(cmd, cwd=str(ROOT), timeout=INGEST_FILE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return {**entry, "success": False, "timed_out": True}
        except OSError as exc:
            return {**entry, "success": False, "error": str(exc)}
        if result.returncode != 0:
            return {**entry, "success": False, "returncode": result.returncode}
        try:
            _mark_ingested(path, signature)
        except OSError as exc:  # ingested, but will be ingested again next run
            logger.warning("Could not write ingestion marker for %s: %s", path.name, exc)
        return entry
    finally:
        release()


def _ingest_changed(force: bool = False, budget_s: float | None = None) -> dict:
    """Ingest every dataset file changed since its last successful ingestion."""
    jsonl_files = sorted(DATASETS_DIR.glob("*.jsonl"))
    non_empty = [f for f in jsonl_files if f.stat().st_size > 0]

    if not non_empty:
        return {"success": False, "reason": "no JSONL files found"}

    started = time.monotonic()
    results = []
    for f in non_empty:
        if budget_s is not None and time.monotonic() - started > budget_s:
            results.append(
                {
                    "file": f.name,
                    "success": True,
                    "timed_out": False,
                    "skipped": True,
                    "reason": "deferred to the next run (time budget used)",
                }
            )
            continue
        results.append(_ingest_file(f, force=force))

    skipped = sum(1 for r in results if r.get("skipped"))
    return {
        "success": all(r["success"] for r in results),
        "files_processed": len(results) - skipped,
        "files_skipped": skipped,
        "results": results,
    }


@app.task(bind=True, max_retries=0, soft_time_limit=21000, time_limit=21600)
def ingest_datasets(self, embed: bool = False, force: bool = False) -> dict:
    """
    Ingest the JSONL files of corpus/datasets/ into PostgreSQL, one subprocess
    per file so a single slow file can't block the rest of the batch. Only
    files modified since their last successful ingestion are read again
    (``force=True`` ingests them all).

    ``embed`` is accepted for compatibility and ignored: see _warn_embed.
    """
    _warn_embed(embed)
    return _ingest_changed(force=force)


def _warn_embed(embed: bool) -> None:
    """Ingestion no longer embeds, whatever the caller asks.

    Re-ingesting a document rebuilds its chunks, so embedding here threw away
    vectors that were already paid for and spent the daily embedding quota on
    them again. The parameter stays in the task signatures because messages
    and beat entries created before this change still carry it.
    """
    if embed:
        logger.warning("embed=True ignored: vectors are written by embed_pending_chunks only")


# ── Crawl runs ───────────────────────────────────────────────────────────────

RUN_MARGIN_S = 600


def run_time_limit(spiders: list[str]) -> int:
    """Worst case of a crawl run: every spider killed at its timeout, every
    ingestion at its own, plus the catch-up pass. The task limits derive from
    it (run_all_spiders had 24 h for a worst case of about 30 h)."""
    crawl_and_ingest = sum(spider_timeout(s) + INGEST_FILE_TIMEOUT_S for s in spiders)
    return crawl_and_ingest + INGEST_SWEEP_BUDGET_S + INGEST_FILE_TIMEOUT_S + RUN_MARGIN_S


WEEKLY_TIME_LIMIT_S = run_time_limit(WEEKLY_SPIDERS)
NEWS_TIME_LIMIT_S = run_time_limit(NEWS_SPIDERS)


def _run_spiders(spiders: list[str]) -> dict:
    """Crawl then ingest each spider in turn, then catch up on other files.

    Each spider's output is ingested as soon as it finishes: the worker is
    recreated on every deploy, and ingesting only at the end of the chain lost
    the whole run when a deploy landed in the middle. Now at most the spider
    in progress is lost.
    """
    results = []
    try:
        for spider in spiders:
            summary = _crawl(spider)
            if not summary.get("skipped"):
                summary["ingest"] = _ingest_file(DATASETS_DIR / f"{spider}.jsonl")
            results.append(summary)
        sweep = _ingest_changed(budget_s=INGEST_SWEEP_BUDGET_S)
    except SoftTimeLimitExceeded:
        done = {r["spider"] for r in results}
        return {
            "success": False,
            "aborted": "time limit",
            "spiders": results,
            "not_run": [s for s in spiders if s not in done],
        }

    ingest_ok = all(r.get("ingest", {}).get("success", True) for r in results)
    return {
        "success": ingest_ok and sweep.get("success", True),
        "spiders": results,
        "skipped": [r["spider"] for r in results if r.get("skipped")],
        "ingest": sweep,
    }


@app.task(
    bind=True,
    max_retries=0,
    soft_time_limit=WEEKLY_TIME_LIMIT_S - 300,
    time_limit=WEEKLY_TIME_LIMIT_S,
)
def run_all_spiders(self, embed: bool = False) -> dict:
    """
    Weekly run: every working spider except the news ones (run daily by
    run_news_spiders), each ingested right after it finishes.
    """
    _warn_embed(embed)
    return _run_spiders(WEEKLY_SPIDERS)


@app.task(
    bind=True,
    max_retries=0,
    soft_time_limit=NEWS_TIME_LIMIT_S - 300,
    time_limit=NEWS_TIME_LIMIT_S,
)
def run_news_spiders(self, embed: bool = False) -> dict:
    """
    Daily run: news/press spiders, incremental, each ingested right after it
    finishes.
    """
    _warn_embed(embed)
    return _run_spiders(NEWS_SPIDERS)


# Embedding backlog. Embeddings used to be computed only while re-ingesting a
# JSONL file, so any chunk inserted with --no-embed (the daily news run) or
# while Gemini was unavailable stayed NULL forever once its source file was
# overwritten by a later crawl: ~10% of the corpus was invisible to vector
# search. This task drains the backlog straight from the database instead.
EMBED_LOCK_KEY = "togolm:lock:embed_pending_chunks"
EMBED_LOCK_TTL_S = 1500


@app.task(bind=True, max_retries=0, soft_time_limit=1380, time_limit=1440)
def embed_pending_chunks(self, max_chunks: int = 4000) -> dict:
    """
    Embed up to ``max_chunks`` chunks that are missing a vector or whose vector
    came from a different model than the canonical one. Guarded by a Redis lock
    so overlapping beat runs don't double the embedding API load.
    """
    import redis

    _ensure_project_on_path()
    from rag.indexation.backfill import embed_pending

    client = redis.Redis.from_url(app.conf.broker_url)
    if not client.set(EMBED_LOCK_KEY, "1", nx=True, ex=EMBED_LOCK_TTL_S):
        return {"skipped": True, "reason": "another run holds the lock"}
    try:
        return embed_pending(max_chunks=max_chunks, deadline_s=1200)
    finally:
        client.delete(EMBED_LOCK_KEY)


# Weekly retrieval quality check. Results go to a short Redis history that
# GET /v1/admin/eval/retrieval serves to the admin.
EVAL_HISTORY_KEY = "togolm:eval:retrieval"
EVAL_HISTORY_LEN = 26  # about six months of weekly runs


@app.task(bind=True, max_retries=0, soft_time_limit=900, time_limit=960)
def run_retrieval_eval(self) -> dict:
    import json

    import redis

    _ensure_project_on_path()
    from rag.evaluation.retrieval import evaluate, load_cases

    report = evaluate(load_cases())
    client = redis.Redis.from_url(app.conf.broker_url)
    client.lpush(EVAL_HISTORY_KEY, json.dumps(report))
    client.ltrim(EVAL_HISTORY_KEY, 0, EVAL_HISTORY_LEN - 1)
    return {k: v for k, v in report.items() if k != "results"}


@app.task(bind=True, max_retries=0, soft_time_limit=1200, time_limit=1260)
def split_journal_officiel(self) -> dict:
    """Split Journal officiel issues stored as one document into one per act."""
    _ensure_project_on_path()
    from rag.indexation.split_issues import split_pending_issues

    return split_pending_issues()


@app.task(bind=True, max_retries=0, soft_time_limit=1200, time_limit=1260)
def send_alert_digests(self) -> dict:
    """Daily digests of new documents matching alert subscriptions."""
    _ensure_project_on_path()
    from api.app.features.alerts.service import send_digests

    return send_digests()


@app.task(bind=True, max_retries=0, soft_time_limit=240, time_limit=270)
def check_channels(self) -> list:
    """Health of the site, API, Telegram and WhatsApp; e-mail when one goes
    down or comes back (api/app/features/admin/usage.py)."""
    _ensure_project_on_path()
    from api.app.features.admin.usage import check_channels as run_checks
    from db import get_conn

    conn = get_conn()
    try:
        return run_checks(conn)
    finally:
        conn.close()


@app.task(bind=True, max_retries=0, soft_time_limit=1200, time_limit=1260)
def classify_questions(self) -> dict:
    """Topic of the questions without one (api/app/features/admin/topics.py)."""
    _ensure_project_on_path()
    from api.app.features.admin.topics import classify_pending
    from db import get_conn

    conn = get_conn()
    try:
        return classify_pending(conn)
    finally:
        conn.close()


@app.task(bind=True, max_retries=0, soft_time_limit=1200, time_limit=1260)
def apply_question_retention(self) -> dict:
    """Store user totals, then erase questions older than
    QUESTION_RETENTION_DAYS (api/app/features/admin/retention.py)."""
    _ensure_project_on_path()
    from api.app.features.admin.retention import apply
    from db import get_conn

    conn = get_conn()
    try:
        return apply(conn)
    finally:
        conn.close()
