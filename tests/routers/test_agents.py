"""External agents in one dispatcher with the general Skynet: ``routers/agents.py`` + ``talk_handlers``.

«Вася» is bound to group 456 and served by ``mock_agent``; the routers are included in
the production order (agents first, then talk_handlers).
"""

import datetime
import json

import pytest
from aiogram import types

from other import constants
from db.repositories import AgentMessageRecord
from other.bot_marker import MARKER_CHAR, marker_url
from middlewares.agent_history import AgentHistoryMiddleware
from other.constants import Agent
from routers.agents import router as agents_router
from routers.talk_handlers import router as talk_router
from services.agent_service import AgentService
from tests.conftest import AGENT_TOKEN, MemoryRedis, RouterTestMiddleware

CHAT = 456  # the group «Вася» is bound to
OTHER_CHAT = 789
PRIVATE = 123
USER_ID = 123
ANSWER_ID = 700  # id of the bot message a user replies to


@pytest.fixture(autouse=True)
async def cleanup_routers():
    yield
    for router in (agents_router, talk_router):
        if router.parent_router:
            router._parent_router = None


def _dispatcher(router_app_context):
    dp = router_app_context.dispatcher
    # The production wiring: the archive sees every update before any router does
    dp.update.middleware(AgentHistoryMiddleware(router_app_context.agent_history_service))
    dp.message.middleware(RouterTestMiddleware(router_app_context))
    dp.include_router(agents_router)
    dp.include_router(talk_router)
    return dp


def _group(chat_id=CHAT):
    return types.Chat(id=chat_id, type="supergroup", title="Group")


def _update(
    text,
    chat_id=CHAT,
    chat_type="supergroup",
    reply_to=None,
    message_id=101,
    user_id=USER_ID,
    edited=False,
    date=None,
    **kwargs,
):
    message = types.Message(
        message_id=message_id,
        date=date or datetime.datetime.now(),
        chat=types.Chat(id=chat_id, type=chat_type, title="Group"),
        from_user=types.User(id=user_id, is_bot=False, first_name="User", username="user") if user_id else None,
        text=text,
        reply_to_message=reply_to,
        **kwargs,
    )
    return types.Update(update_id=1, **{"edited_message" if edited else "message": message})


def _marked(text, owner, offset=None):
    """A text_link entity over the last character (or any other place) with the marker url."""
    return types.MessageEntity(
        type="text_link", offset=len(text) if offset is None else offset, length=1, url=marker_url(owner)
    )


def _bot_message(bot_id, text="Предыдущий ответ", owner="skynet", message_id=ANSWER_ID):
    """A regular message of the bot as Telegram returns it: the trailing marker included."""
    return types.Message(
        message_id=message_id,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=bot_id, is_bot=True, first_name="Bot", username="bot"),
        text=text + MARKER_CHAR,
        entities=[_marked(text, owner)],
    )


def _bot_message_with_link_inside(bot_id):
    """A bot message whose only marker-like link sits in the middle of the text."""
    text = "Смотри "
    return types.Message(
        message_id=ANSWER_ID,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=bot_id, is_bot=True, first_name="Bot", username="bot"),
        text="Смотри документ и ещё слова",
        entities=[_marked(text, "vasya", offset=len(text))],
    )


def _bot_rich_message(bot_id, text="Предыдущий ответ", owner="vasya", message_id=ANSWER_ID):
    """A rich message of the bot in the shape Telegram returns: the marker is the last block item."""
    return types.Message(
        message_id=message_id,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=bot_id, is_bot=True, first_name="Bot", username="bot"),
        rich_message={
            "blocks": [
                {"type": "paragraph", "text": [text, {"type": "url", "text": MARKER_CHAR, "url": marker_url(owner)}]}
            ]
        },
    )


def _field(data, key):
    """A numeric or structured field of a recorded request: aiogram form-encodes the body."""
    value = data[key]
    return json.loads(value) if isinstance(value, str) else value


def _methods(mock_telegram):
    return [r["method"] for r in mock_telegram.get_requests()]


