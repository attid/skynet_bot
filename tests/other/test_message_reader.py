"""Reading one message of a group through the bot's MTProto session: ``other/message_reader.py``.

Telegram is a fake client answering ``get_messages`` from a dict of ids, the way the
backfill tests do it; the record a read yields is the one of the archive.
"""

import datetime
from types import SimpleNamespace

import pytest
from pyrogram.enums import MessageEntityType
from pyrogram.errors import FloodWait

import other.message_reader as module
from other.message_reader import (
    ReaderUnavailable,
    TelegramFloodWait,
    links_from_mtproto,
    read_message,
    session_reader,
)

CHAT = -1001800264199
NOW = datetime.datetime(2026, 12, 28, 12, 0, tzinfo=datetime.timezone.utc)
IVAN = SimpleNamespace(id=123, is_bot=False, username="ivan", first_name="Иван", last_name="П.")
BOT = SimpleNamespace(id=42, is_bot=True, username="bot", first_name="Bot", last_name=None)
ZW = "\u200b"
LINK = "https://t.me/c/1800264199/12"


def _message(message_id, **fields):
    values = dict(
        id=message_id,
        date=NOW,
        edit_date=None,
        text="инструкция",
        caption=None,
        entities=None,
        caption_entities=None,
        from_user=IVAN,
        sender_chat=None,
        service=None,
        reply_to_message_id=None,
        media_group_id=None,
    )
    values.update(fields)
    return SimpleNamespace(**values)


class FakeSession:
    """Answers like the bot's session: the message of an id, or nothing for a missing one."""

    def __init__(self, messages, started=True):
        self.messages = {message.id: message for message in messages}
        self.calls: list[tuple[int, int]] = []
        self.session = object() if started else None
        self.error: Exception | None = None

    async def get_messages(self, chat_id, message_ids):
        self.calls.append((chat_id, message_ids))
        if self.error is not None:
            raise self.error
        return self.messages.get(message_ids, SimpleNamespace(id=message_ids))


async def test_a_message_is_read_by_its_id_and_comes_as_an_archive_record():
    client = FakeSession([_message(501, text="Смотри регламент", entities=[])])

    fetched = await read_message(client, CHAT, 501)

    assert client.calls == [(CHAT, 501)]
    assert fetched is not None
    record = fetched.record
    assert (record.chat_id, record.message_id) == (CHAT, 501)
    assert record.date == NOW and record.edited_at is None and record.thread_id is None
    assert record.author_type == "user" and record.user_id == 123 and record.full_name == "Иван П."
    assert record.text == "Смотри регламент" and record.attachments == [] and fetched.links == []


async def test_a_bot_message_keeps_its_author_and_loses_the_marker():
    client = FakeSession([_message(7, text="Правила" + ZW, from_user=BOT)])

    fetched = await read_message(client, CHAT, 7)

    assert fetched is not None
    assert fetched.record.author_type == "bot" and fetched.record.user_id == 42
    assert fetched.record.text == "Правила"


@pytest.mark.parametrize("message", [_message(9, service="pinned_message"), SimpleNamespace(id=9)])
async def test_a_service_message_and_a_deleted_id_are_nothing(message):
    client = FakeSession([message])

    assert await read_message(client, CHAT, 9) is None


async def test_an_id_telegram_lacks_is_nothing_too():
    assert await read_message(FakeSession([]), CHAT, 404) is None


async def test_a_stopped_session_is_unavailable_and_telegram_is_not_asked():
    client = FakeSession([_message(501)], started=False)

    with pytest.raises(ReaderUnavailable):
        await read_message(client, CHAT, 501)

    assert client.calls == []


async def test_a_flood_wait_carries_its_delay():
    client = FakeSession([_message(501)])
    client.error = FloodWait(25)

    with pytest.raises(TelegramFloodWait) as caught:
        await read_message(client, CHAT, 501)

    assert caught.value.retry_after == 25


def test_links_are_cut_out_of_the_text_and_the_caption_by_utf16_offsets():
    # The emoji is two UTF-16 units: "регламент" starts at offset 3 for Telegram, at 2 for Python.
    text = "\U0001f642 регламент, видимое https://t.me/c/1/2"
    entities = [
        SimpleNamespace(type=MessageEntityType.TEXT_LINK, offset=3, length=9, url=LINK),
        SimpleNamespace(type=MessageEntityType.URL, offset=22, length=17, url="https://t.me/c/1/2"),
        SimpleNamespace(type=MessageEntityType.BOLD, offset=0, length=2, url=None),
    ]
    caption = SimpleNamespace(type=MessageEntityType.TEXT_LINK, offset=0, length=4, url=LINK + "#caption")

    assert links_from_mtproto(_message(1, text=text, entities=entities)) == [{"text": "регламент", "url": LINK}]
    assert links_from_mtproto(_message(1, text=None, caption="файл", caption_entities=[caption])) == [
        {"text": "файл", "url": LINK + "#caption"}
    ]
    assert links_from_mtproto(_message(1, text=None, caption=None, entities=entities)) == []


async def test_the_session_reader_reads_through_the_bot_client(monkeypatch):
    client = FakeSession([_message(501)])
    taken = []
    monkeypatch.setattr(module, "get_pyro_app", lambda: taken.append(1) or client)

    fetched = await session_reader(CHAT, 501)

    assert fetched is not None and fetched.record.message_id == 501
    assert taken == [1] and client.calls == [(CHAT, 501)]
