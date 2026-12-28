"""The archive of the agent groups on storage: ``db/repositories/agent_messages.py`` and its migration.

Queries run on an in-memory SQLite (the project's way of testing repositories);
the migration itself is rendered for PostgreSQL offline, no server is needed.
"""

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from db.repositories import AgentMessageQuery, AgentMessageRecord, AgentMessagesRepository
from shared.infrastructure.database.models import AgentMessage, Base

CHAT = -1001800264199
T0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
REVISION = "a15c6868b362"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "shared" / "infrastructure" / "database" / "alembic" / "alembic.ini"


@pytest_asyncio.fixture
async def repo():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield AgentMessagesRepository(session)
    await engine.dispose()


def _record(message_id, text="текст", chat_id=CHAT, minutes=0, **changes):
    fields = dict(
        chat_id=chat_id,
        message_id=message_id,
        date=T0 + timedelta(minutes=minutes),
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
        attachments=[],
    )
    fields.update(changes)
    return AgentMessageRecord(**fields)


async def _store(repo, *records):
    for record in records:
        await repo.async_upsert(record)
    await repo.session.commit()


async def _rows(repo):
    return (await repo.session.execute(select(AgentMessage).order_by(AgentMessage.message_id))).scalars().all()


# === Storing ===


async def test_the_same_message_is_stored_once(repo):
    await _store(repo, _record(1), _record(1))

    rows = await _rows(repo)
    assert len(rows) == 1
    assert rows[0].archived_at is not None
    assert rows[0].attachments == []


async def test_an_edit_replaces_the_message_and_keeps_its_original_date(repo):
    edited_at = T0 + timedelta(minutes=5)
    await _store(repo, _record(1, text="оригинал"), _record(1, text="правка", edited_at=edited_at))

    rows = await _rows(repo)
    assert len(rows) == 1
    assert rows[0].text == "правка"
    assert rows[0].edited_at == edited_at.replace(tzinfo=None)  # SQLite keeps naive values
    assert rows[0].date == T0.replace(tzinfo=None)


async def test_a_late_original_does_not_overwrite_the_edit(repo):
    edit_time = T0 + timedelta(minutes=5)
    await _store(repo, _record(1, text="правка", edited_at=edit_time))

    await _store(repo, _record(1, text="оригинал"))

    rows = await _rows(repo)
    assert [(row.text, row.edited_at) for row in rows] == [("правка", edit_time.replace(tzinfo=None))]


async def test_an_older_edit_does_not_replace_a_newer_one(repo):
    first, second = T0 + timedelta(minutes=5), T0 + timedelta(minutes=9)
    await _store(repo, _record(1, text="вторая правка", edited_at=second))

    await _store(repo, _record(1, text="первая правка", edited_at=first))

    rows = await _rows(repo)
    assert [row.text for row in rows] == ["вторая правка"]


async def test_the_same_message_id_in_two_chats_is_two_records(repo):
    await _store(repo, _record(1, text="из USDM"), _record(1, text="из другой группы", chat_id=-1001111222233))

    rows = await _rows(repo)
    assert sorted(row.text for row in rows) == ["из USDM", "из другой группы"]


# === Reading ===


async def test_pages_follow_time_then_message_id_without_gaps_or_repeats(repo):
    await _store(
        repo,
        _record(5, minutes=4),
        _record(2, minutes=0),
        _record(3, minutes=1),
        _record(1, minutes=0),
        _record(4, minutes=1),
    )
    query = AgentMessageQuery(limit=2)

    first = await repo.async_list(CHAT, query)
    second = await repo.async_list(CHAT, AgentMessageQuery(limit=2, after=(first[-1].date, first[-1].message_id)))
    third = await repo.async_list(CHAT, AgentMessageQuery(limit=2, after=(second[-1].date, second[-1].message_id)))

    assert [record.message_id for record in first + second + third] == [1, 2, 3, 4, 5]
    assert len(third) == 1


async def test_another_chat_is_never_in_the_page(repo):
    await _store(repo, _record(1), _record(2, chat_id=-1001111222233))

    assert [record.message_id for record in await repo.async_list(CHAT, AgentMessageQuery())] == [1]