def _sent_texts(mock_telegram):
    return [r["data"].get("text", "") for r in mock_telegram.get_requests() if r["method"] == "sendMessage"]


# === Direct address ===


async def test_direct_call_hands_the_task_to_the_agent(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, сделай транзакцию на выплату дивиденда"))

    assert len(mock_agent.requests) == 1
    request = mock_agent.requests[0]
    assert request["path"] == "/v1/messages"
    assert request["authorization"] == f"Bearer {AGENT_TOKEN}"
    body = request["json"]
    assert len(body["request_id"]) == 32
    int(body["request_id"], 16)  # a UUID4 in hex
    assert body == {
        "request_id": body["request_id"],
        "agent": "vasya",
        "chat_id": CHAT,
        "thread_id": None,
        "reply_to_message_id": 101,
        "author": {"user_id": USER_ID, "username": "user", "full_name": "User"},
        "text": "сделай транзакцию на выплату дивиденда",
        "media_group_id": None,
        "attachments": [],
        "context": {
            "quote": None,
            "reply_message_id": None,
            "reply_text": None,
            "reply_author": None,
            "media_group_id": None,
            "attachments": [],
        },
    }
    # The task is taken: the reaction and one typing action follow, nothing else is said
    methods = _methods(mock_telegram)
    assert methods.count("setMessageReaction") == 1
    assert methods.count("sendChatAction") == 1
    assert not any(text for text in _sent_texts(mock_telegram))
    reaction = next(r["data"] for r in mock_telegram.get_requests() if r["method"] == "setMessageReaction")
    assert _field(reaction, "chat_id") == CHAT
    assert _field(reaction, "message_id") == 101
    assert _field(reaction, "reaction") == [{"type": "emoji", "emoji": "👀"}]
    assert not router_app_context.ai_service.talk.called


@pytest.mark.parametrize(
    "text, task",
    [
        ("Вася", ""),
        ("вася сколько", "сколько"),
        ("ВАСЯ! сколько", "сколько"),
        ("Вася? сколько", "сколько"),
        ("Вася — сколько", "сколько"),
        ("Вася 5 штук", "5 штук"),
    ],
)
async def test_name_is_matched_at_the_start_and_any_separator_is_dropped(
    mock_agent, router_app_context, agent_token, text, task
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update(text))

    assert len(mock_agent.requests) == 1
    assert mock_agent.requests[0]["json"]["text"] == task


async def test_a_longer_word_starting_with_the_name_is_not_an_address(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Василий, привет"))

    assert mock_agent.requests == []
    assert mock_telegram.get_requests() == []


async def test_name_in_a_foreign_group_starts_nothing(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет", chat_id=OTHER_CHAT))

    assert mock_agent.requests == []
    assert mock_telegram.get_requests() == []


async def test_name_in_a_private_chat_goes_to_the_general_skynet(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)
    router_app_context.ai_service.talk.return_value = "AI Response"

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("Вася, привет", chat_id=PRIVATE, chat_type="private")
    )

    assert mock_agent.requests == []
    assert router_app_context.ai_service.talk.called
    assert "AI Response" in _sent_texts(mock_telegram)[0]


async def test_an_agent_serving_several_groups_is_addressed_in_each(
    mock_telegram, mock_agent, router_app_context, agent_token, monkeypatch
):
    monkeypatch.setattr(
        constants,
        "AGENTS",
        (Agent(name="Вася", owner="vasya", chat_ids=(CHAT, OTHER_CHAT), url=constants.AGENTS[0].url),),
    )
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет", chat_id=OTHER_CHAT))

    assert len(mock_agent.requests) == 1
    assert mock_agent.requests[0]["json"]["chat_id"] == OTHER_CHAT
    reaction = next(r["data"] for r in mock_telegram.get_requests() if r["method"] == "setMessageReaction")
    assert _field(reaction, "chat_id") == OTHER_CHAT


async def test_task_in_a_topic_carries_the_thread(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет", message_thread_id=77))

    assert mock_agent.requests[0]["json"]["thread_id"] == 77
    action = next(r["data"] for r in mock_telegram.get_requests() if r["method"] == "sendChatAction")
    assert _field(action, "message_thread_id") == 77


async def test_a_channel_post_carries_no_user_id(mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("Вася, проверь", user_id=None, sender_chat=types.Chat(id=-1001, type="channel", title="C")),
    )

    body = mock_agent.requests[0]["json"]
    assert body["author"] == {"user_id": None, "username": None, "full_name": None, "sender_chat_id": -1001}


# === Reply to the agent's message ===


async def test_reply_to_a_regular_agent_message_continues_with_the_context(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("а сколько в декабре?", reply_to=_bot_message(bot_id, owner="vasya")),
    )

    assert len(mock_agent.requests) == 1
    body = mock_agent.requests[0]["json"]
    assert body["text"] == "а сколько в декабре?"
    assert body["reply_to_message_id"] == 101
    assert body["context"] == {
        "quote": None,
        "reply_message_id": ANSWER_ID,
        "reply_text": "Предыдущий ответ",
        "reply_author": "Bot",
        "media_group_id": None,
        "attachments": [],
    }
    assert not router_app_context.ai_service.talk.called
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_reply_to_a_rich_agent_message_is_recognised(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(bot=router_app_context.bot, update=_update("Объясни", reply_to=_bot_rich_message(bot_id)))

    body = mock_agent.requests[0]["json"]
    assert body["text"] == "Объясни"
    # A rich message has no text to quote
    assert body["context"] == {
        "quote": None,
        "reply_message_id": ANSWER_ID,
        "reply_text": None,
        "reply_author": "Bot",
        "media_group_id": None,
        "attachments": [],
    }


async def test_reply_after_a_restart_needs_no_memory(mock_telegram, mock_agent, router_app_context, agent_token):
    """A fresh process keeps nothing; the marker alone routes the reply."""
    router_app_context.agent_service = AgentService(
        router_app_context.bot, MemoryRedis(), router_app_context.db_service
    )
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("ещё раз", reply_to=_bot_rich_message(bot_id, owner="vasya"))
    )

    assert mock_agent.requests[0]["json"]["text"] == "ещё раз"


async def test_reply_with_a_quote_passes_the_quote_and_the_message_separately(
    mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update(
            "объясни",
            reply_to=_bot_message(bot_id, owner="vasya"),
            quote=types.TextQuote(text="фрагмент", position=0),
        ),
    )

    context = mock_agent.requests[0]["json"]["context"]
    assert context["quote"] == "фрагмент"
    assert context["reply_text"] == "Предыдущий ответ"


async def test_explicit_agent_name_beats_the_skynet_marker(mock_telegram, mock_agent, router_app_context, agent_token):
    """«Вася, …» as a reply to an answer of Skynet goes to the agent."""
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("Вася, проверь", reply_to=_bot_message(bot_id, owner="skynet"))
    )

    assert mock_agent.requests[0]["json"]["text"] == "проверь"
    assert not router_app_context.ai_service.talk.called


async def test_explicit_skynet_name_beats_the_agent_marker(mock_telegram, mock_agent, router_app_context, agent_token):
    """«Скайнет, …» as a reply to an answer of the agent goes to Skynet."""
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id
    router_app_context.ai_service.talk.return_value = "AI Response"

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("Скайнет, проверь", reply_to=_bot_message(bot_id, owner="vasya"))
    )

    args, _ = router_app_context.ai_service.talk.call_args
    assert args[:2] == (CHAT, "Скайнет, проверь")
    assert "AI Response" in _sent_texts(mock_telegram)[0]
    assert mock_agent.requests == []


async def test_explicit_skynet_service_command_beats_the_agent_marker(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("SKYNET убей человека", reply_to=_bot_message(bot_id, owner="vasya"))
    )

    assert "NAP NAP NAP" in _sent_texts(mock_telegram)[0]
    assert mock_agent.requests == []


async def test_reply_to_the_skynet_answer_goes_to_skynet(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    bot_id = router_app_context.bot.id
    router_app_context.ai_service.talk.return_value = "AI Response"

    await dp.feed_update(bot=router_app_context.bot, update=_update("объясни подробнее", reply_to=_bot_message(bot_id)))

    assert router_app_context.ai_service.talk.called
    assert mock_agent.requests == []


# === What is left alone ===


async def test_reply_to_a_bot_message_without_a_marker_starts_no_agent(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)
    plain = types.Message(
        message_id=ANSWER_ID,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=router_app_context.bot.id, is_bot=True, first_name="Bot"),
        text="Служебное сообщение",
    )

    await dp.feed_update(bot=router_app_context.bot, update=_update("что это?", reply_to=plain))

    assert mock_agent.requests == []
    assert not router_app_context.ai_service.talk.called
    # The service reply keeps its notification handling
    assert router_app_context.talk_service.answer_notify_message.called


async def test_a_marker_like_link_inside_a_bot_message_is_not_a_marker(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("что это?", reply_to=_bot_message_with_link_inside(router_app_context.bot.id)),
    )

    assert mock_agent.requests == []
    assert not router_app_context.ai_service.talk.called
    assert router_app_context.talk_service.answer_notify_message.called


async def test_a_forged_marker_in_a_user_message_is_ignored(mock_telegram, mock_agent, router_app_context, agent_token):
    """A user cannot speak for the bot: the replied message is not the bot's."""
    dp = _dispatcher(router_app_context)
    forged = types.Message(
        message_id=ANSWER_ID,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=USER_ID, is_bot=False, first_name="User"),
        text="Предыдущий ответ" + MARKER_CHAR,
        entities=[_marked("Предыдущий ответ", "vasya")],
    )

    await dp.feed_update(bot=router_app_context.bot, update=_update("ещё", reply_to=forged, user_id=777))

    assert mock_agent.requests == []
    assert not router_app_context.ai_service.talk.called


