"""Tests for routers/triggers.py and the trigger call at the end of last_handler.

Telegram goes through ``mock_telegram`` and Grist through ``mock_grist``; the menu
must be an ephemeral message (Bot API ``ephemeral_message_parameters``) and a button
press must send a regular public message to the chat.
"""

import datetime
import json

import pytest
from aiogram import types

import routers.last_handler as last_handler
from other.grist_tools import MTLGrist
from routers.last_handler import router as last_router
from routers.triggers import EMPTY_TEXT, MENU_TEXT, TriggerCallbackData, TriggerPageCallbackData, button_label
from routers.triggers import router as triggers_router
from services.external_services import GristService
from services.trigger_service import Trigger, TriggerService
from shared.domain.user import SpamStatus
from tests.conftest import RouterTestMiddleware, create_callback_update
from tests.fakes import FakeAsyncMethod, FakeSession

CHAT_ID = -1001
OTHER_CHAT_ID = -9999
USER_ID = 555


@pytest.fixture(autouse=True)
async def detach_routers():
    """Module-level routers can be attached to one dispatcher only."""
    from other.grist_tools import grist_session_manager

    # The shared Grist HTTP session belongs to one event loop: drop the one
    # left by a previous test before touching Grist here.
    await grist_session_manager.close()
    yield
    for router in (triggers_router, last_router):
        if router.parent_router is not None:
            router._parent_router = None

    await grist_session_manager.close()


@pytest.fixture
def trigger_context(monkeypatch, grist_server_config, mock_grist, router_app_context):
    """app_context with a real TriggerService pointed at the mock Grist server."""
    base_url = f"{grist_server_config['url']}/api/docs"
    monkeypatch.setattr(MTLGrist.TRIGGERS, "base_url", base_url)
    monkeypatch.setattr(MTLGrist.MTL_ADMINS_MEDIA, "base_url", base_url)

    mock_grist.add_records(
        MTLGrist.MTL_ADMINS_MEDIA.table_name,
        [{"id": 1, "fields": {"Name": "Chat", "Platform": "Telegram", "TgId": CHAT_ID}}],
    )
    mock_grist.add_records(
        MTLGrist.TRIGGERS.table_name,
        [
            {"id": 1, "fields": {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "Правила чата"}},
            {"id": 2, "fields": {"Enabled": True, "Hashtag": "#соседи", "Chats": ["L", 1], "Text": "Соседи"}},
            {"id": 3, "fields": {"Enabled": True, "Hashtag": "#помощь #help", "Chats": ["L", 1], "Text": "Помощь"}},
        ],
    )

    router_app_context.trigger_service = TriggerService(GristService(), cooldown_seconds=60)
    return router_app_context


def group_message_update(text, chat_id=CHAT_ID, user_id=USER_ID, message_id=11, entities=None) -> types.Update:
    return types.Update(
        update_id=1,
        message=types.Message(
            message_id=message_id,
            date=datetime.datetime.now(),
            chat=types.Chat(id=chat_id, type="supergroup", title="Chat"),
            from_user=types.User(id=user_id, is_bot=False, first_name="User", username="user"),
            text=text,
            entities=entities or [],
        ),
    )


def requests_of(mock_telegram, method):
    return [request for request in mock_telegram.get_requests() if request["method"] == method]


def parse(data, key):
    """Mock Telegram may receive nested objects as JSON strings."""
    value = data.get(key)
    return json.loads(value) if isinstance(value, str) else value


def add_triggers(mock_grist, start_id: int, count: int) -> None:
    """Seed extra enabled triggers for the chat used in the tests."""
    mock_grist.add_records(
        MTLGrist.TRIGGERS.table_name,
        [
            {
                "id": row_id,
                "fields": {
                    "Enabled": True,
                    "Hashtag": f"#триггер{row_id}",
                    "Chats": ["L", 1],
                    "Text": f"Текст {row_id}",
                },
            }
            for row_id in range(start_id, start_id + count)
        ],
    )


def ephemeral_callback_update(data: str, ephemeral_message_id: int | None = 77, message_id: int = 0) -> types.Update:
    """Callback query from the menu: an ephemeral message (message_id is 0 for those)
    or the public fallback menu sent as a regular message."""
    return types.Update(
        update_id=1,
        callback_query=types.CallbackQuery(
            id="cb1",
            from_user=types.User(id=USER_ID, is_bot=False, first_name="User"),
            chat_instance="ci1",
            message=types.Message(
                message_id=message_id,
                date=datetime.datetime.now(),
                chat=types.Chat(id=CHAT_ID, type="supergroup", title="Chat"),
                ephemeral_message_id=ephemeral_message_id,
            ),
            data=data,
        ),
    )


# --- /triggers menu ---


