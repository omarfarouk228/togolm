"""
Text-to-speech: answers read aloud, as MP3.

French and English use Gemini's speech models. Tested on 2026-12-20, what
Gemini says in Éwé and Kabiyè could not be transcribed back, so it is never
used for them. They use Meta's MMS voices (facebook/mms-tts-ewe and -kbp),
run on the server's CPU, or Yodi (yodi.tg) when YODI_API_KEY is set.

MMS is published under CC-BY-NC 4.0 (non-commercial): used on the owner's
decision of 2026-12-20. MMS_TTS_ENABLED=0 turns it off. Its voices skip
digits ("500 FCFA" is read "FCFA"): numbers would need writing out in each
language, by native speakers.
"""

import io
import os
import re
import threading
import unicodedata
import uuid
import wave

import httpx

# Lite first: measured on 2026-12-20, it read French as faithfully as the
# larger model (round trip 0.97) in 3.3 s instead of 5.6 s.
GEMINI_MODELS = ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts")
GEMINI_VOICE = os.getenv("GEMINI_TTS_VOICE", "Kore")
GEMINI_TIMEOUT_MS = 40_000
YODI_URL = os.getenv("YODI_API_URL", "https://api.yodi.tg/v1").rstrip("/")
YODI_LANGUAGES = {"ee": "ewe_Latn", "kbp": "kbp_Latn"}
# Yodi speaks one passage per call: short ones are read more accurately.
YODI_PASSAGE_CHARS = 220

MMS_MODELS = {"ee": "facebook/mms-tts-ewe", "kbp": "facebook/mms-tts-kbp"}
# Baked into the image (see Dockerfile), so no download at run time.
MMS_CACHE_DIR = os.getenv("MMS_CACHE_DIR", "/opt/mms")
# The server is shared: a voice never takes more than these CPU threads.
MMS_THREADS = int(os.getenv("MMS_THREADS", "2"))
_mms_models: dict[str, tuple] = {}
_mms_lock = threading.Lock()

# About 25 seconds of speech: the first click on "Listen" waits for all of it.
MAX_SPOKEN_CHARS = 450
MP3_BITRATE = 48


class SpeechError(Exception):
    """Raised when no voice could read the text."""


def _mms_enabled() -> bool:
    return os.getenv("MMS_TTS_ENABLED", "1").strip() not in ("0", "false", "")