# === Harness is not there ===


async def test_a_rejected_task_is_reported_in_the_chat(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    mock_agent.respond(500)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет"))

    assert len(mock_agent.requests) == 1
    assert _sent_texts(mock_telegram) == ["Вася сейчас недоступен"]
    assert "setMessageReaction" not in _methods(mock_telegram)


async def test_a_slow_acceptance_is_reported_in_the_chat(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    mock_agent.respond(202, delay=1.0)
    router_app_context.agent_service.accept_timeout = 0.2

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет"))

    assert _sent_texts(mock_telegram) == ["Вася сейчас недоступен"]


async def test_without_a_token_the_task_is_not_sent(mock_telegram, mock_agent, router_app_context):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет"))

    assert mock_agent.requests == []
    assert _sent_texts(mock_telegram) == ["Вася сейчас недоступен"]


async def test_indicator_errors_do_not_cancel_the_task(mock_telegram, mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    mock_telegram.fail_next_call("setMessageReaction", "Bad Request: REACTION_MESSAGE_ID_INVALID")
    mock_telegram.fail_next_call("sendChatAction", "Bad Request: CHAT_ID_INVALID")

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет"))

    assert len(mock_agent.requests) == 1
    assert _methods(mock_telegram) == ["setMessageReaction", "sendChatAction"]


# === The archive of the group: it is written before anything else happens ===


async def test_the_request_is_archived_before_harness_is_called(
    mock_agent, router_app_context, agent_token, agent_archive
):
    """By the time the task reaches Harness, the archive already holds what was said."""
    harness_calls_seen_at_the_write = []
    agent_archive.on_upsert = lambda: harness_calls_seen_at_the_write.append(len(mock_agent.requests))
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, сделай транзакцию", message_thread_id=12))

    assert len(mock_agent.requests) == 1
    assert harness_calls_seen_at_the_write == [0]
    record = agent_archive.of(101)
    assert record.text == "Вася, сделай транзакцию"  # the archive keeps the message as it was sent
    assert record.user_id == USER_ID and record.author_type == "user"
    assert record.thread_id == 12 and record.reply_to_message_id is None


async def test_a_reply_to_the_agent_is_archived_with_its_parent(
    mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("а сколько в декабре?", reply_to=_bot_rich_message(router_app_context.bot.id)),
    )

    record = agent_archive.of(101)
    assert record.text == "а сколько в декабре?"
    assert record.reply_to_message_id == ANSWER_ID


async def test_unhandled_content_is_archived(mock_telegram, mock_agent, router_app_context, agent_token, agent_archive):
    """A sticker no router handles still belongs to the history of the group."""
    dp = _dispatcher(router_app_context)
    sticker = types.Sticker(
        file_id="st", file_unique_id="ust", width=1, height=1, is_animated=False, is_video=False, type="regular"
    )

    await dp.feed_update(bot=router_app_context.bot, update=_update(None, sticker=sticker))

    assert mock_agent.requests == []
    assert mock_telegram.get_requests() == []
    record = agent_archive.of(101)
    assert record.text == ""
    assert [attachment["type"] for attachment in record.attachments] == ["sticker"]


async def test_captions_and_album_elements_are_archived(mock_agent, router_app_context, agent_token, agent_archive):
    dp = _dispatcher(router_app_context)
    first = [types.PhotoSize(file_id="p1", file_unique_id="u1", width=1, height=1)]
    second = [types.PhotoSize(file_id="p2", file_unique_id="u2", width=1, height=1)]

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("Первый кадр", message_id=201, photo=first, media_group_id="900")
    )
    await dp.feed_update(
        bot=router_app_context.bot, update=_update(None, message_id=202, photo=second, media_group_id="900")
    )

    assert agent_archive.of(201).text == "Первый кадр"
    assert agent_archive.of(202).text == ""
    assert agent_archive.of(201).media_group_id == "900" and agent_archive.of(202).media_group_id == "900"
    assert agent_archive.of(201).attachments[0]["file_id"] == "p1"
    assert agent_archive.of(202).attachments[0]["file_id"] == "p2"
    assert mock_agent.requests == []


async def test_an_edit_replaces_the_record_and_starts_no_second_task(
    mock_telegram, mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)
    sent_at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    edited_at = sent_at + datetime.timedelta(minutes=1)  # Telegram dates an edit after the original

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет", date=sent_at))
    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("Вася, привет (исправлено)", date=sent_at, edit_date=int(edited_at.timestamp()), edited=True),
    )

    assert len(agent_archive.records) == 1
    record = agent_archive.of(101)
    assert record.text == "Вася, привет (исправлено)"
    assert record.edited_at == edited_at
    assert len(mock_agent.requests) == 1
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_a_command_is_archived_even_when_no_router_handles_it(
    mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("/triggers"))

    assert agent_archive.of(101).text == "/triggers"
    assert mock_agent.requests == []


async def test_private_and_foreign_chats_are_not_archived(mock_agent, router_app_context, agent_token, agent_archive):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot, update=_update("Вася, привет", chat_id=PRIVATE, chat_type="private")
    )
    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет", chat_id=OTHER_CHAT))

    assert agent_archive.calls == []


