"""Telegram and WhatsApp bots: formatting, commands, quota, webhook security."""

import datetime
import hashlib
import hmac
import json
from unittest.mock import patch

import httpcore
import pytest
from fastapi.testclient import TestClient

from api.app.features.bots import core, telegram, whatsapp, whatsapp_templates
from api.app.main import app

client = TestClient(app)


class FakeRedis:
    def __init__(self):
        self.kv, self.lists = {}, {}

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = str(v)
        return True

    def incr(self, k):
        self.kv[k] = str(int(self.kv.get(k, 0)) + 1)
        return int(self.kv[k])

    def lrange(self, k, start, end):
        return list(self.lists.get(k, []))

    def rpush(self, k, v):
        self.lists.setdefault(k, []).append(v)

    def ltrim(self, k, start, end):
        self.lists[k] = self.lists.get(k, [])[start:]

    def delete(self, k):
        self.lists.pop(k, None)
        self.kv.pop(k, None)

    def expire(self, k, ttl):
        pass

    def pipeline(self):
        outer, results = self, []

        class Pipe:
            def __getattr__(self, name):
                def call(*args, **kwargs):
                    results.append(getattr(outer, name)(*args, **kwargs))
                    return self

                return call

            def execute(self):
                return results

        return Pipe()


@pytest.fixture
def fake_redis():
    fake = FakeRedis()
    with patch.object(core, "_redis", return_value=fake):
        yield fake


def test_markdown_is_converted_for_each_channel():
    md = "### Étapes\n* **Déposer** le dossier & payer\n[Source](https://cfe.tg/a)"
    assert core.to_telegram_html(md) == (
        "<b>Étapes</b>\n• <b>Déposer</b> le dossier &amp; payer\n"
        '<a href="https://cfe.tg/a">Source</a>'
    )
    assert (
        core.to_whatsapp(md)
        == "*Étapes*\n• *Déposer* le dossier & payer\nSource (https://cfe.tg/a)"
    )


def test_answer_rendering_adds_sources_and_splits_long_texts():
    answer = core.Answer("Réponse.", [{"title": "Décret 2026-011", "url": "https://jo.gouv.tg/x"}])
    (message,) = core.render(answer, "html")
    assert message.endswith('<b>Sources</b>\n• <a href="https://jo.gouv.tg/x">Décret 2026-011</a>')
    long = core.Answer("\n\n".join(["mot " * 300] * 6), [])
    parts = core.render(long, "whatsapp")
    assert len(parts) > 1
    assert all(len(p) <= core.MAX_MESSAGE_CHARS for p in parts)


def test_commands_set_language_and_reset_history(fake_redis):
    assert core.handle_text("telegram", "42", "/start", "html") == [core.MENU]
    assert "éwé" in core.handle_text("telegram", "42", "/ee", "html")[0]
    assert core.get_language("telegram", "42") == "ee"
    core._remember("telegram", "42", "Question ?", "Réponse.")
    assert len(core._history("telegram", "42")) == 2
    core.handle_text("telegram", "42", "/nouveau", "html")
    assert core._history("telegram", "42") == []


def test_questions_are_answered_within_the_daily_quota(fake_redis):
    answer = core.Answer("Le taux est de **5,3637 %**.", [])
    with (
        patch.object(core, "_ask", return_value=answer) as ask,
        patch.object(core, "DAILY_LIMIT", 1),
    ):
        assert core.handle_text("whatsapp", "228900", "Taux légal 2026 ?", "whatsapp") == [
            "Le taux est de *5,3637 %*."
        ]
        assert "limite" in core.handle_text("whatsapp", "228900", "Encore ?", "whatsapp")[0]
    ask.assert_called_once()


def test_pipeline_failure_gets_a_polite_reply(fake_redis):
    with patch.object(core, "_ask", side_effect=RuntimeError("down")):
        assert core.handle_text("telegram", "1", "Question ?", "html") == [core.FAILURE]


def test_telegram_webhook_requires_its_secret(monkeypatch):
    update = {"update_id": 1, "message": {"chat": {"id": 7}, "text": "Bonjour"}}
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert client.post("/v1/bots/telegram/webhook", json=update).status_code == 404

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cret")
    bad = {"X-Telegram-Bot-Api-Secret-Token": "nope"}
    assert client.post("/v1/bots/telegram/webhook", json=update, headers=bad).status_code == 403

    with patch.object(telegram, "process_update") as process:
        ok = {"X-Telegram-Bot-Api-Secret-Token": "s3cret"}
        assert client.post("/v1/bots/telegram/webhook", json=update, headers=ok).status_code == 200
    process.assert_called_once_with(update)


