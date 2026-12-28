"""The archive of the agent groups: what is stored and how it is read back.

Contract: ``docs/contracts/skynet-agent-api.md`` (stage 2). One record per message of
a group served by an agent: what the members send, the edits, and the dialogue
messages the bot itself publishes there. The archive does not depend on Harness
being up and never blocks the bot: a failed write is logged without the text. The
chats to archive are the groups of the agents in force (``services/agent_registry.py``).
"""

import asyncio
import base64
import binascii
import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from aiogram.types import Message
from loguru import logger

from db.repositories import (
    AUTHOR_ANONYMOUS,
    AUTHOR_BOT,
    AUTHOR_CHANNEL,
    AUTHOR_USER,
    AgentMessageQuery,
    AgentMessageRecord,
)
from other.bot_marker import strip_marker

#: How long a single archive write may take before it is given up.
WRITE_TIMEOUT_SECONDS = 10
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500
UTC = timezone.utc

_TAG = re.compile(r"<[^>]+>")
_LINE_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_DAY = "%Y-%m-%d"
_SECOND = "%Y-%m-%dT%H:%M:%S"
_KEEP: Any = object()


class HistoryQueryError(ValueError):
    """A history request with a bad parameter."""


@dataclass(frozen=True)
class HistoryFilter:
    """The filters of a history request; ``None`` means no limit on that side."""

    # Inclusive.
    date_from: datetime | None
    # Exclusive.
    date_to: datetime | None
    user_id: int | None
    files_only: bool
    media_group_id: str | None


@dataclass(frozen=True)
class HistoryPage:
    messages: list[AgentMessageRecord]
    # ``None`` when the page is the last one.
    next_cursor: str | None


