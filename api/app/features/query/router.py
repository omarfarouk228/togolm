"""
POST /v1/query        — RAG query endpoint (full response)
POST /v1/query/stream — RAG query endpoint (SSE stream)
POST /v1/embed        — Embedding endpoint

HTTP layer only: validate, delegate to the query feature modules, shape the
response. Classification, generation, retrieval and logging live elsewhere.
"""

import asyncio
import contextvars
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from functools import partial
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from api.app.core.auth import APIKeyRecord, get_api_key
from api.app.core.rate_limit import _get_client_ip
from api.app.features.query.querylog import http_channel, log_query, user_hash
from api.app.features.query.schemas import (
    EmbedRequest,
    EmbedResponse,
    QueryRequest,
    QueryResponse,
    Source,
    SpeechRequest,
    TranscribeRequest,
    TranscribeResponse,
)
from api.app.features.query.speech import SpeechLimitReached, speak
from rag import generation, retrieval
from rag.generation.audio import TranscriptionError, transcribe_audio
from rag.generation.health import short_cause
from rag.generation.language_examples import queue_live_answer
from rag.generation.llm import gemini_available, llm_available
from rag.generation.prompts import LOCAL_LANGUAGES
from rag.generation.speech import SpeechError, speech_available
from rag.indexation.embedder import get_embedder
from rag.orchestration.classification import is_trivially_off_topic
from rag.orchestration.graph import QueryGraphResult, run_query_graph
from rag.retrieval.enrichment import enrich_query

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Query"])

_NO_RESULTS = "Je n'ai pas trouvé de documents pertinents dans le corpus pour cette question."

# Chunks above retrieval min_score (rag.retrieval.search.DEFAULT_MIN_SCORE)
# reach the model as context. Only chunks above this higher threshold are shown
# as sources, so borderline matches don't appear as citations. Calibrated for
# RETRIEVAL_QUERY query embeddings (scores ~0.09 lower than before).
_SOURCE_DISPLAY_MIN_SCORE = 0.70


def _display_sources(sources: list[dict]) -> list[dict]:
    """Sources worth citing: above the display threshold, one per URL."""
    seen: set[str] = set()
    shown = []
    for s in sources:
        if s["score"] < _SOURCE_DISPLAY_MIN_SCORE:
            continue
        key = s.get("url") or s.get("title") or ""
        if key in seen:
            continue
        seen.add(key)
        shown.append(s)
    return shown


def _title_stems(text: str) -> set[str]:
    """Word stems used to match a procedure title against a question."""
    from rag.retrieval.enrichment import normalize_query

    # Six-letter prefixes make "renouveler" meet "renouvellement"; short words
    # (de, du, la, en, ...) carry no meaning here.
    return {w[:6] for w in re.findall(r"[a-z0-9]+", normalize_query(text)) if len(w) >= 4}


# Stems of words every procedure question or title can carry ("quels documents
# faut-il pour...", "Demande de..."): sharing only these says nothing about
# which procedure is meant.
_GENERIC_STEMS = {
    "quel",
    "quels",
    "quell",
    "pour",
    "faut",
    "comme",
    "combie",
    "docume",
    "pieces",
    "piece",
    "demand",
    "dossie",
    "obteni",
    "obtien",
    "obtent",
    "avoir",
    "faire",
    "quoi",
    "sont",
    "dois",
    "doit",
    "besoi",
    "fourni",
    "etape",
    "etapes",
    "procad",
    "proced",
    "delai",
    "cout",
    "coute",
    "prix",
    "togo",
    "togola",
    "mon",
    "notre",
    "votre",
}


def _procedure_for(sources: list[dict], question: str = "") -> dict | None:
    """Card of the displayed procedure source that best matches the question.

    Sibling procedures (a document's obtention and its renouvellement) rank
    side by side, so among the top sources the title sharing the most words
    with the question wins; ties keep the retrieval order.

    With a question, the winning title must share at least one meaningful
    word with it. The corpus has no sheet for some procedures (civil marriage
    on 2026-11-03): the nearest sheet then still ranked in the top 3 and a
    "Demande de passeport" card was shown under a marriage answer.
    """
    from urllib.parse import urlparse

    from api.app.features.procedures.router import card_for_url
    from rag.procedures import PROCEDURE_SOURCES

    candidates = [
        s
        for s in sources[:3]
        if urlparse(s.get("url") or "").netloc.removeprefix("www.") in PROCEDURE_SOURCES
    ]
    if not candidates:
        return None
    words = _title_stems(question)
    best = max(candidates, key=lambda s: len(words & _title_stems(s.get("title") or "")))
    if question and not (words & _title_stems(best.get("title") or "")) - _GENERIC_STEMS:
        return None
    try:
        return card_for_url(best["url"])
    except Exception:
        return None