def test_whatsapp_webhook_verification_and_signature(monkeypatch):
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-me")
    params = {"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"}
    assert client.get("/v1/bots/whatsapp/webhook", params=params).text == "42"
    params["hub.verify_token"] = "wrong"
    assert client.get("/v1/bots/whatsapp/webhook", params=params).status_code == 403

    for name, value in (
        ("WHATSAPP_TOKEN", "token"),
        ("WHATSAPP_PHONE_NUMBER_ID", "123"),
        ("WHATSAPP_APP_SECRET", "app-secret"),
    ):
        monkeypatch.setenv(name, value)
    message = {"from": "22890000000", "id": "wamid.1", "type": "text", "text": {"body": "Salut"}}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [message]}}]}]}).encode()
    signature = "sha256=" + hmac.new(b"app-secret", body, hashlib.sha256).hexdigest()

    bad = {"X-Hub-Signature-256": "sha256=0", "Content-Type": "application/json"}
    assert client.post("/v1/bots/whatsapp/webhook", content=body, headers=bad).status_code == 403
    with patch.object(whatsapp, "process_message") as process:
        good = {"X-Hub-Signature-256": signature, "Content-Type": "application/json"}
        assert (
            client.post("/v1/bots/whatsapp/webhook", content=body, headers=good).status_code == 200
        )
    process.assert_called_once_with(message)


def test_voice_searches_with_the_transcribers_french_translation(fake_redis):
    heard = {"text": "Mbenade, le fonyo de ma", "translation_fr": "Bonjour, comment vas-tu ?"}
    with (
        patch("rag.generation.audio.transcribe_audio", return_value=heard),
        patch.object(core, "_ask", return_value=core.Answer("Woezɔ !", [])) as ask,
    ):
        echo, reply = core.handle_voice("telegram", "9", "audio/ogg", "AAAA", "html")
    assert "Mbenade, le fonyo de ma" in echo
    assert ask.call_args.args[2] == "Bonjour, comment vas-tu ?"
    assert ask.call_args.args[3] is True  # no second translation
    assert reply == "Woezɔ !"


# ── Quota before any voice work ──────────────────────────────────────────────


def test_voice_message_over_the_quota_is_not_transcribed(fake_redis):
    heard = {"text": "Quel est le taux légal ?", "translation_fr": ""}
    with (
        patch("rag.generation.audio.transcribe_audio", return_value=heard) as transcribe,
        patch.object(core, "_ask", return_value=core.Answer("5,36 %.", [])) as ask,
        patch.object(core, "DAILY_LIMIT", 1),
    ):
        first = core.handle_voice("telegram", "9", "audio/ogg", "AAAA", "html")
        second = core.handle_voice("telegram", "9", "audio/ogg", "AAAA", "html")
    assert first[-1] == "5,36 %."
    assert second == [core.QUOTA_REACHED.format(n=1)]
    transcribe.assert_called_once()  # nothing transcribed for the refused message
    ask.assert_called_once()


def test_voice_message_counts_once_against_the_quota(fake_redis):
    heard = {"text": "Quel est le taux légal ?", "translation_fr": ""}
    with (
        patch("rag.generation.audio.transcribe_audio", return_value=heard),
        patch.object(core, "_ask", return_value=core.Answer("5,36 %.", [])),
    ):
        core.handle_voice("whatsapp", "228900", "audio/ogg", "AAAA", "whatsapp")
    assert fake_redis.kv[core._quota_key("whatsapp", "228900")] == "1"


def test_failed_transcriptions_use_the_quota_too(fake_redis):
    """Each one is a paid model call: they cannot be free and unlimited."""
    with (
        patch("rag.generation.audio.transcribe_audio", side_effect=RuntimeError("bad audio")),
        patch.object(core, "DAILY_LIMIT", 2),
    ):
        replies = [
            core.handle_voice("telegram", "5", "audio/ogg", "AAAA", "html") for _ in range(3)
        ]
    assert replies == [[core.VOICE_FAILED], [core.VOICE_FAILED], [core.QUOTA_REACHED.format(n=2)]]


