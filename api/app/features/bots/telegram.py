"""
Telegram bot webhook: POST /v1/bots/telegram/webhook.

Setup (once, see scripts/bots/telegram_setup.py): create the bot with
@BotFather, set TELEGRAM_BOT_TOKEN and TELEGRAM_WEBHOOK_SECRET in the API's
environment, then register the webhook. Telegram signs each delivery with the
secret in X-Telegram-Bot-Api-Secret-Token.

The webhook answers 200 at once and the reply is built in the background
(answers take ~10 s; Telegram would otherwise retry the delivery).
"""

import base64
import logging
import os
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request

from api.app.features.bots import core
from api.app.features.query.querylog import log_event

logger = logging.getLogger("togolm.bots")
router = APIRouter(tags=["Bots"], include_in_schema=False)

API = "https://api.telegram.org"
MAX_VOICE_BYTES = 10 * 1024 * 1024


def _token() -> str:
    return os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _client(timeout: float) -> httpx.Client:
    """About 1% of the connections from the server to Telegram are reset. Only
    the connection is retried, never a request already sent: no double message."""
    return httpx.Client(transport=httpx.HTTPTransport(retries=3), timeout=timeout)


def _call(method: str, **payload) -> dict:
    with _client(30) as client:
        return client.post(f"{API}/bot{_token()}/{method}", json=payload).json()


def menu_keyboard() -> dict:
    """Buttons under the input field; a tap sends the label as a message."""
    labels = [label for _, rows in core.MENU_SECTIONS for _, label, _ in rows]
    return {
        "keyboard": [[{"text": t} for t in labels[i : i + 2]] for i in range(0, len(labels), 2)],
        "resize_keyboard": True,
        "one_time_keyboard": True,
        "input_field_placeholder": "Votre question sur le Togo",
    }


def send(chat_id: int, texts: list[str]) -> None:
    for text in texts:
        if text == core.MENU:
            _call(
                "sendMessage",
                chat_id=chat_id,
                text=core.to_telegram_html(core.MENU_INTRO),
                parse_mode="HTML",
                reply_markup=menu_keyboard(),
            )
            continue
        result = _call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            link_preview_options={"is_disabled": True},
        )
        if not result.get("ok"):
            # Malformed HTML from an unusual answer: send it as plain text.
            retry = _call("sendMessage", chat_id=chat_id, text=text)
            if not retry.get("ok"):
                log_event("telegram", "send_refused", str(retry.get("description"))[:300])


def send_voice(chat_id: int, audio: bytes) -> None:
    with _client(60) as client:
        response = client.post(
            f"{API}/bot{_token()}/sendVoice",
            data={"chat_id": chat_id},
            files={"voice": ("togolm.mp3", audio, "audio/mpeg")},
        )
    if response.status_code >= 400:
        logger.error("Telegram voice refused (%s): %s", response.status_code, response.text[:300])
        log_event("telegram", "send_refused", f"voice {response.status_code}")


@contextmanager
def showing(chat_id: int, action: str) -> Iterator[None]:
    """Show "typing" (or "recording") until the reply is ready: Telegram hides
    it after 5 seconds, and an answer takes longer. Cosmetic, never fails."""
    done = threading.Event()

    def repeat() -> None:
        while True:
            try:
                _call("sendChatAction", chat_id=chat_id, action=action)
            except Exception:
                logger.debug("Telegram chat action failed", exc_info=True)
            if done.wait(4):
                return

    thread = threading.Thread(target=repeat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()


def _download_voice(file_id: str) -> bytes | None:
    info = _call("getFile", file_id=file_id).get("result") or {}
    if not info.get("file_path") or info.get("file_size", 0) > MAX_VOICE_BYTES:
        return None
    with _client(60) as client:
        response = client.get(f"{API}/file/bot{_token()}/{info['file_path']}")
    return response.content if response.status_code == 200 else None


def process_update(update: dict) -> None:
    message = update.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if not chat_id or not core.first_delivery("telegram", str(update.get("update_id"))):
        return
    user_id = str(chat_id)
    answers: list[core.Answer] = []  # filled for a voice message: read aloud too
    try:
        with showing(chat_id, "typing"):
            voice = message.get("voice") or message.get("audio")
            if voice and core.quota_reached("telegram", user_id):
                # Checked before the download: no file fetched, nothing transcribed.
                replies = [core.QUOTA_REACHED.format(n=core.DAILY_LIMIT)]
            elif voice:
                audio = _download_voice(voice["file_id"])
                replies = (
                    core.handle_voice(
                        "telegram",
                        user_id,
                        voice.get("mime_type") or "audio/ogg",
                        base64.b64encode(audio).decode(),
                        "html",
                        answers,
                    )
                    if audio
                    else [core.VOICE_FAILED]
                )
            elif message.get("text"):
                replies = core.handle_text("telegram", user_id, message["text"], "html")
            else:
                replies = [core.MENU]
        send(chat_id, replies)
        for answer in answers:
            with showing(chat_id, "record_voice"):
                spoken = core.spoken_answer(answer)
            if spoken:
                send_voice(chat_id, spoken)
    except Exception as exc:
        logger.exception("Telegram update failed")
        log_event("telegram", "error", type(exc).__name__)


@router.post("/bots/telegram/webhook")
async def telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    expected = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    if not _token() or not expected:
        raise HTTPException(status_code=404)
    if not secrets.compare_digest(x_telegram_bot_api_secret_token or "", expected):
        raise HTTPException(status_code=403)
    background_tasks.add_task(process_update, await request.json())
    return {"ok": True}
