"""The files of the agents' groups: ``services/agent_file_service.py``.

Telegram is the mock server, the archive is the in-memory twin of the repository.
"""

import datetime

import pytest
from aiogram import types

from other import constants
from other.constants import Agent
from services.agent_file_service import (
    FILE_FORBIDDEN,
    FILE_LIMIT_BYTES,
    FILE_TOO_LARGE,
    FILE_UNAVAILABLE,
    AgentFileService,
    file_name_of,
)
from services.agent_history_service import AgentHistoryService
from tests.conftest import MemoryAgentMessagesRepository

CHAT = 456
UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
MARKER = "\u200b"


@pytest.fixture(autouse=True)
def one_agent_group(monkeypatch):
    """«Вася» serves group 456: only such groups register files."""
    monkeypatch.setattr(
        constants, "AGENTS", (Agent(name="Вася", owner="vasya", chat_ids=(CHAT,), url="http://harness:8000"),)
    )


@pytest.fixture
def archive():
    return MemoryAgentMessagesRepository()


@pytest.fixture
def service(router_bot, archive):
    return AgentFileService(router_bot, AgentHistoryService(archive))


def _carrier(message_id, file_id, size=3, mime_type="text/plain", chat_id=CHAT, text="Вот файл", **changes):
    from db.repositories import AgentMessageRecord

    fields = dict(
        chat_id=chat_id,
        message_id=message_id,
        date=T0,
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=123,
        username="ivan",
        full_name="Иван",
        sender_chat_id=None,
        text=text,
        reply_to_message_id=None,
        media_group_id=None,
        attachments=[
            {
                "type": "document",
                "file_id": file_id,
                "file_unique_id": f"u-{file_id}",
                "name": "reg.xlsx",
                "mime_type": mime_type,
                "size": size,
            }
        ],
    )
    fields.update(changes)
    return AgentMessageRecord(**fields)


def _document(file_id="BQACAg_old", file_name="old.xlsx", size=10):
    return types.Document(
        file_id=file_id, file_unique_id="u-old", file_name=file_name, mime_type="x/sheet", file_size=size
    )


def _message(text=None, reply_to=None, caption=None, **fields):
    base = dict(
        message_id=101,
        date=T0,
        chat=types.Chat(id=CHAT, type="supergroup", title="Group"),
        from_user=types.User(id=123, is_bot=False, first_name="Иван", username="ivan"),
    )
    base.update(fields)
    return types.Message(text=text, caption=caption, reply_to_message=reply_to, **base)


def test_file_name_is_a_bare_name():
    assert file_name_of(None) == "file"
    assert file_name_of("report.pdf") == "report.pdf"
    assert file_name_of("a/b/../report.pdf") == "report.pdf"
    assert file_name_of("C:\\tmp\\report.pdf") == "report.pdf"
    assert file_name_of("   ") == "file"


# === A replied file that may predate the archive ===


async def test_a_replied_file_is_registered_under_its_own_message_and_author(archive, service):
    old_date = datetime.datetime(2025, 11, 2, 9, 30, 0, tzinfo=UTC)
    old = types.Message(
        message_id=77,
        date=old_date,
        chat=types.Chat(id=CHAT, type="supergroup"),
        from_user=types.User(id=555, is_bot=False, first_name="Пётр", username="peter"),
        caption="Реестр за октябрь",
        document=_document(),
    )

    await service.register_replied(_message(text="Вася, проверь", reply_to=old))

    record = archive.of(77)
    assert record is not None
    assert record.date == old_date and record.user_id == 555 and record.author_type == "user"
    assert record.text == "Реестр за октябрь"
    assert record.attachments[0]["file_id"] == "BQACAg_old"
    assert archive.calls == [("insert_if_absent", CHAT, 77)]


