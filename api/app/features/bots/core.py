"""
Messaging bots (Telegram, WhatsApp): the channel-agnostic part.

In Togo people ask questions in messaging apps, not on websites. Each channel
module (telegram.py, whatsapp.py) turns its webhook payload into a call to
handle_text / handle_voice and sends back the replies, already formatted for
the channel. Answers come from the same pipeline as POST /v1/query.

Per user, in Redis: the answer language (/fr /ee /kbp /en), the last turns of
the conversation (follow-up questions keep their context) and a daily quota.
Everything is best-effort: Redis down means no history and no quota, never no
answer.
"""

import datetime
import html
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import redis

from api.app.core import redis as shared_redis
from api.app.features.query.querylog import log_event, log_query, user_hash
from api.app.features.query.schemas import HistoryMessage, ImageAttachment, QueryRequest
from rag.small_talk import is_small_talk

logger = logging.getLogger("togolm.bots")

DAILY_LIMIT = int(os.getenv("BOT_DAILY_LIMIT", "30"))
HISTORY_TURNS = 40  # messages kept (20 questions + 20 answers)
HISTORY_TTL_S = 24 * 3600
MAX_MESSAGE_CHARS = 3800  # Telegram and WhatsApp both cap a message at 4096
LANGUAGES = {"fr": "français", "ee": "éwé", "kbp": "kabiyè", "en": "english"}

WELCOME = (
    "Bonjour ! Je suis TogoLM, l'assistant qui répond à vos questions sur le Togo "
    "(démarches, lois, santé, éducation, économie, actualité) à partir de sources "
    "officielles.\n\n"
    "Posez votre question par écrit, en message vocal, ou envoyez la photo d'un document "
    "à expliquer.\n\n"
    "**Langue des réponses**\n"
    "/fr français\n"
    "/ee éwé\n"
    "/kbp kabiyè\n"
    "/en english\n\n"
    "**Alertes chaque matin**\n"
    "/alerte suivi d'un sujet, par exemple : /alerte appel d'offres informatique\n"
    "/alertes pour voir vos alertes\n"
    "/stopalertes pour les arrêter\n\n"
    "**Conversation**\n"
    "/nouveau pour repartir de zéro\n"
    "/erreur pour signaler une erreur dans ma dernière réponse\n"
    "/aide pour revoir ce message"
)
# A bare greeting or "who are you?" gets the welcome and its menu (MENU).
_GREETING_RE = re.compile(
    r"(?:(?:bonjour|bonsoir|salut|coucou|hello|hi|hey|slt|bjr|bsr|cc|togolm)[\s!.,]*)+"
    r"|(?:(?:bonjour|bonsoir|salut)[\s!.,]+)?"
    r"(?:(?:tu es|vous êtes|t'es) qui|qui (?:es[- ]tu|êtes[- ]vous)|who are you|aide|help|menu)"
    r"[\s?!.]*",
    re.IGNORECASE,
)
LANGUAGE_SET = {
    "fr": "C'est noté, je réponds en français.",
    "ee": "C'est noté, je réponds en éwé (expérimental : envoyez /erreur pour signaler une faute).",
    "kbp": "C'est noté, je réponds en kabiyè (expérimental : envoyez /erreur pour signaler une faute).",
    "en": "Noted, I will answer in English.",
}
RESET = "Nouvelle conversation : je ne tiens plus compte des messages précédents."
QUOTA_REACHED = (
    "Vous avez atteint la limite de {n} questions pour aujourd'hui. Revenez demain, "
    "ou utilisez togolm.com."
)
FAILURE = "Désolé, je n'ai pas pu répondre pour le moment. Réessayez dans quelques minutes."
VOICE_FAILED = "Je n'ai pas compris ce message vocal. Pouvez-vous l'écrire ou le réenregistrer ?"
PHOTO_FAILED = "Je n'ai pas pu lire cette photo. Pouvez-vous la reprendre, bien nette et de près ?"
FILE_UNSUPPORTED = "Je lis les photos, pas encore les fichiers. Envoyez une photo du document."
# Sent once per person, before the first photo is answered.
PHOTO_NOTICE = (
    "🔒 Votre photo est transmise à notre modèle d'IA pour être lue. TogoLM ne la garde pas. "
    "Cachez les numéros ou les noms qui ne servent pas à votre question."
)
PHOTO_QUESTION = (
    "Explique simplement ce document : ce qu'il dit, ce qu'il me demande de faire et avant "
    "quelle date."
)
# Marks a photo in the conversation: while it is there, answers may quote a
# personal document. They are then never stored outside Redis (24 hours).
PHOTO_MARK = "[Photo]"
PRIVATE_ANSWER = "[Réponse à une photo, non conservée]"
TOO_SHORT = "Pouvez-vous préciser votre question ?"