async def test_menu_is_ephemeral_and_command_is_deleted(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    await dp.feed_update(bot=trigger_context.bot, update=group_message_update("/triggers"))

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    data = sent[0]["data"]
    assert data["text"] == MENU_TEXT
    assert parse(data, "ephemeral_message_parameters")["receiver_user_id"] == USER_ID

    markup = parse(data, "reply_markup")
    labels = [button["text"] for row in markup["inline_keyboard"] for button in row]
    assert labels == ["#новичкам", "#соседи", "#помощь #help"]

    deleted = requests_of(mock_telegram, "deleteMessage")
    assert len(deleted) == 1
    assert str(deleted[0]["data"]["chat_id"]) == str(CHAT_ID)
    assert str(deleted[0]["data"]["message_id"]) == "11"


async def test_menu_is_ignored_in_private_chat(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    update = types.Update(
        update_id=1,
        message=types.Message(
            message_id=11,
            date=datetime.datetime.now(),
            chat=types.Chat(id=USER_ID, type="private"),
            from_user=types.User(id=USER_ID, is_bot=False, first_name="User"),
            text="/triggers",
        ),
    )
    await dp.feed_update(bot=trigger_context.bot, update=update)

    assert requests_of(mock_telegram, "sendMessage") == []
    assert requests_of(mock_telegram, "deleteMessage") == []


async def test_menu_without_triggers_in_chat(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    await dp.feed_update(bot=trigger_context.bot, update=group_message_update("/triggers", chat_id=OTHER_CHAT_ID))

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == EMPTY_TEXT
    assert not sent[0]["data"].get("reply_markup")
    assert len(requests_of(mock_telegram, "deleteMessage")) == 1


# --- menu callbacks ---


async def test_menu_click_sends_public_message_and_removes_ephemeral_menu(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    update = ephemeral_callback_update(TriggerCallbackData(chat_id=CHAT_ID, row_id=1).pack())
    await dp.feed_update(bot=trigger_context.bot, update=update)

    assert len(requests_of(mock_telegram, "answerCallbackQuery")) == 1

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Правила чата"
    assert str(sent[0]["data"]["chat_id"]) == str(CHAT_ID)
    assert not sent[0]["data"].get("ephemeral_message_parameters")
    assert not sent[0]["data"].get("reply_parameters")

    # The menu is gone once the text is out
    removed = requests_of(mock_telegram, "deleteEphemeralMessage")
    assert len(removed) == 1
    data = removed[0]["data"]
    assert str(data["chat_id"]) == str(CHAT_ID)
    assert str(data["receiver_user_id"]) == str(USER_ID)
    assert str(data["ephemeral_message_id"]) == "77"
    assert requests_of(mock_telegram, "deleteMessage") == []


async def test_menu_click_on_public_fallback_menu_removes_it_as_a_message(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    update = ephemeral_callback_update(
        TriggerCallbackData(chat_id=CHAT_ID, row_id=1).pack(), ephemeral_message_id=None, message_id=11
    )
    await dp.feed_update(bot=trigger_context.bot, update=update)

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Правила чата"

    deleted = requests_of(mock_telegram, "deleteMessage")
    assert len(deleted) == 1
    assert str(deleted[0]["data"]["chat_id"]) == str(CHAT_ID)
    assert str(deleted[0]["data"]["message_id"]) == "11"
    assert requests_of(mock_telegram, "deleteEphemeralMessage") == []


async def test_menu_button_of_multi_hashtag_trigger_sends_its_text(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    update = create_callback_update(USER_ID, TriggerCallbackData(chat_id=CHAT_ID, row_id=3).pack(), message_id=11)
    await dp.feed_update(bot=trigger_context.bot, update=update)

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Помощь"
    assert str(sent[0]["data"]["chat_id"]) == str(CHAT_ID)


def test_button_label_shows_all_hashtags_or_the_first_one_when_too_long():
    short = Trigger(
        row_id=1, hashtags=("#помощь", "#help"), keys=frozenset({"помощь", "help"}), chat_ids=frozenset(), text=""
    )
    assert button_label(short) == "#помощь #help"

    long_tags = ("#" + "а" * 39, "#" + "б" * 39)  # 40 + 1 + 40 > 64
    long = Trigger(row_id=2, hashtags=long_tags, keys=frozenset(), chat_ids=frozenset(), text="")
    assert button_label(long) == long_tags[0]


async def test_menu_button_of_deleted_row_answers_alert(mock_telegram, trigger_context):
    dp = trigger_context.dispatcher
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    update = create_callback_update(USER_ID, TriggerCallbackData(chat_id=CHAT_ID, row_id=99).pack(), message_id=11)
    await dp.feed_update(bot=trigger_context.bot, update=update)

    answers = requests_of(mock_telegram, "answerCallbackQuery")
    assert len(answers) == 1
    assert str(answers[0]["data"].get("show_alert")).lower() == "true"
    assert requests_of(mock_telegram, "sendMessage") == []
    # Nothing was sent, so the menu stays for another try
    assert requests_of(mock_telegram, "deleteEphemeralMessage") == []
    assert requests_of(mock_telegram, "deleteMessage") == []


# --- menu pagination ---


async def test_menu_is_paged_and_page_button_edits_the_ephemeral_menu(mock_telegram, mock_grist, trigger_context):
    add_triggers(mock_grist, 4, 12)  # 15 triggers in total -> two pages
    dp = trigger_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(trigger_context))
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    await dp.feed_update(bot=trigger_context.bot, update=group_message_update("/triggers"))

    markup = parse(requests_of(mock_telegram, "sendMessage")[0]["data"], "reply_markup")
    assert [button["text"] for row in markup["inline_keyboard"] for button in row] == [
        "#новичкам",
        "#соседи",
        "#помощь #help",
        *[f"#триггер{row_id}" for row_id in range(4, 11)],
        "Вперёд ▶",
    ]

    await dp.feed_update(
        bot=trigger_context.bot,
        update=ephemeral_callback_update(TriggerPageCallbackData(chat_id=CHAT_ID, page=1).pack()),
    )

    edits = requests_of(mock_telegram, "editEphemeralMessageReplyMarkup")
    assert len(edits) == 1
    data = edits[0]["data"]
    assert str(data["chat_id"]) == str(CHAT_ID)
    assert str(data["receiver_user_id"]) == str(USER_ID)
    assert str(data["ephemeral_message_id"]) == "77"
    page_markup = parse(data, "reply_markup")
    assert [button["text"] for row in page_markup["inline_keyboard"] for button in row] == [
        *[f"#триггер{row_id}" for row_id in range(11, 16)],
        "◀ Назад",
    ]
    assert len(requests_of(mock_telegram, "answerCallbackQuery")) == 1


async def test_page_button_without_ephemeral_message_answers_alert(mock_telegram, mock_grist, trigger_context):
    add_triggers(mock_grist, 4, 12)
    dp = trigger_context.dispatcher
    dp.callback_query.middleware(RouterTestMiddleware(trigger_context))
    dp.include_router(triggers_router)

    await dp.feed_update(
        bot=trigger_context.bot,
        update=ephemeral_callback_update(
            TriggerPageCallbackData(chat_id=CHAT_ID, page=1).pack(), ephemeral_message_id=None
        ),
    )

    answers = requests_of(mock_telegram, "answerCallbackQuery")
    assert len(answers) == 1
    assert str(answers[0]["data"].get("show_alert")).lower() == "true"
    assert requests_of(mock_telegram, "editEphemeralMessageReplyMarkup") == []


# --- hashtag path through last_handler ---


async def test_hashtag_trigger_replies_without_stopping_other_checks(mock_telegram, trigger_context):
    ctx = trigger_context
    ctx.spam_status_service.set_status(USER_ID, SpamStatus.GOOD)
    ctx.feature_flags.enable(CHAT_ID, "listen")
    ctx.db_service.save_message = FakeAsyncMethod()

    text = "привет #новичкам"
    message = group_message_update(
        text, entities=[types.MessageEntity(type="hashtag", offset=7, length=len("#новичкам"))]
    ).message
    message.as_(ctx.bot)

    await last_handler.cmd_last_check(
        message=message,
        session=FakeSession(),
        bot=ctx.bot,
        state=ctx.dispatcher.fsm.get_context(bot=ctx.bot, chat_id=CHAT_ID, user_id=USER_ID),
        app_context=ctx,
    )

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Правила чата"
    assert parse(sent[0]["data"], "reply_parameters")["message_id"] == 11

    # The trigger runs last: the "listen" save of the same message must still happen
    ctx.db_service.save_message.assert_awaited_once()


async def test_message_without_trigger_hashtag_is_not_answered(mock_telegram, trigger_context):
    ctx = trigger_context
    ctx.spam_status_service.set_status(USER_ID, SpamStatus.GOOD)

    message = group_message_update("просто текст").message
    message.as_(ctx.bot)

    await last_handler.cmd_last_check(
        message=message,
        session=FakeSession(),
        bot=ctx.bot,
        state=ctx.dispatcher.fsm.get_context(bot=ctx.bot, chat_id=CHAT_ID, user_id=USER_ID),
        app_context=ctx,
    )

    assert requests_of(mock_telegram, "sendMessage") == []


async def test_hashtag_trigger_matches_any_of_its_hashtags(mock_telegram, trigger_context):
    ctx = trigger_context
    ctx.spam_status_service.set_status(USER_ID, SpamStatus.GOOD)

    text = "привет #help"
    message = group_message_update(
        text, entities=[types.MessageEntity(type="hashtag", offset=7, length=len("#help"))]
    ).message
    message.as_(ctx.bot)

    await last_handler.cmd_last_check(
        message=message,
        session=FakeSession(),
        bot=ctx.bot,
        state=ctx.dispatcher.fsm.get_context(bot=ctx.bot, chat_id=CHAT_ID, user_id=USER_ID),
        app_context=ctx,
    )

    sent = requests_of(mock_telegram, "sendMessage")
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Помощь"