async def test_a_registered_file_can_then_be_opened_in_that_chat_only(router_bot, archive, mock_telegram, service):
    mock_telegram.add_file("BQACAg_old", b"xlsx bytes", file_path="documents/old.xlsx")
    old = types.Message(
        message_id=77, date=T0, chat=types.Chat(id=CHAT, type="supergroup"), from_user=None, document=_document()
    )
    await service.register_replied(_message(text="проверь", reply_to=old))

    handed = await service.open_file(CHAT, "BQACAg_old")

    assert handed.content == b"xlsx bytes" and handed.mime_type == "x/sheet" and handed.name == "old.xlsx"
    with pytest.raises(type(FILE_FORBIDDEN)):
        await service.open_file(-1001111222233, "BQACAg_old")


async def test_registration_never_replaces_what_the_archive_holds(archive, service):
    archived = _carrier(77, "BQACAg_old", text="Реестр за октябрь (исправлен)", edited_at=T0)
    archive.records[(CHAT, 77)] = archived
    old = types.Message(
        message_id=77,
        date=T0,
        chat=types.Chat(id=CHAT, type="supergroup"),
        from_user=types.User(id=555, is_bot=False, first_name="Пётр"),
        caption="Реестр за октябрь",
        document=_document(),
    )

    await service.register_replied(_message(text="проверь", reply_to=old))

    assert archive.of(77) is archived


@pytest.mark.parametrize(
    "reply",
    [
        None,
        types.Message(
            message_id=77, date=T0, chat=types.Chat(id=CHAT, type="supergroup"), from_user=None, text="без файла"
        ),
        types.Message(
            message_id=77,
            date=T0,
            chat=types.Chat(id=-1009999999999, type="supergroup"),
            from_user=None,
            document=_document(),
        ),
    ],
)
async def test_nothing_is_registered_without_a_file_in_the_same_group(archive, service, reply):
    await service.register_replied(_message(text="проверь", reply_to=reply))

    assert archive.calls == []


async def test_a_failing_registration_never_stops_the_task(archive, service):
    archive.fail = RuntimeError("database is gone")
    old = types.Message(
        message_id=77, date=T0, chat=types.Chat(id=CHAT, type="supergroup"), from_user=None, document=_document()
    )

    await service.register_replied(_message(text="проверь", reply_to=old))


# === Giving a file out ===


async def test_a_file_the_chat_never_had_is_refused_once_telegram_names_it(mock_telegram, archive, service):
    """A file of another chat and an unknown one are refused alike: Telegram names the id, nothing more."""
    archive.records[(CHAT, 1)] = _carrier(1, "mine", chat_id=-1001111222233)

    with pytest.raises(type(FILE_FORBIDDEN)):
        await service.open_file(CHAT, "mine")
    with pytest.raises(type(FILE_FORBIDDEN)):
        await service.open_file(CHAT, "never-seen")

    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile", "getFile"]
    assert archive.calls == [
        ("find_file", CHAT, 0),
        ("find_file_by_unique_id", CHAT, 0),
        ("find_file", CHAT, 0),
        ("find_file_by_unique_id", CHAT, 0),
    ]


async def test_another_id_of_an_archived_file_is_given_out_by_its_unique_id(mock_telegram, archive, service):
    """A reply brought the photo again under another id: Telegram names it, the archive vouches for it."""
    photo = {"type": "photo", "file_id": "AgAC_old", "file_unique_id": "AgAD_same", "name": None, "mime_type": None}
    archive.records[(CHAT, 4285)] = _carrier(4285, "AgAC_old", attachments=[photo])
    mock_telegram.add_file("AgAC_fresh", b"jpg", file_path="photos/file_3.jpg", file_unique_id="AgAD_same")

    handed = await service.open_file(CHAT, "AgAC_fresh")

    assert handed.content == b"jpg" and handed.mime_type is None and handed.name is None
    assert archive.calls == [("find_file", CHAT, 0), ("find_file_by_unique_id", CHAT, 0)]
    assert [r["data"] for r in mock_telegram.get_requests()] == [{"file_id": "AgAC_fresh"}]


async def test_an_id_telegram_does_not_know_is_refused_not_reported_unavailable(mock_telegram, archive, service):
    mock_telegram.fail_next_call("getFile", "Bad Request: wrong file identifier")

    with pytest.raises(type(FILE_FORBIDDEN)):
        await service.open_file(CHAT, "expired")

    assert archive.calls == [("find_file", CHAT, 0)]


