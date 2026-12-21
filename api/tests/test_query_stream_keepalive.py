"""
/v1/query/stream keeps the connection alive: a status event as soon as the
request is accepted, one per stage, and a heartbeat while a stage is slow.

The chat site drops the answer when no SSE event arrives for 25 s. Slow stages
are simulated with threading.Event (released by the test once it has seen the
heartbeats), never with real sleeps; the heartbeat interval is patched to 10 ms.
"""

import json
import threading
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from api.app.core.rate_limit import check_rate_limit
from api.app.features.query import router as query_router
from api.app.features.query.schemas import QueryRequest
from api.app.main import app
from rag.retrieval import RetrievedChunk

client = TestClient(app)

FAKE_CHUNK = RetrievedChunk(
    title="Constitution du Togo",
    url="https://assemblee-nationale.tg/constitution",
    source="assemblee-nationale.tg",
    category="legal",
    content="Le Togo est une République. Le Chef de l'État est le Président.",
    score=0.91,
)
FAKE_IMAGE = {"mime_type": "image/jpeg", "data": "ZmFrZS1pbWFnZS1ieXRlcw=="}
QUESTION = "Quel est le régime politique du Togo ?"
HISTORY = [
    {"role": "user", "content": "Comment fonctionne le système éducatif au Togo ?"},
    {"role": "assistant", "content": "Le système comprend le primaire..."},
]
# Generous bound for "the other thread got there": only reached on a failure.
WAIT_S = 5


@pytest.fixture(scope="module", autouse=True)
def disable_rate_limit():
    app.dependency_overrides[check_rate_limit] = lambda: None
    yield
    app.dependency_overrides.pop(check_rate_limit, None)


@pytest.fixture(autouse=True)
def fast_and_offline(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
    monkeypatch.setattr(query_router, "_HEARTBEAT_INTERVAL_S", 0.01)
    monkeypatch.setattr(query_router, "_SPECULATIVE_SEARCH", True)
    monkeypatch.setattr(query_router, "log_query", lambda *args, **kwargs: None)
    monkeypatch.setattr(query_router, "queue_live_answer", lambda *args, **kwargs: None)


def _event(frame: str):
    assert frame.startswith("data: ") and frame.endswith("\n\n")
    payload = frame[len("data: ") :].strip()
    return payload if payload == "[DONE]" else json.loads(payload)


def _events(text: str) -> list:
    return [_event(frame + "\n\n") for frame in text.split("\n\n") if frame]


def _stages(events: list) -> list[str]:
    """Stages in order of appearance, heartbeats (repeats) folded."""
    stages: list[str] = []
    for e in events:
        if isinstance(e, dict) and e.get("type") == "status" and stages[-1:] != [e["stage"]]:
            stages.append(e["stage"])
    return stages


def _types(events: list) -> list[str]:
    """Event types in order, consecutive repeats folded."""
    types: list[str] = []
    for e in events:
        kind = e if isinstance(e, str) else e["type"]
        if types[-1:] != [kind]:
            types.append(kind)
    return types


def _text_stream(**body):
    request = QueryRequest(**{"question": QUESTION, **body})
    return query_router._stream_text_query(request, None, 0.0, {})


def _answer(*events):
    return lambda *args, **kwargs: iter(events)


class TestEventSequence:
    def test_on_topic_question(self):
        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]),
            patch(
                "rag.generation.stream_answer",
                side_effect=_answer(
                    ("thinking", "hmm"), ("chunk", "Une "), ("chunk", "République.")
                ),
            ),
        ):
            resp = client.post("/v1/query/stream", json={"question": QUESTION})
        events = _events(resp.text)
        assert events[0] == {"type": "status", "stage": "routing"}
        assert _stages(events) == ["routing", "retrieving", "generating"]
        # What the client already relied on is unchanged, and still last.
        assert [e for e in events if isinstance(e, str) or e["type"] != "status"] == [
            {"type": "thinking", "text": "hmm"},
            {"type": "chunk", "text": "Une "},
            {"type": "chunk", "text": "République."},
            {
                "type": "sources",
                "sources": [{"title": FAKE_CHUNK.title, "url": FAKE_CHUNK.url, "score": 0.91}],
                "latency_ms": events[-2]["latency_ms"],
            },
            "[DONE]",
        ]
        assert resp.text.endswith("data: [DONE]\n\n")

    def test_follow_up_reports_the_rewrite(self):
        rewrite_may_finish = threading.Event()

        def slow_rewrite(question, history):
            assert rewrite_may_finish.wait(WAIT_S)
            return "Régime politique du Togo"

        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.generation.rewrite_question_with_history", side_effect=slow_rewrite),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]) as retrieve,
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            stream = _text_stream(history=HISTORY)
            seen = []
            for frame in stream:
                seen.append(_event(frame))
                if seen[-2:] == [{"type": "status", "stage": "rewriting"}] * 2:
                    rewrite_may_finish.set()  # two in a row: boundary, then a heartbeat
        assert _stages(seen) == ["routing", "rewriting", "retrieving", "generating"]
        assert _types(seen) == ["status", "chunk", "sources", "[DONE]"]
        # The search ran on the rewritten question.
        assert "regime politique du togo" in retrieve.call_args.kwargs["question"]

    def test_local_language_question_reports_the_translation(self):
        with (
            patch("rag.generation.question_for_pipeline", return_value=QUESTION) as translate,
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[]),
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Ŋuɖoɖo"))),
        ):
            events = [_event(f) for f in _text_stream(question="Togo ƒe dukplɔla?", language="ee")]
        translate.assert_called_once_with("Togo ƒe dukplɔla?", "ee")
        assert events[0] == {"type": "status", "stage": "translating"}
        assert _stages(events) == ["translating", "routing", "retrieving", "generating"]

    def test_greeting_skips_router_and_search(self):
        with (
            patch("rag.generation.route_query") as route,
            patch("rag.retrieval.retrieve") as retrieve,
            patch("rag.generation.stream_without_corpus", side_effect=_answer(("chunk", "Salut"))),
        ):
            resp = client.post("/v1/query/stream", json={"question": "Bonjour !"})
        events = _events(resp.text)
        assert _stages(events) == ["routing", "generating"]
        assert _types(events) == ["status", "chunk", "sources", "[DONE]"]
        route.assert_not_called()
        retrieve.assert_not_called()


