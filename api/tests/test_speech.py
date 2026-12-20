"""Spoken answers: /v1/speech, the voices and the bots' voice replies."""

import io
import wave
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.app.features.bots import core, telegram, whatsapp
from api.app.features.query import speech as cached
from api.app.main import app
from rag.generation import speech

client = TestClient(app)


def _wav(rate: int = 8000, seconds: float = 0.5) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\1\0" * int(rate * seconds))
    return out.getvalue()


def test_the_spoken_text_has_no_formatting_or_links():
    markdown = (
        "## Coût\nLe **casier** coûte 500 FCFA ([source](https://a.tg/x)).\n\n"
        "* TMoney\n* Flooz\n\nhttps://b.tg/y"
    )
    assert speech.spoken_text(markdown, "fr") == (
        "Coût. Le casier coûte 500 francs CFA (source). TMoney. Flooz."
    )


def test_a_long_answer_is_cut_after_a_sentence():
    text = speech.spoken_text("Une phrase assez courte. " * 60, "fr")
    assert len(text) <= speech.MAX_SPOKEN_CHARS
    assert text.endswith("courte.")


def test_passages_keep_every_word():
    text = " ".join(f"mot{i}" + ("." if i % 9 == 0 else "") for i in range(300))
    parts = speech._passages(text)
    assert " ".join(parts) == text
    assert all(len(p) <= speech.YODI_PASSAGE_CHARS for p in parts)


def test_ewe_and_kabiye_never_use_gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.delenv("YODI_API_KEY", raising=False)
    monkeypatch.setenv("MMS_TTS_ENABLED", "0")
    assert speech.speech_available("fr")
    assert not speech.speech_available("ee")
    with patch.object(speech, "_gemini") as gemini, pytest.raises(speech.SpeechError):
        speech.synthesize("x", "kbp")
    gemini.assert_not_called()


def test_ewe_and_kabiye_use_mms_then_yodi_if_it_fails(monkeypatch):
    monkeypatch.delenv("MMS_TTS_ENABLED", raising=False)
    monkeypatch.delenv("YODI_API_KEY", raising=False)
    assert speech.speech_available("kbp")
    with patch.object(speech, "_mms", return_value=(8000, b"\1\0" * 800)) as mms:
        assert speech.synthesize("Woezɔ.", "ee")
    mms.assert_called_once_with("Woezɔ.", "ee")
    monkeypatch.setenv("YODI_API_KEY", "k")
    with (
        patch.object(speech, "_mms", side_effect=speech.SpeechError("x")),
        patch.object(speech, "_yodi", return_value=(8000, b"\1\0" * 800)) as yodi,
    ):
        assert speech.synthesize("Woezɔ.", "ee")
    yodi.assert_called_once()


def test_mms_reads_the_kabiye_letter_it_knows():
    assert speech.mms_text("pυ", "kbp") == "pʋ"
    assert speech.mms_text("pυ", "ee") == "pυ"


def test_yodi_audio_becomes_mp3_and_the_key_stays_with_the_api(monkeypatch):
    monkeypatch.setenv("YODI_API_KEY", "secret")
    monkeypatch.setenv("MMS_TTS_ENABLED", "0")
    http = MagicMock()
    http.__enter__.return_value = http
    http.post.return_value.json.return_value = {"data": {"audioUrl": "https://files.yodi.tg/a.wav"}}
    http.get.return_value.content = _wav()
    with patch.object(speech.httpx, "Client", return_value=http):
        audio = speech.synthesize("Woezɔ.", "ee")
    assert audio[:3] == b"ID3" or audio[0] == 0xFF
    assert http.post.call_args.kwargs["json"] == {"text": "Woezɔ.", "lang": "ewe_Latn"}
    assert "headers" not in http.get.call_args.kwargs


