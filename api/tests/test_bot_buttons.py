"""Bots: rating buttons, follow-up questions and photos of documents."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.app.features.bots import core, telegram, whatsapp
from api.tests.test_bots import fake_redis  # noqa: F401  (fixture)
from db import get_conn
from rag.generation import suggestions

SECRET = "M. KOFFI doit 45 000 FCFA"


def _saved(channel="telegram", user="7", questions=(), **fields):
    answer = core.Answer("Il coûte 30 000 FCFA.", [], question="Prix du passeport ?", **fields)
    core._save_answer(channel, user, answer)
    if questions:
        with patch.object(suggestions, "suggest_questions", return_value=list(questions)):
            core.follow_up(channel, user, answer)
    return answer


def _reports() -> list[tuple]:
    """The reports made by the bots, removed as they are read."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM response_feedback WHERE api_key_prefix LIKE 'bot:%' "
                "RETURNING category, comment, question, answer"
            )
            rows = cur.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


# ── Rating ───────────────────────────────────────────────────────────────────


def test_not_useful_is_one_report_completed_by_the_remark(fake_redis):  # noqa: F811
    _reports()
    answer = _saved()
    _, not_useful = core.rate_ids(answer.token)
    with patch.object(core, "log_event") as event:
        assert core.rate("telegram", "7", not_useful) == core.RATED_NOT_USEFUL
        assert core.rate("telegram", "7", not_useful) == core.RATED_ALREADY
    event.assert_called_once_with("telegram", "not_useful")
    core.handle_text("telegram", "7", "/erreur C'est 35 000 FCFA", "html")
    assert _reports() == [
        ("incorrect", "C'est 35 000 FCFA", "Prix du passeport ?", "Il coûte 30 000 FCFA.")
    ]


def test_useful_is_only_counted(fake_redis):  # noqa: F811
    _reports()
    useful, _ = core.rate_ids(_saved().token)
    with patch.object(core, "log_event") as event:
        assert core.rate("telegram", "7", useful) == core.RATED_USEFUL
    event.assert_called_once_with("telegram", "useful")
    assert _reports() == []


def test_nobody_rates_the_answer_of_someone_else(fake_redis):  # noqa: F811
    useful, _ = core.rate_ids(_saved(user="7").token)
    assert core.rate("telegram", "8", useful) == core.ANSWER_EXPIRED


def test_ratings_are_counted_but_are_not_incidents():
    from api.app.features.admin import usage
    from api.app.features.query.querylog import log_event

    log_event("telegram", "useful")
    log_event("telegram", "error", "test ratings")
    conn = get_conn()
    try:
        stats = next(c for c in usage.summary(conn, 1)["channels"] if c["channel"] == "telegram")
        assert stats["useful"] >= 1 and "useful" not in stats["incidents"]
        kinds = {e["kind"] for e in usage.events(conn, 50, "telegram")}
        assert "error" in kinds and "useful" not in kinds
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM channel_events WHERE kind = 'useful' OR detail = 'test ratings'"
            )
        conn.commit()
    finally:
        conn.close()


# ── Follow-up questions ──────────────────────────────────────────────────────


def test_suggestions_never_look_like_a_command_or_a_link():
    items = [
        "/stopalertes tout de suite",
        "Voir https://x.tg ?",
        "x" * 61,
        3,
        "Quel est le délai ?",
    ]
    assert suggestions._usable([*items, "Quel est le délai ?"]) == ["Quel est le délai ?"]
    assert suggestions._usable({"a": 1}) == []