def speech_available(language: str) -> bool:
    if language in YODI_LANGUAGES:
        return _mms_enabled() or bool(os.getenv("YODI_API_KEY", "").strip())
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def _cut(text: str, limit: int) -> str:
    """At most `limit` characters, ending on a sentence when there is one."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    ends = [m.end() for m in re.finditer(r"[.!?…](?=\s)", head)]
    if ends and ends[-1] > limit // 3:
        return head[: ends[-1]]
    return head[: head.rfind(" ")] if " " in head else head


def spoken_text(markdown: str, language: str) -> str:
    """What is read aloud: the start of the answer, without its formatting.
    The written answer stays complete."""
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", markdown)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"^\s*\|.*\|\s*$", "", text, flags=re.MULTILINE)
    # A heading or list item without punctuation would run into the next line.
    text = re.sub(r"^\s*(?:#{1,6}|[*•-]|\d+\.)\s+(.*?)\s*$", r"\1", text, flags=re.MULTILINE)
    text = re.sub(r"[*_`#>]", "", text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    text = " ".join(line if line[-1] in ".!?:;,…" else line + "." for line in lines)
    if language == "fr":
        text = re.sub(r"\bF\s?CFA\b", "francs CFA", text)
    return _cut(" ".join(text.split()), MAX_SPOKEN_CHARS)


# The first part is short so that it is ready sooner: the site asks for both
# parts at once and plays the second while the first is heard.
FIRST_PART_CHARS = 160


def spoken_parts(text: str) -> list[str]:
    """spoken_text() in two parts, cut between sentences: a short first one."""
    first = _cut(text, FIRST_PART_CHARS)
    rest = text[len(first) :].strip()
    return [first, rest] if rest else [first]


def _read_wav(data: bytes) -> tuple[int, bytes]:
    """(sample rate, 16-bit mono samples) of a WAV file."""
    with wave.open(io.BytesIO(data)) as wav:
        if wav.getsampwidth() != 2 or wav.getnchannels() != 1:
            raise SpeechError("unexpected audio format")
        return wav.getframerate(), wav.readframes(wav.getnframes())


def _to_mp3(rate: int, samples: bytes) -> bytes:
    import lameenc

    encoder = lameenc.Encoder()
    encoder.set_bit_rate(MP3_BITRATE)
    encoder.set_in_sample_rate(rate)
    encoder.set_channels(1)
    encoder.set_quality(5)
    encoder.silence()
    return bytes(encoder.encode(samples) + encoder.flush())


def _gemini(text: str) -> tuple[int, bytes]:
    from google import genai
    from google.genai import types

    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        # The speech models are only served by the beta API.
        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS, api_version="v1beta"),
    )
    voice = types.VoiceConfig(
        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=GEMINI_VOICE)
    )
    config = types.GenerateContentConfig(
        response_modalities=["AUDIO"], speech_config=types.SpeechConfig(voice_config=voice)
    )
    error: Exception | None = None
    for model in GEMINI_MODELS:
        try:
            response = client.models.generate_content(model=model, contents=text, config=config)
            audio = response.candidates[0].content.parts[0].inline_data
            if audio.data[:4] == b"RIFF":
                return _read_wav(audio.data)
            rate = re.search(r"rate=(\d+)", audio.mime_type or "")
            return int(rate.group(1)) if rate else 24000, audio.data
        except Exception as e:  # try the next model
            error = e
    raise SpeechError(f"Gemini speech failed: {type(error).__name__}") from error


def _passages(text: str) -> list[str]:
    parts: list[str] = []
    for sentence in re.split(r"(?<=[.!?…:;])\s+", text):
        while len(sentence) > YODI_PASSAGE_CHARS:
            head = _cut(sentence, YODI_PASSAGE_CHARS)
            parts.append(head)
            sentence = sentence[len(head) :].strip()
        if parts and len(parts[-1]) + len(sentence) < YODI_PASSAGE_CHARS:
            parts[-1] += " " + sentence
        elif sentence:
            parts.append(sentence)
    return parts


def _yodi(text: str, language: str) -> tuple[int, bytes]:
    key = os.getenv("YODI_API_KEY", "").strip()
    if not key:
        raise SpeechError("no voice configured for this language")
    rate, samples = 0, b""
    try:
        with httpx.Client(timeout=60) as client:
            for passage in _passages(re.sub(r"\bTogoLM\b", "Togo L M", text)):
                response = client.post(
                    f"{YODI_URL}/audio/speech",
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Idempotency-Key": str(uuid.uuid4()),
                    },
                    json={"text": passage, "lang": YODI_LANGUAGES[language]},
                )
                response.raise_for_status()
                url = response.json()["data"]["audioUrl"]
                if not url.startswith("https://"):
                    raise SpeechError("unexpected audio address")
                # A signed file address: the key is not sent to it.
                audio = client.get(url, follow_redirects=True)
                audio.raise_for_status()
                passage_rate, data = _read_wav(audio.content)
                if rate and passage_rate != rate:
                    raise SpeechError("sample rates differ")
                rate = passage_rate
                samples += data + b"\0\0" * (rate // 4)  # a short pause
    except SpeechError:
        raise
    except Exception as e:
        raise SpeechError(f"Yodi speech failed: {type(e).__name__}") from e
    return rate, samples


def _load_mms(name: str, local_files_only: bool) -> tuple:
    from transformers import AutoTokenizer, VitsModel

    options = {"cache_dir": MMS_CACHE_DIR, "local_files_only": local_files_only}
    return (
        AutoTokenizer.from_pretrained(name, **options),
        VitsModel.from_pretrained(name, **options).eval(),
    )


def _mms_model(language: str) -> tuple:
    """(tokenizer, model), loaded once per process on first use."""
    with _mms_lock:
        if language not in _mms_models:
            import torch

            torch.set_num_threads(MMS_THREADS)
            name = MMS_MODELS[language]
            try:  # the copy baked into the image, without asking the Hub
                loaded = _load_mms(name, local_files_only=True)
            except OSError:
                loaded = _load_mms(name, local_files_only=False)
            _mms_models[language] = loaded
        return _mms_models[language]


def mms_text(text: str, language: str) -> str:
    """The text as the MMS voices spell it."""
    text = unicodedata.normalize("NFC", text)
    if language == "kbp":
        # The answers sometimes write the Greek upsilon for the Kabiyè letter ʋ.
        text = text.replace("υ", "ʋ").replace("Υ", "Ʋ")
    return text


def _mms(text: str, language: str) -> tuple[int, bytes]:
    try:
        import numpy as np
        import torch

        tokenizer, model = _mms_model(language)
        rate = model.config.sampling_rate
        pause = np.zeros(rate // 4, dtype=np.float32)
        chunks = []
        for passage in _passages(mms_text(text, language)):
            inputs = tokenizer(passage, return_tensors="pt")
            if inputs["input_ids"].shape[1] < 2:  # nothing the voice can say
                continue
            with torch.no_grad():
                chunks += [model(**inputs).waveform[0].numpy(), pause]
    except Exception as e:
        raise SpeechError(f"MMS speech failed: {type(e).__name__}") from e
    if not chunks:
        raise SpeechError("nothing the voice can say")
    audio = np.concatenate(chunks)
    audio = audio / max(float(np.abs(audio).max()), 1e-6) * 0.9
    return rate, (audio * 32767).astype("<i2").tobytes()


def synthesize(text: str, language: str) -> bytes:
    """MP3 of a text already cleaned by spoken_text()."""
    if language not in YODI_LANGUAGES:
        rate, samples = _gemini(text)
    elif _mms_enabled():
        try:
            rate, samples = _mms(text, language)
        except SpeechError:
            if not os.getenv("YODI_API_KEY", "").strip():
                raise
            rate, samples = _yodi(text, language)
    else:
        rate, samples = _yodi(text, language)
    if not samples:
        raise SpeechError("empty audio")
    return _to_mp3(rate, samples)