async def test_filters_narrow_the_page_and_work_together(repo):
    document = [{"type": "document", "file_id": "BQACAg_x", "file_unique_id": "AgAD_x", "size": 10}]
    await _store(
        repo,
        _record(1, minutes=0, user_id=123),
        _record(2, minutes=1, user_id=456),
        _record(3, minutes=2, user_id=123, attachments=document, media_group_id="100"),
        _record(4, minutes=3, user_id=456, attachments=document, media_group_id="100"),
        _record(5, minutes=10_000, user_id=123),  # about a week later
    )
    same_day = dict(date_from=T0, date_to=T0 + timedelta(days=1))

    only_user = await repo.async_list(CHAT, AgentMessageQuery(user_id=123, **same_day))
    assert [record.message_id for record in only_user] == [1, 3]

    with_files = await repo.async_list(CHAT, AgentMessageQuery(files_only=True))
    assert [record.message_id for record in with_files] == [3, 4]

    album = await repo.async_list(CHAT, AgentMessageQuery(media_group_id="100"))
    assert [record.message_id for record in album] == [3, 4]

    combined = await repo.async_list(CHAT, AgentMessageQuery(user_id=123, files_only=True, **same_day))
    assert [record.message_id for record in combined] == [3]

    later = await repo.async_list(CHAT, AgentMessageQuery(date_from=T0 + timedelta(days=1)))
    assert [record.message_id for record in later] == [5]

    nothing = await repo.async_list(CHAT, AgentMessageQuery(user_id=999))
    assert nothing == []


async def test_the_record_keeps_what_was_stored(repo):
    attachments = [{"type": "photo", "file_id": "AgACAg_x", "file_unique_id": "AQAD_x", "size": None}]
    await _store(
        repo,
        _record(
            1,
            text="Реестр",
            thread_id=12,
            reply_to_message_id=900,
            media_group_id="777",
            attachments=attachments,
        ),
    )

    (record,) = await repo.async_list(CHAT, AgentMessageQuery())

    assert record.chat_id == CHAT and record.message_id == 1
    assert record.thread_id == 12 and record.reply_to_message_id == 900 and record.media_group_id == "777"
    assert record.author_type == "user" and record.user_id == 123 and record.username == "ivan"
    assert record.sender_chat_id is None
    assert record.attachments == attachments


async def test_count_of_the_table_is_the_number_of_messages(repo):
    await _store(repo, _record(1), _record(2))
    await _store(repo, _record(1, text="правка", edited_at=T0 + timedelta(minutes=1)))

    total = await repo.session.scalar(select(func.count()).select_from(AgentMessage))
    assert total == 2


# === The migration ===


def _alembic_sql(*args):
    """SQL the migration chain renders for PostgreSQL offline."""
    env = {**os.environ, "POSTGRES_URL": "postgresql://user:password@127.0.0.1:5432/mtldb"}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), *args, "--sql"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _ddl_columns(sql):
    block = sql.split("CREATE TABLE agent_messages (", 1)[1].split("CONSTRAINT pk_agent_messages", 1)[0]
    return {line.strip().split(" ", 1)[0] for line in block.strip().splitlines()}