# Embedder of the /embed endpoint: the canonical one (rag.indexation.embedder),
# so the vectors live in the same space as the corpus. With a Gemini key that
# is the Gemini API and the local MiniLM model (torch) is never loaded here.
_embedder = None


def _get_embedder():
    global _embedder
    if _embedder is None:
        _embedder = get_embedder()
    return _embedder


def _sse(event_type: str, text: str) -> str:
    """Frame a semantic generation event as an SSE data line."""
    return f"data: {json.dumps({'type': event_type, 'text': text})}\n\n"


# --- Keeping /query/stream alive ------------------------------------------------
#
# The chat site gives up when no SSE event arrives for 25 s, and routing,
# rewriting, retrieval and the wait for the first token can take longer than
# that together (Gemini 503/504, then the fallback model). Each stage therefore
# runs in a worker thread while the response generator waits on it with a
# timeout: a status event goes out at every stage boundary, and again every
# _HEARTBEAT_INTERVAL_S while the stage is still running.

_HEARTBEAT_INTERVAL_S = float(os.getenv("QUERY_STREAM_HEARTBEAT_S", "10"))
# Longest the search may run before the stream ends with an error. The LLM
# stages are bounded by their own client timeouts.
_STAGE_TIMEOUT_S = float(os.getenv("QUERY_STAGE_TIMEOUT_S", "120"))
# Rewrite (when there is history) and retrieval start while the router LLM call
# runs, and are dropped if the message is routed off-topic. "0" turns it off.
_SPECULATIVE_SEARCH = os.getenv("QUERY_SPECULATIVE_SEARCH", "1").strip() != "0"

_stage_executor = ThreadPoolExecutor(
    max_workers=int(os.getenv("QUERY_STAGE_THREADS", "32")), thread_name_prefix="query-stage"
)


def _status(stage: str) -> str:
    """Progress event: sent when a stage starts, repeated as a heartbeat."""
    return f"data: {json.dumps({'type': 'status', 'stage': stage})}\n\n"


def _frame(event_type: str, text: str) -> str:
    return _status(text) if event_type == "status" else _sse(event_type, text)


