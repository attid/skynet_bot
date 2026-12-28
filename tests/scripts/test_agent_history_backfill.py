"""The one-off backfill of an agent group's history: ``scripts/agent_history_backfill.py``.

Telegram is a fake client answering ``get_messages`` from a dict of ids; the archive
is the in-memory twin of the repository.
"""

import datetime
from types import SimpleNamespace

import pytest

from other.message_reader import author_type_from_mtproto, record_from_mtproto
from scripts import agent_history_backfill as backfill
from tests.conftest import MemoryAgentMessagesRepository

CHAT = 456
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
IVAN = SimpleNamespace(id=123, is_bot=False, username="ivan", first_name="Иван", last_name="П.")
BOT = SimpleNamespace(id=42, is_bot=True, username="bot", first_name="Bot", last_name=None)
ZW = "\u200b"


@pytest.fixture(autouse=True)
def one_agent_group(monkeypatch):
    from other import constants
    from other.constants import Agent

    monkeypatch.setattr(
        constants, "AGENTS", (Agent(name="Вася", owner="vasya", chat_ids=(CHAT,), url="http://harness:8000"),)
    )


def _message(message_id, days_ago=0.0, text="сообщение", caption=None, user=IVAN, **fields):
    values = dict(
        id=message_id,
        date=NOW - datetime.timedelta(days=days_ago),
        edit_date=None,
        text=text,
        caption=caption,
        from_user=user,
        sender_chat=None,
        service=None,
        reply_to_message_id=None,
        media_group_id=None,
    )
    values.update(fields)
    return SimpleNamespace(**values)


def _empty(message_id):
    """What a deleted id comes back as: the id and nothing else."""
    return SimpleNamespace(id=message_id)


class FakeTelegram:
    """Answers like the bot's session: an existing message, or an empty one per missing id."""

    def __init__(self, messages):
        self.messages = {message.id: message for message in messages}
        self.requests: list[int] = []
        self.started = 0
        self.stopped = 0

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def get_messages(self, chat_id, message_ids):
        ids = [message_ids] if isinstance(message_ids, int) else list(message_ids)
        self.requests.append(len(ids))
        got = [self.messages.get(message_id, _empty(message_id)) for message_id in ids]
        return got[0] if isinstance(message_ids, int) else got


@pytest.fixture
def archive():
    return MemoryAgentMessagesRepository()


def test_window_opens_thirty_days_back_in_utc():
    naive = datetime.datetime(2026, 12, 26, 15, 0)
    assert backfill.window_start(30, naive) == datetime.datetime(2026, 11, 26, 15, 0, tzinfo=UTC)
    assert backfill.window_start(30, NOW) == NOW - datetime.timedelta(days=30)


def test_record_of_a_message():
    edited = NOW - datetime.timedelta(hours=1)
    message = _message(77, days_ago=1, text="Ответ" + ZW, reply_to_message_id=5, edit_date=edited, media_group_id="9")

    record = record_from_mtproto(message, CHAT)

    assert (record.chat_id, record.message_id) == (CHAT, 77)
    assert record.date == NOW - datetime.timedelta(days=1) and record.edited_at == edited
    assert record.text == "Ответ" and record.reply_to_message_id == 5 and record.media_group_id == "9"
    assert record.author_type == "user" and record.user_id == 123 and record.username == "ivan"
    assert record.full_name == "Иван П." and record.attachments == []
    assert record.thread_id is None


def test_record_of_a_caption_with_files():
    document = SimpleNamespace(
        file_id="d", file_unique_id="ud", file_name="reg.xlsx", mime_type="x/sheet", file_size=10
    )
    small = SimpleNamespace(file_id="s", file_unique_id="us", file_size=1)
    large = SimpleNamespace(file_id="l", file_unique_id="ul", file_size=9)
    sticker = SimpleNamespace(file_id="st", file_unique_id="ust")
    message = _message(5, text=None, caption="Реестр", document=document, photo=[small, large], sticker=sticker)

    record = record_from_mtproto(message, CHAT)

    assert record.text == "Реестр"
    assert record.attachments == [
        {"type": "photo", "file_id": "l", "file_unique_id": "ul", "name": None, "mime_type": None, "size": 9},
        {
            "type": "document",
            "file_id": "d",
            "file_unique_id": "ud",
            "name": "reg.xlsx",
            "mime_type": "x/sheet",
            "size": 10,
        },
        {"type": "sticker", "file_id": "st", "file_unique_id": "ust", "name": None, "mime_type": None, "size": None},
    ]