# The welcome with a menu instead of commands to type. A reply equal to MENU is
# a marker: the channel sends MENU_INTRO with its own interactive menu (a
# WhatsApp list behind a "Menu" button, a Telegram keyboard). Choosing an entry
# sends its label (Telegram) or its id (WhatsApp), both handled by menu_reply.
MENU = "\x00menu"
MENU_CHANNELS = frozenset({"telegram", "whatsapp"})
MENU_BUTTON = "Menu"
MENU_INTRO = (
    "Bonjour ! Je suis TogoLM, l'assistant qui répond à vos questions sur le Togo "
    "(démarches, lois, santé, éducation, économie, actualité) à partir de sources "
    "officielles.\n\n"
    "Posez votre question par écrit, en message vocal, ou envoyez la photo d'un document "
    "à expliquer.\n\n"
    "Touchez « Menu » pour choisir la langue des réponses, recevoir des alertes "
    "ou repartir de zéro."
)
# (section, [(id, label, description)]). WhatsApp limits: 10 rows, a label of
# 24 characters, a description of 72, a section title of 24.
MENU_SECTIONS = (
    (
        "Langue des réponses",
        (
            ("fr", "Français", "Réponses en français"),
            ("ee", "Éwé", "Réponses en éwé (expérimental)"),
            ("kbp", "Kabiyè", "Réponses en kabiyè (expérimental)"),
            ("en", "English", "Answers in English"),
        ),
    ),
    (
        "Alertes chaque matin",
        (
            ("alerte", "Créer une alerte", "Les nouveaux documents publics sur un sujet"),
            ("alertes", "Mes alertes", "Les sujets que vous suivez"),
            ("stopalertes", "Arrêter mes alertes", "Ne plus rien recevoir"),
        ),
    ),
    (
        "Conversation",
        (
            ("nouveau", "Nouvelle conversation", "Oublier les messages précédents"),
            ("erreur", "Signaler une erreur", "Corriger ma dernière réponse"),
            ("commandes", "Commandes à taper", "Les mêmes choix, à écrire soi-même"),
        ),
    ),
)
MENU_PREFIX = "menu:"
_MENU_LABELS = {label.casefold(): key for _, rows in MENU_SECTIONS for key, label, _ in rows}
ALERT_PROMPT = (
    "Quel sujet voulez-vous suivre ? Écrivez-le simplement, par exemple : "
    "appel d'offres informatique"
)

REPORT_PROMPT = (
    "Qu'est-ce qui est faux dans ma dernière réponse ? Écrivez-le simplement, "
    "avec la bonne information ou la bonne formulation si vous la connaissez."
)
REPORT_THANKS = "Merci ! Votre signalement est transmis à l'équipe TogoLM."
REPORT_NOTHING = "Je n'ai pas de réponse récente à corriger. Posez d'abord une question."
REPORTS_PER_DAY = 20

# Hosts a clickable link may point to besides the sources cited for the answer
# (every *.gouv.tg host is accepted too). These are the sites the corpus is
# collected from: a link label is model output, which a retrieved page or the
# user's own message can steer, so "[Payer ici](https://anything)" must not
# become a clean-looking link in a chat. Other URLs are printed in full.
TRUSTED_LINK_HOSTS = frozenset(
    {
        "togolm.com",
        "assemblee-nationale.tg",
        "cour-constitutionnelle.tg",
        "otr.tg",
        "cfe.tg",
        "inseed.tg",
        "cnss.tg",
        "inam.tg",
        "ceet.tg",
        "tde.tg",
        "haac.tg",
        "arcep.tg",
        "atop.tg",
        "univ-lome.tg",
        "ul.tg",
        "investirautogo.tg",
        "togo-port.net",
        "anpetogo.org",
        "republicoftogo.com",
        "agencetogopresse.com",
        "togofirst.com",
        "ohada.org",
    }
)


def _redis() -> redis.Redis:
    """The process-wide client (api.app.core.redis): connect and read timeouts."""
    return shared_redis.get_redis()