async def test_the_archive_does_not_depend_on_harness(
    mock_telegram, mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)
    mock_agent.respond(500)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, привет"))

    assert agent_archive.of(101).text == "Вася, привет"
    assert _sent_texts(mock_telegram) == ["Вася сейчас недоступен"]


async def test_both_update_types_are_requested_from_telegram(router_app_context):
    """Only the update types with a handler are fetched, so edits need one of their own."""
    dp = _dispatcher(router_app_context)

    assert {"message", "edited_message"} <= set(dp.resolve_used_update_types())


# === Stage 3: captions and files ===


def _document(file_id):
    return types.Document(
        file_id=file_id, file_unique_id=f"u-{file_id}", file_name="reg.xlsx", mime_type="x/sheet", file_size=145236
    )


def _photo(file_id):
    return [types.PhotoSize(file_id=file_id, file_unique_id=f"u-{file_id}", width=1, height=1)]


def _bot_file_message(bot_id, caption="Пришлите реестр", owner="vasya", message_id=ANSWER_ID):
    """A file the agent published: the marker is the last entity of its caption."""
    entity = types.MessageEntity(type="text_link", offset=len(caption), length=1, url=marker_url(owner))
    return types.Message(
        message_id=message_id,
        date=datetime.datetime.now(),
        chat=_group(),
        from_user=types.User(id=bot_id, is_bot=True, first_name="Bot", username="bot"),
        caption=caption + MARKER_CHAR,
        caption_entities=[entity],
        document=types.Document(
            file_id="vasya_doc", file_unique_id="uv", file_name="шаблон.xlsx", mime_type="x/sheet", file_size=1000
        ),
    )


