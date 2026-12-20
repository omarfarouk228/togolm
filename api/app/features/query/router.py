"""
POST /v1/query        — RAG query endpoint (full response)
POST /v1/query/stream — RAG query endpoint (SSE stream)
POST /v1/embed        — Embedding endpoint

HTTP layer only: validate, delegate to the query feature modules, shape the
response. Classification, generation, retrieval and logging live elsewhere.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Iterator

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse

from api.app.core.auth import APIKeyRecord, get_api_key
from api.app.features.query.querylog import log_query
from api.app.features.query.schemas import (
    EmbedRequest,
    EmbedResponse,
    QueryRequest,
    QueryResponse,
    Source,
    TranscribeRequest,
    TranscribeResponse,
)
from rag import generation, retrieval
from rag.generation import rewrite_question_with_history
from rag.generation.audio import TranscriptionError, transcribe_audio
from rag.generation.health import short_cause
from rag.generation.language_examples import queue_live_answer
from rag.generation.llm import gemini_available, llm_available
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
        answer = generation.answer_without_corpus(request.question, request.history or [])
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
            request.question, chunks, image.mime_type, image.data, history=request.history
        )
    else:
        answer = generation.answer_from_image(
            image.mime_type, image.data, request.question, history=request.history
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
    )
    if not result.is_off_topic:
        queue_live_answer(request.language, request.question, question, result.answer)
    return result


@router.post("/query", response_model=QueryResponse)
async def query_corpus(
    request: QueryRequest,
    background_tasks: BackgroundTasks,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
):
    """Query the Togolese corpus via RAG and return an answer with sources."""
    t0 = time.monotonic()

    try:
        if request.image:
            result = await asyncio.to_thread(_run_image_query, request)
        else:
            result = await asyncio.to_thread(_run_text_query, request)
    except Exception:
        # Details stay in the logs: exception text can carry internal hosts.
        logger.exception("Query failed")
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
    request: QueryRequest, api_key: APIKeyRecord | str | None, t0: float
) -> Iterator[str]:
    """Image branch of /query/stream: understand the image, search the corpus, then
    fall back to a vision-grounded answer when nothing relevant is found."""
    image = request.image
    assert image is not None
    search_question = generation.describe_image_question(
        image.mime_type, image.data, request.question
    )
    # See _run_image_query: guard on what the image shows, not on request.question.
    if generation.route_query(search_question, request.history or []) == "off_topic":
        for event_type, text in generation.stream_without_corpus(
            request.question, request.history or []
        ):
            yield _sse(event_type, text)
        latency_ms = int((time.monotonic() - t0) * 1000)
        log_query(
            request.question, request.language, request.category, True, 0, latency_ms, api_key
        )
        yield f"data: {json.dumps({'type': 'sources', 'sources': [], 'latency_ms': latency_ms})}\n\n"
        yield "data: [DONE]\n\n"
        return

    enriched = enrich_query(search_question, category=request.category)

    try:
        chunks = retrieval.retrieve(
            question=enriched.search_query, category=request.category, top_k=5
        )
    except Exception:
        logger.exception("Retrieval failed (stream)")
        yield f"data: {json.dumps({'type': 'error', 'message': 'Retrieval error'})}\n\n"
        yield "data: [DONE]\n\n"
        return

    sources = [{"title": c.title, "url": c.url, "score": round(c.score, 4)} for c in chunks]

    if llm_available():
        try:
            events = (
                generation.stream_answer_with_image(
                    request.question,
                    chunks,
                    image.mime_type,
                    image.data,
                    request.history or [],
                    max_output_tokens=request.max_tokens,
                )
                if chunks
                else generation.stream_answer_from_image(
                    image.mime_type,
                    image.data,
                    request.question,
                    request.history or [],
                    max_output_tokens=request.max_tokens,
                )
            )
            for event_type, text in events:
                yield _sse(event_type, text)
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
    )
    display_sources = _display_sources(sources)
    yield f"data: {json.dumps({'type': 'sources', 'sources': display_sources, 'latency_ms': latency_ms})}\n\n"
    yield "data: [DONE]\n\n"


@router.post("/query/stream")
def stream_query(
    request: QueryRequest,
    api_key: APIKeyRecord | str | None = Depends(get_api_key),
):
    """Stream a RAG answer via Server-Sent Events.

    Events (newline-delimited JSON after 'data: '):
      {type: 'thinking', text: str}
      {type: 'chunk',    text: str}
      {type: 'sources',  sources: [...], latency_ms: int, procedure?: {...}}
      {type: 'error',    message: str}
    Terminated by: data: [DONE]
    """

    def generate():
        t0 = time.monotonic()

        if request.image:
            yield from _stream_image_query(request, api_key, t0)
            return

        # Éwé/Kabiyè questions go through routing and retrieval in French.
        question = generation.question_for_pipeline(request.question, request.language)

        off_topic = is_trivially_off_topic(question, has_history=bool(request.history)) or (
            generation.route_query(question, request.history or []) == "off_topic"
        )
        if off_topic:
            for event_type, text in generation.stream_without_corpus(
                question, request.history or []
            ):
                yield _sse(event_type, text)
            latency_ms = int((time.monotonic() - t0) * 1000)
            log_query(
                request.question, request.language, request.category, True, 0, latency_ms, api_key
            )
            yield f"data: {json.dumps({'type': 'sources', 'sources': [], 'latency_ms': latency_ms})}\n\n"
            yield "data: [DONE]\n\n"
            return

        # Rewrite the question using conversation history so the vector search
        # operates on a standalone, fully-resolved query instead of a pronoun-laden follow-up.
        search_question = question
        if request.history:
            search_question = rewrite_question_with_history(question, request.history)
        enriched = enrich_query(search_question, category=request.category)

        try:
            chunks = retrieval.retrieve(
                question=enriched.search_query, category=request.category, top_k=5
            )
        except Exception:
            logger.exception("Retrieval failed (stream)")
            yield f"data: {json.dumps({'type': 'error', 'message': 'Retrieval error'})}\n\n"
            yield "data: [DONE]\n\n"
            return

        sources = [{"title": c.title, "url": c.url, "score": round(c.score, 4)} for c in chunks]

        if llm_available():
            try:
                streamed: list[str] = []
                for event_type, text in generation.stream_answer(
                    question,
                    chunks,
                    request.history or [],
                    max_output_tokens=request.max_tokens,
                    language=request.language,
                ):
                    if event_type == "chunk":
                        streamed.append(text)
                    yield _sse(event_type, text)
                queue_live_answer(request.language, request.question, question, "".join(streamed))
            except Exception:
                events = (
                    generation.stream_extractive(chunks)
                    if chunks
                    else iter([("chunk", _NO_RESULTS)])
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
        )
        display_sources = _display_sources(sources)
        event = {"type": "sources", "sources": display_sources, "latency_ms": latency_ms}
        procedure = _procedure_for(display_sources, search_question)
        if procedure:
            event["procedure"] = procedure
        yield f"data: {json.dumps(event)}\n\n"
        yield "data: [DONE]\n\n"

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
    spoken plus a French translation. Counts toward the query rate limit.
    """
    if not gemini_available():
        raise HTTPException(status_code=503, detail="Transcription unavailable.")
    try:
        result = await asyncio.to_thread(
            transcribe_audio, request.audio.mime_type, request.audio.data, request.language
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