def _key(channel: str, user_id: str, name: str) -> str:
    return f"togolm:bot:{channel}:{user_id}:{name}"


def first_delivery(channel: str, message_id: str) -> bool:
    """False when this webhook delivery was already handled (channels retry)."""
    try:
        return bool(_redis().set(f"togolm:bot:{channel}:seen:{message_id}", 1, nx=True, ex=86400))
    except Exception:
        return True


def _chosen_language(channel: str, user_id: str) -> str | None:
    try:
        return _redis().get(_key(channel, user_id, "lang"))
    except Exception:
        return None


def get_language(channel: str, user_id: str) -> str:
    return _chosen_language(channel, user_id) or "fr"


def _set_language(channel: str, user_id: str, language: str) -> None:
    try:
        _redis().set(_key(channel, user_id, "lang"), language)
    except Exception:
        pass


def _history(channel: str, user_id: str) -> list[HistoryMessage]:
    try:
        raw = _redis().lrange(_key(channel, user_id, "history"), 0, -1)
        return [HistoryMessage(**json.loads(item)) for item in raw]
    except Exception:
        return []


def _remember(channel: str, user_id: str, question: str, answer: str) -> None:
    key = _key(channel, user_id, "history")
    try:
        pipe = _redis().pipeline()
        pipe.rpush(key, json.dumps({"role": "user", "content": question[:1000]}))
        pipe.rpush(key, json.dumps({"role": "assistant", "content": answer[:2000]}))
        pipe.ltrim(key, -HISTORY_TURNS, -1)
        pipe.expire(key, HISTORY_TTL_S)
        pipe.execute()
    except Exception:
        pass


def _reset(channel: str, user_id: str) -> None:
    try:
        last = _redis().get(_key(channel, user_id, "last"))
        for name in ("history", "last", *([f"answer:{last}"] if last else [])):
            _redis().delete(_key(channel, user_id, name))
    except Exception:
        pass


def _quota_key(channel: str, user_id: str) -> str:
    return _key(channel, user_id, f"day:{datetime.date.today().isoformat()}")


def quota_reached(channel: str, user_id: str) -> bool:
    """Whether today's quota is already used up, without counting anything.
    For the channels, before they download a voice message."""
    try:
        return int(_redis().get(_quota_key(channel, user_id)) or 0) >= DAILY_LIMIT
    except Exception:
        return False


def _within_quota(channel: str, user_id: str) -> bool:
    """Count one question; False once the daily quota is exceeded."""
    key = _quota_key(channel, user_id)
    try:
        pipe = _redis().pipeline()
        pipe.incr(key)
        pipe.expire(key, 2 * 86400)
        count = pipe.execute()[0]
    except Exception:
        return True
    return int(count) <= DAILY_LIMIT


# ── Formatting ───────────────────────────────────────────────────────────────


@dataclass
class Answer:
    text: str
    sources: list[dict]
    procedure: dict | None = None
    language: str = "fr"
    question: str = ""
    off_topic: bool = False
    private: bool = False  # about a photo sent by the user (PHOTO_MARK)
    token: str = field(default_factory=lambda: secrets.token_hex(6))


def _procedure_block(card: dict, style: str) -> str:
    """Exact documents, cost and time of a procedure (rag.procedures)."""
    bold = (lambda t: f"<b>{t}</b>") if style == "html" else (lambda t: f"*{t}*")
    esc = html.escape if style == "html" else (lambda t: t)
    lines = [bold(f"📋 Fiche : {esc(card['title'])}")]
    if card.get("documents"):
        lines.append(bold("Pièces à fournir"))
        lines += [f"☐ {esc(d)[:300]}" for d in card["documents"][:10]]
    if card.get("cost"):
        lines.append(f"💰 {bold('Coût')} : {esc(card['cost'])[:300]}")
    if card.get("duration"):
        lines.append(f"⏱ {bold('Délai')} : {esc(card['duration'])[:300]}")
    if card.get("office"):
        lines.append(f"📍 {esc(card['office'])[:300]}")
    return "\n".join(lines)


def _split(text: str) -> list[str]:
    """Messages of at most MAX_MESSAGE_CHARS, cut between paragraphs."""
    parts, current = [], ""
    for paragraph in text.split("\n\n"):
        while len(paragraph) > MAX_MESSAGE_CHARS:
            parts.append(paragraph[:MAX_MESSAGE_CHARS])
            paragraph = paragraph[MAX_MESSAGE_CHARS:]
        if current and len(current) + len(paragraph) + 2 > MAX_MESSAGE_CHARS:
            parts.append(current)
            current = paragraph
        else:
            current = f"{current}\n\n{paragraph}" if current else paragraph
    if current:
        parts.append(current)
    return parts


