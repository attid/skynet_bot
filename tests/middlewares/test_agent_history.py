"""The history middleware: ``middlewares/agent_history.py``.

A real dispatcher is used: the point of the middleware is to see every update, also
the ones no handler handles.
"""

import datetime

import pytest
from aiogram import Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, Sticker, Update, User

from middlewares.agent_history import AgentHistoryMiddleware
from other import constants
from other.constants import Agent
from routers.agents import router as agents_router
from services.agent_history_service import AgentHistoryService
from tests.conftest import MemoryAgentMessagesRepository

CHAT = 456
UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
IVAN = User(id=123, is_bot=False, first_name="Иван", username="ivan")


@pytest.fixture(autouse=True)
def one_agent_group(monkeypatch):
    """«Вася» serves group 456: that is what makes the group an archived one."""
    monkeypatch.setattr(
        constants, "AGENTS", (Agent(name="Вася", owner="vasya", chat_ids=(CHAT,), url="http://harness:8000"),)
    )


@pytest.fixture
def archive():
    return MemoryAgentMessagesRepository()


@pytest.fixture
def history(archive):
    return AgentHistoryService(archive)


def _dispatcher(history, handler=None, event="message"):
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.middleware(AgentHistoryMiddleware(history))
    if handler is not None:
        router = Router()
        getattr(router, event)()(handler)  # the observer is its own decorator factory
        dp.include_router(router)
    return dp


def _message(text="привет", chat_id=CHAT, chat_type="supergroup", **fields):
    base = dict(message_id=1, date=T0, text=text, chat=Chat(id=chat_id, type=chat_type, title="Group"), from_user=IVAN)
    base.update(fields)
    return Message(**base)


def _update(**kwargs):
    return Update(update_id=1, **kwargs)


async def test_the_message_is_archived_before_any_handler_runs(router_bot, history, archive):
    seen = {}

    async def handler(message: Message):
        seen["archived_by_then"] = list(archive.records)
        return "handled"

    dp = _dispatcher(history, handler)

    result = await dp.feed_update(bot=router_bot, update=_update(message=_message(text="Вася, привет")))

    assert result == "handled"
    assert seen["archived_by_then"] == [(CHAT, 1)]
    record = archive.of(1)
    assert record.text == "Вася, привет" and record.user_id == 123 and record.author_type == "user"
    assert record.date == T0 and record.edited_at is None


async def test_unhandled_updates_are_archived_too(router_bot, history, archive):
    """A sticker no handler handles still belongs to the history of the group."""
    dp = _dispatcher(history)  # no handler at all
    sticker = Sticker(
        file_id="st", file_unique_id="ust", width=1, height=1, is_animated=False, is_video=False, type="regular"
    )
    await dp.feed_update(bot=router_bot, update=_update(message=_message(text=None, sticker=sticker)))

    assert list(archive.records) == [(CHAT, 1)]
    record = archive.of(1)
    assert record.text == ""
    assert record.attachments == [
        {"type": "sticker", "file_id": "st", "file_unique_id": "ust", "name": None, "mime_type": None, "size": None}
    ]


async def test_an_edit_replaces_the_record(router_bot, history, archive):
    edited_at = T0 + datetime.timedelta(minutes=2)
    dp = _dispatcher(history)

    await dp.feed_update(bot=router_bot, update=_update(message=_message(text="было")))
    await dp.feed_update(
        bot=router_bot,
        update=_update(edited_message=_message(text="стало", edit_date=int(edited_at.timestamp()))),
    )

    assert list(archive.records) == [(CHAT, 1)]
    record = archive.of(1)
    assert record.text == "стало"
    assert record.edited_at == edited_at


async def test_private_and_foreign_chats_are_left_alone(router_bot, history, archive):
    dp = _dispatcher(history)

    await dp.feed_update(bot=router_bot, update=_update(message=_message(chat_id=123, chat_type="private")))
    await dp.feed_update(bot=router_bot, update=_update(message=_message(chat_id=789)))
    await dp.feed_update(
        bot=router_bot, update=_update(edited_message=_message(chat_id=789, edit_date=int(T0.timestamp())))
    )

    assert archive.records == {}
    assert archive.calls == []


async def test_updates_without_a_message_pass_through(router_bot, history, archive):
    calls = []

    async def handler(query: CallbackQuery):
        calls.append(query.data)
        return "ok"

    dp = _dispatcher(history, handler, event="callback_query")
    query = CallbackQuery(id="1", from_user=IVAN, chat_instance="ci", data="vote:1")

    result = await dp.feed_update(bot=router_bot, update=_update(callback_query=query))

    assert result == "ok" and calls == ["vote:1"]
    assert archive.calls == []


async def test_a_failing_archive_never_stops_the_bot(router_bot, history, archive):
    calls = []

    async def handler(message: Message):
        calls.append(message.message_id)
        return "handled"

    archive.fail = RuntimeError("database is gone")
    dp = _dispatcher(history, handler)

    result = await dp.feed_update(bot=router_bot, update=_update(message=_message()))

    assert result == "handled" and calls == [1]
    assert archive.calls == [("upsert", CHAT, 1)]


def test_both_update_types_are_requested_once_the_agents_router_is_loaded():
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(agents_router)
    try:
        assert {"message", "edited_message"} <= set(dp.resolve_used_update_types())
    finally:
        agents_router._parent_router = None