def test_a_failed_suggestion_leaves_the_rating(fake_redis, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    answer = _saved()
    with patch.object(suggestions, "_client", side_effect=RuntimeError("down")):
        extras = core.follow_up("telegram", "7", answer)
    assert extras.questions == []
    assert len(telegram.answer_buttons(extras)["inline_keyboard"]) == 1


def test_small_talk_has_no_buttons(fake_redis):  # noqa: F811
    assert core.follow_up("telegram", "7", _saved(off_topic=True)) is None


def test_telegram_button_asks_the_question(fake_redis):  # noqa: F811
    token = _saved(questions=["Quel est le délai du passeport ?"]).token
    data = f"ask:{token}:0"
    assert len(data.encode()) <= 64  # Telegram's limit
    update = {
        "update_id": 5,
        "callback_query": {"id": "c", "data": data, "message": {"chat": {"id": 7}}},
    }
    with (
        patch.object(telegram, "_call", return_value={"ok": True, "result": {"message_id": 9}}),
        patch.object(core, "_ask", return_value=core.Answer("Cinq jours.", [])) as ask,
    ):
        telegram.process_update(update)
        telegram.process_update(update)  # delivered twice: answered once
    ask.assert_called_once()
    assert ask.call_args.args[2] == "Quel est le délai du passeport ?"


def test_telegram_adds_the_buttons_under_the_last_message(fake_redis):  # noqa: F811
    def ask(channel, user_id, question, *args, **kwargs):
        answer = core.Answer("Réponse.", [], question=question)
        core._save_answer(channel, user_id, answer)
        return answer

    update = {"update_id": 6, "message": {"chat": {"id": 7}, "text": "Prix du passeport ?"}}
    reply = {"ok": True, "result": {"message_id": 42}}
    with (
        patch.object(telegram, "_call", return_value=reply) as call,
        patch.object(core, "_ask", side_effect=ask),
        patch.object(suggestions, "suggest_questions", return_value=["Où le déposer ?"]),
    ):
        telegram.process_update(update)
    edit = next(c for c in call.call_args_list if c.args[0] == "editMessageReplyMarkup")
    assert edit.kwargs["message_id"] == 42
    rows = edit.kwargs["reply_markup"]["inline_keyboard"]
    assert [b["text"] for row in rows for b in row] == [
        "Où le déposer ?",
        "👍 Utile",
        "👎 Pas utile",
    ]


def test_whatsapp_message_within_meta_limits_and_answers_a_number(fake_redis):  # noqa: F811
    questions = ["Quel est le délai du passeport ?", "Où déposer la demande de passeport ?"]
    token = _saved("whatsapp", "228", questions).token
    payload = whatsapp.follow_up_message("228", core.FollowUp(token, questions))["interactive"]
    assert "tapez 1 ou 2" in payload["body"]["text"] and len(payload["body"]["text"]) <= 1024
    assert all(len(b["reply"]["title"]) <= 20 for b in payload["action"]["buttons"])
    with patch.object(core, "_ask", return_value=core.Answer("Ici.", [])) as ask:
        core.handle_text("whatsapp", "228", "2", "whatsapp")
        assert ask.call_args.args[2] == questions[1]
        assert core.handle_text("whatsapp", "228", "3", "whatsapp") == [core.TOO_SHORT]


@pytest.mark.parametrize(("emoji", "kind"), [("👍", "useful"), ("👎🏾", "not_useful"), ("❤️", None)])
def test_whatsapp_reactions(fake_redis, emoji, kind):  # noqa: F811
    _saved("whatsapp", "228")
    message = {"type": "reaction", "reaction": {"emoji": emoji}}
    with patch.object(core, "log_event") as event, patch.object(core, "_record_report"):
        replies = whatsapp._replies(message, "228", [])
    assert [c.args[1] for c in event.call_args_list] == ([kind] if kind else [])
    assert bool(replies) is bool(kind)  # no menu in reply to a heart


# ── Photos ───────────────────────────────────────────────────────────────────


def _result(answer):
    return SimpleNamespace(answer=answer, chunks=[], is_off_topic=False, search_category=None)


def test_a_photo_leaves_no_trace_outside_the_conversation(fake_redis):  # noqa: F811
    _reports()
    router = "api.app.features.query.router"
    answers = []
    with (
        patch(f"{router}._run_image_query", return_value=_result(SECRET)) as run,
        patch(f"{router}.queue_live_answer") as review,
        patch("rag.orchestration.graph.run_query_graph", return_value=_result(SECRET)),
        patch("rag.generation.question_for_pipeline", return_value="Avant quand ?"),
        patch.object(suggestions, "suggest_questions") as suggest,
        patch.object(core, "log_query") as log,
    ):
        reply = core.handle_photo("telegram", "7", "image/jpeg", "QUJD", "", "html", answers)
        assert SECRET in reply[0]
        assert run.call_args.args[0].question == core.PHOTO_QUESTION
        assert log.call_args.args[0] == "[Photo]"
        assert log.call_args.kwargs["input_mode"] == "image"
        # A question about it, in Éwé: not offered for public review either.
        core._set_language("telegram", "7", "ee")
        core.handle_text("telegram", "7", "Ɣekaɣi ?", "html", answers=answers)
        review.assert_not_called()
        for answer in answers:
            assert core.follow_up("telegram", "7", answer).questions == []
        suggest.assert_not_called()
    core.handle_text("telegram", "7", "/erreur Mauvaise date", "html")
    (report,) = _reports()
    assert report[3] == core.PRIVATE_ANSWER
    kept = [json.loads(v) for k, v in fake_redis.kv.items() if ":answer:" in k]
    assert kept and all(SECRET not in json.dumps(r, ensure_ascii=False) for r in kept)
    core.handle_text("telegram", "7", "/nouveau", "html")
    assert SECRET not in json.dumps([fake_redis.kv, fake_redis.lists], ensure_ascii=False)


def test_photo_notice_only_once(fake_redis):  # noqa: F811
    assert core.photo_notice("whatsapp", "228") == core.PHOTO_NOTICE
    assert core.photo_notice("whatsapp", "228") is None


def test_unreadable_photo_is_not_counted(fake_redis):  # noqa: F811
    assert core.handle_photo("telegram", "7", "image/heic", "QUJD", "", "html") == [
        core.PHOTO_FAILED
    ]
    assert core._quota_key("telegram", "7") not in fake_redis.kv


def test_telegram_picks_the_largest_photo_within_the_limit():
    sizes = [
        {"file_id": "s", "width": 90, "height": 90, "file_size": 1_000},
        {"file_id": "m", "width": 800, "height": 800, "file_size": 200_000},
        {"file_id": "l", "width": 9000, "height": 9000, "file_size": 9_000_000},
    ]
    assert telegram._photo_of({"photo": sizes}) == ("m", "image/jpeg")
    assert (
        telegram._photo_of({"document": {"file_id": "d", "mime_type": "application/pdf"}}) is None
    )


def test_whatsapp_photo_goes_to_the_model_with_its_caption(fake_redis):  # noqa: F811
    message = {"type": "image", "image": {"id": "M", "caption": "Que dois-je payer ?"}}
    with (
        patch.object(whatsapp, "send") as send,
        patch.object(whatsapp, "_download_media", return_value=(b"abc", "image/jpeg")),
        patch.object(core, "handle_photo", return_value=["ok"]) as photo,
    ):
        assert whatsapp._replies(message, "228", []) == ["ok"]
        document = {"type": "document", "document": {"id": "D", "mime_type": "application/pdf"}}
        assert whatsapp._replies(document, "228", []) == [core.FILE_UNSUPPORTED]
    send.assert_called_once_with("228", [core.PHOTO_NOTICE])
    assert photo.call_args.args[2:5] == ("image/jpeg", "YWJj", "Que dois-je payer ?")


@pytest.mark.parametrize(("language", "expected"), [("fr", False), ("ee", True)])
def test_image_answers_follow_the_chosen_language(language, expected):
    from rag.generation import chains

    with patch.object(chains, "_language_section", return_value="RÉPONDS EN ÉWÉ\n\n"):
        for messages in (
            chains._image_answer_messages("image/png", "QUJD", "Quoi ?", [], language),
            chains._image_context_answer_messages("Quoi ?", [], "image/png", "QUJD", [], language),
        ):
            assert ("RÉPONDS EN ÉWÉ" in messages[-1].content[1]["text"]) is expected


def test_light_model_thinking_setting():
    from rag.generation.audio import DEFAULT_LIGHT_MODEL, _thinking_off

    assert _thinking_off(DEFAULT_LIGHT_MODEL) == {"thinking_level": "MINIMAL"}
    assert _thinking_off("gemini-3.8-flash") == {"thinking_budget": 0}


def test_photo_answer_is_text_when_the_model_replies_in_blocks(monkeypatch):
    from langchain_core.messages import AIMessage

    from rag.generation import chains

    reply = AIMessage(
        content=[{"type": "text", "text": "Payez 45 000 FCFA.", "extras": {"signature": "Eqs"}}]
    )
    model = SimpleNamespace(invoke=lambda messages: reply)
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.fake-key")
    with patch.object(chains, "get_chat_model_with_fallback", return_value=model):
        assert chains.describe_image_question("image/png", "QUJD", "?") == "Payez 45 000 FCFA."
        assert chains.answer_from_image("image/png", "QUJD", "?") == "Payez 45 000 FCFA."
        answer = chains.build_answer_with_image("?", [], "image/png", "QUJD")
    assert answer == "Payez 45 000 FCFA."


def test_admin_filters_reports_by_channel_and_remark(fake_redis):  # noqa: F811
    from api.app.features.admin import service

    _reports()
    record = {"question": "Q ?", "answer": "R.", "language": "fr"}
    core._record_report("telegram", record, None)
    core._record_report("whatsapp", record, "Mauvais prix")
    conn = get_conn()
    try:

        def found(**filters):
            items = service.list_feedback(conn, 1, 100, **filters).items
            return {i.api_key_prefix for i in items if (i.api_key_prefix or "").startswith("bot:")}

        assert found() == {"bot:telegram", "bot:whatsapp"}
        assert found(channel="telegram") == {"bot:telegram"}
        assert found(commented=True) == {"bot:whatsapp"}
        assert found(channel="web") == found(channel="api") == set()
    finally:
        conn.close()
        _reports()