def _attachment(file_id, kind="document"):
    return {
        "type": kind,
        "file_id": file_id,
        "file_unique_id": f"u-{file_id}",
        "name": "reg.xlsx" if kind == "document" else None,
        "mime_type": "x/sheet" if kind == "document" else None,
        "size": 145236 if kind == "document" else None,
    }


async def test_a_caption_that_names_the_agent_is_a_task_with_the_file(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot, update=_update(None, caption="Вася, проверь документ", document=_document("d1"))
    )

    body = mock_agent.requests[0]["json"]
    assert body["text"] == "проверь документ"
    assert body["attachments"] == [_attachment("d1")]
    assert body["media_group_id"] is None
    assert body["context"]["attachments"] == [] and body["context"]["media_group_id"] is None
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_a_file_in_reply_to_the_agent_is_a_task_without_text(
    mock_telegram, mock_agent, router_app_context, agent_token
):
    """The contract's example: a file sent in answer to the agent's request, no words."""
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update(None, document=_document("d2"), reply_to=_bot_file_message(router_app_context.bot.id)),
    )

    body = mock_agent.requests[0]["json"]
    assert body["text"] == ""
    assert body["attachments"] == [_attachment("d2")]
    assert body["media_group_id"] is None
    assert body["context"] == {
        "quote": None,
        "reply_message_id": ANSWER_ID,
        "reply_text": "Пришлите реестр",
        "reply_author": "Bot",
        "media_group_id": None,
        "attachments": [
            {
                "type": "document",
                "file_id": "vasya_doc",
                "file_unique_id": "uv",
                "name": "шаблон.xlsx",
                "mime_type": "x/sheet",
                "size": 1000,
            }
        ],
    }
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_text_in_reply_to_a_file_of_the_agent_is_a_task(mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update("что это?", reply_to=_bot_file_message(router_app_context.bot.id)),
    )

    body = mock_agent.requests[0]["json"]
    assert body["text"] == "что это?"
    assert body["attachments"] == []
    assert body["context"]["attachments"][0]["file_id"] == "vasya_doc"


