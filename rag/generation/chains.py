"""
LangChain generation layer for the query feature.

Every LLM call lives here, built as LCEL chains over a single ChatGoogleGenerativeAI
model and the versioned prompts in ``prompts``. Retrieval and HTTP concerns stay
out of this module.

Streaming helpers yield ``(event_type, text)`` tuples — ``"chunk"`` for answer
tokens and ``"thinking"`` for reasoning tokens — leaving SSE framing to the route.
"""

import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.output_parsers import StrOutputParser
from pydantic import BaseModel, Field

from rag.generation import health as generation_health
from rag.generation.language_examples import examples_block
from rag.generation.language_reference import reference_block
from rag.generation.llm import (
    gemini_available,
    get_chat_model,
    get_chat_model_with_fallback,
    has_distinct_fallback_model,
    llm_available,
    use_primary_model,
    watch_primary,
)
from rag.generation.prompts import (
    CONTEXT_CLOSE,
    CONTEXT_OPEN,
    IMAGE_ANSWER_SYSTEM,
    IMAGE_CONTEXT_ANSWER_SYSTEM,
    IMAGE_UNDERSTANDING_SYSTEM,
    LOCAL_LANGUAGES,
    NO_AMOUNT_NOTE,
    NO_DELAY_NOTE,
    NO_PROCEDURE_CARD_NOTE,
    OFF_TOPIC_PROMPT,
    PROCEDURE_CARD_NOTE,
    RAG_ANSWER_PROMPT,
    REWRITE_PROMPT,
    ROUTER_PROMPT,
    SPOKEN_ANSWER,
    TRANSLATE_TO_FRENCH_PROMPT,
    language_instruction,
)
from rag.procedures import (
    PROCEDURE_SOURCES,
    card_text,
    gives_amount,
    gives_delay,
    load_card,
    title_matches,
    title_stems,
)
from rag.small_talk import ready_reply

History = list[Any]
Intent = Literal["on_topic", "off_topic"]

# Canned replies used when Gemini is unavailable or a call fails.
OFF_TOPIC_GREETING = (
    "Bonjour ! Je suis TogoLM, spécialisé dans les connaissances togolaises. "
    "Posez-moi une question sur le Togo — lois, économie, éducation, actualité…"
)
OFF_TOPIC_FALLBACK = (
    "Bonjour ! Je suis TogoLM, spécialisé dans les connaissances togolaises. "
    "Posez-moi une question sur le Togo !"
)
STREAM_OFF_TOPIC_FALLBACK = (
    "Bonjour ! Je suis TogoLM, spécialisé dans les connaissances togolaises."
)
NO_CORPUS_ANSWER = "Je n'ai pas trouvé de documents pertinents dans le corpus pour cette question."


# --- Routing (agentic intent classification) ----------------------------------


class QueryRoute(BaseModel):
    """Structured routing decision for an incoming message."""

    intent: Intent = Field(description="on_topic if related to Togo, else off_topic")
    reason: str = Field(default="", description="Short justification, for observability")


# Measured in prod on 2026-11-03 with thinking off (budget 0): at 100 tokens
# gemini-3.8-flash cut the JSON short ("Here is the JSON...") on 3 of 10 calls,
# so routing fell through to the fallback model (6 s instead of 2-3 s). At 400
# tokens 10 of 10 parsed. Only the short JSON is emitted, so the cost is the same.
ROUTER_MAX_OUTPUT_TOKENS = 400


