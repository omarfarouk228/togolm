"""
WhatsApp bot webhook (Meta WhatsApp Cloud API): /v1/bots/whatsapp/webhook.

Setup: a Meta Business account with a WhatsApp phone number, then in the API's
environment WHATSAPP_TOKEN (permanent access token), WHATSAPP_PHONE_NUMBER_ID,
WHATSAPP_APP_SECRET (signs deliveries, X-Hub-Signature-256) and
WHATSAPP_VERIFY_TOKEN (any string, also typed in Meta's webhook settings; Meta
checks it with a GET). Then run scripts/bots/whatsapp_setup.py once: it points
the phone number's webhook at this API and checks the "messages" subscription.

Users write first, so replies are free-form messages inside WhatsApp's 24-hour
customer service window. Only the morning alerts may fall outside it: they then
use a message template (whatsapp_templates.py).
"""

import base64
import hashlib
import hmac
import logging
import os
import secrets

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from api.app.features.bots import core, whatsapp_templates
from api.app.features.query.querylog import log_event

logger = logging.getLogger("togolm.bots")
router = APIRouter(tags=["Bots"], include_in_schema=False)

GRAPH = "https://graph.facebook.com/" + os.getenv("WHATSAPP_GRAPH_VERSION", "v27.0")
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_PHOTO_BYTES = 3_900_000  # ImageAttachment takes about 4 MB
# Meta's window is 24 hours; the margin covers a digest run that takes a while.
WINDOW_S = 23 * 3600


def _configured() -> bool:
    return all(
        os.getenv(name)
        for name in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_APP_SECRET")
    )


def _headers() -> dict:
    return {"Authorization": f"Bearer {os.environ['WHATSAPP_TOKEN']}"}


def _messages_url() -> str:
    return f"{GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/messages"


def _post_message(payload: dict) -> bool:
    response = httpx.post(_messages_url(), headers=_headers(), json=payload, timeout=30)
    if response.status_code >= 400:
        # Meta refuses with a JSON error (expired token, unapproved template,
        # unknown number): without this line the answer is lost and nothing
        # says why.
        logger.error("WhatsApp send refused (%s): %s", response.status_code, response.text[:500])
        log_event("whatsapp", "send_refused", f"{response.status_code} {response.text[:300]}")
        return False
    return True


def menu_message(to: str) -> dict:
    """The welcome with a "Menu" button that opens the list of choices."""
    return {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": core.to_whatsapp(core.MENU_INTRO)},
            "footer": {"text": "togolm.com"},
            "action": {
                "button": core.MENU_BUTTON,
                "sections": [
                    {
                        "title": title[:24],
                        "rows": [
                            {
                                "id": core.MENU_PREFIX + key,
                                "title": label[:24],
                                "description": description[:72],
                            }
                            for key, label, description in rows
                        ],
                    }
                    for title, rows in core.MENU_SECTIONS
                ],
            },
        },
    }


def follow_up_message(to: str, extras: core.FollowUp) -> dict:
    """Rating buttons, under the numbered follow-up questions: WhatsApp cuts a
    button at 20 characters, so a question is picked by typing its number."""
    english = extras.language == "en"
    body = "Was this answer useful?" if english else "Cette réponse vous a-t-elle aidé ?"
    if extras.questions:
        numbers = [str(i) for i in range(1, len(extras.questions) + 1)]
        choice = numbers[0]
        if len(numbers) > 1:
            choice = ", ".join(numbers[:-1]) + (" or " if english else " ou ") + numbers[-1]
        header = (
            f"To go further, reply {choice}:" if english else f"Pour continuer, tapez {choice} :"
        )
        lines = [f"{n}. {q}" for n, q in zip(numbers, extras.questions, strict=True)]
        body = "\n".join([f"*{header}*", *lines]) + f"\n\n{body}"
    titles = (
        core.label(core.RATE_USEFUL, extras.language),
        core.label(core.RATE_NOT_USEFUL, extras.language),
    )
    return {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": button_id, "title": title}}
                    for button_id, title in zip(core.rate_ids(extras.token), titles, strict=True)
                ]
            },
        },
    }


