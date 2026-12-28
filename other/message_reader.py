"""Reading one message of a group through the bot's MTProto session, as a record of the archive.

Bots cannot list the history of a chat, but they can read a message of a supergroup
by its id, however old it is. That is how a message an agent asks for by id is read
when the archive does not hold it yet (``GET /agent/v1/history/{message_id}``), and
how the one-off backfill enumerates a group. The session is the one ``other.pyro_tools``
starts with the bot token; nothing here connects on its own.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from loguru import logger
from pyrogram.enums import MessageEntityType
from pyrogram.errors import FloodWait

from db.repositories import AUTHOR_ANONYMOUS, AUTHOR_BOT, AUTHOR_CHANNEL, AUTHOR_USER, AgentMessageRecord
from other.bot_marker import strip_marker
from other.pyro_tools import get_pyro_app

#: How long a single read may take before it is given up.
READ_TIMEOUT_SECONDS = 30
#: Telegram counts entity offsets and lengths in UTF-16 code units.
_UTF16 = "utf-16-le"


class ReaderUnavailable(Exception):
    """The MTProto session of the bot is not running: pyrogram is off or has not started."""


class TelegramFloodWait(Exception):
    """Telegram asked to wait before the next read; ``retry_after`` is in seconds."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"flood wait {retry_after}")
        self.retry_after = retry_after


@dataclass(frozen=True)
class FetchedMessage:
    """A message read through the session: what goes to the archive, and what only the caller gets."""

    record: AgentMessageRecord
    #: The urls hidden behind words; the archive keeps plain text and loses them.
    links: list[dict[str, str]]


#: What the agent API calls to read a message the archive lacks: ``(chat_id, message_id)``.
MessageReader = Callable[[int, int], Awaitable[FetchedMessage | None]]


def is_running(client: Any) -> bool:
    """Whether the session of the client is up: Pyrogram keeps it in ``client.session`` only while started."""
    return getattr(client, "session", None) is not None


def exists(message: Any) -> bool:
    """A message that is there; a deleted id comes back without a date."""
    return getattr(message, "date", None) is not None


def is_readable(message: Any) -> bool:
    """Whether there is a message to give out: it exists and is not a service event."""
    return exists(message) and getattr(message, "service", None) is None


def time_from_mtproto(value: datetime) -> datetime:
    """A Telegram time in UTC. Pyrogram hands out naive timestamps in the local time of the
    machine (UTC in a container, something else on a laptop): a naive value is local time."""
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def author_type_from_mtproto(message: Any) -> str:
    """Who speaks: a member, the bot, a channel, or an anonymous administrator."""
    sender = getattr(message, "sender_chat", None)
    if sender is not None:
        return AUTHOR_CHANNEL if getattr(sender, "type", None) == "channel" else AUTHOR_ANONYMOUS
    user = getattr(message, "from_user", None)
    return AUTHOR_BOT if user is not None and getattr(user, "is_bot", False) else AUTHOR_USER


def _full_name(user: Any) -> str | None:
    if user is None:
        return None
    parts = [getattr(user, "first_name", None), getattr(user, "last_name", None)]
    return " ".join(part for part in parts if part) or None


def _attachment(kind: str, file: Any, *, name: str | None = None, mime_type: str | None = None) -> dict[str, Any]:
    return {
        "type": kind,
        "file_id": getattr(file, "file_id", None),
        "file_unique_id": getattr(file, "file_unique_id", None),
        "name": name,
        "mime_type": mime_type,
        "size": getattr(file, "file_size", None),
    }


def attachments_from_mtproto(message: Any) -> list[dict[str, Any]]:
    """Metadata of the files of a message, in the shape of the archive; a photo as its largest size."""
    out: list[dict[str, Any]] = []
    photo = getattr(message, "photo", None) or []
    if photo:
        out.append(_attachment("photo", photo[-1]))
    document = getattr(message, "document", None)
    if document is not None:
        out.append(
            _attachment(
                "document",
                document,
                name=getattr(document, "file_name", None),
                mime_type=getattr(document, "mime_type", None),
            )
        )
    for kind in ("video", "animation", "audio"):
        file = getattr(message, kind, None)
        if file is not None:
            out.append(
                _attachment(
                    kind, file, name=getattr(file, "file_name", None), mime_type=getattr(file, "mime_type", None)
                )
            )
    voice = getattr(message, "voice", None)
    if voice is not None:
        out.append(_attachment("voice", voice, mime_type=getattr(voice, "mime_type", None)))
    video_note = getattr(message, "video_note", None)
    if video_note is not None:
        out.append(_attachment("video_note", video_note))
    sticker = getattr(message, "sticker", None)
    if sticker is not None:
        out.append(_attachment("sticker", sticker))
    return out