def utc(value: datetime) -> datetime:
    """A Telegram time in UTC; a naive value (as SQLite returns it) is taken as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def visible_text(html_text: str) -> str:
    """What a reader sees in the HTML we send: line breaks back, tags dropped, entities decoded."""
    return html.unescape(_TAG.sub("", _LINE_BREAK.sub("\n", html_text)))


def author_type_of(message: Message) -> str:
    """Who speaks: a member, the bot, a channel, or an anonymous administrator."""
    sender = message.sender_chat
    if sender is not None:
        return AUTHOR_CHANNEL if sender.type == "channel" else AUTHOR_ANONYMOUS
    user = message.from_user
    return AUTHOR_BOT if user is not None and user.is_bot else AUTHOR_USER


def _attachment(
    kind: str, file: Any, *, name: str | None = None, mime_type: str | None = None, size: int | None = None
):
    return {
        "type": kind,
        "file_id": file.file_id,
        "file_unique_id": file.file_unique_id,
        "name": name,
        "mime_type": mime_type,
        "size": size,
    }


def attachments_of(message: Message) -> list[dict[str, Any]]:
    """Metadata of the files of a message; a photo stands as its largest size."""
    out: list[dict[str, Any]] = []
    if message.photo:
        largest = message.photo[-1]
        out.append(_attachment("photo", largest, size=largest.file_size))
    document = message.document
    if document is not None:
        out.append(
            _attachment(
                "document", document, name=document.file_name, mime_type=document.mime_type, size=document.file_size
            )
        )
    for kind, file in (("video", message.video), ("animation", message.animation), ("audio", message.audio)):
        if file is not None:
            out.append(_attachment(kind, file, name=file.file_name, mime_type=file.mime_type, size=file.file_size))
    if message.voice is not None:
        out.append(_attachment("voice", message.voice, mime_type=message.voice.mime_type, size=message.voice.file_size))
    if message.video_note is not None:
        out.append(_attachment("video_note", message.video_note, size=message.video_note.file_size))
    if message.sticker is not None:
        out.append(_attachment("sticker", message.sticker))
    return out


def edit_time_of(message: Message) -> datetime | None:
    """When the message was last edited, UTC. aiogram keeps ``edit_date`` as a Unix time."""
    value = message.edit_date
    if value is None:
        return None
    if isinstance(value, datetime):
        return utc(value)
    return datetime.fromtimestamp(int(value), tz=UTC)


def record_of(message: Message, **overrides: Any) -> AgentMessageRecord:
    """The archive record of a message; ``text``, ``reply_to_message_id`` and ``thread_id``
    may be given explicitly for a message the bot has just published."""
    user = message.from_user
    sender = message.sender_chat
    reply = message.reply_to_message
    text = overrides.get("text", _KEEP)
    reply_to = overrides.get("reply_to_message_id", _KEEP)
    thread_id = overrides.get("thread_id", _KEEP)
    return AgentMessageRecord(
        chat_id=message.chat.id,
        message_id=message.message_id,
        date=utc(message.date),
        edited_at=edit_time_of(message),
        thread_id=message.message_thread_id if thread_id is _KEEP else thread_id,
        author_type=author_type_of(message),
        user_id=user.id if user is not None else None,
        username=user.username if user is not None else None,
        full_name=user.full_name if user is not None else None,
        sender_chat_id=sender.id if sender is not None else None,
        text=(strip_marker(message.text or message.caption or "") or "") if text is _KEEP else text,
        reply_to_message_id=(reply.message_id if reply is not None else None) if reply_to is _KEEP else reply_to,
        media_group_id=message.media_group_id,
        attachments=attachments_of(message),
    )


def _day(value: str) -> date:
    try:
        return datetime.strptime(value, _DAY).date()
    except ValueError:
        raise HistoryQueryError(f"{value!r} is not a YYYY-MM-DD day") from None


def _optional_int(params: Mapping[str, str], name: str) -> int | None:
    value = params.get(name)
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        raise HistoryQueryError(f"{name} must be an integer") from None


def _flag(value: str | None) -> bool:
    if value in (None, "", "false", "0"):
        return False
    if value in ("true", "1"):
        return True
    raise HistoryQueryError(f"{value!r} is not a boolean")


def parse_history_filter(params: Mapping[str, str]) -> HistoryFilter:
    """The filters of a history request. Days are UTC; ``date`` excludes ``from`` and ``to``."""
    date_from: datetime | None = None
    date_to: datetime | None = None
    if params.get("date"):
        if params.get("from") or params.get("to"):
            raise HistoryQueryError("date is not compatible with from and to")
        day = _day(params["date"])
        date_from = datetime(day.year, day.month, day.day, tzinfo=UTC)
        date_to = date_from + timedelta(days=1)
    else:
        if params.get("from"):
            day = _day(params["from"])
            date_from = datetime(day.year, day.month, day.day, tzinfo=UTC)
        if params.get("to"):
            day = _day(params["to"])
            date_to = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return HistoryFilter(
        date_from=date_from,
        date_to=date_to,
        user_id=_optional_int(params, "user_id"),
        files_only=_flag(params.get("files_only")),
        media_group_id=params.get("media_group_id") or None,
    )


def parse_page_size(params: Mapping[str, str]) -> int:
    value = params.get("limit", str(DEFAULT_PAGE_SIZE))
    try:
        size = int(value)
    except ValueError:
        raise HistoryQueryError("limit must be an integer") from None
    if not 1 <= size <= MAX_PAGE_SIZE:
        raise HistoryQueryError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    return size


def encode_cursor(position: tuple[datetime, int]) -> str:
    """An opaque cursor: where the next page starts."""
    moment, message_id = position
    payload = json.dumps({"d": utc(moment).strftime(_SECOND), "m": message_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, int]:
    try:
        payload = json.loads(base64.urlsafe_b64decode((value + "=" * (-len(value) % 4)).encode()))
        return datetime.strptime(payload["d"], _SECOND).replace(tzinfo=UTC), int(payload["m"])
    except (ValueError, TypeError, KeyError, binascii.Error):
        raise HistoryQueryError("unknown cursor") from None


def to_api(record: AgentMessageRecord) -> dict[str, Any]:
    """A record as the history endpoint returns it."""
    author: dict[str, Any] = {
        "user_id": record.user_id,
        "username": record.username,
        "full_name": record.full_name,
    }
    if record.sender_chat_id is not None:
        author["sender_chat_id"] = record.sender_chat_id
    return {
        "message_id": record.message_id,
        "date": _iso(record.date),
        "edited_at": _iso(record.edited_at) if record.edited_at is not None else None,
        "thread_id": record.thread_id,
        "author": author,
        "text": record.text,
        "reply_to_message_id": record.reply_to_message_id,
        "media_group_id": record.media_group_id,
        "attachments": list(record.attachments or []),
    }


class AgentHistoryService:
    """Writes the archive and reads pages out of it. Which chats are archived follows the agents in force."""

    def __init__(self, repository: Any, registry: Any = None) -> None:
        self.repository = repository
        #: ``services.agent_registry.AgentRegistry``; without one no chat is archived.
        self.registry = registry

    def archived_chats(self) -> frozenset[int]:
        """The groups served by agents: one archive per chat, however many agents it has."""
        return self.registry.archived_chats() if self.registry is not None else frozenset()

    def is_archived(self, chat_id: int) -> bool:
        return chat_id in self.archived_chats()

    async def archive_incoming(self, message: Message) -> None:
        """Keep what a group received. Never raises: the archive is a by-stander."""
        if not self.is_archived(message.chat.id):
            return
        try:
            await self.store(record_of(message))
        except Exception as exc:
            logger.warning("agent archive skipped a message: chat={} error={}", message.chat.id, type(exc).__name__)

    async def archive_outgoing(self, message: Message, **overrides: Any) -> None:
        """Keep a dialogue message the bot has just published in a group; never raises."""
        if not self.is_archived(message.chat.id):
            return
        try:
            await self.store(record_of(message, **overrides))
        except Exception as exc:
            logger.warning("agent archive skipped a bot message: chat={} error={}", message.chat.id, type(exc).__name__)

    async def find_message(self, chat_id: int, message_id: int) -> AgentMessageRecord | None:
        """One message of the chat by its id; ``None`` when the archive does not hold it."""
        return await self.repository.find_message(chat_id, message_id)

    async def store(self, record: AgentMessageRecord) -> None:
        """Keep a message; never raises. A write that fails is logged without the text."""
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                await self.repository.upsert(record)
        except Exception as exc:
            # The text of the message stays out of the log on purpose.
            logger.warning(
                "agent archive write failed: chat={} message={} error={}",
                record.chat_id,
                record.message_id,
                type(exc).__name__,
            )

    async def page(self, chat_id: int, history_filter: HistoryFilter, cursor: str | None, size: int) -> HistoryPage:
        """One page of the chat's history, oldest first, with the cursor of the next page."""
        after = decode_cursor(cursor) if cursor else None
        records = await self.repository.list_messages(
            chat_id,
            AgentMessageQuery(
                date_from=history_filter.date_from,
                date_to=history_filter.date_to,
                user_id=history_filter.user_id,
                files_only=history_filter.files_only,
                media_group_id=history_filter.media_group_id,
                after=after,
                limit=size + 1,
            ),
        )
        next_cursor = None
        if len(records) > size:
            last = records[size - 1]
            next_cursor = encode_cursor((last.date, last.message_id))
            records = records[:size]
        return HistoryPage(records, next_cursor)