def test_the_endpoint_returns_mp3_and_reports_failures(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.delenv("YODI_API_KEY", raising=False)
    monkeypatch.setenv("MMS_TTS_ENABLED", "0")
    path = "api.app.features.query.router.speak"
    with patch(path, return_value=b"mp3") as speak:
        ok = client.post("/v1/speech", json={"text": "Bonjour", "language": "fr-TG"})
        assert client.post("/v1/speech", json={"text": "x", "language": "ee"}).status_code == 503
    assert (ok.status_code, ok.headers["content-type"], ok.content) == (200, "audio/mpeg", b"mp3")
    speak.assert_called_once_with("Bonjour", "fr", None)
    with patch(path, side_effect=speech.SpeechError("down")):
        assert client.post("/v1/speech", json={"text": "Bonjour"}).status_code == 502


def test_the_same_answer_is_synthesized_once_within_the_daily_limit():
    store: dict = {}
    redis = MagicMock()
    redis.get.side_effect = store.get
    redis.set.side_effect = lambda k, v, ex: store.__setitem__(k, v)
    redis.incr.side_effect = [1, 2]
    with (
        patch.object(cached, "get_redis", return_value=redis),
        patch.object(cached, "DAILY_LIMIT", 1),
        patch.object(speech, "synthesize", return_value=b"mp3") as synthesize,
    ):
        assert cached.speak("**Bonjour**", "fr") == cached.speak("Bonjour", "fr") == b"mp3"
        with pytest.raises(cached.SpeechLimitReached):
            cached.speak("Autre", "fr")
    synthesize.assert_called_once()


HEARD = {"text": "Aleke ?", "translation_fr": "Comment faire ?", "spoken_language": "ee"}


def _handle_voice(chosen: str | None):
    answers: list[core.Answer] = []
    with (
        patch.object(core, "_redis", side_effect=ConnectionError("down")),
        patch.object(core, "_chosen_language", return_value=chosen),
        patch("rag.generation.audio.transcribe_audio", return_value=HEARD),
        patch.object(core, "_ask", return_value=core.Answer("Ɛ̃.", [])) as ask,
    ):
        core.handle_voice("telegram", "9", "audio/ogg", "AAAA", "html", answers)
    assert len(answers) == 1
    return ask.call_args.args[4]


def test_a_voice_message_is_answered_in_the_language_spoken_unless_one_was_chosen():
    assert _handle_voice(None) == "ee"
    assert _handle_voice("fr") == "fr"


def _answering(*args):
    args[-1].append(core.Answer("Réponse.", []))
    return ["Réponse."]


def test_telegram_sends_the_spoken_answer_after_the_text():
    update = {"update_id": 1, "message": {"chat": {"id": 7}, "voice": {"file_id": "F"}}}
    with (
        patch.object(core, "first_delivery", return_value=True),
        patch.object(core, "quota_reached", return_value=False),
        patch.object(core, "handle_voice", side_effect=_answering),
        patch.object(core, "spoken_answer", return_value=b"mp3"),
        patch.object(telegram, "_call"),
        patch.object(telegram, "_download_voice", return_value=b"ogg"),
        patch.object(telegram, "send") as send,
        patch.object(telegram, "send_voice") as send_voice,
    ):
        telegram.process_update(update)
    send.assert_called_once_with(7, ["Réponse."])
    send_voice.assert_called_once_with(7, b"mp3")


@pytest.mark.parametrize("audio", [b"mp3", None])
def test_whatsapp_sends_the_spoken_answer_when_there_is_one(audio):
    message = {"from": "22890000000", "id": "w1", "type": "audio", "audio": {"id": "M"}}
    with (
        patch.object(core, "first_delivery", return_value=True),
        patch.object(core, "quota_reached", return_value=False),
        patch.object(core, "handle_voice", side_effect=_answering),
        patch.object(core, "spoken_answer", return_value=audio),
        patch.object(whatsapp, "_open_window"),
        patch.object(whatsapp, "acknowledge"),
        patch.object(whatsapp, "_download_media", return_value=(b"ogg", "audio/ogg")),
        patch.object(whatsapp, "send") as send,
        patch.object(whatsapp, "send_audio") as send_audio,
    ):
        whatsapp.process_message(message)
    send.assert_called_once_with("22890000000", ["Réponse."])
    assert send_audio.call_count == (1 if audio else 0)


def test_the_first_part_is_short_and_both_parts_keep_every_word():
    text = speech.spoken_text("Le casier coûte 500 FCFA. " + "Il se demande en ligne. " * 12, "fr")
    first, rest = speech.spoken_parts(text)
    assert first == "Le casier coûte 500 francs CFA. Il se demande en ligne." or len(first) <= 160
    assert f"{first} {rest}" == text
    assert speech.spoken_parts("Court.") == ["Court."]


def test_a_missing_second_part_is_204(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    with (
        patch.object(cached, "get_redis", side_effect=ConnectionError),
        patch.object(speech, "synthesize", return_value=b"mp3") as synthesize,
    ):
        first = client.post("/v1/speech", json={"text": "Court.", "part": 0})
        second = client.post("/v1/speech", json={"text": "Court.", "part": 1})
    assert (first.status_code, second.status_code) == (200, 204)
    synthesize.assert_called_once_with("Court.", "fr")