async def test_an_old_file_replied_to_is_registered_before_harness_is_called(
    mock_agent, router_app_context, agent_token, agent_archive
):
    """A reply to a file that predates the archive: the file is registered first, under its own message."""
    harness_calls_seen_at_registration = []
    original = agent_archive.insert_if_absent

    async def spying(record):
        harness_calls_seen_at_registration.append(len(mock_agent.requests))
        return await original(record)

    agent_archive.insert_if_absent = spying
    old_date = datetime.datetime(2025, 11, 2, 9, 30, 0, tzinfo=datetime.timezone.utc)
    old = types.Message(
        message_id=77,
        date=old_date,
        chat=_group(),
        from_user=types.User(id=555, is_bot=False, first_name="Пётр", username="peter"),
        caption="Реестр за октябрь",
        document=_document("old"),
    )
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, проверь это", reply_to=old))

    assert harness_calls_seen_at_registration == [0]
    assert len(mock_agent.requests) == 1
    record = agent_archive.of(77)
    assert record.date == old_date and record.user_id == 555 and record.author_type == "user"
    assert record.text == "Реестр за октябрь" and record.attachments[0]["file_id"] == "old"


async def test_registration_never_replaces_what_the_archive_holds(
    mock_agent, router_app_context, agent_token, agent_archive
):
    newer = AgentMessageRecord(
        chat_id=CHAT,
        message_id=77,
        date=datetime.datetime(2025, 11, 2, 9, 30, tzinfo=datetime.timezone.utc),
        edited_at=datetime.datetime(2025, 11, 3, 9, 30, tzinfo=datetime.timezone.utc),
        thread_id=None,
        author_type="user",
        user_id=555,
        username="peter",
        full_name="Пётр",
        sender_chat_id=None,
        text="Реестр (исправлен)",
        reply_to_message_id=None,
        media_group_id=None,
        attachments=[_attachment("old")],
    )
    agent_archive.records[(CHAT, 77)] = newer
    old = types.Message(
        message_id=77,
        date=datetime.datetime(2025, 11, 2, 9, 30, tzinfo=datetime.timezone.utc),
        chat=_group(),
        from_user=types.User(id=555, is_bot=False, first_name="Пётр"),
        caption="Реестр за октябрь",
        document=_document("old"),
    )
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update("Вася, проверь это", reply_to=old))

    assert agent_archive.of(77) is newer
    assert len(mock_agent.requests) == 1