def test_quota_reached_does_not_count(fake_redis):
    with patch.object(core, "DAILY_LIMIT", 1):
        assert core.quota_reached("telegram", "7") is False
        assert core.quota_reached("telegram", "7") is False  # asking is free
        assert core._within_quota("telegram", "7") is True
        assert core.quota_reached("telegram", "7") is True
    with patch.object(core, "_redis", side_effect=ConnectionError("down")):
        assert core.quota_reached("telegram", "7") is False  # fail open


def test_telegram_does_not_download_voice_once_the_quota_is_reached(fake_redis):
    update = {"update_id": 77, "message": {"chat": {"id": 7}, "voice": {"file_id": "F1"}}}
    with (
        patch.object(core, "DAILY_LIMIT", 0),
        patch.object(telegram, "_call", return_value={"ok": True}),
        patch.object(telegram, "_download") as download,
        patch.object(telegram, "send") as send,
        patch.object(core, "handle_voice") as handle_voice,
    ):
        telegram.process_update(update)
    download.assert_not_called()
    handle_voice.assert_not_called()
    send.assert_called_once_with(7, [core.QUOTA_REACHED.format(n=0)])


def test_whatsapp_does_not_download_audio_once_the_quota_is_reached(fake_redis):
    message = {"from": "22890000000", "id": "wamid.9", "type": "audio", "audio": {"id": "M1"}}
    with (
        patch.object(core, "DAILY_LIMIT", 0),
        patch.object(whatsapp, "_download_media") as download,
        patch.object(whatsapp, "send") as send,
    ):
        whatsapp.process_message(message)
    download.assert_not_called()
    send.assert_called_once_with("22890000000", [core.QUOTA_REACHED.format(n=0)])


def test_whatsapp_marks_the_message_read_then_answers(monkeypatch, fake_redis):
    monkeypatch.setenv("WHATSAPP_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    message = {"from": "22890000000", "id": "wamid.5", "type": "text", "text": {"body": "Salut"}}
    with (
        patch.object(core, "handle_text", return_value=["Bonjour"]),
        patch.object(whatsapp.httpx, "post") as post,
    ):
        post.return_value.status_code = 200
        whatsapp.process_message(message)
    receipt, answer = (call.kwargs["json"] for call in post.call_args_list)
    assert receipt == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.5",
        "typing_indicator": {"type": "text"},
    }
    assert answer["to"] == "22890000000"
    assert answer["text"]["body"] == "Bonjour"
    assert post.call_args_list[0].args[0].endswith("/123/messages")