def _link_host(url: str) -> str:
    """Lower-case host of an http(s) URL without "www.", '' when it has none
    or when the URL is written to look like another host."""
    if "\\" in url:  # browsers read "\" as "/": evil.com\@jo.gouv.tg is evil.com
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return ""
    return (parts.hostname or "").lower().removeprefix("www.")


def link_allowed(url: str, cited_hosts: Iterable[str] = ()) -> bool:
    """True when `url` points to a source cited for the answer (exact host) or
    to a trusted site (TRUSTED_LINK_HOSTS and their subdomains, *.gouv.tg)."""
    host = _link_host(url)
    if not host:
        return False
    if host in cited_hosts or host.endswith(".gouv.tg"):
        return True
    return any(host == h or host.endswith("." + h) for h in TRUSTED_LINK_HOSTS)


def source_hosts(sources: list[dict]) -> set[str]:
    return {h for h in (_link_host(s.get("url") or "") for s in sources) if h}


def to_telegram_html(markdown: str, cited_hosts: Iterable[str] = ()) -> str:
    """The model's Markdown as the HTML subset Telegram renders.

    A Markdown link becomes a clickable link only when link_allowed() accepts
    its URL; otherwise the label is followed by the URL in full, so nobody
    taps a friendly label that leads somewhere else."""
    cited = set(cited_hosts)

    def link(match: re.Match) -> str:
        label, escaped_url = match.group(1), match.group(2)
        url = html.unescape(escaped_url)
        if link_allowed(url, cited):
            return f'<a href="{html.escape(url)}">{label}</a>'
        return escaped_url if label.strip() == escaped_url else f"{label} ({escaped_url})"

    text = html.escape(markdown, quote=False)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"^\s*[*-]\s+", "• ", text, flags=re.MULTILINE)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", link, text)
    return text


def to_whatsapp(markdown: str) -> str:
    """The model's Markdown as WhatsApp formatting (*bold*, _italic_)."""
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", markdown, flags=re.MULTILINE)
    text = re.sub(r"^\s*[*-]\s+", "• ", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)
    return text


def render(answer: Answer, style: str) -> list[str]:
    """Messages to send for an answer: the text, then up to 3 sources."""
    if style == "html":
        body = to_telegram_html(answer.text, source_hosts(answer.sources))
    else:
        body = to_whatsapp(answer.text)
    if answer.sources:
        lines = []
        for s in answer.sources[:3]:
            title = (s.get("title") or s.get("url") or "")[:90]
            if style == "html":
                lines.append(f'• <a href="{html.escape(s["url"])}">{html.escape(title)}</a>')
            else:
                lines.append(f"• {title}\n  {s['url']}")
        header = "<b>Sources</b>" if style == "html" else "*Sources*"
        body += f"\n\n{header}\n" + "\n".join(lines)
    if answer.procedure:
        body += "\n\n" + _procedure_block(answer.procedure, style)
    return _split(body)


# ── Handling ─────────────────────────────────────────────────────────────────


def _command(channel: str, user_id: str, text: str) -> str | None:
    word = text.strip().split()[0].lower().lstrip("/").split("@")[0] if text.strip() else ""
    if not text.strip().startswith("/"):
        return None
    if word in ("start", "aide", "help", "menu"):
        return MENU
    if word in ("commandes", "commands"):
        return WELCOME
    if word in LANGUAGES:
        _set_language(channel, user_id, word)
        return LANGUAGE_SET[word]
    if word in ("langue", "language"):
        parts = text.split()
        if len(parts) > 1 and parts[1].lower() in LANGUAGES:
            _set_language(channel, user_id, parts[1].lower())
            return LANGUAGE_SET[parts[1].lower()]
        return "Langues : /fr, /ee (éwé), /kbp (kabiyè), /en."
    if word in ("nouveau", "new", "reset"):
        _reset(channel, user_id)
        return RESET
    if word in ("erreur", "error"):
        words = text.split(maxsplit=1)[1:]
        if words:
            return _report(channel, user_id, words[0])
        if not _last_answer(channel, user_id):
            return REPORT_NOTHING
        if not _expect(channel, user_id, "pending_report"):
            return "Écrivez-le après la commande, par exemple : /erreur le prix a changé"
        return REPORT_PROMPT
    if word in ("alerte", "alert"):
        return _alert_command(channel, user_id, text.split(maxsplit=1)[1:] or [""])
    if word in ("alertes", "alerts"):
        from api.app.features.alerts import service

        subs = service.list_for(channel, user_id)
        if not subs:
            return "Aucune alerte. Exemple : /alerte concours fonction publique"
        return "Vos alertes :\n" + "\n".join(f"• {s['query']}" for s in subs)
    if word in ("stopalertes", "stopalerts"):
        from api.app.features.alerts import service

        count = service.stop_all(channel, user_id)
        return f"{count} alerte(s) arrêtée(s)." if count else "Aucune alerte en cours."
    return MENU


