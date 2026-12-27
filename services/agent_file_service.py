"""Files of the agents' groups: registering and giving them out.

Contract: ``docs/contracts/skynet-agent-api.md`` (stage 3). Bytes never travel in
JSON and are never kept: a file is streamed through Skynet and cut at the size
limit. What gives a file to a chat is the archive: the ``(chat_id, file_id)`` pair,
or the ``file_unique_id`` of the file once Telegram names it for an id the archive
does not know, so a file of another chat and an unknown file are refused the same way.
"""

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import aiofiles
import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import File, Message
from loguru import logger

from services.agent_history_service import WRITE_TIMEOUT_SECONDS, attachments_of, record_of

#: Size limit of a file in both directions: 10 MiB.
FILE_LIMIT_BYTES = 10 * 1024 * 1024
FILE_CHUNK_BYTES = 65536
FILE_DOWNLOAD_TIMEOUT_SECONDS = 30


class AgentFileError(Exception):
    """A file request refused. ``status`` and ``code`` are what the contract promises."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


#: The chat never had such a file.
FILE_FORBIDDEN = AgentFileError(403, "file_forbidden")
#: More bytes than the limit allows.
FILE_TOO_LARGE = AgentFileError(413, "file_too_large")
#: Registered in the archive, but Telegram no longer gives it out.
FILE_UNAVAILABLE = AgentFileError(404, "file_unavailable")


@dataclass(frozen=True)
class AgentFile:
    """The bytes of a file as given out, with what the archive knows about them."""

    content: bytes
    mime_type: str | None
    name: str | None


def file_name_of(filename: str | None) -> str:
    """The name a file is sent under: the base name of what Harness gave, never a path.

    Multipart encodes unusual names with ``filename*``, which may reach us still
    percent-encoded; those are decoded first.
    """
    name = unquote(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name or "file"


def _too_large(size: int | None) -> bool:
    return size is not None and size > FILE_LIMIT_BYTES


def _carried(carrier: Any, field: str, value: str) -> dict[str, Any] | None:
    """The attachment of the archived message where ``field`` is ``value``; ``None`` without one."""
    if carrier is None:
        return None
    return next((item for item in carrier.attachments if item.get(field) == value), None)


class AgentFileService:
    """The archive side of the files: what may be fetched, and what has to be registered first."""

    def __init__(self, bot: Bot, history: Any) -> None:
        self.bot = bot
        self.history = history

    @property
    def repository(self) -> Any:
        return self.history.repository

    async def register_replied(self, message: Message) -> None:
        """Register a replied message that carries a file and may predate the archive.

        The file is registered under its own message, date and author, as Telegram
        describes it in the reply. Nothing already archived is replaced and no file
        id is ever invented. A failure is logged and never stops the task.
        """
        reply = message.reply_to_message
        if reply is None or reply.chat.id != message.chat.id or not self.history.is_archived(reply.chat.id):
            return
        if not attachments_of(reply):
            return
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                stored = await self.repository.insert_if_absent(record_of(reply))
            if stored:
                logger.info(
                    "agent archive: a replied message with a file is registered: chat={} message={}",
                    reply.chat.id,
                    reply.message_id,
                )
        except Exception as exc:
            logger.warning(
                "agent archive: a replied message is not registered: chat={} message={} error={}",
                reply.chat.id,
                reply.message_id,
                type(exc).__name__,
            )

    async def open_file(self, chat_id: int, file_id: str) -> AgentFile:
        """The bytes of a file of the chat, streamed through and cut at the limit.

        The archive gives the file to the chat. Its ``file_id`` is tried first; an id
        the archive does not know is served only when Telegram says it is a file the
        chat had (the same ``file_unique_id``): a reply or an edit brings a photo
        under another id. Anything else is refused, and an id Telegram does not know
        is refused the same way.
        """
        attachment = _carried(await self.repository.find_file(chat_id, file_id), "file_id", file_id)
        file: File | None = None
        if attachment is None:
            try:
                file = await self.bot.get_file(file_id)
            except TelegramAPIError as exc:
                logger.info("agent file is unknown to Telegram: chat={} error={}", chat_id, type(exc).__name__)
                raise FILE_FORBIDDEN from exc
            carrier = await self.repository.find_file_by_unique_id(chat_id, file.file_unique_id)
            attachment = _carried(carrier, "file_unique_id", file.file_unique_id)
            if attachment is None:
                raise FILE_FORBIDDEN
        elif _too_large(attachment.get("size")):
            raise FILE_TOO_LARGE
        if file is None:
            try:
                file = await self.bot.get_file(file_id)
            except TelegramAPIError as exc:
                logger.warning("agent file is unavailable in Telegram: chat={} error={}", chat_id, type(exc).__name__)
                raise FILE_UNAVAILABLE from exc
        if _too_large(file.file_size):
            raise FILE_TOO_LARGE
        if not file.file_path:
            raise FILE_UNAVAILABLE

        content = bytearray()
        stream = self._stream(file.file_path)
        try:
            async for chunk in stream:
                content.extend(chunk)
                if len(content) > FILE_LIMIT_BYTES:
                    raise FILE_TOO_LARGE  # the stream is closed right here, nothing more is read
        except aiohttp.ClientError as exc:
            logger.warning("agent file download failed: chat={} error={}", chat_id, type(exc).__name__)
            raise FILE_UNAVAILABLE from exc
        finally:
            await stream.aclose()
        return AgentFile(bytes(content), attachment.get("mime_type") or None, attachment.get("name") or None)

    async def _stream(self, file_path: str):
        """The bytes of a Telegram file, chunk by chunk."""
        session = self.bot.session
        if session.api.is_local:
            # A self-hosted Bot API server keeps the files on the local disk.
            async with aiofiles.open(session.api.wrap_local_file.to_local(file_path), "rb") as handle:
                while chunk := await handle.read(FILE_CHUNK_BYTES):
                    yield chunk
            return
        stream = session.stream_content(
            url=session.api.file_url(self.bot.token, file_path),
            timeout=FILE_DOWNLOAD_TIMEOUT_SECONDS,
            chunk_size=FILE_CHUNK_BYTES,
            raise_for_status=True,
        )
        try:
            async for chunk in stream:
                yield chunk
        finally:
            await stream.aclose()