def test_author_types():
    assert author_type_from_mtproto(_message(1, user=BOT)) == "bot"
    channel = SimpleNamespace(id=-1001, type="channel")
    assert author_type_from_mtproto(_message(1, user=None, sender_chat=channel)) == "channel"
    group_itself = SimpleNamespace(id=CHAT, type="supergroup")
    assert author_type_from_mtproto(_message(1, user=None, sender_chat=group_itself)) == "anonymous"
    record = record_from_mtproto(_message(1, user=None, sender_chat=channel), CHAT)
    assert record.sender_chat_id == -1001 and record.user_id is None


def test_what_counts_as_content():
    assert backfill.is_content(_message(1))
    assert not backfill.is_content(_empty(1))  # a deleted id
    assert not backfill.is_content(_message(1, service="new_chat_members"))  # a join or a pin
    assert not backfill.is_content(_message(1, user=BOT))
    assert backfill.is_content(_message(1, user=BOT), include_bots=True)


async def test_backfill_reads_back_to_the_window_and_stops(archive):
    messages = []
    for message_id in range(1, 41):  # id 40 is the newest, each id one day older downwards
        messages.append(_message(message_id, days_ago=(40 - message_id) + 0.5))
    messages[38] = _message(39, days_ago=1.5, user=BOT)  # a bot's message is left out
    messages[37] = _message(38, days_ago=2.5, service="pinned_message")  # so is a service event
    messages.pop(34)  # id 35 is deleted
    client = FakeTelegram(messages)

    report = await backfill.backfill(client, archive, CHAT, days=30, latest=40, now=NOW, pause=0)

    assert (report.requests, report.read, report.newest_id) == (1, 40, 40)
    assert report.stored == 27  # ids 11..40 without the bot, the service event and the deleted id
    assert report.skipped == 2
    assert report.oldest == NOW - datetime.timedelta(days=29.5)
    assert sorted(key[1] for key in archive.records) == [i for i in range(11, 41) if i not in (35, 38, 39)]
    assert archive.of(11).text == "сообщение" and archive.of(40).author_type == "user"

    # A second run writes nothing twice
    again = await backfill.backfill(client, archive, CHAT, days=30, latest=40, now=NOW, pause=0)
    assert again.stored == 27 and len(archive.records) == 27


async def test_backfill_finds_the_newest_and_reads_in_pages(archive):
    messages = [_message(message_id, days_ago=(250 - message_id) * 0.2) for message_id in range(1, 251)]
    client = FakeTelegram(messages)

    report = await backfill.backfill(client, archive, CHAT, days=30, now=NOW, pause=0)

    assert report.newest_id == 250
    assert report.stored == 151  # ids 100..250: everything within 30 days, the boundary included
    assert min(key[1] for key in archive.records) == 100 and max(key[1] for key in archive.records) == 250
    assert max(client.requests) <= backfill.IDS_PER_REQUEST  # never more ids than one request may carry


async def test_newest_message_id_tolerates_holes():
    ids = [1, 2, 3, 4, 5, 8, 9, 10, 14, 15, 16, 17, 40]
    client = FakeTelegram([_message(message_id, days_ago=1000 - message_id) for message_id in ids])

    assert await backfill.newest_message_id(client, CHAT) == 40
    assert await backfill.newest_message_id(client, CHAT, start=10) == 40

    top = FakeTelegram([_message(message_id) for message_id in (1, 2, 3)])
    assert await backfill.newest_message_id(top, CHAT, start=3) == 3
    assert await backfill.newest_message_id(FakeTelegram([]), CHAT) is None