def menu_choice(channel: str, user_id: str, key: str) -> str:
    """The reply to a menu entry (its id, without MENU_PREFIX)."""
    if key == "alerte":
        if not _expect(channel, user_id, "pending_alert"):
            return "Indiquez le sujet suivi, par exemple : /alerte appel d'offres informatique"
        return ALERT_PROMPT
    if key not in {k for _, rows in MENU_SECTIONS for k, _, _ in rows}:
        return MENU
    return _command(channel, user_id, "/" + key) or MENU


_PENDING = ("pending_alert", "pending_report")


def _expect(channel: str, user_id: str, name: str) -> bool:
    """The next message answers a question we asked, not one for the assistant.
    Only the last one asked counts."""
    try:
        pipe = _redis().pipeline()
        for other in _PENDING:
            pipe.delete(_key(channel, user_id, other))
        pipe.set(_key(channel, user_id, name), "1", ex=15 * 60)
        pipe.execute()
        return True
    except Exception:
        return False


def _take_pending(channel: str, user_id: str, name: str) -> bool:
    """True once after _expect: the next message is the subject or the report."""
    try:
        pipe = _redis().pipeline()
        pipe.get(_key(channel, user_id, name))
        pipe.delete(_key(channel, user_id, name))
        return bool(pipe.execute()[0])
    except Exception:
        return False


def _report(channel: str, user_id: str, comment: str) -> str:
    """Send what the user says is wrong with the last answer to the admin,
    next to the reports made on the site."""
    from api.app.core.rate_limit import within_limit
    from api.app.features.feedback.router import complete_feedback

    last = _last_answer(channel, user_id)
    if last is None:
        return REPORT_NOTHING
    if not within_limit("bot-report", f"{channel}:{user_id}", REPORTS_PER_DAY, 86_400):
        return "Vous avez déjà envoyé beaucoup de signalements aujourd'hui. Merci, et à demain !"
    record, comment = last[1], comment.strip()[:2000]
    try:
        if record.get("report_id"):  # already reported with "Pas utile"
            complete_feedback(record["report_id"], comment)
        else:
            _record_report(channel, record, comment)
    except Exception:
        logger.exception("Bot report not saved (%s)", channel)
        return "Désolé, le signalement n'a pas pu être enregistré. Réessayez dans quelques minutes."
    return REPORT_THANKS


def menu_reply(channel: str, user_id: str, menu_id: str, style: str) -> list[str]:
    """A tap on a WhatsApp list entry (id "menu:<key>")."""
    key = menu_id.removeprefix(MENU_PREFIX)
    reply = menu_choice(channel, user_id, key)
    if reply == MENU:
        return [MENU]
    return [to_telegram_html(reply) if style == "html" else to_whatsapp(reply)]


def _alert_command(channel: str, user_id: str, words: list[str]) -> str:
    from api.app.features.alerts import service

    query = words[0].strip()
    if len(query) < 3:
        return "Indiquez le sujet suivi, par exemple : /alerte appel d'offres informatique"
    try:
        sub = service.create(channel, user_id, query)
    except service.AlertError:
        return f"Vous suivez déjà {service.MAX_PER_TARGET} sujets : /stopalertes pour repartir de zéro."
    return (
        f"🔔 Alerte créée : « {sub['query']} ». Chaque matin, je vous envoie les nouveaux "
        "documents publics qui en parlent."
    )


