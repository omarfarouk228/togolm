"""Conversation is answered as such: no search, so no sources."""

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from rag.orchestration.classification import is_small_talk, is_trivially_off_topic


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


def test_small_talk_has_no_sources_and_runs_no_search(client: TestClient):
    from api.app.features.query import router

    with (
        patch.object(router, "_SearchPreparation") as search,
        patch.object(
            router.generation, "stream_without_corpus", return_value=iter([("chunk", "Oui !")])
        ),
    ):
        events = _events(client, question="Hello, tu m'entends ?")
    search.assert_not_called()
    assert "".join(e["text"] for e in events if e["type"] == "chunk") == "Oui !"
    assert [e["sources"] for e in events if e["type"] == "sources"] == [[]]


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