async def test_a_file_over_the_limit_is_refused_by_its_declared_size(mock_telegram, archive, service):
    mock_telegram.add_file("big", b"x")
    archive.records[(CHAT, 1)] = _carrier(1, "big", size=FILE_LIMIT_BYTES + 1)

    with pytest.raises(type(FILE_TOO_LARGE)):
        await service.open_file(CHAT, "big")

    assert mock_telegram.get_requests() == []


async def test_a_file_telegram_no_longer_gives_out_is_unavailable(mock_telegram, archive, service):
    archive.records[(CHAT, 1)] = _carrier(1, "gone", size=None)
    mock_telegram.fail_next_call("getFile", "Bad Request: file is too big")

    with pytest.raises(type(FILE_UNAVAILABLE)):
        await service.open_file(CHAT, "gone")

    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile"]


async def test_the_size_telegram_reports_is_checked_before_the_download(mock_telegram, archive, service):
    mock_telegram.add_file("big", b"x", file_path="files/big.bin")
    archive.records[(CHAT, 1)] = _carrier(1, "big", size=None)
    mock_telegram.add_response(
        "getFile",
        {
            "ok": True,
            "result": {
                "file_id": "big",
                "file_unique_id": "u",
                "file_path": "files/big.bin",
                "file_size": FILE_LIMIT_BYTES + 1,
            },
        },
    )

    with pytest.raises(type(FILE_TOO_LARGE)):
        await service.open_file(CHAT, "big")

    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile"]


async def test_a_stream_longer_than_declared_is_cut_at_the_limit(mock_telegram, archive, service):
    mock_telegram.add_file("big", b"x" * (FILE_LIMIT_BYTES + 1), file_path="files/big.bin")
    archive.records[(CHAT, 1)] = _carrier(1, "big", size=None)
    mock_telegram.add_response(
        "getFile",
        {
            "ok": True,
            "result": {"file_id": "big", "file_unique_id": "u", "file_path": "files/big.bin", "file_size": 10},
        },
    )

    with pytest.raises(type(FILE_TOO_LARGE)):
        await service.open_file(CHAT, "big")


async def test_a_file_at_the_limit_is_given_out_whole(mock_telegram, archive, service):
    content = b"x" * FILE_LIMIT_BYTES
    mock_telegram.add_file("edge", content, file_path="files/edge.bin")
    archive.records[(CHAT, 1)] = _carrier(1, "edge", size=FILE_LIMIT_BYTES, mime_type=None)

    handed = await service.open_file(CHAT, "edge")

    assert len(handed.content) == FILE_LIMIT_BYTES and handed.mime_type is None


async def test_the_bytes_come_through_with_what_the_archive_knows(mock_telegram, archive, service):
    mock_telegram.add_file("doc", b"pdf bytes", file_path="documents/doc.pdf")
    archive.records[(CHAT, 5)] = _carrier(5, "doc", size=9, mime_type="application/pdf", text="")
    mock_telegram.add_response(
        "getFile",
        {
            "ok": True,
            "result": {"file_id": "doc", "file_unique_id": "u", "file_path": "documents/doc.pdf", "file_size": 9},
        },
    )

    handed = await service.open_file(CHAT, "doc")

    assert handed.content == b"pdf bytes"
    assert handed.mime_type == "application/pdf" and handed.name == "reg.xlsx"
    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile"]


async def test_a_failed_download_is_unavailable(mock_telegram, archive, service):
    archive.records[(CHAT, 1)] = _carrier(1, "doc", size=None)
    mock_telegram.add_response(
        "getFile",
        {
            "ok": True,
            "result": {"file_id": "doc", "file_unique_id": "u", "file_path": "files/missing.bin", "file_size": None},
        },
    )

    with pytest.raises(type(FILE_UNAVAILABLE)):
        await service.open_file(CHAT, "doc")