class TestHeartbeat:
    def test_status_is_sent_before_any_slow_stage_runs(self):
        with (
            patch("rag.generation.route_query") as route,
            patch("rag.generation.rewrite_question_with_history") as rewrite,
            patch("rag.retrieval.retrieve") as retrieve,
        ):
            stream = _text_stream(history=HISTORY)
            first = _event(next(stream))
            # Nothing slow has started yet: the client's stall timer is re-armed
            # before the router, the rewrite or the search are even called.
            route.assert_not_called()
            rewrite.assert_not_called()
            retrieve.assert_not_called()
            stream.close()
        assert first == {"type": "status", "stage": "routing"}

    def test_heartbeat_while_the_router_is_slow(self):
        router_may_answer = threading.Event()

        def slow_route(question, history):
            assert router_may_answer.wait(WAIT_S)
            return "on_topic"

        with (
            patch("rag.generation.route_query", side_effect=slow_route),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]),
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            stream = _text_stream()
            # Boundary event, then heartbeats for as long as the router hangs.
            waiting = [_event(next(stream)) for _ in range(4)]
            assert waiting == [{"type": "status", "stage": "routing"}] * 4
            router_may_answer.set()
            rest = [_event(frame) for frame in stream]
        assert _stages(waiting + rest) == ["routing", "retrieving", "generating"]
        assert _types(rest)[-3:] == ["chunk", "sources", "[DONE]"]

    def test_heartbeat_while_retrieval_is_slow(self):
        search_may_finish = threading.Event()

        def slow_retrieve(**kwargs):
            assert search_may_finish.wait(WAIT_S)
            return [FAKE_CHUNK]

        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", side_effect=slow_retrieve),
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            seen = []
            for frame in _text_stream():
                seen.append(_event(frame))
                if seen[-3:] == [{"type": "status", "stage": "retrieving"}] * 3:
                    search_may_finish.set()
        assert _stages(seen) == ["routing", "retrieving", "generating"]
        assert seen.count({"type": "status", "stage": "retrieving"}) >= 3

    def test_heartbeat_while_waiting_for_the_first_token_and_between_tokens(self):
        first_token = threading.Event()
        second_token = threading.Event()

        def slow_answer(*args, **kwargs):
            assert first_token.wait(WAIT_S)
            yield ("chunk", "Une ")
            assert second_token.wait(WAIT_S)
            yield ("chunk", "République.")

        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]),
            patch("rag.generation.stream_answer", side_effect=slow_answer),
        ):
            seen = []
            for frame in _text_stream():
                seen.append(_event(frame))
                if seen[-3:] == [{"type": "status", "stage": "generating"}] * 3:
                    (second_token if first_token.is_set() else first_token).set()
        generating = {"type": "status", "stage": "generating"}
        first = seen.index({"type": "chunk", "text": "Une "})
        second = seen.index({"type": "chunk", "text": "République."})
        assert seen[first - 3 : first] == [generating] * 3
        assert seen[second - 3 : second] == [generating] * 3
        assert _types(seen[second:]) == ["chunk", "sources", "[DONE]"]

    def test_generation_failure_still_falls_back_to_the_extract(self):
        def failing_answer(*args, **kwargs):
            yield ("chunk", "Début ")
            raise RuntimeError("503 UNAVAILABLE")

        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]),
            patch("rag.generation.stream_answer", side_effect=failing_answer),
        ):
            events = [_event(frame) for frame in _text_stream()]
        chunks = [e["text"] for e in events if isinstance(e, dict) and e["type"] == "chunk"]
        assert chunks[0] == "Début "
        assert "assemblee-nationale.tg" in chunks[1]  # extractive answer, as before
        assert _types(events)[-2:] == ["sources", "[DONE]"]

    def test_image_question(self):
        image_understood = threading.Event()

        def slow_describe(mime_type, data, question):
            assert image_understood.wait(WAIT_S)
            return "requête dérivée"

        with (
            patch("rag.generation.describe_image_question", side_effect=slow_describe),
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]),
            patch(
                "rag.generation.stream_answer_with_image", side_effect=_answer(("chunk", "Réponse"))
            ),
        ):
            request = QueryRequest(question="Que dit ce document ?", image=FAKE_IMAGE)
            seen = []
            for frame in query_router._stream_image_query(request, None, 0.0, {}):
                seen.append(_event(frame))
                if seen[-3:] == [{"type": "status", "stage": "analyzing"}] * 3:
                    image_understood.set()
        assert seen[0] == {"type": "status", "stage": "analyzing"}
        assert _stages(seen) == ["analyzing", "routing", "retrieving", "generating"]
        assert _types(seen) == ["status", "chunk", "sources", "[DONE]"]


