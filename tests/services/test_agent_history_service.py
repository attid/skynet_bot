"""The archive of the agent groups: ``services/agent_history_service.py``."""

import datetime
from zoneinfo import ZoneInfo

import pytest
from aiogram import types

from other import constants
from other.constants import Agent
from services import agent_history_service as module
from services.agent_history_service import (
    AgentHistoryService,
    HistoryQueryError,
    attachments_of,
    author_type_of,
    decode_cursor,
    encode_cursor,
    parse_history_filter,
    parse_page_size,
    record_of,
    to_api,
    utc,
    visible_text,
)
from tests.conftest import MemoryAgentMessagesRepository

CHAT = 456
UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
IVAN = types.User(id=123, is_bot=False, first_name="Иван", username="ivan")


def _message(**fields):
    base = dict(message_id=100, date=T0, chat=types.Chat(id=CHAT, type="supergroup", title="Group"), from_user=IVAN)
    base.update(fields)
    return types.Message(**base)


def _service():
    archive = MemoryAgentMessagesRepository()
    return AgentHistoryService(archive), archive


def test_utc_takes_a_naive_time_as_utc_and_converts_the_rest():
    assert utc(datetime.datetime(2026, 1, 1, 15, 0)) == datetime.datetime(2026, 1, 1, 15, 0, tzinfo=UTC)
    moscow = datetime.datetime(2026, 1, 1, 15, 0, tzinfo=ZoneInfo("Europe/Moscow"))
    assert utc(moscow) == datetime.datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def test_visible_text_is_what_a_reader_sees():
    assert visible_text('<b>Итог</b>: 150<br>a &amp; b &lt;c&gt;<a href="https://x.y">док</a>') == (
        "Итог: 150\na & b <c>док"
    )


def test_attachments_of_a_message():
    sizes = [types.PhotoSize(file_id="s", file_unique_id="us", width=1, height=1, file_size=10)]
    sizes.append(types.PhotoSize(file_id="l", file_unique_id="ul", width=2, height=2, file_size=90))
    message = _message(
        photo=sizes,
        document=types.Document(
            file_id="d", file_unique_id="ud", file_name="reg.xlsx", mime_type="x/sheet", file_size=145236
        ),
        voice=types.Voice(file_id="v", file_unique_id="uv", duration=1, mime_type="audio/ogg", file_size=999),
        sticker=types.Sticker(
            file_id="st", file_unique_id="ust", width=1, height=1, is_animated=False, is_video=False, type="regular"
        ),
    )

    assert attachments_of(message) == [
        # A photo stands as its largest size, the thumbnails are not files of their own
        {"type": "photo", "file_id": "l", "file_unique_id": "ul", "name": None, "mime_type": None, "size": 90},
        {
            "type": "document",
            "file_id": "d",
            "file_unique_id": "ud",
            "name": "reg.xlsx",
            "mime_type": "x/sheet",
            "size": 145236,
        },
        {"type": "voice", "file_id": "v", "file_unique_id": "uv", "name": None, "mime_type": "audio/ogg", "size": 999},
        {"type": "sticker", "file_id": "st", "file_unique_id": "ust", "name": None, "mime_type": None, "size": None},
    ]


def test_attachments_of_a_plain_message_are_empty():
    assert attachments_of(_message(text="просто текст")) == []


def test_author_type_of_a_message():
    channel = types.Chat(id=-1001, type="channel", title="C")
    group_itself = types.Chat(id=CHAT, type="supergroup", title="Group")

    assert author_type_of(_message(text="текст")) == "user"
    assert author_type_of(_message(from_user=types.User(id=42, is_bot=True, first_name="Bot"))) == "bot"
    assert author_type_of(_message(from_user=None, sender_chat=channel)) == "channel"
    assert author_type_of(_message(from_user=None, sender_chat=group_itself)) == "anonymous"


def test_record_of_a_message():
    replied = types.Message(
        message_id=77,
        date=T0,
        chat=types.Chat(id=CHAT, type="supergroup"),
        from_user=types.User(id=5, is_bot=False, first_name="Пётр"),
        text="Вопрос",
    )
    message = _message(
        text="Ответ" + "\u200b",
        reply_to_message=replied,
        message_thread_id=12,
        media_group_id="555",
    )

    record = record_of(message)

    assert (record.chat_id, record.message_id) == (CHAT, 100)
    assert record.date == T0 and record.edited_at is None
    assert record.thread_id == 12 and record.media_group_id == "555"
    assert record.author_type == "user" and record.user_id == 123 and record.full_name == "Иван"
    assert record.sender_chat_id is None
    assert record.text == "Ответ"  # no ownership marker in the archive
    assert record.reply_to_message_id == 77