def send(to: str, texts: list[str]) -> bool:
    """Free-form messages; False when Meta refused one of them."""
    sent = [
        _post_message(
            menu_message(to)
            if text == core.MENU
            else {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"body": text, "preview_url": False},
            }
        )
        for text in texts
    ]
    return all(sent)


def send_audio(to: str, audio: bytes) -> bool:
    """Upload an MP3 to Meta, then send it."""
    response = httpx.post(
        f"{GRAPH}/{os.environ['WHATSAPP_PHONE_NUMBER_ID']}/media",
        headers=_headers(),
        data={"messaging_product": "whatsapp", "type": "audio/mpeg"},
        files={"file": ("togolm.mp3", audio, "audio/mpeg")},
        timeout=60,
    )
    if response.status_code >= 400:
        logger.error("WhatsApp audio refused (%s): %s", response.status_code, response.text[:500])
        log_event("whatsapp", "send_refused", f"audio {response.status_code} {response.text[:300]}")
        return False
    return _post_message(
        {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "audio",
            "audio": {"id": response.json()["id"]},
        }
    )


def _open_window(user_id: str) -> None:
    try:
        core._redis().set(core._key("whatsapp", user_id, "window"), 1, ex=WINDOW_S)
    except Exception:
        logger.debug("WhatsApp window not recorded", exc_info=True)


def window_open(user_id: str) -> bool:
    """Whether the user wrote recently enough for a free-form message. Unknown
    means no: the template is accepted in both cases."""
    try:
        return bool(core._redis().get(core._key("whatsapp", user_id, "window")))
    except Exception:
        return False


def send_alert(sub: dict, docs: list[dict]) -> None:
    """Morning digest: the full list inside the 24-hour window, else the
    template whose button asks for it. Raises when refused, so that the
    documents are sent again the next day instead of being lost."""
    from api.app.features.alerts import service

    if window_open(sub["target"]):
        sent = send(sub["target"], [service.digest(sub, docs, "whatsapp")])
    else:
        sent = _post_message(
            whatsapp_templates.alert_message(
                sub["target"],
                sub["id"],
                sub["since"].isoformat(),
                sub["query"],
                service.count_label(docs),
                docs[0]["title"],
            )
        )
    if not sent:
        raise RuntimeError("WhatsApp refused the alert")


def _button_replies(sender: str, payload: str) -> list[str]:
    """Answer to a tap on one of the alert template's buttons."""
    from api.app.features.alerts import service

    action, _, rest = payload.partition(":")
    sub_id, _, since = rest.partition(":")
    if action == whatsapp_templates.STOP_PREFIX:
        query = service.stop_one("whatsapp", sender, sub_id)
        return [f"Alerte « {query} » arrêtée." if query else "Cette alerte est déjà arrêtée."]
    if action == whatsapp_templates.SHOW_PREFIX:
        text = service.digest_since("whatsapp", sender, sub_id, since, "whatsapp")
        return [text or "Ces documents ne sont plus disponibles."]
    return [core.MENU]


def acknowledge(message_id: str) -> None:
    """Mark the message as read and show "typing" while the answer is built
    (an answer takes several seconds). Cosmetic: a failure is ignored."""
    if not message_id:
        return
    try:
        httpx.post(
            _messages_url(),
            headers=_headers(),
            json={
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": message_id,
                "typing_indicator": {"type": "text"},
            },
            timeout=10,
        )
    except Exception:
        logger.debug("WhatsApp read receipt failed", exc_info=True)


def _download_media(media_id: str, max_bytes: int = MAX_AUDIO_BYTES) -> tuple[bytes, str] | None:
    info = httpx.get(f"{GRAPH}/{media_id}", headers=_headers(), timeout=30).json()
    if not info.get("url") or int(info.get("file_size") or 0) > max_bytes:
        return None
    response = httpx.get(info["url"], headers=_headers(), timeout=60)
    if response.status_code != 200:
        return None
    return response.content, (info.get("mime_type") or "audio/ogg").split(";")[0]


def _photo_of(message: dict) -> dict | None:
    """The image of a message, sent as a photo or as a file."""
    media = message.get(message.get("type", "")) or {}
    is_image = message.get("type") == "image" or (
        message.get("type") == "document" and (media.get("mime_type") or "").startswith("image/")
    )
    return media if is_image else None