def test_whatsapp_still_answers_when_the_read_receipt_fails(monkeypatch, fake_redis):
    monkeypatch.setenv("WHATSAPP_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    message = {"from": "22890000000", "id": "wamid.6", "type": "text", "text": {"body": "Salut"}}
    with (
        patch.object(core, "handle_text", return_value=["Bonjour"]),
        patch.object(whatsapp, "acknowledge", wraps=whatsapp.acknowledge),
        patch.object(whatsapp.httpx, "post", side_effect=[OSError("down"), None]) as post,
        patch.object(whatsapp, "send") as send,
    ):
        whatsapp.process_message(message)
    assert post.call_count == 1  # the receipt only: send is patched
    send.assert_called_once_with("22890000000", ["Bonjour"])


def test_whatsapp_logs_a_refused_send(monkeypatch, caplog):
    monkeypatch.setenv("WHATSAPP_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    with patch.object(whatsapp.httpx, "post") as post:
        post.return_value.status_code = 401
        post.return_value.text = '{"error": {"message": "Session has expired"}}'
        with caplog.at_level("ERROR", logger="togolm.bots"):
            whatsapp.send("22890000000", ["Bonjour"])
    assert "WhatsApp send refused (401)" in caplog.text
    assert "Session has expired" in caplog.text
    assert "token" not in caplog.text


@pytest.mark.parametrize(
    "text",
    ["Bonjour", "bonsoir !", "Salut TogoLM", "Qui es-tu ?", "Bonjour, qui êtes-vous ?", "menu"],
)
def test_a_greeting_gets_the_welcome_menu(fake_redis, text):
    with patch.object(core, "_ask") as ask:
        assert core.handle_text("whatsapp", "228900", text, "whatsapp") == [core.MENU]
    ask.assert_not_called()


def test_commands_to_type_are_still_listed_on_request(fake_redis):
    reply = core.handle_text("whatsapp", "228900", "/commandes", "whatsapp")[0]
    for command in ("/fr", "/ee", "/kbp", "/en", "/alerte", "/alertes", "/stopalertes", "/nouveau"):
        assert command in reply
    assert "*Alertes chaque matin*" in reply and "**" not in reply


def test_a_channel_without_menu_gets_the_commands_as_text(fake_redis):
    reply = core.handle_text("demo", "1", "Bonjour", "whatsapp")[0]
    assert reply != core.MENU and "/alerte" in reply


def test_whatsapp_menu_is_a_list_within_meta_limits():
    payload = whatsapp.menu_message("22890000000")
    interactive = payload["interactive"]
    assert payload["type"] == "interactive" and interactive["type"] == "list"
    assert interactive["action"]["button"] == "Menu"
    rows = [r for section in interactive["action"]["sections"] for r in section["rows"]]
    assert len(rows) <= 10
    assert len({r["id"] for r in rows}) == len(rows)
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    assert all(len(s["title"]) <= 24 for s in interactive["action"]["sections"])
    assert "/alerte" not in interactive["body"]["text"]


def test_send_turns_the_menu_marker_into_the_list():
    with patch.object(whatsapp, "_post_message", return_value=True) as post:
        whatsapp.send("22890000000", [core.MENU, "Texte"])
    first, second = (c.args[0] for c in post.call_args_list)
    assert first["type"] == "interactive" and second["type"] == "text"


def test_whatsapp_list_choice_sets_the_language(fake_redis):
    replies = core.menu_reply("whatsapp", "228900", "menu:ee", "whatsapp")
    assert "éwé" in replies[0]
    assert core.get_language("whatsapp", "228900") == "ee"


def test_telegram_call_survives_a_reset_connection(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    body = b'{"ok": true}'
    stream = httpcore.MockStream(
        [b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body), body]
    )
    with patch(
        "httpcore._backends.sync.SyncBackend.connect_tcp",
        side_effect=[httpcore.ConnectError("reset"), stream],
    ) as connect:
        assert telegram._call("sendMessage", chat_id=1, text="x") == {"ok": True}
    assert connect.call_count == 2


def test_telegram_keyboard_label_sets_the_language(fake_redis):
    assert "kabiyè" in core.handle_text("telegram", "42", "Kabiyè", "html")[0]
    assert core.get_language("telegram", "42") == "kbp"
    keyboard = telegram.menu_keyboard()["keyboard"]
    assert [b["text"] for row in keyboard for b in row][:2] == ["Français", "Éwé"]


def test_create_alert_from_the_menu_takes_the_next_message_as_subject(fake_redis):
    assert core.menu_reply("whatsapp", "228900", "menu:alerte", "whatsapp") == [
        core.to_whatsapp(core.ALERT_PROMPT)
    ]
    sub = {"query": "concours fonction publique"}
    with (
        patch("api.app.features.alerts.service.create", return_value=sub) as create,
        patch.object(core, "_ask") as ask,
    ):
        reply = core.handle_text("whatsapp", "228900", "concours fonction publique", "whatsapp")
        assert "Alerte créée" in reply[0]
        create.assert_called_once_with("whatsapp", "228900", "concours fonction publique")
        ask.assert_not_called()
        # Only the next message: the one after is a question again.
        with patch.object(core, "_within_quota", return_value=True):
            core.handle_text("whatsapp", "228900", "Prix du passeport ?", "whatsapp")
        ask.assert_called_once()


def test_unknown_menu_id_shows_the_menu_again(fake_redis):
    assert core.menu_reply("whatsapp", "228900", "menu:nimporte", "whatsapp") == [core.MENU]


def test_a_greeting_followed_by_a_question_is_answered(fake_redis):
    with patch.object(core, "_ask", return_value=core.Answer("Réponse.", [])) as ask:
        core.handle_text(
            "whatsapp", "228900", "Bonjour, quel est le prix du passeport ?", "whatsapp"
        )
    ask.assert_called_once()


ALERT = {
    "id": "0b0f7a52-6d4e-4d8e-9f3b-0c9d1c1d7a11",
    "target": "22890000000",
    "query": "budget",
    "since": datetime.datetime(2026, 12, 20, 6, 0),
}
DOCS = [{"title": "Loi de\nfinances 2027", "url": "https://x.tg/a", "source": "x.tg"}]


def _send_alert(monkeypatch, status=200):
    monkeypatch.setenv("WHATSAPP_TOKEN", "token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    with patch.object(whatsapp.httpx, "post") as post:
        post.return_value.status_code = status
        post.return_value.text = "refused"
        whatsapp.send_alert(ALERT, DOCS)
    return post.call_args.kwargs["json"]


def test_whatsapp_alert_uses_the_template_outside_the_24_hour_window(monkeypatch, fake_redis):
    sent = _send_alert(monkeypatch)
    assert sent["type"] == "template"
    template = whatsapp_templates.TEMPLATES[0]
    assert sent["template"]["name"] == template["name"]
    body, show, stop = sent["template"]["components"]
    values = [p["text"] for p in body["parameters"]]
    assert values == ["budget", "1 nouveau document", "Loi de finances 2027"]
    assert all(f"{{{{{i}}}}}" in template["components"][0]["text"] for i in (1, 2, 3))
    assert show["parameters"][0]["payload"] == f"alert-show:{ALERT['id']}:2026-12-20T06:00:00"
    assert stop["parameters"][0]["payload"] == f"alert-stop:{ALERT['id']}"


def test_whatsapp_alert_is_the_full_list_inside_the_window(monkeypatch, fake_redis):
    whatsapp._open_window(ALERT["target"])
    sent = _send_alert(monkeypatch)
    assert sent["type"] == "text" and "https://x.tg/a" in sent["text"]["body"]


def test_a_refused_whatsapp_alert_is_an_error_so_it_is_retried(monkeypatch, fake_redis):
    with pytest.raises(RuntimeError):
        _send_alert(monkeypatch, status=400)


def test_whatsapp_alert_buttons(fake_redis):
    def tap(payload, n):
        message = {
            "from": "22890000000",
            "id": f"wamid.b{n}",
            "type": "button",
            "button": {"payload": payload, "text": "x"},
        }
        with patch.object(whatsapp, "acknowledge"), patch.object(whatsapp, "send") as send:
            whatsapp.process_message(message)
        return send.call_args.args[1][0]

    with patch("api.app.features.alerts.service.digest_since", return_value="Liste") as since:
        assert tap(f"alert-show:{ALERT['id']}:2026-12-20T06:00:00", 1) == "Liste"
    since.assert_called_once_with(
        "whatsapp", "22890000000", ALERT["id"], "2026-12-20T06:00:00", "whatsapp"
    )
    with patch("api.app.features.alerts.service.stop_one", return_value="budget"):
        assert "« budget » arrêtée" in tap(f"alert-stop:{ALERT['id']}", 2)
    assert whatsapp.window_open("22890000000")


# ── Links in Telegram answers ────────────────────────────────────────────────


def test_links_to_unknown_sites_are_printed_not_hidden_behind_a_label():
    html_text = core.to_telegram_html(
        "[Payer ma taxe ici](https://otr-paiement.example/pay?a=1&b=2)"
    )
    assert "<a " not in html_text
    assert html_text == "Payer ma taxe ici (https://otr-paiement.example/pay?a=1&amp;b=2)"


def test_links_to_cited_sources_and_trusted_sites_stay_clickable():
    cited = core.source_hosts([{"url": "https://www.lomeinfos.com/article-1"}, {"url": None}])
    assert cited == {"lomeinfos.com"}
    assert core.to_telegram_html("[Article](https://lomeinfos.com/article-2)", cited) == (
        '<a href="https://lomeinfos.com/article-2">Article</a>'
    )
    # Not cited for this answer, not on the list: plain text.
    assert "<a " not in core.to_telegram_html("[Article](https://lomeinfos.com/article-2)")
    for url in (
        "https://service-public.gouv.tg/demarche/12",
        "https://www.otr.tg/index.php",
        "https://e-services.otr.tg/login",
        "https://togolm.com/contribute",
    ):
        assert core.to_telegram_html(f"[Lien]({url})") == f'<a href="{url}">Lien</a>'


@pytest.mark.parametrize(
    "url",
    [
        "https://jo.gouv.tg.evil.example/decret",  # trusted name as a prefix
        "https://jo.gouv.tg@evil.example/decret",  # trusted name as user info
        "https://evil.example\\@jo.gouv.tg/decret",  # backslash read as a slash
        "https://evilotr.tg/decret",  # not a subdomain of otr.tg
        "https://gouv.tg.example/",
        "https:///decret",
    ],
)
def test_lookalike_urls_are_not_trusted(url):
    assert core.link_allowed(url) is False
    assert "<a " not in core.to_telegram_html(f"[Journal officiel]({url})")


def test_link_urls_cannot_break_out_of_the_href():
    rendered = core.to_telegram_html('[JO](https://jo.gouv.tg/a"onclick="x)')
    assert rendered == '<a href="https://jo.gouv.tg/a&quot;onclick=&quot;x">JO</a>'


def test_rendering_trusts_the_hosts_of_the_answers_own_sources():
    answer = core.Answer(
        "Voir [l'article](https://lomeinfos.com/a) et [ce site](https://ailleurs.example/b).",
        [{"title": "Lomé Infos", "url": "https://lomeinfos.com/a"}],
    )
    (message,) = core.render(answer, "html")
    assert '<a href="https://lomeinfos.com/a">l\'article</a>' in message
    assert "ce site (https://ailleurs.example/b)" in message


def test_whatsapp_list_reply_message_is_routed_to_the_menu(fake_redis):
    message = {
        "from": "22890000000",
        "id": "wamid.menu1",
        "type": "interactive",
        "interactive": {"type": "list_reply", "list_reply": {"id": "menu:fr", "title": "Français"}},
    }
    with (
        patch.object(whatsapp, "acknowledge"),
        patch.object(whatsapp, "send") as send,
    ):
        whatsapp.process_message(message)
    replies = send.call_args.args[1]
    assert "français" in replies[0]


# ── Reporting an error ───────────────────────────────────────────────────────


def test_error_report_reaches_the_admin_with_the_last_answer(fake_redis):
    from db import get_conn

    answer = core.Answer("Il coûte 10 000 FCFA.", [], question="Prix du passeport ?")
    core._save_answer("whatsapp", "228901", answer)
    prompt = core.menu_reply("whatsapp", "228901", "menu:erreur", "whatsapp")
    assert "faux" in prompt[0]
    with patch.object(core, "_ask") as ask:
        reply = core.handle_text("whatsapp", "228901", "C'est 30 000 FCFA", "whatsapp")
    ask.assert_not_called()
    assert reply == [core.REPORT_THANKS]
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM response_feedback WHERE api_key_prefix = 'bot:whatsapp' "
                "RETURNING category, comment, question, answer"
            )
            rows = cur.fetchall()
        conn.commit()
    finally:
        conn.close()
    assert rows == [
        ("incorrect", "C'est 30 000 FCFA", "Prix du passeport ?", "Il coûte 10 000 FCFA.")
    ]
    # Once only: the next message is a question again.
    assert not core._take_pending("whatsapp", "228901", "pending_report")


def test_error_report_needs_a_previous_answer(fake_redis):
    assert core.handle_text("telegram", "77", "/erreur", "html") == [
        core.to_telegram_html(core.REPORT_NOTHING)
    ]


def test_asking_for_an_alert_cancels_a_pending_report(fake_redis):
    core._save_answer("telegram", "78", core.Answer("Réponse.", [], question="Question ?"))
    core.menu_choice("telegram", "78", "erreur")
    core.menu_choice("telegram", "78", "alerte")
    assert not core._take_pending("telegram", "78", "pending_report")
    assert core._take_pending("telegram", "78", "pending_alert")


def test_small_talk_is_not_counted(fake_redis):
    with patch.object(core, "_ask", return_value=core.Answer("Avec plaisir !", [])):
        core.handle_text("telegram", "79", "Merci beaucoup !", "html")
    assert core._quota_key("telegram", "79") not in fake_redis.kv


def test_menu_respects_the_whatsapp_limits():
    rows = [row for _, entries in core.MENU_SECTIONS for row in entries]
    assert len(rows) <= 10
    assert all(len(label) <= 24 and len(text) <= 72 for _, label, text in rows)


def test_telegram_keeps_showing_typing_and_survives_a_failure():
    with patch.object(telegram, "_call", side_effect=RuntimeError("reset")) as call:
        with telegram.showing(5, "typing"):
            pass
    assert call.call_count <= 1
