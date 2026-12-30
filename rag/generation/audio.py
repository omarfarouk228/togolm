"""
Speech-to-text for voice questions, including Éwé and Kabiyè.

Browsers' built-in dictation (Web Speech API) has no Éwé or Kabiyè model, so
the chat sends the recording here instead and Gemini, which understands
audio, transcribes it. The transcription is returned in the language spoken
(standard orthography) together with a French translation, unless the caller
has no use for one: writing it takes as long as the transcription itself.
"""

import base64
import json
import logging
import os
import time
from functools import lru_cache

from rag.generation.llm import _fallback_model_name, _primary_model_name

logger = logging.getLogger("togolm.speech")


def _thinking_off(model: str) -> dict:
    # Checked in prod on 2026-12-30: gemini-3.5-flash-lite answers 400 to a zero
    # budget (every light call failed over to a slower model), and
    # gemini-3.8-flash answers 400 to "minimal".
    if "lite" in model:
        return {"thinking_level": "MINIMAL"}
    return {"thinking_budget": 0}


LANGUAGE_NAMES = {
    "fr": "français",
    "en": "anglais",
    "ee": "éwé (Èʋegbe)",
    "kbp": "kabiyè (Kabɩyɛ)",
}

ORTHOGRAPHY_HINTS = {
    "ee": "Si la personne parle éwé, utilise l'orthographe standard (ɖ, ɛ, ƒ, ɣ, ŋ, ɔ, ʋ).",
    "kbp": "Si la personne parle kabiyè, utilise l'orthographe standard (ɖ, ɛ, ɩ, ŋ, ɔ, ʊ).",
}

PROMPT = (
    "Transcris fidèlement cet enregistrement d'une question posée à TogoLM, un "
    "assistant sur le Togo. Écris EXACTEMENT ce que la personne dit, dans la "
    "langue qu'elle parle réellement : ne traduis jamais la transcription. "
    "La personne a choisi de parler en {language}, mais elle peut aussi parler "
    "français ou mélanger les deux (noms d'institutions, de lieux, sigles). "
    "{orthography} N'invente rien : si un passage est inaudible, écris [inaudible]. "
    "Réponds UNIQUEMENT avec un objet JSON de la forme "
    '{{"langue": "<code de la langue réellement parlée : fr, ee, kbp, en ou autre>", '
    '"transcription": "<texte exact dans la langue parlée>"{translation}}}.'
)
TRANSLATION_FIELD = (
    ', "francais": "<traduction française fidèle, vide si tout est déjà en français>"'
)


# A stalled call must not hold the request open forever.
TRANSCRIBE_TIMEOUT_MS = 30_000
# The first model answers in about 3 s; past this, the fallback is faster than
# waiting. 10 s is the shortest deadline the Gemini API accepts.
FIRST_MODEL_TIMEOUT_MS = 10_000


# French and English are easy: a light model hears them, the usual ones take
# over if it fails. Éwé and Kabiyè stay on the usual models, for quality.
EASY_LANGUAGES = ("fr", "en")
DEFAULT_LIGHT_MODEL = "gemini-3.5-flash-lite"


def _models(language: str) -> list[str]:
    models = [_primary_model_name(), _fallback_model_name()]
    if language in EASY_LANGUAGES:
        light = os.getenv("GEMINI_TRANSCRIBE_MODEL", "").strip() or DEFAULT_LIGHT_MODEL
        models.insert(0, light)
    return list(dict.fromkeys(models))


class TranscriptionError(Exception):
    """Raised when no model could transcribe the recording."""


@lru_cache(maxsize=1)
def _client(api_key: str):
    """Kept between calls: a new one costs a TLS handshake each time."""
    from google import genai

    return genai.Client(api_key=api_key)


def transcribe_audio(mime_type: str, data_b64: str, language: str, translate: bool = True) -> dict:
    """Return {"text", "translation_fr", "spoken_language"} for the recording.
    Without `translate`, translation_fr is empty and the answer comes sooner."""
    from google.genai import types

    client = _client(os.environ["GEMINI_API_KEY"])
    prompt = PROMPT.format(
        language=LANGUAGE_NAMES.get(language, "français"),
        orthography=ORTHOGRAPHY_HINTS.get(language, ""),
        translation=TRANSLATION_FIELD if translate else "",
    )
    contents = [
        types.Part.from_bytes(data=base64.b64decode(data_b64), mime_type=mime_type),
        prompt,
    ]

    last_error: Exception | None = None
    models = _models(language)
    for model in models:
        last = model == models[-1]
        config = types.GenerateContentConfig(
            http_options=types.HttpOptions(
                timeout=TRANSCRIBE_TIMEOUT_MS if last else FIRST_MODEL_TIMEOUT_MS
            ),
            response_mime_type="application/json",
            temperature=0,
            max_output_tokens=1024,
            thinking_config=types.ThinkingConfig(**_thinking_off(model)),
        )
        try:
            started = time.monotonic()
            response = client.models.generate_content(model=model, contents=contents, config=config)
            result = parse_transcription(response.text or "")
            # The language asked for is only a default: someone may speak Éwé
            # to it, which the light model is not trusted with.
            if model != models[-1] and model not in _models("ee"):
                if result["spoken_language"] not in EASY_LANGUAGES:
                    logger.info("%s heard %r: asking again", model, result["spoken_language"])
                    continue
            if translate and result["spoken_language"] == "fr" and not result["translation_fr"]:
                result["translation_fr"] = result["text"]
            logger.info("Transcribed by %s in %.1f s", model, time.monotonic() - started)
            return result
        except Exception as e:  # try the next model
            logger.warning("Transcription failed on %s: %s", model, type(e).__name__)
            last_error = e
    raise TranscriptionError(str(last_error))


def parse_transcription(raw: str) -> dict:
    """Parse the model's JSON answer; tolerate code fences or plain text."""
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"text": text, "translation_fr": "", "spoken_language": ""}
    if not isinstance(payload, dict):
        return {"text": str(payload), "translation_fr": "", "spoken_language": ""}
    return {
        "text": str(payload.get("transcription", "")).strip(),
        "translation_fr": str(payload.get("francais", "")).strip(),
        "spoken_language": str(payload.get("langue", "")).strip().lower(),
    }
