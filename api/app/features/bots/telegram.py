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
import html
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
MAX_PHOTO_BYTES = 3_900_000  # ImageAttachment takes about 4 MB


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


def send(chat_id: int, texts: list[str]) -> int | None:
    """Send the messages; the id of the last one, to attach buttons to it."""
    message_id = None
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
            result = _call("sendMessage", chat_id=chat_id, text=text)
            if not result.get("ok"):
                log_event("telegram", "send_refused", str(result.get("description"))[:300])
        message_id = (result.get("result") or {}).get("message_id")
    return message_id


def answer_buttons(extras: core.FollowUp) -> dict:
    """Follow-up questions, one per row, then the rating."""
    useful, not_useful = core.rate_ids(extras.token)
    rows = [
        [{"text": q, "callback_data": f"{core.ASK_PREFIX}{extras.token}:{i}"}]
        for i, q in enumerate(extras.questions)
    ]
    rows.append(
        [
            {
                "text": core.label(core.RATE_USEFUL, extras.language),
                "callback_data": useful,
            },
            {
                "text": core.label(core.RATE_NOT_USEFUL, extras.language),
                "callback_data": not_useful,
            },
        ]
    )
    return {"inline_keyboard": rows}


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


def _download(file_id: str, max_bytes: int = MAX_VOICE_BYTES) -> bytes | None:
    info = _call("getFile", file_id=file_id).get("result") or {}
    if not info.get("file_path") or info.get("file_size", 0) > max_bytes:
        return None
    with _client(60) as client:
        response = client.get(f"{API}/file/bot{_token()}/{info['file_path']}")
    return response.content if response.status_code == 200 else None


def _photo_of(message: dict) -> tuple[str, str] | None:
    """(file id, type) of the photo in a message: the largest size Telegram
    offers within the limit, or an image sent as a file."""
    sizes = [p for p in message.get("photo") or [] if p.get("file_size", 0) <= MAX_PHOTO_BYTES]
    if sizes:
        best = max(sizes, key=lambda p: p.get("width", 0) * p.get("height", 0))
        return best["file_id"], "image/jpeg"
    document = message.get("document") or {}
    if (document.get("mime_type") or "").startswith("image/"):
        return document["file_id"], document["mime_type"]
    return None


def _replies(message: dict, chat_id: int, user_id: str, answers: list[core.Answer]) -> list[str]:
    voice = message.get("voice") or message.get("audio")
    photo = _photo_of(message)
    if (voice or photo) and core.quota_reached("telegram", user_id):
        # Checked before the download: no file fetched, nothing transcribed.
        return [core.QUOTA_REACHED.format(n=core.DAILY_LIMIT)]
    if voice:
        audio = _download(voice["file_id"])
        if not audio:
            return [core.VOICE_FAILED]
        mime_type = voice.get("mime_type") or "audio/ogg"
        data = base64.b64encode(audio).decode()
        return core.handle_voice("telegram", user_id, mime_type, data, "html", answers)
    if photo:
        if notice := core.photo_notice("telegram", user_id):
            send(chat_id, [notice])
        image = _download(photo[0], MAX_PHOTO_BYTES)
        if not image:
            return [core.PHOTO_FAILED]
        data = base64.b64encode(image).decode()
        caption = message.get("caption") or ""
        return core.handle_photo("telegram", user_id, photo[1], data, caption, "html", answers)
    if message.get("document"):
        return [core.FILE_UNSUPPORTED]
    if message.get("text"):
        return core.handle_text("telegram", user_id, message["text"], "html", answers=answers)
    return [core.MENU]


def _offer_more(chat_id: int, user_id: str, message_id: int | None, answer: core.Answer) -> None:
    """Add the buttons under an answer already sent."""
    if message_id and (extras := core.follow_up("telegram", user_id, answer)):
        _call(
            "editMessageReplyMarkup",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=answer_buttons(extras),
        )


def process_button(callback: dict) -> None:
    """A tap on a button under an answer."""
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    data = callback.get("data") or ""
    if not chat_id:
        return
    user_id = str(chat_id)
    if data.startswith(core.RATE_PREFIX):
        text = core.rate("telegram", user_id, data)
        _call("answerCallbackQuery", callback_query_id=callback["id"], text=text)
        return
    question = core.suggested_question("telegram", user_id, data)
    if question is None:
        _call(
            "answerCallbackQuery", callback_query_id=callback["id"], text=core.ANSWER_EXPIRED[:200]
        )
        return
    _call("answerCallbackQuery", callback_query_id=callback["id"])
    # The tap leaves no trace in the chat: show the question being answered.
    send(chat_id, [f"<b>{html.escape(question)}</b>"])
    process_message({"chat": {"id": chat_id}, "text": question})


def process_message(message: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = str(chat_id)
    answers: list[core.Answer] = []
    with showing(chat_id, "typing"):
        replies = _replies(message, chat_id, user_id, answers)
    message_id = send(chat_id, replies)
    for answer in answers:
        if message.get("voice") or message.get("audio"):  # asked aloud, read aloud
            with showing(chat_id, "record_voice"):
                spoken = core.spoken_answer(answer)
            if spoken:
                send_voice(chat_id, spoken)
        _offer_more(chat_id, user_id, message_id, answer)


def process_update(update: dict) -> None:
    callback, message = update.get("callback_query"), update.get("message") or {}
    if not callback and not (message.get("chat") or {}).get("id"):
        return
    if not core.first_delivery("telegram", str(update.get("update_id"))):
        return
    try:
        if callback:
            process_button(callback)
        else:
            process_message(message)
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