def test_record_of_a_caption_and_of_an_edit():
    edited_at = T0 + datetime.timedelta(minutes=3)
    photo = [types.PhotoSize(file_id="p", file_unique_id="up", width=1, height=1)]
    message = _message(
        text=None,
        caption="Подпись",
        photo=photo,
        edit_date=int(edited_at.timestamp()),
        from_user=None,
        sender_chat=types.Chat(id=-1001, type="channel", title="C"),
    )

    record = record_of(message)

    assert record.text == "Подпись"
    assert record.edited_at == edited_at  # a Unix time becomes a UTC datetime
    assert record.author_type == "channel" and record.sender_chat_id == -1001
    assert record.user_id is None and record.username is None


def test_record_of_a_published_message_takes_what_is_not_in_the_message():
    """A rich message the bot sent has no text of its own; the archive is told the rest."""
    sent = _message(
        message_id=1001,
        text=None,
        from_user=types.User(id=42, is_bot=True, first_name="Bot"),
        date=T0 + datetime.timedelta(minutes=1),
    )

    record = record_of(sent, text="Проверил.\n150", reply_to_message_id=100, thread_id=77)

    assert record.author_type == "bot" and record.text == "Проверил.\n150"
    assert record.reply_to_message_id == 100 and record.thread_id == 77


async def test_the_archive_follows_the_agents_bound_to_the_chat(monkeypatch):
    history, archive = _service()
    monkeypatch.setattr(
        constants, "AGENTS", (Agent(name="Вася", owner="vasya", chat_ids=(CHAT, 789), url="http://harness:8000"),)
    )
    assert AgentHistoryService.archived_chats() == frozenset({CHAT, 789})

    await history.archive_incoming(_message())
    await history.archive_incoming(_message(chat=types.Chat(id=123, type="private")))
    await history.archive_incoming(_message(chat=types.Chat(id=999, type="supergroup")))

    assert [key for key in archive.records] == [(CHAT, 100)]

    monkeypatch.setattr(constants, "AGENTS", ())
    assert not history.is_archived(CHAT)


async def test_a_failing_or_slow_archive_never_raises(monkeypatch):
    history, archive = _service()

    archive.fail = RuntimeError("database is gone")
    await history.archive_incoming(_message())
    await history.archive_outgoing(_message(), text="ответ")
    assert archive.records == {}

    archive.fail = None
    archive.delay = 1.0
    monkeypatch.setattr(module, "WRITE_TIMEOUT_SECONDS", 0.05)
    loop = datetime.datetime.now()
    await history.archive_incoming(_message(message_id=101))
    assert (datetime.datetime.now() - loop).total_seconds() < 0.9
    assert archive.records == {}


def test_filter_of_one_utc_day():
    history_filter = parse_history_filter({"date": "2026-12-26"})

    assert history_filter.date_from == datetime.datetime(2026, 12, 26, tzinfo=UTC)
    assert history_filter.date_to == datetime.datetime(2026, 12, 27, tzinfo=UTC)
    assert history_filter.user_id is None and not history_filter.files_only and history_filter.media_group_id is None


def test_filter_of_a_range_with_open_ends():
    both = parse_history_filter(
        {
            "from": "2026-12-20",
            "to": "2026-12-27",
            "user_id": "123",
            "files_only": "true",
            "media_group_id": "987654321",
        }
    )
    assert both.date_from == datetime.datetime(2026, 12, 20, tzinfo=UTC)
    assert both.date_to == datetime.datetime(2026, 12, 27, tzinfo=UTC)
    assert both.user_id == 123 and both.files_only and both.media_group_id == "987654321"

    only_from = parse_history_filter({"from": "2026-12-20"})
    assert only_from.date_to is None
    only_to = parse_history_filter({"to": "2026-12-27"})
    assert only_to.date_from is None


@pytest.mark.parametrize(
    "params",
    [
        {"date": "2026-13-40"},
        {"date": "26.12.2026"},
        {"date": "2026-12-26", "from": "2026-12-20"},
        {"date": "2026-12-26", "to": "2026-12-27"},
        {"from": "yesterday"},
        {"to": "2026-02-30"},
        {"user_id": "ivan"},
        {"user_id": "1.5"},
        {"files_only": "maybe"},
    ],
)
def test_filter_rejects_what_it_cannot_read(params):
    with pytest.raises(HistoryQueryError):
        parse_history_filter(params)


@pytest.mark.parametrize(
    "value, expected", [(None, False), ("", False), ("false", False), ("0", False), ("true", True), ("1", True)]
)
def test_files_only_flag(value, expected):
    assert parse_history_filter({"files_only": value} if value is not None else {}).files_only is expected