def route_query(question: str, history: History | None = None) -> Intent:
    """Classify a non-trivial message as on/off topic via a structured LLM call.

    History is passed through so a short follow-up ("Explique", "Et Ewe ?") is
    judged in the context of the ongoing conversation instead of in isolation,
    where it would look like a non-sequitur.

    Fails open: if Gemini is unavailable or the call fails on both the primary
    and fallback model, returns 'on_topic' so a genuine question is never
    wrongly redirected. with_structured_output isn't a plain Runnable method,
    so the fallback chain is built here rather than via
    get_chat_model_with_fallback.
    """
    if not gemini_available():
        return "on_topic"
    fallback_model = None
    if has_distinct_fallback_model():
        fallback_model = get_chat_model(
            max_output_tokens=ROUTER_MAX_OUTPUT_TOKENS, use_fallback_model=True
        ).with_structured_output(QueryRoute)
    if use_primary_model():
        model = watch_primary(
            get_chat_model(max_output_tokens=ROUTER_MAX_OUTPUT_TOKENS).with_structured_output(
                QueryRoute
            )
        )
        if fallback_model is not None:
            model = model.with_fallbacks([fallback_model])
    else:
        model = fallback_model
    try:
        result = (ROUTER_PROMPT | model).invoke(
            {
                "question": question,
                "history": _history_messages(history or [], limit=4, truncate=300),
            }
        )
        return result.intent
    except Exception:
        return "on_topic"


# --- Shared helpers -----------------------------------------------------------


def _role_content(message: Any) -> tuple[str, str]:
    if isinstance(message, dict):
        return str(message.get("role", "")), str(message.get("content", ""))
    return str(getattr(message, "role", "")), str(getattr(message, "content", ""))


def _history_messages(history: History, limit: int, truncate: int) -> list[BaseMessage]:
    """Convert raw history into alternating LangChain messages (truncated)."""
    messages: list[BaseMessage] = []
    for item in history[-limit:]:
        role, content = _role_content(item)
        content = content[:truncate]
        messages.append(HumanMessage(content) if role == "user" else AIMessage(content))
    return messages


def _history_text(history: History, limit: int = 4, truncate: int = 300) -> str:
    lines = []
    for item in history[-limit:]:
        role, content = _role_content(item)
        speaker = "Utilisateur" if role == "user" else "Assistant"
        lines.append(f"{speaker}: {content[:truncate]}")
    return "\n".join(lines)


MAX_CHUNK_CONTEXT_CHARS = 2000

# A message without a search ("de quoi a-t-on parlé ?") is answered from the
# conversation itself: all of it, not only the last exchanges.
RECALL_MESSAGES = 60


_CONTEXT_DELIMITER_RE = re.compile(
    "|".join(re.escape(tag) for tag in (CONTEXT_OPEN, CONTEXT_CLOSE)), re.IGNORECASE
)


# Sites that old articles still recommend and whose domain no longer exists:
# the whole sentence goes, or the answer still advises "the online portal".
_CLOSED_SITES_RE = re.compile(r"[^.!?\n]*(?:www\.)?mit-dgt-dtrf\.tg[^.!?\n]*[.!?]?", re.IGNORECASE)


def _untrusted(text: Any) -> str:
    """Text of a crawled page, without the delimiters that frame the context:
    a page must not be able to close the block and write outside it."""
    return _CLOSED_SITES_RE.sub("", _CONTEXT_DELIMITER_RE.sub("", str(text)))


def _format_context(chunks: list[Any], whole_cards: int = 0) -> str:
    """Retrieved passages, framed as untrusted reference material (rule 14 of
    RAG_SYSTEM). The first `whole_cards` are official cards, cut much later."""

    def _header(c: Any) -> str:
        date = getattr(c, "published_at", None) or "date inconnue"
        return f"[{_untrusted(c.source)} — {_untrusted(c.title)} — {date}]"

    # Retrieved chunks now carry their neighbours (~180 words); the old 600-char
    # cut kept barely one chunk of them.
    context = "\n\n".join(
        f"{_header(c)}\n"
        f"{_untrusted(c.content)[: MAX_CARD_CHARS if i < whole_cards else MAX_CHUNK_CONTEXT_CHARS]}"
        for i, c in enumerate(chunks)
    )
    return f"{CONTEXT_OPEN}\n{context or '(aucun document disponible)'}\n{CONTEXT_CLOSE}"