def _ask(
    channel: str,
    user_id: str,
    question: str,
    translated: bool = False,
    language: str | None = None,
    input_mode: str = "text",
    image: ImageAttachment | None = None,
) -> Answer:
    """`question` is empty for a photo sent without a caption."""
    from api.app.features.query.router import (
        _display_sources,
        _procedure_for,
        _run_image_query,
        _run_text_query,
    )

    language = language or get_language(channel, user_id)
    history = _history(channel, user_id)
    private = image is not None or any(m.content.startswith(PHOTO_MARK) for m in history)
    request = QueryRequest(
        question=question or PHOTO_QUESTION, language=language, history=history, image=image
    )
    if image is not None:
        question = f"{PHOTO_MARK} {question}".strip()
    t0 = time.monotonic()
    if image is not None:
        result = _run_image_query(request)
    elif translated or private:
        # Already French (voice): skip the pipeline's own translation step.
        # About a photo: translated here, because _run_text_query also offers
        # Éwé and Kabiyè answers for public review.
        from rag.generation import question_for_pipeline
        from rag.orchestration.graph import run_query_graph

        result = run_query_graph(
            question=question if translated else question_for_pipeline(question, language),
            category=None,
            language=language,
            history=request.history,
        )
    else:
        result = _run_text_query(request)
    log_query(
        question,
        language,
        result.search_category,
        result.is_off_topic,
        len(result.chunks),
        int((time.monotonic() - t0) * 1000),
        f"bot:{channel}",
        channel=channel,
        input_mode=input_mode,
        user=user_hash(channel, user_id),
    )
    _remember(channel, user_id, question, result.answer)
    sources = _display_sources(
        [{"title": c.title, "url": c.url, "score": round(c.score, 4)} for c in result.chunks]
    )
    answer = Answer(
        result.answer,
        [s for s in sources if s.get("url")],
        _procedure_for(sources, question),
        language,
        question=question,
        off_topic=result.is_off_topic,
        private=private,
    )
    _save_answer(channel, user_id, answer)
    return answer


# ── After an answer: rating and follow-up questions ──────────────────────────


@dataclass
class FollowUp:
    """What a channel offers under an answer, as buttons."""

    token: str
    questions: list[str]
    language: str = "fr"


RATE_PREFIX = "rate:"
ASK_PREFIX = "ask:"
RATE_USEFUL = {"fr": "👍 Utile", "en": "👍 Useful"}
RATE_NOT_USEFUL = {"fr": "👎 Pas utile", "en": "👎 Not useful"}
RATED_USEFUL = "Merci pour votre retour !"
RATED_NOT_USEFUL = (
    "C'est noté, merci. Pour dire ce qui n'allait pas, envoyez /erreur suivi de votre remarque."
)
RATED_ALREADY = "Vous avez déjà donné votre avis sur cette réponse, merci."
ANSWER_EXPIRED = "Cette réponse est trop ancienne. Posez de nouveau votre question."


def label(texts: dict[str, str], language: str) -> str:
    """French for the languages without their own wording."""
    return texts.get(language, texts["fr"])


def rate_ids(token: str) -> tuple[str, str]:
    return f"{RATE_PREFIX}{token}:1", f"{RATE_PREFIX}{token}:0"


def _store_record(channel: str, user_id: str, token: str, record: dict) -> None:
    _redis().set(_key(channel, user_id, f"answer:{token}"), json.dumps(record), ex=HISTORY_TTL_S)


def _save_answer(channel: str, user_id: str, answer: Answer) -> None:
    """Keep the answer for a day, for its buttons and /erreur."""
    if answer.off_topic:
        return
    record = {
        "question": answer.question[:2000],
        "answer": PRIVATE_ANSWER if answer.private else answer.text[:8000],
        "language": answer.language,
    }
    try:
        _store_record(channel, user_id, answer.token, record)
        _redis().set(_key(channel, user_id, "last"), answer.token, ex=HISTORY_TTL_S)
    except Exception:
        logger.debug("Bot answer not kept", exc_info=True)


def _saved_answer(channel: str, user_id: str, token: str) -> dict | None:
    """Looked up under the user's own key: nobody can rate someone else's."""
    try:
        raw = _redis().get(_key(channel, user_id, f"answer:{token}"))
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _last_answer(channel: str, user_id: str) -> tuple[str, dict] | None:
    try:
        token = _redis().get(_key(channel, user_id, "last"))
    except Exception:
        return None
    record = _saved_answer(channel, user_id, token) if token else None
    return (token, record) if record else None