def _replies(message: dict, sender: str, answers: list[core.Answer]) -> list[str]:
    kind = message.get("type")
    photo = _photo_of(message)
    if (kind == "audio" or photo) and core.quota_reached("whatsapp", sender):
        # Checked before the download: no file fetched, nothing transcribed.
        return [core.QUOTA_REACHED.format(n=core.DAILY_LIMIT)]
    if kind == "text":
        text = (message.get("text") or {}).get("body", "")
        return core.handle_text("whatsapp", sender, text, "whatsapp", answers=answers)
    if kind == "audio":
        media = _download_media((message.get("audio") or {}).get("id", ""))
        if not media:
            return [core.VOICE_FAILED]
        data = base64.b64encode(media[0]).decode()
        return core.handle_voice("whatsapp", sender, media[1], data, "whatsapp", answers)
    if photo:
        if notice := core.photo_notice("whatsapp", sender):
            send(sender, [notice])
        media = _download_media(photo.get("id", ""), MAX_PHOTO_BYTES)
        if not media:
            return [core.PHOTO_FAILED]
        data = base64.b64encode(media[0]).decode()
        caption = photo.get("caption") or ""
        return core.handle_photo("whatsapp", sender, media[1], data, caption, "whatsapp", answers)
    if kind == "document":
        return [core.FILE_UNSUPPORTED]
    if kind == "button":
        return _button_replies(sender, (message.get("button") or {}).get("payload", ""))
    if kind == "interactive":
        interactive = message.get("interactive") or {}
        choice = interactive.get("list_reply") or interactive.get("button_reply") or {}
        choice_id = choice.get("id", "")
        if choice_id.startswith(core.RATE_PREFIX):
            return [core.rate("whatsapp", sender, choice_id)]
        return core.menu_reply("whatsapp", sender, choice_id, "whatsapp")
    if kind == "reaction":
        # A thumb rates the last answer; any other reaction needs no reply.
        emoji = (message.get("reaction") or {}).get("emoji") or ""
        if emoji[:1] in ("👍", "👎"):
            reply = core.rate_last("whatsapp", sender, emoji[:1] == "👍")
            return [reply] if reply else []
        return []
    return [core.MENU]


def process_message(message: dict) -> None:
    sender = message.get("from")
    if not sender or not core.first_delivery("whatsapp", message.get("id", "")):
        return
    _open_window(sender)
    acknowledge(message.get("id", ""))
    answers: list[core.Answer] = []
    try:
        send(sender, _replies(message, sender, answers))
        for answer in answers:
            if message.get("type") == "audio":  # asked aloud, read aloud
                if spoken := core.spoken_answer(answer):
                    send_audio(sender, spoken)
            if extras := core.follow_up("whatsapp", sender, answer):
                _post_message(follow_up_message(sender, extras))
    except Exception as exc:
        logger.exception("WhatsApp message failed")
        log_event("whatsapp", "error", type(exc).__name__)


def signature_valid(body: bytes, signature: str | None) -> bool:
    secret = os.getenv("WHATSAPP_APP_SECRET", "").encode()
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return secrets.compare_digest(signature or "", expected)


@router.get("/bots/whatsapp/webhook")
def whatsapp_verify(
    mode: str = Query("", alias="hub.mode"),
    token: str = Query("", alias="hub.verify_token"),
    challenge: str = Query("", alias="hub.challenge"),
):
    expected = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
    if mode == "subscribe" and expected and secrets.compare_digest(token, expected):
        return PlainTextResponse(challenge)
    raise HTTPException(status_code=403)


@router.post("/bots/whatsapp/webhook")
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks):
    if not _configured():
        raise HTTPException(status_code=404)
    body = await request.body()
    if not signature_valid(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403)
    payload = await request.json()
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            for message in value.get("messages", []):
                background_tasks.add_task(process_message, message)
            for status in value.get("statuses", []):
                # Accepted by Meta, then not delivered: only reported here.
                if status.get("status") == "failed":
                    logger.error("WhatsApp delivery failed: %s", str(status.get("errors"))[:500])
                    background_tasks.add_task(
                        log_event, "whatsapp", "delivery_failed", str(status.get("errors"))[:300]
                    )
    return {"ok": True}