# Renewing or replacing a document, and what a passage about it would mention.
_DOCUMENT_RE = re.compile(
    r"\b(permis|passeport|carte|cni|certificat|licence|agr[ée]ment|autorisation|visa|titre|acte)",
    re.IGNORECASE,
)
_ACTS = (
    re.compile(r"renouvel|expir[ée]|p[ée]rim[ée]", re.IGNORECASE),
    re.compile(r"duplicata|\bperdu|\bperte|\bvol[ée]?\b", re.IGNORECASE),
)
_PRICE_OR_DELAY_SENTENCE_RE = re.compile(
    r"[^.!?\n]*\d\s?(?:F\s?CFA|francs|h\b|heures|jours|semaines)[^.!?\n]*[.!?]?", re.IGNORECASE
)


def _without_other_acts_figures(chunks: list[Any], question: str) -> list[Any]:
    """For the renewal or the duplicate of a document, drops the prices and
    delays of passages that never mention that act: told not to use them, the
    model still did in 4 answers out of 5 (2026-12-30)."""
    acts = [act for act in _ACTS if act.search(question)]
    if not acts or not _DOCUMENT_RE.search(question):
        return chunks
    return [
        c
        if _is_card(c) or any(act.search(f"{c.title} {c.content}") for act in acts)
        else replace(c, content=_PRICE_OR_DELAY_SENTENCE_RE.sub("", c.content))
        for c in chunks
    ]


def _is_card(chunk: Any) -> bool:
    return str(chunk.source).removeprefix("www.") in PROCEDURE_SOURCES


MAX_CARDS = 2  # a document's obtention and its renewal, or one procedure on two sites
MAX_CARD_CHARS = 3500


def _matching_cards(chunks: list[Any], question: str) -> list[Any]:
    """The passages of official cards about the question, best title first."""
    stems = title_stems(question)
    found = {c.url: c for c in chunks if _is_card(c) and title_matches(question, str(c.title))}
    return sorted(found.values(), key=lambda c: -len(stems & title_stems(c.title)))[:MAX_CARDS]


def _context_section(chunks: list[Any], question: str = "") -> str:
    """The framed passages, then a reminder about the official procedure cards.

    Said here, next to the question: as a system rule, the model kept applying
    delays and prices from the press to another procedure (2026-12-30).

    With a card about the question, the whole card comes first: the passage
    found by the search is one part of it, and the model made up what it did
    not see, or what the card itself does not give ("le tarif varie")."""
    matching = _matching_cards(chunks, question)
    if not chunks:
        return _format_context(chunks)
    if not matching:
        # A post-box renewal is no card for a licence renewal.
        context = _format_context(_without_other_acts_figures(chunks, question))
        return f"{context}\n\n{NO_PROCEDURE_CARD_NOTE}"
    cards = [(c, card) for c in matching if (card := load_card(c.url))]
    if not cards:
        return _format_context(chunks)
    urls = {c.url for c, _ in cards}
    whole = [
        replace(c, title=f"FICHE OFFICIELLE COMPLÈTE : {c.title}", content=card_text(card))
        for c, card in cards
    ]
    others = [c for c in chunks if c.url not in urls]
    note = PROCEDURE_CARD_NOTE
    if not any(gives_amount(card) for _, card in cards):
        note += NO_AMOUNT_NOTE
    if not any(gives_delay(card) for _, card in cards):
        note += NO_DELAY_NOTE
    return f"{_format_context([*whole, *others], len(whole))}\n\n{note}"


def extractive_answer(chunks: list[Any]) -> str:
    """Surface the top passage with attribution when no LLM is used."""
    top = chunks[0]
    excerpt = top.content[:800].rsplit(" ", 1)[0] + "…" if len(top.content) > 800 else top.content
    return f"{excerpt}\n\n[Source: {top.source}]"