def test_migration_is_the_only_head_and_revises_the_previous_one():
    script = (ALEMBIC_INI.parent / "versions" / f"{REVISION}_create_agent_messages.py").read_text(encoding="utf-8")
    assert 'down_revision: Union[str, Sequence[str], None] = "fdbd5d0bbfcb"' in script

    heads = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), "heads"],
        env={**os.environ, "POSTGRES_URL": "postgresql://user:password@127.0.0.1:5432/mtldb"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert f"{REVISION} (head)" in heads


def test_upgrade_creates_the_table_the_model_describes():
    sql = _alembic_sql("upgrade", "head")

    assert "CREATE TABLE agent_messages (" in sql
    assert _ddl_columns(sql) == set(AgentMessage.__table__.columns.keys())
    assert "attachments JSONB DEFAULT '[]' NOT NULL" in sql
    assert "CONSTRAINT pk_agent_messages PRIMARY KEY (chat_id, message_id)" in sql
    assert "CREATE INDEX ix_agent_messages_chat_date ON agent_messages (chat_id, date, message_id);" in sql
    assert "CREATE INDEX ix_agent_messages_chat_media_group ON agent_messages (chat_id, media_group_id);" in sql
    assert "CREATE INDEX ix_agent_messages_attachments ON agent_messages USING gin (attachments);" in sql
    # The summaries and the old saved messages are left alone
    assert "t_saved_messages" not in sql.split("CREATE TABLE agent_messages", 1)[1]
    assert "t_summary" not in sql.split("CREATE TABLE agent_messages", 1)[1]


def test_downgrade_drops_only_the_archive():
    sql = _alembic_sql("downgrade", f"{REVISION}:fdbd5d0bbfcb")

    tail = sql.split(f"Running downgrade {REVISION} -> fdbd5d0bbfcb", 1)[1]
    assert "DROP TABLE agent_messages;" in tail
    assert "DROP TABLE t_saved_messages" not in tail and "DROP TABLE t_summary" not in tail
    assert "UPDATE alembic_version SET version_num='fdbd5d0bbfcb'" in tail


# === A file of the chat ===

DOCUMENT = {
    "type": "document",
    "file_id": "BQACAg_x",
    "file_unique_id": "AgAD_x",
    "name": "reg.xlsx",
    "mime_type": None,
    "size": 10,
}


async def test_a_new_record_is_stored_and_an_archived_one_is_left_alone(repo):
    await _store(repo, _record(1, text="правка", edited_at=T0 + timedelta(minutes=5)))

    assert await repo.async_insert_if_absent(_record(2, text="новое")) is True
    # the copy Telegram attaches to a reply is older than what the archive holds
    assert await repo.async_insert_if_absent(_record(1, text="оригинал")) is False
    await repo.session.commit()

    rows = await _rows(repo)
    assert [(row.message_id, row.text) for row in rows] == [(1, "правка"), (2, "новое")]


async def test_a_file_is_found_in_its_chat_only(repo):
    await _store(
        repo,
        _record(5, minutes=5, attachments=[DOCUMENT]),
        _record(1, attachments=[DOCUMENT]),
        _record(9, chat_id=-1001111222233, attachments=[{"file_id": "other", "type": "photo"}]),
    )

    earliest = await repo.async_find_file(CHAT, "BQACAg_x")
    assert earliest.message_id == 1
    assert await repo.async_find_file(CHAT, "other") is None
    assert await repo.async_find_file(-1001111222233, "BQACAg_x") is None
    assert await repo.async_find_file(CHAT, "never-seen") is None


async def test_a_file_is_found_by_its_unique_id_whatever_its_id(repo):
    # A reply brought the same file under another file_id; the unique id stayed
    again = dict(DOCUMENT, file_id="BQACAg_again")
    foreign = dict(DOCUMENT, file_unique_id="AgAD_other")
    await _store(
        repo,
        _record(5, minutes=5, attachments=[again]),
        _record(1, attachments=[DOCUMENT]),
        _record(9, chat_id=-1001111222233, attachments=[foreign]),
    )

    earliest = await repo.async_find_file_by_unique_id(CHAT, "AgAD_x")
    assert earliest.message_id == 1
    assert await repo.async_find_file_by_unique_id(-1001111222233, "AgAD_x") is None
    assert await repo.async_find_file_by_unique_id(CHAT, "never-seen") is None
    # The other id is still no id for the exact search
    assert (await repo.async_find_file(CHAT, "BQACAg_again")).message_id == 5


async def test_a_message_is_found_by_its_id_in_its_chat_only(repo):
    await _store(
        repo,
        _record(7, text="оригинал"),
        _record(7, text="правка", minutes=5, edited_at=T0 + timedelta(minutes=5)),
        _record(7, text="другой чат", chat_id=-1001111222233),
    )

    found = await repo.async_find_message(CHAT, 7)
    edited_at = T0 + timedelta(minutes=5)
    assert found is not None and found.text == "правка"
    assert found.edited_at == edited_at.replace(tzinfo=None)  # SQLite keeps naive values
    assert found.chat_id == CHAT and found.message_id == 7
    other = await repo.async_find_message(-1001111222233, 7)
    assert other is not None and other.text == "другой чат"
    assert await repo.async_find_message(CHAT, 8) is None
    assert await repo.async_find_message(-1009999999999, 7) is None