class TestSpeculativeSearch:
    """The search starts while the router LLM call runs."""

    def test_search_runs_while_the_router_is_still_thinking(self):
        searched = threading.Event()

        def route(question, history):
            # The router only answers once the search has been started: this
            # would time out if the search waited for the router.
            assert searched.wait(WAIT_S)
            return "on_topic"

        def retrieve(**kwargs):
            searched.set()
            return [FAKE_CHUNK]

        with (
            patch("rag.generation.route_query", side_effect=route),
            patch("rag.retrieval.retrieve", side_effect=retrieve) as mock_retrieve,
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            events = [_event(frame) for frame in _text_stream()]
        # Searched once, with the same arguments as the sequential flow.
        mock_retrieve.assert_called_once()
        kwargs = mock_retrieve.call_args.kwargs
        assert kwargs["category"] is None and kwargs["top_k"] == 5
        assert "regime politique du togo" in kwargs["question"]
        assert events[-2]["sources"][0]["url"] == FAKE_CHUNK.url

    def test_follow_up_is_rewritten_while_the_router_is_still_thinking(self):
        searched = threading.Event()

        def route(question, history):
            assert searched.wait(WAIT_S)
            return "on_topic"

        def retrieve(**kwargs):
            searched.set()
            return [FAKE_CHUNK]

        with (
            patch("rag.generation.route_query", side_effect=route),
            patch("rag.generation.rewrite_question_with_history", return_value="Budget du Togo"),
            patch("rag.retrieval.retrieve", side_effect=retrieve) as mock_retrieve,
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            events = [
                _event(frame) for frame in _text_stream(question="Et le budget ?", history=HISTORY)
            ]
        mock_retrieve.assert_called_once()
        assert "budget du togo" in mock_retrieve.call_args.kwargs["question"]
        assert _types(events)[-3:] == ["chunk", "sources", "[DONE]"]

    def test_search_is_discarded_when_routed_off_topic(self):
        searched = threading.Event()

        def route(question, history):
            assert searched.wait(WAIT_S)
            return "off_topic"

        def retrieve(**kwargs):
            searched.set()
            return [FAKE_CHUNK]

        with (
            patch("rag.generation.route_query", side_effect=route),
            patch("rag.retrieval.retrieve", side_effect=retrieve),
            patch("rag.generation.stream_answer") as answer,
            patch(
                "rag.generation.stream_without_corpus", side_effect=_answer(("chunk", "Hors sujet"))
            ) as off_topic,
        ):
            events = [
                _event(frame) for frame in _text_stream(question="Écris une fonction Python de tri")
            ]
        # Same events as before the search was moved ahead of the router's answer.
        assert _stages(events) == ["routing", "generating"]
        assert [e for e in events if isinstance(e, str) or e["type"] != "status"] == [
            {"type": "chunk", "text": "Hors sujet"},
            {"type": "sources", "sources": [], "latency_ms": events[-2]["latency_ms"]},
            "[DONE]",
        ]
        off_topic.assert_called_once()
        answer.assert_not_called()

    def test_failed_search_is_ignored_when_routed_off_topic(self):
        searched = threading.Event()

        def route(question, history):
            assert searched.wait(WAIT_S)
            return "off_topic"

        def retrieve(**kwargs):
            searched.set()
            raise RuntimeError("DB down")

        with (
            patch("rag.generation.route_query", side_effect=route),
            patch("rag.retrieval.retrieve", side_effect=retrieve),
            patch(
                "rag.generation.stream_without_corpus", side_effect=_answer(("chunk", "Hors sujet"))
            ),
        ):
            events = [
                _event(frame) for frame in _text_stream(question="Écris une fonction Python de tri")
            ]
        assert not [e for e in events if isinstance(e, dict) and e["type"] == "error"]
        assert _types(events) == ["status", "chunk", "sources", "[DONE]"]

    def test_failed_search_is_an_error_when_on_topic(self):
        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", side_effect=RuntimeError("DB down at 10.0.0.3")),
            patch("rag.generation.stream_answer") as answer,
        ):
            events = [_event(frame) for frame in _text_stream()]
        assert events[-2:] == [{"type": "error", "message": "Retrieval error"}, "[DONE]"]
        answer.assert_not_called()

    def test_switched_off_the_search_waits_for_the_router(self, monkeypatch):
        monkeypatch.setattr(query_router, "_SPECULATIVE_SEARCH", False)
        with (
            patch("rag.generation.route_query", return_value="off_topic"),
            patch("rag.retrieval.retrieve") as retrieve,
            patch("rag.generation.stream_without_corpus", side_effect=_answer(("chunk", "Non"))),
        ):
            list(_text_stream(question="Écris une fonction Python de tri"))
        retrieve.assert_not_called()

        with (
            patch("rag.generation.route_query", return_value="on_topic"),
            patch("rag.retrieval.retrieve", return_value=[FAKE_CHUNK]) as retrieve,
            patch("rag.generation.stream_answer", side_effect=_answer(("chunk", "Réponse"))),
        ):
            events = [_event(frame) for frame in _text_stream()]
        retrieve.assert_called_once()
        assert _stages(events) == ["routing", "retrieving", "generating"]
        assert _types(events) == ["status", "chunk", "sources", "[DONE]"]
