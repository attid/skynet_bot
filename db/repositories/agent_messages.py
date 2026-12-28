"""The archive of the agent groups' messages: ``agent_messages``.

One row per ``(chat_id, message_id)`` holding the latest known version. The upsert
never lets a late original overwrite a stored edit, and an older edit never replaces
a newer one. Nothing is deleted and no versions are kept.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import and_, cast, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB, insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from db.repositories.base import BaseRepository
from shared.infrastructure.database.models import AgentMessage

AUTHOR_USER = "user"
AUTHOR_BOT = "bot"
AUTHOR_CHANNEL = "channel"
AUTHOR_ANONYMOUS = "anonymous"

#: Columns a new version of a message may change; the original ``date`` stays.
_VERSION_COLUMNS = (
    "edited_at",
    "thread_id",
    "author_type",
    "user_id",
    "username",
    "full_name",
    "sender_chat_id",
    "text",
    "reply_to_message_id",
    "media_group_id",
    "attachments",
)


@dataclass(frozen=True)
class AgentMessageRecord:
    """One archived message as the service layer passes it around."""

    chat_id: int
    message_id: int
    # Telegram time of the message, UTC.
    date: datetime
    # Telegram time of the latest known edit, UTC; ``None`` for an unedited message.
    edited_at: datetime | None
    thread_id: int | None
    # One of the ``AUTHOR_*`` constants.
    author_type: str
    user_id: int | None
    username: str | None
    full_name: str | None
    sender_chat_id: int | None
    # Text or caption; no ownership marker inside.
    text: str
    reply_to_message_id: int | None
    media_group_id: str | None
    # Metadata only: type, file_id, file_unique_id, name, mime_type, size.
    attachments: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class AgentMessageQuery:
    """What a history page needs: the filters, where the previous page stopped, the size."""

    # Inclusive.
    date_from: datetime | None = None
    # Exclusive.
    date_to: datetime | None = None
    user_id: int | None = None
    files_only: bool = False
    media_group_id: str | None = None
    # ``(date, message_id)`` of the last record already given out.
    after: tuple[datetime, int] | None = None
    limit: int = 100


class AgentMessagesRepository(BaseRepository):
    async def async_upsert(self, record: AgentMessageRecord) -> None:
        """Store the record, or replace the stored version when the new one is not older.

        A message version is dated by its edit time, or by the message time when it
        was never edited. A late original therefore loses against a stored edit.
        """
        values = {"chat_id": record.chat_id, "message_id": record.message_id, "date": record.date}
        values.update({column: getattr(record, column) for column in _VERSION_COLUMNS})
        insert = sqlite_insert if self._dialect == "sqlite" else postgres_insert
        statement = insert(AgentMessage).values(**values)
        fresh = func.coalesce(statement.excluded.edited_at, statement.excluded.date)
        stored = func.coalesce(AgentMessage.edited_at, AgentMessage.date)
        statement = statement.on_conflict_do_update(
            index_elements=["chat_id", "message_id"],
            set_={
                **{column: getattr(statement.excluded, column) for column in _VERSION_COLUMNS},
                "archived_at": func.now(),
            },
            where=fresh >= stored,
        )
        await self.session.execute(statement)

    async def async_insert_if_absent(self, record: AgentMessageRecord) -> bool:
        """Store the record only when its message is not archived yet.

        Used for a replied message that predates the archive: the copy Telegram
        attaches to a reply is older than what the archive may already hold, so
        nothing is ever replaced here. Returns whether the record was stored.
        """
        insert = sqlite_insert if self._dialect == "sqlite" else postgres_insert
        values = {"chat_id": record.chat_id, "message_id": record.message_id, "date": record.date}
        values.update({column: getattr(record, column) for column in _VERSION_COLUMNS})
        statement = (
            insert(AgentMessage).values(**values).on_conflict_do_nothing(index_elements=["chat_id", "message_id"])
        )
        result = await self.session.execute(statement)
        return bool(result.rowcount)

    async def async_find_message(self, chat_id: int, message_id: int) -> AgentMessageRecord | None:
        """One archived message by its key, the latest known version; ``None`` when the archive lacks it."""
        statement = select(AgentMessage).where(AgentMessage.chat_id == chat_id, AgentMessage.message_id == message_id)
        row = (await self.session.execute(statement)).scalars().first()
        return self._record(row) if row is not None else None

    async def async_find_file(self, chat_id: int, file_id: str) -> AgentMessageRecord | None:
        """The earliest archived message of the chat that carries the file.

        This is what gives the file to the chat and to no other: ``None`` means the
        chat never had such a file, whatever the caller knows about it.
        """
        return await self._find_by_attachment(chat_id, "file_id", file_id)

    async def async_find_file_by_unique_id(self, chat_id: int, file_unique_id: str) -> AgentMessageRecord | None:
        """The earliest archived message of the chat that carries the file, by its ``file_unique_id``.

        One file reaches the bot under several ids: a reply or an edit brings a photo
        with another ``file_id``, and the sizes of a photo differ in it as well. The
        unique id is the same for all of them, so it is what tells the same file from
        another one.
        """
        return await self._find_by_attachment(chat_id, "file_unique_id", file_unique_id)

    async def _find_by_attachment(self, chat_id: int, field: str, value: str) -> AgentMessageRecord | None:
        """The earliest archived message of the chat with an attachment where ``field`` is ``value``."""
        statement = select(AgentMessage).where(AgentMessage.chat_id == chat_id)
        if self._dialect == "postgresql":
            contained = cast(literal(json.dumps([{field: value}])), JSONB)
            statement = statement.where(AgentMessage.attachments.op("@>")(contained))
        else:
            element = func.json_each(AgentMessage.attachments).table_valued("value")
            has_it = func.json_extract(element.c.value, f"$.{field}") == value
            statement = statement.where(
                exists(select(literal(1)).select_from(element).where(has_it)).correlate(AgentMessage)
            )
        statement = statement.order_by(AgentMessage.date.asc(), AgentMessage.message_id.asc()).limit(1)
        row = (await self.session.execute(statement)).scalars().first()
        return self._record(row) if row is not None else None

    async def async_list(self, chat_id: int, query: AgentMessageQuery) -> list[AgentMessageRecord]:
        """Records of the chat matching every filter, oldest first, at most ``limit`` of them.

        Ties on the Telegram time are broken by the message id, which also makes the
        page boundary unambiguous.
        """
        statement = select(AgentMessage).where(AgentMessage.chat_id == chat_id)
        if query.date_from is not None:
            statement = statement.where(AgentMessage.date >= query.date_from)
        if query.date_to is not None:
            statement = statement.where(AgentMessage.date < query.date_to)
        if query.user_id is not None:
            statement = statement.where(AgentMessage.user_id == query.user_id)
        if query.files_only:
            # jsonb has a function of its own on PostgreSQL; SQLite knows only this one.
            array_length = func.jsonb_array_length if self._dialect == "postgresql" else func.json_array_length
            statement = statement.where(array_length(AgentMessage.attachments) > 0)
        if query.media_group_id is not None:
            statement = statement.where(AgentMessage.media_group_id == query.media_group_id)
        if query.after is not None:
            date, message_id = query.after
            statement = statement.where(
                or_(AgentMessage.date > date, and_(AgentMessage.date == date, AgentMessage.message_id > message_id))
            )
        statement = statement.order_by(AgentMessage.date.asc(), AgentMessage.message_id.asc()).limit(query.limit)
        rows = (await self.session.execute(statement)).scalars().all()
        return [self._record(row) for row in rows]

    @property
    def _dialect(self) -> str:
        return self.session.get_bind().dialect.name

    @staticmethod
    def _record(row: AgentMessage) -> AgentMessageRecord:
        return AgentMessageRecord(
            chat_id=row.chat_id,
            message_id=row.message_id,
            date=row.date,
            edited_at=row.edited_at,
            thread_id=row.thread_id,
            author_type=row.author_type,
            user_id=row.user_id,
            username=row.username,
            full_name=row.full_name,
            sender_chat_id=row.sender_chat_id,
            text=row.text,
            reply_to_message_id=row.reply_to_message_id,
            media_group_id=row.media_group_id,
            attachments=list(row.attachments or []),
        )