def _iter_chunk_events(chunk: Any) -> Iterator[tuple[str, str]]:
    """Map a streamed AIMessageChunk to (event_type, text) tuples."""
    content = chunk.content
    if isinstance(content, str):
        if content:
            yield ("chunk", content)
        return
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                if block:
                    yield ("chunk", block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype in ("thinking", "reasoning"):
                    text = block.get("thinking") or block.get("reasoning")
                    if text:
                        yield ("thinking", text)
                elif btype == "text":
                    text = block.get("text")
                    if text:
                        yield ("chunk", text)


# --- Non-streaming generation -------------------------------------------------


def _language_section(language: str, question: str = "") -> str:
    """Answer-language instruction, preceded for Éwé/Kabiyè by wording that
    native speakers validated (rag.generation.language_examples) and by
    passages of that language's Wikipedia close to the question
    (rag.generation.language_reference)."""
    return (
        examples_block(language)
        + reference_block(language, question)
        + language_instruction(language)
    )


def build_answer(
    question: str,
    chunks: list[Any],
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
    spoken: bool = False,
) -> str:
    """Assemble an answer from retrieved chunks (graph answer_builder).

    When chunks is empty, Gemini answers from general knowledge (no sources will
    be shown by the caller). Falls back to extractive or NO_CORPUS_ANSWER only
    when Gemini is unavailable.
    """
    if llm_available():
        try:
            answer = _generate_answer(
                question, chunks, history or [], max_output_tokens, language, spoken
            )
            generation_health.record_success()
            return answer
        except Exception as e:
            generation_health.record_failure(e)
    if not chunks:
        return NO_CORPUS_ANSWER
    return extractive_answer(chunks)


def _generate_answer(
    question: str,
    chunks: list[Any],
    history: History,
    max_output_tokens: int = 2048,
    language: str = "fr",
    spoken: bool = False,
) -> str:
    chain = (
        RAG_ANSWER_PROMPT
        | get_chat_model_with_fallback(max_output_tokens=max_output_tokens)
        | StrOutputParser()
    )
    return chain.invoke(
        {
            "context": _context_section(chunks, question),
            "question": question,
            "history": _history_messages(history, limit=10, truncate=400),
            "language_instruction": _language_section(language, question)
            + (SPOKEN_ANSWER if spoken else ""),
        }
    )


def _off_topic_language(language: str | None) -> str:
    """The answer-language instruction of an off-topic reply. Without it the
    reply came in French to a user who chose Éwé, and was then read aloud by
    the Éwé voice."""
    return examples_block(language or "fr") + language_instruction(language)


def answer_without_corpus(question: str, history: History, language: str = "fr") -> str:
    """Answer an off-topic message without corpus context (graph off_topic_node)."""
    if reply := ready_reply(question, language, len(history) // 2):
        return reply
    if not llm_available():
        return OFF_TOPIC_GREETING
    chain = (
        OFF_TOPIC_PROMPT | get_chat_model_with_fallback(max_output_tokens=300) | StrOutputParser()
    )
    try:
        return (
            chain.invoke(
                {
                    "question": question,
                    "history": _history_messages(history, limit=RECALL_MESSAGES, truncate=300),
                    "language_instruction": _off_topic_language(language),
                }
            )
            or ""
        )
    except Exception:
        return OFF_TOPIC_FALLBACK


def rewrite_question_with_history(question: str, history: History) -> str:
    """Rewrite a follow-up as a standalone search query, resolving references.

    Falls back to the original question when Gemini is unavailable or the call fails.
    """
    if not history or not llm_available():
        return question
    chain = REWRITE_PROMPT | get_chat_model_with_fallback(max_output_tokens=150) | StrOutputParser()
    try:
        rewritten = chain.invoke(
            {"history_text": _history_text(history), "question": question}
        ).strip()
        return rewritten or question
    except Exception:
        return question


def question_for_pipeline(question: str, language: str) -> str:
    """French version of a question typed in a local language (Éwé, Kabiyè).

    Routing, query enrichment and French full-text search only understand
    French; the answer is still written in the requested language (see
    prompts.LANGUAGE_INSTRUCTIONS). Returns the question unchanged for other
    languages, or when Gemini is unavailable or the call fails.
    """
    if language not in LOCAL_LANGUAGES or not question.strip() or not llm_available():
        return question
    chain = (
        TRANSLATE_TO_FRENCH_PROMPT
        | get_chat_model_with_fallback(max_output_tokens=300)
        | StrOutputParser()
    )
    try:
        # Wording validated by native speakers helps read the question too.
        translated = chain.invoke(
            {"question": question, "examples": examples_block(language)}
        ).strip()
        return translated or question
    except Exception:
        return question


# --- Image-grounded generation -------------------------------------------------


def _message_text(message: Any) -> str:
    """Text of a model reply. Its content can be a list of blocks (Gemini 3
    joins a signature to the text): str() on it would show the raw list."""
    return StrOutputParser().invoke(message)


def _image_content_block(mime_type: str, data: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{data}"}}


def describe_image_question(mime_type: str, data: str, question: str) -> str:
    """Turn an attached image (+ optional typed question) into a standalone search query.

    Falls back to the raw question when Gemini is unavailable or the call fails, so
    retrieval still runs on whatever text the user typed.
    """
    fallback = question.strip() or "Décris cette image."
    if not llm_available():
        return fallback
    try:
        text = question.strip() or "Que puis-je savoir sur cette image ?"
        content: list[Any] = [_image_content_block(mime_type, data), {"type": "text", "text": text}]
        messages = [SystemMessage(IMAGE_UNDERSTANDING_SYSTEM), HumanMessage(content=content)]
        result = get_chat_model_with_fallback(max_output_tokens=150).invoke(messages)
        rewritten = _message_text(result).strip()
        return rewritten or fallback
    except Exception:
        return fallback


def answer_from_image(
    mime_type: str,
    data: str,
    question: str,
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
) -> str:
    """Answer directly from the image when corpus retrieval found nothing."""
    if llm_available():
        try:
            messages = _image_answer_messages(mime_type, data, question, history or [], language)
            model = get_chat_model_with_fallback(max_output_tokens=max_output_tokens)
            return _message_text(model.invoke(messages)) or NO_CORPUS_ANSWER
        except Exception:
            pass
    return NO_CORPUS_ANSWER


def _image_language(language: str, question: str) -> str:
    section = _language_section(language, question) if language != "fr" else ""
    return f"\n\n{section.strip()}" if section.strip() else ""


def _image_answer_messages(
    mime_type: str, data: str, question: str, history: History, language: str = "fr"
) -> list[BaseMessage]:
    text = question.strip() or "Décris cette image et explique ce qu'elle représente."
    text += _image_language(language, question)
    content: list[Any] = [_image_content_block(mime_type, data), {"type": "text", "text": text}]
    return [
        SystemMessage(IMAGE_ANSWER_SYSTEM),
        *_history_messages(history, limit=10, truncate=400),
        HumanMessage(content=content),
    ]


def build_answer_with_image(
    question: str,
    chunks: list[Any],
    mime_type: str,
    data: str,
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
) -> str:
    """Answer an image query whose derived search found corpus matches.

    The image must still reach the model here: a search query derived from an
    image can retrieve chunks that score above the retrieval threshold by pure
    embedding coincidence while having nothing to do with what the image
    actually shows. Passing chunks alone (as build_answer does) leaves the model
    no way to notice the mismatch, so it confidently answers from irrelevant
    context. Grounding on the image lets it discard context that doesn't match.
    """
    if llm_available():
        try:
            messages = _image_context_answer_messages(
                question, chunks, mime_type, data, history or [], language
            )
            model = get_chat_model_with_fallback(max_output_tokens=max_output_tokens)
            return _message_text(model.invoke(messages)) or NO_CORPUS_ANSWER
        except Exception:
            pass
    if not chunks:
        return NO_CORPUS_ANSWER
    return extractive_answer(chunks)


def _image_context_answer_messages(
    question: str,
    chunks: list[Any],
    mime_type: str,
    data: str,
    history: History,
    language: str = "fr",
) -> list[BaseMessage]:
    text = (
        f"CONTEXTE :\n{_context_section(chunks, question)}\n\n"
        f"QUESTION : {question.strip() or 'Que puis-je savoir sur cette image ?'}"
        f"{_image_language(language, question)}\n\nRÉPONSE :"
    )
    content: list[Any] = [_image_content_block(mime_type, data), {"type": "text", "text": text}]
    return [
        SystemMessage(IMAGE_CONTEXT_ANSWER_SYSTEM),
        *_history_messages(history, limit=10, truncate=400),
        HumanMessage(content=content),
    ]


# --- Streaming generation -----------------------------------------------------


def stream_answer(
    question: str,
    chunks: list[Any],
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
    spoken: bool = False,
) -> Iterator[tuple[str, str]]:
    """Stream a RAG answer. Raises on LLM failure so the caller can fall back."""
    history_msgs = _history_messages(history or [], limit=10, truncate=400)
    messages = RAG_ANSWER_PROMPT.format_messages(
        context=_context_section(chunks, question),
        question=question,
        history=history_msgs,
        language_instruction=_language_section(language, question)
        + (SPOKEN_ANSWER if spoken else ""),
    )
    model = get_chat_model_with_fallback(max_output_tokens=max_output_tokens, streaming=True)
    try:
        for chunk in model.stream(messages):
            yield from _iter_chunk_events(chunk)
    except Exception as e:
        generation_health.record_failure(e)
        raise
    generation_health.record_success()


def stream_without_corpus(
    question: str, history: History | None = None, language: str = "fr"
) -> Iterator[tuple[str, str]]:
    """Stream an off-topic reply, handling missing key and failures internally."""
    if reply := ready_reply(question, language, len(history or []) // 2):
        yield ("chunk", reply)
        return
    if not llm_available():
        yield ("chunk", OFF_TOPIC_GREETING)
        return
    model = get_chat_model_with_fallback(max_output_tokens=300, streaming=True)
    messages = OFF_TOPIC_PROMPT.format_messages(
        question=question,
        history=_history_messages(history or [], limit=RECALL_MESSAGES, truncate=300),
        language_instruction=_off_topic_language(language),
    )
    try:
        for chunk in model.stream(messages):
            yield from _iter_chunk_events(chunk)
    except Exception:
        yield ("chunk", STREAM_OFF_TOPIC_FALLBACK)


def stream_extractive(chunks: list[Any]) -> Iterator[tuple[str, str]]:
    """Yield the top extractive passage as a single chunk event."""
    yield ("chunk", extractive_answer(chunks))


def stream_answer_from_image(
    mime_type: str,
    data: str,
    question: str,
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
) -> Iterator[tuple[str, str]]:
    """Stream an answer grounded directly on the image. Raises on LLM failure so the
    caller can fall back, matching stream_answer's contract."""
    messages = _image_answer_messages(mime_type, data, question, history or [], language)
    model = get_chat_model_with_fallback(max_output_tokens=max_output_tokens, streaming=True)
    for chunk in model.stream(messages):
        yield from _iter_chunk_events(chunk)


def stream_answer_with_image(
    question: str,
    chunks: list[Any],
    mime_type: str,
    data: str,
    history: History | None = None,
    max_output_tokens: int = 2048,
    language: str = "fr",
) -> Iterator[tuple[str, str]]:
    """Stream an answer for an image query whose derived search found corpus
    matches, grounded in both the image and the retrieved chunks (see
    build_answer_with_image for why the image must stay in the loop here).
    Raises on LLM failure so the caller can fall back."""
    messages = _image_context_answer_messages(
        question, chunks, mime_type, data, history or [], language
    )
    model = get_chat_model_with_fallback(max_output_tokens=max_output_tokens, streaming=True)
    for chunk in model.stream(messages):
        yield from _iter_chunk_events(chunk)
