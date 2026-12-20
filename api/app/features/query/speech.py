"""
Spoken answers for the site (POST /v1/speech) and the bots: cache and daily cap
around rag.generation.speech.

Every synthesis is a paid call. The same answer played twice is served from
Redis, and SPEECH_DAILY_LIMIT bounds the new ones per day for everyone.
"""

import base64
import datetime
import hashlib
import logging
import os

from api.app.core.redis import get_redis
from rag.generation import speech

logger = logging.getLogger("togolm.speech")

CACHE_TTL_S = 6 * 3600
DAILY_LIMIT = int(os.getenv("SPEECH_DAILY_LIMIT", "1000"))


class SpeechLimitReached(speech.SpeechError):
    """Today's syntheses are used up."""


def _count_one() -> None:
    key = f"togolm:speech:day:{datetime.date.today().isoformat()}"
    try:
        redis = get_redis()
        count = redis.incr(key)
        redis.expire(key, 2 * 86400)
    except Exception:
        return
    if int(count) > DAILY_LIMIT:
        raise SpeechLimitReached("daily limit")


def speak(markdown: str, language: str) -> bytes:
    """MP3 of an answer (its first sentences). Raises SpeechError."""
    text = speech.spoken_text(markdown, language)
    if not text:
        raise speech.SpeechError("nothing to read")
    digest = hashlib.sha256(f"{language}:{text}".encode()).hexdigest()
    key = f"togolm:speech:{digest}"
    try:
        if cached := get_redis().get(key):
            return base64.b64decode(cached)
    except Exception:
        logger.debug("Speech cache unavailable", exc_info=True)
    _count_one()
    audio = speech.synthesize(text, language)
    try:
        get_redis().set(key, base64.b64encode(audio).decode(), ex=CACHE_TTL_S)
    except Exception:
        logger.debug("Speech not cached", exc_info=True)
    return audio