def record_from_mtproto(message: Any, chat_id: int) -> AgentMessageRecord:
    """The archive record of a message read through MTProto.

    The topic of a forum message is not exposed by this Pyrogram version, so
    ``thread_id`` stays empty for such a record.
    """
    user = getattr(message, "from_user", None)
    sender = getattr(message, "sender_chat", None)
    edit_date = getattr(message, "edit_date", None)
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    return AgentMessageRecord(
        chat_id=chat_id,
        message_id=message.id,
        date=time_from_mtproto(message.date),
        edited_at=time_from_mtproto(edit_date) if edit_date is not None else None,
        thread_id=None,
        author_type=author_type_from_mtproto(message),
        user_id=getattr(user, "id", None),
        username=getattr(user, "username", None),
        full_name=_full_name(user),
        sender_chat_id=getattr(sender, "id", None),
        text=strip_marker(text) or "",
        reply_to_message_id=getattr(message, "reply_to_message_id", None),
        media_group_id=getattr(message, "media_group_id", None),
        attachments=attachments_from_mtproto(message),
    )


def _part(text: str, offset: int, length: int) -> str:
    """The part of ``text`` the entity points at, by the units Telegram counts in."""
    raw = text.encode(_UTF16)
    return raw[2 * offset : 2 * (offset + length)].decode(_UTF16, errors="replace")


def links_from_mtproto(message: Any) -> list[dict[str, str]]:
    """The urls hidden behind words: the ``text_link`` entities of the text and of the caption.
    The archive keeps plain text: a visible url survives there, a link behind a word
    does not. An old message is often read for the sake of such links, so they travel
    with the record.
    """
    links: list[dict[str, str]] = []
    pairs = (
        (getattr(message, "text", None), getattr(message, "entities", None)),
        (getattr(message, "caption", None), getattr(message, "caption_entities", None)),
    )
    for text, entities in pairs:
        if not text:
            continue
        for entity in entities or []:
            url = getattr(entity, "url", None)
            if getattr(entity, "type", None) != MessageEntityType.TEXT_LINK or not url:
                continue
            links.append({"text": _part(text, getattr(entity, "offset", 0), getattr(entity, "length", 0)), "url": url})
    return links


async def read_message(client: Any, chat_id: int, message_id: int) -> FetchedMessage | None:
    """The message of the chat at ``message_id``, or ``None`` when there is nothing to give out.

    A deleted id, an id that never existed and a service message all come back as
    ``None``: the caller gets the same answer for all of them. A session that is not
    up and a flood wait of Telegram are reported as their own errors.
    """
    if not is_running(client):
        raise ReaderUnavailable("the MTProto session of the bot is not running")
    try:
        async with asyncio.timeout(READ_TIMEOUT_SECONDS):
            message = await client.get_messages(chat_id, message_ids=message_id)
    except FloodWait as exc:
        logger.warning("agent message read: Telegram flood wait of {} seconds, chat={}", exc.value, chat_id)
        raise TelegramFloodWait(int(exc.value)) from exc
    if isinstance(message, list):  # a build that answers one id with a list
        message = message[0] if message else None
    if message is None or not is_readable(message):
        return None
    return FetchedMessage(record=record_from_mtproto(message, chat_id), links=links_from_mtproto(message))


async def session_reader(chat_id: int, message_id: int) -> FetchedMessage | None:
    """The reader over the bot's own session, as the agent API uses it.

    The client is taken here, on the first read, and not at import: a session that
    has not started is then reported instead of assumed.
    """
    return await read_message(get_pyro_app(), chat_id, message_id)