def follow_up(channel: str, user_id: str, answer: Answer) -> FollowUp | None:
    """Buttons for an answer already sent; None for small talk or without
    Redis. No question is suggested from an answer about a personal document."""
    from rag.generation.suggestions import suggest_questions

    record = _saved_answer(channel, user_id, answer.token)
    if record is None:
        return None
    questions = (
        [] if answer.private else suggest_questions(answer.question, answer.text, answer.language)
    )
    if questions:
        try:
            _store_record(channel, user_id, answer.token, {**record, "questions": questions})
        except Exception:
            questions = []
    return FollowUp(answer.token, questions, answer.language)


def suggested_question(channel: str, user_id: str, data: str) -> str | None:
    """The question behind a button ("ask:<token>:<index>")."""
    token, _, index = data.removeprefix(ASK_PREFIX).partition(":")
    questions = (_saved_answer(channel, user_id, token) or {}).get("questions") or []
    return questions[int(index)] if index.isdecimal() and int(index) < len(questions) else None


def rate(channel: str, user_id: str, data: str) -> str:
    """Reply to a tap on "Utile" or "Pas utile" ("rate:<token>:<1 or 0>")."""
    token, _, value = data.removeprefix(RATE_PREFIX).partition(":")
    record = _saved_answer(channel, user_id, token)
    if record is None:
        return ANSWER_EXPIRED
    try:
        first = _redis().set(
            _key(channel, user_id, f"rated:{token}"), value, nx=True, ex=HISTORY_TTL_S
        )
    except Exception:
        first = True
    if not first:
        return RATED_ALREADY
    if value == "1":
        log_event(channel, "useful")
        return RATED_USEFUL
    log_event(channel, "not_useful")
    try:
        report_id = _record_report(channel, record, None)
        _store_record(channel, user_id, token, {**record, "report_id": report_id})
    except Exception:
        logger.exception("Bot rating not saved (%s)", channel)
    return RATED_NOT_USEFUL


def rate_last(channel: str, user_id: str, useful: bool) -> str | None:
    """A 👍 or 👎 reaction, on the last answer; None when there is none."""
    last = _last_answer(channel, user_id)
    return rate(channel, user_id, rate_ids(last[0])[0 if useful else 1]) if last else None


def _record_report(channel: str, record: dict, comment: str | None) -> str:
    from api.app.features.feedback.router import FeedbackRequest, record_feedback

    category = "incorrect" if comment else "other"
    return record_feedback(
        FeedbackRequest(
            category=category,
            question=record["question"],
            answer=record["answer"] or "-",
            comment=comment,
            language=record["language"],
        ),
        category,
        f"bot:{channel}",
    )


def handle_text(
    channel: str,
    user_id: str,
    text: str,
    style: str,
    translated: bool = False,
    counted: bool = False,
    language: str | None = None,
    answers: list[Answer] | None = None,
    input_mode: str = "text",
) -> list[str]:
    """Replies (already formatted for the channel) to a text message.
    `counted`: the caller already took this question from the daily quota.
    `answers`: receives the answer itself, for its buttons (follow_up) or for a
    channel that reads it aloud."""

    def fmt(reply: str) -> list[str]:
        if reply == MENU:
            reply = MENU if channel in MENU_CHANNELS else WELCOME
            if reply == MENU:
                return [MENU]
        return [to_telegram_html(reply) if style == "html" else to_whatsapp(reply)]

    menu_key = _MENU_LABELS.get(text.strip().casefold())
    if menu_key and channel in MENU_CHANNELS:
        return fmt(menu_choice(channel, user_id, menu_key))
    if not text.strip().startswith("/"):
        if _take_pending(channel, user_id, "pending_alert"):
            return fmt(_alert_command(channel, user_id, [text]))
        if _take_pending(channel, user_id, "pending_report"):
            return fmt(_report(channel, user_id, text))
    reply = _command(channel, user_id, text)
    if reply is not None:
        return fmt(reply)
    if _GREETING_RE.fullmatch(text.strip().replace("\u2019", "'")):
        return fmt(MENU)
    if text.strip().rstrip(".") in ("1", "2", "3"):  # a suggested question, by its number
        last = _last_answer(channel, user_id)
        index = int(text.strip().rstrip(".")) - 1
        questions = (last[1].get("questions") or []) if last else []
        if index < len(questions):
            text = questions[index]
    if len(text.strip()) < 3:
        return [TOO_SHORT]
    # "Merci !" gets a ready reply: it costs nothing, so it is not counted.
    if not counted and not is_small_talk(text) and not _within_quota(channel, user_id):
        return [QUOTA_REACHED.format(n=DAILY_LIMIT)]
    try:
        answer = _ask(channel, user_id, text.strip()[:4000], translated, language, input_mode)
        if answers is not None:
            answers.append(answer)
        return render(answer, style)
    except Exception as exc:
        logger.exception("Bot answer failed (%s)", channel)
        log_query(
            text.strip()[:4000],
            language or get_language(channel, user_id),
            None,
            False,
            0,
            0,
            f"bot:{channel}",
            channel=channel,
            input_mode=input_mode,
            user=user_hash(channel, user_id),
            status="error",
            error=type(exc).__name__,
        )
        return [FAILURE]