async def test_a_hole_right_below_the_top_is_tolerated():
    ids = [1, 2, 3, 4, 5, 6, 7, 9]  # 8 is deleted, 9 is the top
    client = FakeTelegram([_message(message_id) for message_id in ids])

    assert await backfill.newest_message_id(client, CHAT) == 9


async def test_dry_run_counts_and_writes_nothing(archive):
    client = FakeTelegram([_message(message_id, days_ago=message_id) for message_id in range(1, 6)])

    report = await backfill.backfill(client, archive, CHAT, days=30, latest=5, now=NOW, pause=0, dry_run=True)

    assert report.stored == 5
    assert archive.records == {}


async def test_the_anchor_comes_from_the_archive(archive):
    from db.repositories import AgentMessageRecord

    recent = AgentMessageRecord(
        chat_id=CHAT,
        message_id=1900,
        date=NOW - datetime.timedelta(days=1),
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=1,
        username=None,
        full_name=None,
        sender_chat_id=None,
        text="",
        reply_to_message_id=None,
        media_group_id=None,
    )
    archive.records[(CHAT, 1900)] = recent

    assert await backfill._anchor(archive, CHAT, NOW) == 1900
    assert await backfill._anchor(MemoryAgentMessagesRepository(), CHAT, NOW) == 1


async def test_a_chat_no_agent_serves_is_refused_before_telegram(archive):
    client = FakeTelegram([])
    args = backfill._parser().parse_args(["--chat", "999", "--pause", "0"])

    assert await backfill.run(args, client_factory=lambda: client, repository=archive) == 2

    assert client.started == 0 and client.requests == []


async def test_run_reads_from_the_archive_anchor_and_stops_the_client(archive):
    client = FakeTelegram([_message(message_id, days_ago=5 - message_id) for message_id in range(1, 6)])
    args = backfill._parser().parse_args(["--chat", str(CHAT), "--days", "30", "--pause", "0"])

    code = await backfill.run(args, client_factory=lambda: client, repository=archive)

    assert code == 0
    assert client.started == 1 and client.stopped == 1
    assert sorted(key[1] for key in archive.records) == [1, 2, 3, 4, 5]


async def test_the_client_is_stopped_even_when_telegram_fails(archive):
    class Broken(FakeTelegram):
        async def get_messages(self, chat_id, message_ids):
            raise RuntimeError("telegram is gone")

    client = Broken([])
    args = backfill._parser().parse_args(["--chat", str(CHAT), "--pause", "0"])

    with pytest.raises(RuntimeError):
        await backfill.run(args, client_factory=lambda: client, repository=archive)

    assert client.stopped == 1


def test_a_naive_time_is_read_as_local_time_and_stored_in_utc():
    """Pyrogram hands out naive timestamps in the local time of the machine."""
    naive_local = datetime.datetime(2026, 12, 20, 12, 0, 0)
    message = _message(9, text="текст")
    message.date = naive_local
    message.edit_date = naive_local

    record = record_from_mtproto(message, CHAT)

    expected = naive_local.astimezone().astimezone(UTC)
    assert record.date == expected and record.edited_at == expected


async def test_the_window_is_applied_to_naive_times_too(archive):
    """A message of 29 days ago is inside the window whether its time is naive or aware."""
    now_naive = datetime.datetime.now().replace(tzinfo=None)
    messages = [
        _message(1, text="за окном"),  # the older id lies outside the window
        _message(2, text="внутри окна"),
    ]
    messages[0].date = now_naive - datetime.timedelta(days=31)
    messages[1].date = now_naive - datetime.timedelta(days=29)
    client = FakeTelegram(messages)

    report = await backfill.backfill(client, archive, CHAT, days=30, latest=2, pause=0)

    assert report.stored == 1 and archive.of(2).text == "внутри окна"
    assert report.oldest.tzinfo is not None
