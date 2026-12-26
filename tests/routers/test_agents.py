"""External agents in one dispatcher with the general Skynet: ``routers/agents.py`` + ``talk_handlers``.

«Вася» is bound to group 456 and served by ``mock_agent``; the routers are included in
the production order (agents first, then talk_handlers).
"""

import datetime
import json

import pytest
from aiogram import types

from other import constants
from other.bot_marker import MARKER_CHAR, marker_url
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
    dp.message.middleware(RouterTestMiddleware(router_app_context))
    dp.include_router(agents_router)
    dp.include_router(talk_router)
    return dp


def _group(chat_id=CHAT):
    return types.Chat(id=chat_id, type="supergroup", title="Group")


def _update(text, chat_id=CHAT, chat_type="supergroup", reply_to=None, message_id=101, user_id=USER_ID, **kwargs):
    message = types.Message(
        message_id=message_id,
        date=datetime.datetime.now(),
        chat=types.Chat(id=chat_id, type=chat_type, title="Group"),
        from_user=types.User(id=user_id, is_bot=False, first_name="User", username="user") if user_id else None,
        text=text,
        reply_to_message=reply_to,
        **kwargs,
    )
    return types.Update(update_id=1, message=message)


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
        "context": {"quote": None, "reply_message_id": None, "reply_text": None, "reply_author": None},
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
    assert body["context"] == {"quote": None, "reply_message_id": ANSWER_ID, "reply_text": None, "reply_author": "Bot"}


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