async def test_a_file_without_an_address_only_reaches_the_archive(
    mock_telegram, mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)

    await dp.feed_update(bot=router_app_context.bot, update=_update(None, document=_document("d3")))

    assert mock_agent.requests == []
    assert mock_telegram.get_requests() == []
    record = agent_archive.of(101)
    assert record.attachments == [_attachment("d3")] and record.text == ""


async def test_an_album_addressed_to_the_agent_is_handed_over_once(
    mock_telegram, mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)
    answer = _bot_rich_message(router_app_context.bot.id)

    for number, message_id in enumerate((301, 302, 303)):
        await dp.feed_update(
            bot=router_app_context.bot,
            update=_update(
                None, message_id=message_id, photo=_photo(f"p{number}"), media_group_id="900", reply_to=answer
            ),
        )

    assert len(mock_agent.requests) == 1
    body = mock_agent.requests[0]["json"]
    assert body["media_group_id"] == "900"
    assert body["reply_to_message_id"] == 301  # the first element carries the task
    assert body["attachments"][0]["file_id"] == "p0"
    # every element is in the archive, Harness can list the rest through the history
    assert [agent_archive.of(message_id).attachments[0]["file_id"] for message_id in (301, 302, 303)] == [
        "p0",
        "p1",
        "p2",
    ]
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_a_late_album_element_only_reaches_the_archive(
    mock_telegram, mock_agent, router_app_context, agent_token, agent_archive
):
    dp = _dispatcher(router_app_context)
    answer = _bot_rich_message(router_app_context.bot.id)

    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update(None, message_id=401, photo=_photo("p0"), media_group_id="901", reply_to=answer),
    )
    # the album keeps arriving after the task is already out
    await dp.feed_update(
        bot=router_app_context.bot,
        update=_update(None, message_id=402, photo=_photo("p1"), media_group_id="901", reply_to=answer),
    )

    assert len(mock_agent.requests) == 1
    assert agent_archive.of(402) is not None
    assert _methods(mock_telegram).count("setMessageReaction") == 1


async def test_two_replies_with_different_albums_are_two_tasks(mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    answer = _bot_rich_message(router_app_context.bot.id)

    for media_group_id in ("902", "903"):
        await dp.feed_update(
            bot=router_app_context.bot,
            update=_update(None, photo=_photo("p"), media_group_id=media_group_id, reply_to=answer),
        )

    assert [request["json"]["media_group_id"] for request in mock_agent.requests] == ["902", "903"]


async def test_separate_files_without_an_album_are_separate_tasks(mock_agent, router_app_context, agent_token):
    dp = _dispatcher(router_app_context)
    answer = _bot_rich_message(router_app_context.bot.id)

    for file_id in ("s1", "s2"):
        await dp.feed_update(
            bot=router_app_context.bot, update=_update(None, document=_document(file_id), reply_to=answer)
        )

    assert [request["json"]["attachments"][0]["file_id"] for request in mock_agent.requests] == ["s1", "s2"]