def _submit(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
    """Run a blocking stage in a worker thread, with the caller's context."""
    context = contextvars.copy_context()
    return _stage_executor.submit(context.run, lambda: fn(*args, **kwargs))


def _wait(future: Future, stage: str, timeout: float | None = None) -> Generator[str, None, Any]:
    """Yield a heartbeat every _HEARTBEAT_INTERVAL_S until the stage is done,
    then return its result (or raise its exception). With ``timeout``, a stage
    still running after that many seconds raises TimeoutError."""
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        done, _ = wait_futures([future], timeout=_HEARTBEAT_INTERVAL_S)
        if done:
            return future.result()
        if deadline is not None and time.monotonic() >= deadline:
            # Heartbeats keep the client waiting for as long as we send them,
            # so a stage that never returns (lock wait, stuck search) must end
            # here: the caller turns this into the usual error event.
            future.cancel()
            raise TimeoutError(f"stage {stage!r} exceeded {timeout:.0f} s")
        yield _status(stage)


def _run_stage(stage: str, fn: Callable[..., Any], *args: Any, **kwargs: Any):
    """Announce a stage, run it off the response thread, keep the stream alive."""
    yield _status(stage)
    return (yield from _wait(_submit(fn, *args, **kwargs), stage))


def _discard(future: Future) -> None:
    """Drop a speculative result; its failure, if any, concerns nobody."""
    future.add_done_callback(lambda f: f.cancelled() or f.exception())


def _stream_with_heartbeat(
    make_events: Callable[[], Iterator[tuple[str, str]]], stage: str
) -> Iterator[tuple[str, str]]:
    """Relay generation events produced in a worker thread.

    Yields ("status", stage) whenever nothing arrived for
    _HEARTBEAT_INTERVAL_S: before the first token (primary model timing out,
    then the fallback) and during a pause in the middle of an answer. An
    exception raised by the producer is raised here, in order.
    """
    events: queue.Queue = queue.Queue()
    stop = threading.Event()

    def produce() -> None:
        try:
            iterator = make_events()
            try:
                for item in iterator:
                    if stop.is_set():
                        break
                    events.put(("event", item))
            finally:
                close = getattr(iterator, "close", None)
                if close:
                    close()
        except BaseException as exc:
            events.put(("error", exc))
        finally:
            events.put(("end", None))

    _submit(produce)
    try:
        while True:
            try:
                kind, payload = events.get(timeout=_HEARTBEAT_INTERVAL_S)
            except queue.Empty:
                yield ("status", stage)
                continue
            if kind == "event":
                yield payload
            elif kind == "error":
                raise payload
            else:
                return
    finally:
        # Client gone or answer complete: the producer stops at its next event.
        stop.set()


class _SearchPreparation:
    """Rewrite (with history), enrichment and retrieval for one question.

    Runs as one unit in a worker thread so it can start before the router has
    answered. `rewritten` is set once the rewrite step is over, which lets the
    stream report the stage really in progress.
    """

    def __init__(self, question: str, history: list, category: str | None):
        self.rewritten = threading.Event()
        self.future = _submit(self._run, question, history, category)

    def _run(self, question: str, history: list, category: str | None):
        try:
            # Rewrite the question using conversation history so the vector search
            # operates on a standalone, fully-resolved query instead of a
            # pronoun-laden follow-up.
            search_question = question
            if history:
                search_question = generation.rewrite_question_with_history(question, history)
        finally:
            self.rewritten.set()
        enriched = enrich_query(search_question, category=category)
        chunks = retrieval.retrieve(question=enriched.search_query, category=category, top_k=5)
        return search_question, enriched, chunks


def _sources_of(chunks: list) -> list[dict]:
    return [{"title": c.title, "url": c.url, "score": round(c.score, 4)} for c in chunks]


def _retrieval_error(
    request: QueryRequest, api_key: APIKeyRecord | str | None, t0: float, usage: dict
) -> Iterator[str]:
    latency_ms = int((time.monotonic() - t0) * 1000)
    log_query(
        request.question,
        request.language,
        request.category,
        False,
        0,
        latency_ms,
        api_key,
        **{**usage, "status": "error", "error": "retrieval"},
    )
    yield f"data: {json.dumps({'type': 'error', 'message': 'Retrieval error'})}\n\n"
    yield "data: [DONE]\n\n"


def _stream_off_topic(
    request: QueryRequest,
    question: str,
    api_key: APIKeyRecord | str | None,
    t0: float,
    usage: dict,
) -> Iterator[str]:
    yield _status("generating")
    for event_type, text in _stream_with_heartbeat(
        lambda: generation.stream_without_corpus(question, request.history or [], request.language),
        "generating",
    ):
        yield _frame(event_type, text)
    latency_ms = int((time.monotonic() - t0) * 1000)
    log_query(
        request.question, request.language, request.category, True, 0, latency_ms, api_key, **usage
    )
    yield f"data: {json.dumps({'type': 'sources', 'sources': [], 'latency_ms': latency_ms})}\n\n"
    yield "data: [DONE]\n\n"


def _run_image_query(request: QueryRequest) -> QueryGraphResult:
    """Image branch of /query: understand the image, search the corpus, then fall
    back to a vision-grounded answer when nothing relevant is found (bypasses the
    text-only graph, mirroring how /query/stream already handles its own flow)."""
    image = request.image
    assert image is not None
    search_question = generation.describe_image_question(
        image.mime_type, image.data, request.question
    )
    # The off-topic guard runs on what the image actually shows, not on request.question:
    # a trivial/empty typed question ("salut", "c'est quoi ?") is fine to answer from the
    # image, but an image whose content is itself off-topic (e.g. a code screenshot) must
    # still be redirected like a text-only off-topic message would be.
    if generation.route_query(search_question, request.history or []) == "off_topic":
        answer = generation.answer_without_corpus(
            request.question, request.history or [], request.language
        )
        return QueryGraphResult(
            answer=answer,
            chunks=[],
            is_off_topic=True,
            search_question=search_question,
            search_category=request.category,
            added_terms=(),
        )
    enriched = enrich_query(search_question, category=request.category)
    chunks = retrieval.retrieve(question=enriched.search_query, category=request.category, top_k=5)
    if chunks:
        answer = generation.build_answer_with_image(
            request.question,
            chunks,
            image.mime_type,
            image.data,
            history=request.history,
            language=request.language,
        )
    else:
        answer = generation.answer_from_image(
            image.mime_type,
            image.data,
            request.question,
            history=request.history,
            language=request.language,
        )
    return QueryGraphResult(
        answer=answer,
        chunks=chunks,
        is_off_topic=False,
        search_question=enriched.search_query,
        search_category=enriched.category,
        added_terms=enriched.added_terms,
    )


def _run_text_query(request: QueryRequest):
    """Run the query graph, translating local-language questions to French
    first; the answer is still written in request.language. Éwé/Kabiyè answers
    are queued for native-speaker review."""
    question = generation.question_for_pipeline(request.question, request.language)
    result = run_query_graph(
        question=question,
        category=request.category,
        language=request.language,
        history=request.history,
        answer_builder=partial(generation.build_answer, spoken=True) if request.spoken else None,
    )
    if not result.is_off_topic:
        queue_live_answer(request.language, request.question, question, result.answer)
    return result


def _usage(request: QueryRequest, http: Request, api_key: APIKeyRecord | str | None) -> dict:
    """Channel, input mode and hashed user of an HTTP question, for the usage stats."""
    channel = http_channel(http.headers, api_key)
    who = str(api_key.id) if isinstance(api_key, APIKeyRecord) else _get_client_ip(http)
    return {
        "channel": channel,
        "input_mode": "image" if request.image else "text",
        "user": user_hash(channel, who),
    }


@router.post("/query", response_model=QueryResponse)
async def query_corpus(
    request: QueryRequest,
    background_tasks: BackgroundTasks,
    http: Request,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
):
    """Query the Togolese corpus via RAG and return an answer with sources."""
    t0 = time.monotonic()
    usage = _usage(request, http, api_key)

    try:
        if request.image:
            result = await asyncio.to_thread(_run_image_query, request)
        else:
            result = await asyncio.to_thread(_run_text_query, request)
    except Exception:
        # Details stay in the logs: exception text can carry internal hosts.
        logger.exception("Query failed")
        await asyncio.to_thread(
            log_query,
            request.question,
            request.language,
            request.category,
            False,
            0,
            int((time.monotonic() - t0) * 1000),
            api_key,
            **{**usage, "status": "error", "error": "query failed"},
        )
        raise HTTPException(status_code=500, detail="Retrieval error") from None

    latency_ms = int((time.monotonic() - t0) * 1000)

    background_tasks.add_task(
        log_query,
        request.question,
        request.language,
        result.search_category,
        result.is_off_topic,
        len(result.chunks),
        latency_ms,
        api_key,
        **usage,
    )
    # Only show chunks that score above the display threshold as sources.
    # Chunks between retrieval min_score and this threshold still reach the model
    # as context but are not presented as citations (they may be borderline matches
    # that the model ignored in favour of general knowledge).
    display_sources = _display_sources(
        [{"title": c.title, "url": c.url, "score": round(c.score, 4)} for c in result.chunks]
    )
    return QueryResponse(
        answer=result.answer,
        sources=[Source(**src) for src in display_sources],
        model="togolm-rag-v1",
        latency_ms=latency_ms,
        procedure=_procedure_for(display_sources, request.question),
    )


def _stream_image_query(
    request: QueryRequest, api_key: APIKeyRecord | str | None, t0: float, usage: dict
) -> Iterator[str]:
    """Image branch of /query/stream: understand the image, search the corpus, then
    fall back to a vision-grounded answer when nothing relevant is found."""
    image = request.image
    assert image is not None
    history = request.history or []
    search_question = yield from _run_stage(
        "analyzing",
        generation.describe_image_question,
        image.mime_type,
        image.data,
        request.question,
    )
    # See _run_image_query: guard on what the image shows, not on request.question.
    route = yield from _run_stage("routing", generation.route_query, search_question, history)
    if route == "off_topic":
        yield from _stream_off_topic(request, request.question, api_key, t0, usage)
        return

    enriched = enrich_query(search_question, category=request.category)

    try:
        chunks = yield from _run_stage(
            "retrieving",
            retrieval.retrieve,
            question=enriched.search_query,
            category=request.category,
            top_k=5,
        )
    except Exception:
        logger.exception("Retrieval failed (stream)")
        yield from _retrieval_error(request, api_key, t0, usage)
        return

    sources = _sources_of(chunks)

    yield _status("generating")
    if llm_available():

        def answer_events() -> Iterator[tuple[str, str]]:
            if chunks:
                return generation.stream_answer_with_image(
                    request.question,
                    chunks,
                    image.mime_type,
                    image.data,
                    history,
                    max_output_tokens=request.max_tokens,
                    language=request.language,
                )
            return generation.stream_answer_from_image(
                image.mime_type,
                image.data,
                request.question,
                history,
                max_output_tokens=request.max_tokens,
                language=request.language,
            )

        try:
            for event_type, text in _stream_with_heartbeat(answer_events, "generating"):
                yield _frame(event_type, text)
        except Exception:
            events = (
                generation.stream_extractive(chunks) if chunks else iter([("chunk", _NO_RESULTS)])
            )
            for event_type, text in events:
                yield _sse(event_type, text)
    elif chunks:
        for event_type, text in generation.stream_extractive(chunks):
            yield _sse(event_type, text)
    else:
        yield _sse("chunk", _NO_RESULTS)

    latency_ms = int((time.monotonic() - t0) * 1000)
    log_query(
        request.question,
        request.language,
        enriched.category,
        False,
        len(chunks),
        latency_ms,
        api_key,
        **usage,
    )
    display_sources = _display_sources(sources)
    yield f"data: {json.dumps({'type': 'sources', 'sources': display_sources, 'latency_ms': latency_ms})}\n\n"
    yield "data: [DONE]\n\n"


def _stream_text_query(
    request: QueryRequest, api_key: APIKeyRecord | str | None, t0: float, usage: dict
) -> Iterator[str]:
    """Text branch of /query/stream."""
    history = request.history or []

    # Éwé/Kabiyè questions go through routing and retrieval in French.
    if request.language in LOCAL_LANGUAGES:
        question = yield from _run_stage(
            "translating", generation.question_for_pipeline, request.question, request.language
        )
    else:
        question = generation.question_for_pipeline(request.question, request.language)

    yield _status("routing")
    off_topic = is_trivially_off_topic(question, has_history=bool(history))
    search: _SearchPreparation | None = None
    if not off_topic:
        if _SPECULATIVE_SEARCH:
            # The search does not depend on the router's answer: start it now
            # and drop it if the message turns out to be off-topic.
            search = _SearchPreparation(question, history, request.category)
        try:
            route = yield from _wait(_submit(generation.route_query, question, history), "routing")
        except BaseException:
            if search:
                _discard(search.future)
            raise
        off_topic = route == "off_topic"
    if off_topic:
        if search:
            _discard(search.future)
        yield from _stream_off_topic(request, question, api_key, t0, usage)
        return

    if search is None:
        search = _SearchPreparation(question, history, request.category)
    if history and not search.rewritten.is_set():
        yield _status("rewriting")
        while not search.rewritten.wait(_HEARTBEAT_INTERVAL_S):
            yield _status("rewriting")
    try:
        yield _status("retrieving")
        search_question, enriched, chunks = yield from _wait(
            search.future, "retrieving", _STAGE_TIMEOUT_S
        )
    except Exception:
        logger.exception("Retrieval failed (stream)")
        yield from _retrieval_error(request, api_key, t0, usage)
        return

    sources = _sources_of(chunks)

    yield _status("generating")
    if llm_available():
        try:
            streamed: list[str] = []
            for event_type, text in _stream_with_heartbeat(
                lambda: generation.stream_answer(
                    question,
                    chunks,
                    history,
                    max_output_tokens=request.max_tokens,
                    language=request.language,
                    spoken=request.spoken,
                ),
                "generating",
            ):
                if event_type == "chunk":
                    streamed.append(text)
                yield _frame(event_type, text)
            queue_live_answer(request.language, request.question, question, "".join(streamed))
        except Exception:
            events = (
                generation.stream_extractive(chunks) if chunks else iter([("chunk", _NO_RESULTS)])
            )
            for event_type, text in events:
                yield _sse(event_type, text)
    elif chunks:
        for event_type, text in generation.stream_extractive(chunks):
            yield _sse(event_type, text)
    else:
        yield _sse("chunk", _NO_RESULTS)

    latency_ms = int((time.monotonic() - t0) * 1000)
    log_query(
        request.question,
        request.language,
        enriched.category,
        False,
        len(chunks),
        latency_ms,
        api_key,
        **usage,
    )
    display_sources = _display_sources(sources)
    event = {"type": "sources", "sources": display_sources, "latency_ms": latency_ms}
    procedure = _procedure_for(display_sources, search_question)
    if procedure:
        event["procedure"] = procedure
    yield f"data: {json.dumps(event)}\n\n"
    yield "data: [DONE]\n\n"


@router.post("/query/stream")
def stream_query(
    request: QueryRequest,
    http: Request,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
):
    """Stream a RAG answer via Server-Sent Events.

    Events (newline-delimited JSON after 'data: '):
      {type: 'status',   stage: str}
      {type: 'thinking', text: str}
      {type: 'chunk',    text: str}
      {type: 'sources',  sources: [...], latency_ms: int, procedure?: {...}}
      {type: 'error',    message: str}
    Terminated by: data: [DONE]

    'status' carries no answer text: it says which stage is running, so a client
    can show progress, and it keeps the connection alive. The first one is sent
    as soon as the request is accepted, one is sent at each stage boundary, and
    the current one is repeated about every 10 s (QUERY_STREAM_HEARTBEAT_S)
    while a stage is slow, including while waiting for the next answer token.
    Stages, in order (those in brackets only when they apply):
      [translating]  Éwé/Kabiyè question translated to French
      [analyzing]    attached image turned into a search question
      routing        on-topic or off-topic
      [rewriting]    follow-up made standalone, when there is history
      retrieving     corpus search (skipped for an off-topic message)
      generating     the answer; 'thinking'/'chunk' events follow
    Clients must ignore event types and stages they do not know.
    """

    usage = _usage(request, http, api_key)

    def generate():
        t0 = time.monotonic()
        if request.image:
            yield from _stream_image_query(request, api_key, t0, usage)
        else:
            yield from _stream_text_query(request, api_key, t0, usage)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/embed", response_model=EmbedResponse)
async def embed_text(request: EmbedRequest):
    """Generate an embedding vector for the provided text.

    Uses the embedder the corpus is indexed with, so the vector can be compared
    with corpus vectors; `model` in the response names it.
    """
    try:
        embedder = _get_embedder()
        vector = await asyncio.to_thread(embedder.encode_one, request.text)
    except Exception as exc:
        # Only the kind of failure is logged ("429 RESOURCE_EXHAUSTED", a class
        # name): never the text to embed, and not the provider's message,
        # which can carry internal details.
        logger.error("Embedding failed: %s (%s)", short_cause(exc), type(exc).__name__)
        raise HTTPException(status_code=500, detail="Embedding error") from None

    return EmbedResponse(
        embedding=vector,
        model=getattr(embedder, "model_id", "togolm-embed-v1"),
        token_count=len(request.text.split()),
    )


@router.post("/transcribe", response_model=TranscribeResponse)
async def transcribe(request: TranscribeRequest):
    """Transcribe a spoken question (Éwé and Kabiyè included).

    Browsers' built-in dictation has no Éwé or Kabiyè model, so clients send
    the recording and Gemini transcribes it. Returns the text in the language
    spoken plus a French translation. Has its own allowance: a spoken
    question counts as one query, whatever it takes to hear it and read the
    answer.
    """
    if not gemini_available():
        raise HTTPException(status_code=503, detail="Transcription unavailable.")
    try:
        result = await asyncio.to_thread(
            transcribe_audio,
            request.audio.mime_type,
            request.audio.data,
            request.language,
            request.translate,
        )
    except TranscriptionError:
        raise HTTPException(status_code=502, detail="Transcription failed, try again.")
    if not result["text"]:
        raise HTTPException(status_code=422, detail="No speech recognized.")
    return TranscribeResponse(
        text=result["text"],
        translation_fr=result["translation_fr"],
        language=request.language,
        spoken_language=result.get("spoken_language", ""),
    )


@router.post(
    "/speech",
    response_class=Response,
    responses={200: {"content": {"audio/mpeg": {}}, "description": "MP3 audio"}},
)
async def speech(request: SpeechRequest):
    """Read an answer aloud (MP3): French, English, Éwé or Kabiyè.

    Formatting and links are left out, and only the first sentences are read
    (about 450 characters). With `part`, the site asks for the short first
    sentence and the rest at the same time, and starts playing sooner.
    Does not count as a query (see /transcribe).
    """
    if not speech_available(request.language):
        raise HTTPException(status_code=503, detail="No voice available for this language.")
    try:
        audio = await asyncio.to_thread(speak, request.text, request.language, request.part)
    except SpeechLimitReached:
        raise HTTPException(status_code=503, detail="Voice limit reached for today.")
    except SpeechError as exc:
        logger.error("Speech failed (%s): %s", request.language, exc)
        raise HTTPException(status_code=502, detail="Speech failed, try again.")
    if audio is None:
        return Response(status_code=204)
    return Response(content=audio, media_type="audio/mpeg")