@pytest.mark.parametrize(
    "params, expected",
    [({}, 100), ({"limit": "7"}, 7), ({"limit": "1"}, 1), ({"limit": "500"}, 500)],
)
def test_page_size(params, expected):
    assert parse_page_size(params) == expected


@pytest.mark.parametrize("params", [{"limit": "0"}, {"limit": "501"}, {"limit": "abc"}, {"limit": ""}])
def test_page_size_is_bounded(params):
    with pytest.raises(HistoryQueryError):
        parse_page_size(params)


def test_cursor_round_trip_and_garbage():
    position = (T0, 501)

    assert decode_cursor(encode_cursor(position)) == position

    for bad in ("", "%%%", "bm90LWEtY3Vyc29y", "eyJub3RpbmciOiAxfQ"):
        with pytest.raises(HistoryQueryError):
            decode_cursor(bad)


def _stored(message_id, minutes, **changes):
    from db.repositories import AgentMessageRecord

    fields = dict(
        chat_id=CHAT,
        message_id=message_id,
        date=T0 + datetime.timedelta(minutes=minutes),
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=123,
        username="ivan",
        full_name="Иван",
        sender_chat_id=None,
        text=f"сообщение {message_id}",
        reply_to_message_id=None,
        media_group_id=None,
        attachments=[],
    )
    fields.update(changes)
    return AgentMessageRecord(**fields)


async def test_pages_carry_a_cursor_only_while_more_follows():
    history, archive = _service()
    for message_id in range(1, 6):
        archive.records[(CHAT, message_id)] = _stored(message_id, message_id)
    history_filter = parse_history_filter({})

    first = await history.page(CHAT, history_filter, None, 2)
    second = await history.page(CHAT, history_filter, first.next_cursor, 2)
    third = await history.page(CHAT, history_filter, second.next_cursor, 2)

    assert [record.message_id for record in first.messages] == [1, 2] and first.next_cursor
    assert [record.message_id for record in second.messages] == [3, 4] and second.next_cursor
    assert [record.message_id for record in third.messages] == [5] and third.next_cursor is None


async def test_a_page_honours_the_filter():
    history, archive = _service()
    archive.records[(CHAT, 1)] = _stored(1, 0)
    archive.records[(CHAT, 2)] = _stored(2, 10_000)  # the next day
    archive.records[(CHAT, 3)] = _stored(3, 5, user_id=456)
    archive.records[(789, 1)] = _stored(1, 0, chat_id=789)

    page = await history.page(CHAT, parse_history_filter({"date": "2026-12-26"}), None, 100)
    assert [record.message_id for record in page.messages] == [1, 3]

    page = await history.page(CHAT, parse_history_filter({"user_id": "456"}), None, 100)
    assert [record.message_id for record in page.messages] == [3]


def test_to_api_shapes_a_record_like_the_contract():
    from db.repositories import AgentMessageRecord

    document = {
        "type": "document",
        "file_id": "BQACAg_example",
        "file_unique_id": "AgAD_example",
        "name": "register.xlsx",
        "mime_type": None,
        "size": 145236,
    }
    record = AgentMessageRecord(
        chat_id=-1001800264199,
        message_id=501,
        date=datetime.datetime(2026, 12, 26, 15, 32),  # naive, as SQLite returns it
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=123,
        username="ivan",
        full_name="Иван",
        sender_chat_id=None,
        text="Реестр за декабрь",
        reply_to_message_id=None,
        media_group_id="987654321",
        attachments=[document],
    )

    assert to_api(record) == {
        "message_id": 501,
        "date": "2026-12-26T15:32:00Z",
        "edited_at": None,
        "thread_id": None,
        "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
        "text": "Реестр за декабрь",
        "reply_to_message_id": None,
        "media_group_id": "987654321",
        "attachments": [document],
    }

    anonymous = AgentMessageRecord(
        chat_id=CHAT,
        message_id=502,
        date=T0,
        edited_at=T0,
        thread_id=4,
        author_type="anonymous",
        user_id=None,
        username=None,
        full_name=None,
        sender_chat_id=CHAT,
        text="",
        reply_to_message_id=501,
        media_group_id=None,
    )
    shaped = to_api(anonymous)
    assert shaped["edited_at"] == "2026-12-26T12:00:00Z"
    assert shaped["author"] == {"user_id": None, "username": None, "full_name": None, "sender_chat_id": CHAT}
    assert shaped["attachments"] == [] and shaped["text"] == ""


async def test_a_message_is_found_by_its_id_in_the_archive_or_not():
    service, archive = _service()
    record = record_of(_message(message_id=5))
    await service.store(record)

    assert await service.find_message(CHAT, 5) == record
    assert await service.find_message(CHAT, 6) is None
    assert archive.calls == [("upsert", CHAT, 5), ("find_message", CHAT, 5), ("find_message", CHAT, 6)]
