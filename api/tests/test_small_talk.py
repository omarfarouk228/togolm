"""Conversation is answered as such: no search, so no sources."""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rag.orchestration.classification import is_trivially_off_topic
from rag.small_talk import is_small_talk, ready_reply


@pytest.mark.parametrize(
    "message",
    [
        "Bonjour, comment tu vas ?",
        "bonjour comment vas-tu",
        "Hello, tu m'entends ?",
        "Est-ce que vous m\u2019entendez ?",
        "Parlons en français.",
        "Merci beaucoup, à bientôt !",
        "Salut TogoLM, ça va ?",
        "Hi, how are you?",
    ],
)
def test_small_talk_is_recognised_even_during_a_conversation(message):
    assert is_small_talk(message)
    assert is_trivially_off_topic(message, has_history=True)


@pytest.mark.parametrize(
    "message",
    [
        "Bonjour, comment avoir un passeport ?",
        "Comment ça va se passer pour les élections ?",
        "Merci, et combien ça coûte ?",
        "Parlons en français de la loi de finances",
        "Bien immobilier à Lomé",
        "Explique",
        "OK et pour Kara ?",
        "Hôpital de Kara",
        "...",
    ],
)
def test_real_questions_still_reach_the_search(message):
    assert not is_small_talk(message)


def _events(client: TestClient, **body) -> list[dict]:
    response = client.post("/v1/query/stream", json=body)
    lines = [line[6:] for line in response.text.splitlines() if line.startswith("data: {")]
    return [json.loads(line) for line in lines]


def test_small_talk_is_answered_without_search_model_or_sources(client: TestClient):
    from api.app.features.query import router
    from rag.generation import chains

    with (
        patch.object(router, "_SearchPreparation") as search,
        patch.object(chains, "get_chat_model_with_fallback") as model,
    ):
        events = _events(client, question="Hello, tu m'entends ?")
    search.assert_not_called()
    model.assert_not_called()
    assert "je vous entends" in "".join(e["text"] for e in events if e["type"] == "chunk")
    assert [e["sources"] for e in events if e["type"] == "sources"] == [[]]


@pytest.mark.parametrize(
    ("message", "language", "expected"),
    [
        ("Bonjour, comment tu vas ?", "fr", "Je vais très bien"),
        ("Merci beaucoup, à bientôt !", "fr", "Au revoir"),
        ("Bien merci, et toi ?", "fr", "Je vais très bien"),
        ("Merci !", "fr", "Avec plaisir"),
        ("D'accord", "fr", "Très bien"),
        ("Hi, can you hear me?", "en", "I can hear you"),
        # These need the model.
        ("Parlons en anglais", "fr", None),
        ("Bonjour", "ee", None),
        ("Bonjour, comment avoir un passeport ?", "fr", None),
    ],
)
def test_ready_reply(message, language, expected):
    reply = ready_reply(message, language)
    assert (expected in reply) if expected else reply is None


def test_ready_replies_vary_and_their_audio_is_kept(monkeypatch):
    from api.app.features.query import speech as spoken

    first, second = (ready_reply("Bonjour", "fr", turn) for turn in (0, 1))
    assert first != second
    kept = {}

    class Redis:
        def get(self, key):
            return None

        def incr(self, key):
            return 1

        def expire(self, *args):
            pass

        def set(self, key, value, ex):
            kept[len(kept)] = ex

    monkeypatch.setattr(spoken, "get_redis", lambda: Redis())
    monkeypatch.setattr(spoken.speech, "synthesize", lambda text, language: b"mp3")
    spoken.speak(first, "fr")
    spoken.speak("Le passeport coûte 30 000 francs CFA.", "fr")
    assert list(kept.values()) == [spoken.READY_CACHE_TTL_S, spoken.CACHE_TTL_S]


def test_light_model_hears_french_but_not_ewe(monkeypatch):
    from rag.generation import audio

    monkeypatch.setenv("GEMINI_MODEL", "principal")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "secours")
    monkeypatch.delenv("GEMINI_TRANSCRIBE_MODEL", raising=False)
    assert audio._models("fr") == [audio.DEFAULT_LIGHT_MODEL, "principal", "secours"]
    assert audio._models("ee") == ["principal", "secours"]


def test_spoken_answers_are_asked_to_be_short(monkeypatch):
    from rag.generation import chains

    prompts = []

    class Model:
        def stream(self, messages):
            prompts.append(" ".join(str(m.content) for m in messages))
            return iter([])

    monkeypatch.setattr(chains, "get_chat_model_with_fallback", lambda **kw: Model())
    for spoken in (True, False):
        list(chains.stream_answer("Le prix du passeport ?", [], spoken=spoken))
    assert ["RÉPONSE ORALE" in p for p in prompts] == [True, False]


def test_spoken_option_reaches_the_answer_without_streaming(monkeypatch):
    from api.app.features.query import router
    from api.app.features.query.schemas import QueryRequest

    asked = []
    monkeypatch.setattr(
        router.generation, "build_answer", lambda *a, **kw: asked.append(kw.get("spoken")) or "R."
    )
    monkeypatch.setattr(
        router,
        "run_query_graph",
        lambda **kw: (
            kw["answer_builder"] and kw["answer_builder"]("Q", []),
            type("R", (), {"is_off_topic": True})(),
        )[1],
    )
    router._run_text_query(QueryRequest(question="Le prix du passeport ?", spoken=True))
    router._run_text_query(QueryRequest(question="Le prix du passeport ?"))
    assert asked == [True]