def handle_photo(
    channel: str,
    user_id: str,
    mime_type: str,
    data_b64: str,
    caption: str,
    style: str,
    answers: list[Answer] | None = None,
) -> list[str]:
    """Explain a photographed document, or answer the caption about it. The
    photo is only held in memory; the log keeps the caption, not the content."""
    try:
        image = ImageAttachment(mime_type=mime_type, data=data_b64)
    except ValueError:
        return [PHOTO_FAILED]
    if not _within_quota(channel, user_id):
        return [QUOTA_REACHED.format(n=DAILY_LIMIT)]
    try:
        answer = _ask(channel, user_id, caption.strip()[:4000], input_mode="image", image=image)
    except Exception as exc:
        logger.error("Bot photo failed (%s): %s", channel, type(exc).__name__)
        log_event(channel, "error", f"photo: {type(exc).__name__}")
        return [FAILURE]
    if answers is not None:
        answers.append(answer)
    return render(answer, style)


def photo_notice(channel: str, user_id: str) -> str | None:
    """What happens to a photo, the first time someone sends one."""
    try:
        key = _key(channel, user_id, "photo_notice")
        return PHOTO_NOTICE if _redis().set(key, 1, nx=True, ex=90 * 86400) else None
    except Exception:
        return PHOTO_NOTICE


def handle_voice(
    channel: str,
    user_id: str,
    mime_type: str,
    data_b64: str,
    style: str,
    answers: list[Answer] | None = None,
) -> list[str]:
    """Transcribe a voice message (French, Éwé, Kabiyè), then answer it, in
    the language spoken unless the user chose one (/fr, /ee...).

    The daily quota is taken first: transcription is a paid model call, and it
    used to run for every voice message, quota or not."""
    from rag.generation.audio import transcribe_audio

    if not _within_quota(channel, user_id):
        return [QUOTA_REACHED.format(n=DAILY_LIMIT)]
    language = get_language(channel, user_id)
    try:
        heard = transcribe_audio(mime_type, data_b64, language)
    except Exception as exc:
        logger.exception("Bot voice transcription failed (%s)", channel)
        log_event(channel, "error", f"transcription: {type(exc).__name__}")
        return [VOICE_FAILED]
    text = (heard.get("text") or "").strip()
    if len(text) < 3:
        return [VOICE_FAILED]
    quote = html.escape(text) if style == "html" else text
    echo = f"🎙️ <i>« {quote} »</i>" if style == "html" else f"🎙️ _« {quote} »_"
    # Search with the transcriber's own French translation, made from the
    # audio: translating the Éwé/Kabiyè transcript again turned "fonyo"
    # ("Mbenade, le fonyo de ma") into "fonio", the cereal, and the answer
    # came with articles about it. The answer stays in the chosen language.
    question = (heard.get("translation_fr") or "").strip() or text
    spoken = heard.get("spoken_language")
    if spoken in LANGUAGES and not _chosen_language(channel, user_id):
        language = spoken
    return [
        echo,
        *handle_text(
            channel,
            user_id,
            question,
            style,
            translated=question != text,
            counted=True,
            language=language,
            answers=answers,
            input_mode="voice",
        ),
    ]


def spoken_answer(answer: Answer) -> bytes | None:
    """MP3 of an answer to a voice message; None when there is no voice for
    its language or it failed: the written answer was already sent."""
    from api.app.features.query.speech import speak
    from rag.generation.speech import SpeechError, speech_available

    if not speech_available(answer.language):
        return None
    try:
        return speak(answer.text, answer.language)
    except SpeechError as exc:
        logger.warning("No spoken answer (%s): %s", answer.language, exc)
        return None
