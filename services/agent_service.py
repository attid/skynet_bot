"""External agents (Harness): handing over tasks and publishing their texts and files.

Contract: ``docs/contracts/skynet-agent-api.md``. Skynet is a thin client here. It hands
a task to Harness and waits only for the acceptance; the result arrives later as a
publication on the inbound server. Skynet keeps no task registry: Harness repeats the
chat, topic and replied message of the task in every publication, and a delivery is
deduplicated by ``(agent, message_id)`` in Redis for a day.

A message an agent asks for by its id is first looked up in the archive of the groups;
what the archive does not hold is read through the bot's MTProto session
(``other.message_reader.py``), a few times an hour per agent, and kept from then on.
"""

import asyncio
import html
import json
import math
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

import aiohttp
from aiohttp import web
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import BufferedInputFile, InputRichMessage, Message, ReplyParameters
from loguru import logger

from other.bot_marker import CAPTION_LIMIT, caption_html, marker_html, signature_html, signature_text
from other.config_reader import config
from other.constants import Agent
from other.message_reader import MessageReader, ReaderUnavailable, TelegramFloodWait
from other.talk_context import TalkContext
from services.agent_file_service import FILE_LIMIT_BYTES, AgentFileError, AgentFileService, file_name_of
from services.agent_history_service import (
    AgentHistoryService,
    HistoryQueryError,
    attachments_of,
    parse_history_filter,
    parse_page_size,
    to_api,
    visible_text,
)

#: How long Skynet waits for Harness to accept a task.
ACCEPT_TIMEOUT_SECONDS = 15
#: How long a delivered ``message_id`` is remembered to drop repeats.
DEDUPE_TTL_SECONDS = 24 * 60 * 60
#: Raw text limit, markup included. Telegram allows 16384 characters after parsing.
TEXT_LIMIT = 16000
PATH_PUBLISH = "/agent/v1/messages"
PATH_CHATS = "/agent/v1/chats"
PATH_HISTORY = "/agent/v1/history"
PATH_MESSAGE = "/agent/v1/history/{message_id}"
PATH_FILES = "/agent/v1/files/{file_id}"
#: How many messages one agent may have read from Telegram per window; the archive is asked first.
FETCH_LIMIT_PER_HOUR = 10
FETCH_WINDOW_SECONDS = 60 * 60
#: How long the first element of an album keeps its task to itself.
ALBUM_TTL_SECONDS = 600
#: What a file may be sent as; anything that is not a photo goes as a document.
FILE_KINDS = ("document", "photo")
#: Room for the metadata part and the multipart framing around a maximal file.
UPLOAD_OVERHEAD_BYTES = 64 * 1024

_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INT = re.compile(r"-?\d+")
_TAG = re.compile(r"<[^>]+>")
#: What Telegram says when it cannot parse the markup we sent.
_MARKUP_ERROR_HINTS = ("entit", "parse", "tag", "reserved", "unsupported")


class _Invalid(Exception):
    """A request field of the wrong type or value; the message names the field."""

    def __init__(self, details: str) -> None:
        super().__init__(details)
        self.details = details


@dataclass(frozen=True)
class _Upload:
    """What came in the file part of a multipart publication."""

    content: bytes
    filename: str | None
    content_type: str | None


@dataclass(frozen=True)
class _Target:
    """Where a publication goes: the chat, the topic, the message it answers."""

    chat_id: int
    thread_id: int | None
    reply_to_message_id: int | None


def _error(status: int, code: str, details: str | None = None, extra: dict[str, Any] | None = None) -> web.Response:
    """An error in the JSON of the contract; ``details`` names the field when there is one,
    ``extra`` carries what the code promises besides it (``retry_after``)."""
    if code == "duplicate":
        return web.json_response({"ok": False, "duplicate": True}, status=status)
    body: dict[str, Any] = {"ok": False, "error": code}
    if details:
        body["details"] = details
    body.update(extra or {})
    return web.json_response(body, status=status)


@web.middleware
async def _json_errors(request: web.Request, handler: Any) -> web.StreamResponse:
    """Whatever a handler does not name itself is still answered in JSON, never as a bare 500.

    A storage that is gone must not turn into ``text/plain``: the caller gets the
    ``internal_error`` of the contract and can tell it from its own mistakes.
    """
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as exc:
        # The database error itself is safe to log; a wrapper could carry row values.
        reason = getattr(exc, "orig", None) or exc
        logger.error(
            "agent API failed: {} {} -> {}: {}", request.method, request.path, type(exc).__name__, str(reason)[:200]
        )
        return _error(500, "internal_error")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if _is_int(value):
        return value
    raise _Invalid(f"{name} must be an integer")


def _optional_id(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _ID_PATTERN.fullmatch(value):
        return value
    raise _Invalid(f"{name} must be 1-64 characters: letters, digits, underscore or dash")


def _required_id(value: Any, name: str) -> str:
    found = _optional_id(value, name)
    if found is None:
        raise _Invalid(f"{name} is required")
    return found


def _query_int(value: Any, name: str) -> int:
    if isinstance(value, str) and _INT.fullmatch(value):
        return int(value)
    raise _Invalid(f"{name} must be an integer")


def _author(message: Message) -> dict[str, Any]:
    """Who wrote the message; a channel or anonymous sender carries no user id."""
    user = message.from_user
    sender_chat = message.sender_chat
    if user is None:
        return {
            "user_id": None,
            "username": None,
            "full_name": None,
            "sender_chat_id": sender_chat.id if sender_chat is not None else None,
        }
    return {"user_id": user.id, "username": user.username, "full_name": user.full_name}


def _is_markup_error(exc: TelegramBadRequest) -> bool:
    """Whether Telegram rejected the markup rather than the chat or the addressee."""
    message = (exc.message or "").lower()
    return any(hint in message for hint in _MARKUP_ERROR_HINTS)


def _message_response(chat_id: int, record: Any, links: list[dict[str, str]]) -> web.Response:
    """The answer to a message read by its id: the record as the history gives it, and the
    urls hidden behind words, which the archive does not keep."""
    return web.json_response({"chat_id": chat_id, "message": to_api(record), "links": links})


class AgentService:
    """Tasks to Harness and publications from Harness."""

    def __init__(
        self,
        bot: Bot,
        redis: Any,
        db_service: Any,
        history: AgentHistoryService | None = None,
        files: AgentFileService | None = None,
        reader: MessageReader | None = None,
        registry: Any = None,
    ) -> None:
        self.bot = bot
        self.redis = redis
        self.db_service = db_service
        #: The archive of the agent groups; its publications are kept there.
        self.history = history
        #: The archive side of the files: what a task replies to, what may be fetched.
        self.files = files
        #: Reads a message the archive does not hold, through the bot's MTProto session.
        self.reader = reader
        #: The agents in force (``services.agent_registry.AgentRegistry``); without one nobody is served.
        self.registry = registry
        #: Telegram reads per agent inside ``fetch_window`` seconds; in memory only, so a
        #: restart clears them. Tests shorten both.
        self.fetch_limit = FETCH_LIMIT_PER_HOUR
        self.fetch_window = FETCH_WINDOW_SECONDS
        self._fetches: dict[str, deque[float]] = {}
        #: Seconds to wait for Harness to accept a task; tests shorten it.
        self.accept_timeout = ACCEPT_TIMEOUT_SECONDS
        self._runner: web.AppRunner | None = None

    @property
    def token(self) -> str | None:
        """The shared Bearer token; without it nothing is sent and the API stays closed."""
        secret = config.agents_auth_token
        return secret.get_secret_value() if secret else None

    # === Skynet -> Harness: a task ===

    @staticmethod
    def build_task(agent: Agent, message: Message, text: str, context: TalkContext | None) -> dict[str, Any]:
        """The task body of the contract: who wrote what and where, plus the reply context.

        The files of the message and the files of the replied message travel apart,
        as metadata only: the bytes are fetched through the file endpoint.
        """
        reply = message.reply_to_message
        return {
            "request_id": uuid.uuid4().hex,
            "agent": agent.owner,
            "chat_id": message.chat.id,
            "thread_id": message.message_thread_id,
            "reply_to_message_id": message.message_id,
            "author": _author(message),
            "text": text,
            "media_group_id": message.media_group_id,
            "attachments": attachments_of(message),
            "context": {
                "quote": context.quote if context is not None else None,
                "reply_message_id": context.reply_message_id if context is not None else None,
                "reply_text": context.reply_text if context is not None else None,
                "reply_author": context.reply_author if context is not None else None,
                "media_group_id": reply.media_group_id if reply is not None else None,
                "attachments": attachments_of(reply) if reply is not None else [],
            },
        }

    async def admit_task(self, message: Message, agent: Agent) -> bool:
        """What must hold before a task goes to Harness; ``False`` when there is no task.

        An album is handed over once, by its first element addressed to the agent;
        the other elements only reach the archive. A reply to a file that predates
        the archive registers that file first, so that Harness can fetch it.
        """
        media_group_id = message.media_group_id
        if media_group_id and not await self._reserve_album(message.chat.id, agent.owner, media_group_id):
            logger.info(
                "agent task skipped: another element of album {} already went to {}",
                media_group_id,
                agent.owner,
            )
            return False
        if self.files is not None:
            await self.files.register_replied(message)
        return True

    async def _reserve_album(self, chat_id: int, owner: str, media_group_id: str) -> bool:
        try:
            reserved = await self.redis.set(
                f"agent_album:{chat_id}:{owner}:{media_group_id}", "1", nx=True, ex=ALBUM_TTL_SECONDS
            )
        except Exception as exc:
            # Without the key nothing can tell the elements apart: the task goes out rather than get lost.
            logger.warning("agent album key not reserved: chat={} error={}", chat_id, type(exc).__name__)
            return True
        return bool(reserved)

    async def send_task(self, agent: Agent, message: Message, text: str, context: TalkContext | None = None) -> bool:
        """Hand the task to Harness. ``True`` once it is accepted; the result comes later."""
        payload = self.build_task(agent, message, text, context)
        token = self.token
        if token is None:
            logger.warning("agent task not sent, AGENTS_AUTH_TOKEN is not set: agent={}", agent.owner)
            return False
        url = agent.url.rstrip("/") + "/v1/messages"
        try:
            timeout = aiohttp.ClientTimeout(total=self.accept_timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload, headers={"Authorization": f"Bearer {token}"}) as response:
                    status = response.status
                    body = (await response.text())[:200]
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning(
                "agent task not accepted: agent={} request_id={} error={}",
                agent.owner,
                payload["request_id"],
                exc,
            )
            return False
        if not 200 <= status < 300:
            logger.warning(
                "agent task rejected: agent={} request_id={} status={} body={!r}",
                agent.owner,
                payload["request_id"],
                status,
                body,
            )
            return False
        logger.info("agent task accepted: agent={} request_id={}", agent.owner, payload["request_id"])
        return True

    # === Inbound server ===

    def build_app(self) -> web.Application:
        """The aiohttp application of the agent API."""
        app = web.Application(client_max_size=FILE_LIMIT_BYTES + UPLOAD_OVERHEAD_BYTES, middlewares=[_json_errors])
        app.add_routes(
            [
                web.post(PATH_PUBLISH, self.handle_publish),
                web.get(PATH_CHATS, self.handle_chats),
                web.get(PATH_HISTORY, self.handle_history),
                web.get(PATH_MESSAGE, self.handle_message),
                web.get(PATH_FILES, self.handle_file),
            ]
        )
        return app

    async def start_server(self, port: int) -> bool:
        """Start the inbound server. ``False`` when no token is configured."""
        if self.token is None:
            logger.warning("Agent API is not opened: AGENTS_AUTH_TOKEN is not set")
            return False
        self._runner = web.AppRunner(self.build_app())
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", port).start()
        logger.info(f"Agent API server started on port {port}")
        return True

    async def stop_server(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            logger.info("Agent API server stopped")

    def _check_token(self, request: web.Request) -> bool:
        token = self.token
        return bool(token) and request.headers.get("Authorization") == f"Bearer {token}"

    def _agent(self, name: Any) -> Agent | None:
        """The agent the request names, among those in force."""
        return self.registry.by_owner(name) if self.registry is not None else None

    async def handle_chats(self, request: web.Request) -> web.Response:
        """``GET /agent/v1/chats``: the groups the agent works with and the channels it may post to."""
        if not self._check_token(request):
            return _error(401, "unauthorized")
        agent = self._agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        chats = [
            {"chat_id": chat_id, "title": await self._stored_title(chat_id), "kind": "group"}
            for chat_id in agent.chat_ids
        ]
        channels = [
            {"chat_id": chat_id, "title": await self._stored_title(chat_id), "kind": "channel"}
            for chat_id in agent.channel_ids
        ]
        return web.json_response({"chats": chats + channels})

    async def _stored_title(self, chat_id: int) -> str | None:
        """The title the bot has stored; Telegram is not asked for it."""
        try:
            chat = await self.db_service.get_chat_by_id(chat_id) if self.db_service is not None else None
        except Exception as exc:
            logger.warning("agent chats: stored title of {} is unavailable: {}", chat_id, exc)
            return None
        if chat is None:
            return None
        return chat.title or chat.username or None

    async def handle_history(self, request: web.Request) -> web.Response:
        """``GET /agent/v1/history``: one page of a group's archive, oldest first.

        The rights are checked before anything is read: the token, the agent, then
        the chat of the request; only after that the filters are parsed.
        """
        if not self._check_token(request):
            return _error(401, "unauthorized")
        agent = self._agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        try:
            chat_id = _query_int(request.query.get("chat_id"), "chat_id")
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        if chat_id not in agent.chat_ids:
            return _error(403, "chat_forbidden")
        if self.history is None:
            return _error(500, "internal_error")
        try:
            history_filter = parse_history_filter(request.query)
            size = parse_page_size(request.query)
            page = await self.history.page(chat_id, history_filter, request.query.get("cursor"), size)
        except HistoryQueryError as exc:
            return _error(400, "invalid_request", str(exc))
        return web.json_response(
            {
                "chat_id": chat_id,
                "messages": [to_api(record) for record in page.messages],
                "next_cursor": page.next_cursor,
            }
        )

    async def handle_message(self, request: web.Request) -> web.Response:
        """``GET /agent/v1/history/{message_id}``: one message of the chat, by its id.

        The rights are checked before anything is read: the token, the agent, the
        chat, then the id. The archive is asked first: what it holds is returned
        without Telegram and without spending the limit. Only a miss is read through
        the bot's session, at most ``fetch_limit`` times an hour per agent, and then
        kept: from now on it is in the history and its files can be downloaded.
        """
        if not self._check_token(request):
            return _error(401, "unauthorized")
        agent = self._agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        try:
            chat_id = _query_int(request.query.get("chat_id"), "chat_id")
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        if chat_id not in agent.chat_ids:
            return _error(403, "chat_forbidden")
        try:
            message_id = _query_int(request.match_info["message_id"], "message_id")
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        if message_id < 1:
            return _error(400, "invalid_request", "message_id must be positive")
        if self.history is None:
            return _error(500, "internal_error")
        stored = await self.history.find_message(chat_id, message_id)
        if stored is not None:
            return _message_response(chat_id, stored, [])
        if self.reader is None:
            return _error(503, "reader_unavailable")
        wait = self._reserve_fetch(agent.owner)
        if wait is not None:
            logger.info(
                "agent message read refused: agent={} chat={} message={} retry_after={}",
                agent.owner,
                chat_id,
                message_id,
                wait,
            )
            return _error(429, "rate_limited", extra={"retry_after": wait})
        try:
            fetched = await self.reader(chat_id, message_id)
        except ReaderUnavailable:
            return _error(503, "reader_unavailable")
        except TelegramFloodWait as exc:
            return _error(429, "rate_limited", extra={"retry_after": exc.retry_after})
        if fetched is None:
            return _error(404, "message_unavailable")
        logger.info("agent message read from Telegram: agent={} chat={} message={}", agent.owner, chat_id, message_id)
        await self.history.store(fetched.record)
        return _message_response(chat_id, fetched.record, fetched.links)

    def _reserve_fetch(self, owner: str) -> int | None:
        """Count one Telegram read of the agent inside the window.

        ``None`` when it fits. Otherwise nothing is counted and the seconds are
        returned that remain until the oldest read of the window has aged out.
        """
        now = time.monotonic()
        reads = self._fetches.setdefault(owner, deque())
        horizon = now - self.fetch_window
        while reads and reads[0] <= horizon:
            reads.popleft()
        if len(reads) >= self.fetch_limit:
            return max(1, math.ceil(reads[0] - horizon))
        reads.append(now)
        return None

    async def handle_file(self, request: web.Request) -> web.Response:
        """``GET /agent/v1/files/{file_id}``: the bytes of a file of one of the agent's groups.

        The rights are checked before anything is read or asked of Telegram: the
        token, the agent, the chat, then the archive itself.
        """
        if not self._check_token(request):
            return _error(401, "unauthorized")
        agent = self._agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        try:
            chat_id = _query_int(request.query.get("chat_id"), "chat_id")
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        if chat_id not in agent.chat_ids:
            return _error(403, "chat_forbidden")
        if self.files is None:
            return _error(500, "internal_error")
        try:
            file = await self.files.open_file(chat_id, request.match_info["file_id"])
        except AgentFileError as exc:
            return _error(exc.status, exc.code)
        return web.Response(body=file.content, headers={"Content-Type": file.mime_type or "application/octet-stream"})

    async def handle_publish(self, request: web.Request) -> web.Response:
        """``POST /agent/v1/messages``: publish a text, or a file with a caption.

        The order is fixed by the contract: token, agent, chat, the other fields, and
        only then the delivery key is reserved and Telegram is called.
        """
        if not self._check_token(request):
            return _error(401, "unauthorized")
        if request.content_type.startswith("multipart/"):
            return await self._publish_upload(request)
        return await self._publish_text(request)

    async def _publish_text(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _error(400, "invalid_request", "body is not JSON")
        if not isinstance(body, dict):
            return _error(400, "invalid_request", "body must be a JSON object")
        agent = self._agent(body.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        chat_id = body.get("chat_id")
        if not _is_int(chat_id):
            return _error(400, "invalid_request", "chat_id must be an integer")
        channel = chat_id in agent.channel_ids
        if chat_id not in agent.chat_ids and not channel:
            return _error(403, "chat_forbidden")
        try:
            fields = _validate_publication(body, channel)
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        if len(fields["text"]) > TEXT_LIMIT:
            return _error(400, "text_too_long")

        if not await self._reserve(agent, fields["message_id"]):
            return _error(200, "duplicate")
        try:
            sent = await self._publish(agent, chat_id, fields, channel)
        except TelegramAPIError as exc:
            return self._delivery_failed(agent, fields["message_id"], exc)
        visible = "" if channel else signature_text(agent.name)
        visible += visible_text(fields["text"]) if fields["parse_mode"] == "html" else fields["text"]
        return await self._delivered(agent, chat_id, fields, sent, visible)

    async def _publish_upload(self, request: web.Request) -> web.Response:
        """A file with its caption: one multipart request, one file."""
        try:
            form = await request.post()
        except web.HTTPRequestEntityTooLarge:
            return _error(413, "file_too_large")
        metadata = form.get("metadata")
        if isinstance(metadata, (bytes, bytearray)):
            # A part that came with a content type (httpx adds one) is handed over as bytes.
            try:
                metadata = bytes(metadata).decode("utf-8")
            except UnicodeDecodeError:
                metadata = None
        upload: Any = form.get("file")  # a file field: aiohttp leaves this type unannotated
        if not isinstance(metadata, str):
            return _error(400, "invalid_request", "the metadata part is missing or not UTF-8")
        if isinstance(upload, str) or upload is None:
            return _error(400, "invalid_request", "the file part is missing")
        try:
            body = json.loads(metadata)
        except ValueError:
            return _error(400, "invalid_request", "metadata is not JSON")
        if not isinstance(body, dict):
            return _error(400, "invalid_request", "metadata must be a JSON object")
        agent = self._agent(body.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        chat_id = body.get("chat_id")
        if not _is_int(chat_id):
            return _error(400, "invalid_request", "chat_id must be an integer")
        channel = chat_id in agent.channel_ids
        if chat_id not in agent.chat_ids and not channel:
            return _error(403, "chat_forbidden")
        try:
            fields = _validate_upload(body, agent.name, channel)
        except _Invalid as exc:
            return _error(400, "invalid_request", exc.details)
        content = upload.file.read()
        if len(content) > FILE_LIMIT_BYTES:
            return _error(413, "file_too_large")
        file = _Upload(content=content, filename=upload.filename, content_type=upload.content_type)

        if not await self._reserve(agent, fields["message_id"]):
            return _error(200, "duplicate")
        try:
            sent = await self._publish_file(agent, chat_id, fields, file, channel)
        except TelegramAPIError as exc:
            return self._delivery_failed(agent, fields["message_id"], exc)
        visible = "" if channel else signature_text(agent.name)
        visible += visible_text(fields["caption"]) if fields["parse_mode"] == "html" else fields["caption"]
        return await self._delivered(agent, chat_id, fields, sent, visible)

    async def _reserve(self, agent: Agent, message_id: str) -> bool:
        """Reserve the delivery key; a repeat inside a day is a duplicate, not a new send."""
        reserved = await self.redis.set(
            f"agent_inbound:{agent.owner}:{message_id}", "1", nx=True, ex=DEDUPE_TTL_SECONDS
        )
        return bool(reserved)

    def _delivery_failed(self, agent: Agent, message_id: str, exc: Exception) -> web.Response:
        logger.warning(
            "agent publication failed: agent={} message_id={} error={}", agent.owner, message_id, type(exc).__name__
        )
        return _error(500, "delivery_failed")

    async def _delivered(
        self, agent: Agent, chat_id: int, fields: dict[str, Any], sent: Message, visible: str
    ) -> web.Response:
        logger.info(
            "agent publication sent: agent={} message_id={} request_id={} chat={} telegram_message_id={}",
            agent.owner,
            fields["message_id"],
            fields["request_id"],
            chat_id,
            sent.message_id,
        )
        if self.history is not None:
            # The published text as a reader sees it. The message is already sent, so
            # the archive is only told about it and never fails the request.
            await self.history.archive_outgoing(
                sent,
                text=visible,
                reply_to_message_id=fields["reply_to_message_id"],
                thread_id=fields["thread_id"] if fields["thread_id"] is not None else sent.message_thread_id,
            )
        return web.json_response({"ok": True, "message_id": sent.message_id, "chat_id": chat_id})

    async def _publish(self, agent: Agent, chat_id: int, fields: dict[str, Any], channel: bool = False) -> Message:
        """One rich message; when the markup is rejected, the same text as safe plain.

        A channel gets neither the signature line nor the marker, and when it refuses
        a rich message altogether, the same text as an ordinary HTML message.
        """
        signed = not channel
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "rich_message": InputRichMessage(
                html=_rich_html(fields["text"], fields["parse_mode"], agent.owner, agent.name, signed=signed)
            ),
            "message_thread_id": fields["thread_id"],
        }
        if fields["reply_to_message_id"] is not None:
            kwargs["reply_parameters"] = ReplyParameters(message_id=fields["reply_to_message_id"])
        try:
            return await self.bot.send_rich_message(**kwargs)
        except TelegramBadRequest as exc:
            if fields["parse_mode"] != "html" or not _is_markup_error(exc):
                if channel:
                    return await self._publish_as_html(agent, chat_id, fields, exc)
                raise
            reason = str(exc)
        logger.warning("agent markup rejected, sending plain text: agent={} error={}", agent.owner, reason)
        plain = html.escape(_TAG.sub("", fields["text"]))
        kwargs["rich_message"] = InputRichMessage(html=_rich_html(plain, None, agent.owner, agent.name, signed=signed))
        return await self.bot.send_rich_message(**kwargs)

    async def _publish_as_html(self, agent: Agent, chat_id: int, fields: dict[str, Any], exc: Exception) -> Message:
        """A channel that took no rich message gets the same text as an ordinary HTML message."""
        logger.warning(
            "agent rich message refused by the channel, sending it as HTML: agent={} error={}", agent.owner, exc
        )
        html_text = fields["text"] if fields["parse_mode"] == "html" else html.escape(fields["text"])
        return await self.bot.send_message(chat_id=chat_id, text=html_text, parse_mode="HTML")

    async def _publish_file(
        self, agent: Agent, chat_id: int, fields: dict[str, Any], file: _Upload, channel: bool = False
    ) -> Message:
        """One file with its caption, as a document or as a photo, never both ways at once.

        A channel gets neither the signature line nor the marker in the caption.
        """
        target = _Target(
            chat_id=chat_id, thread_id=fields["thread_id"], reply_to_message_id=fields["reply_to_message_id"]
        )
        name = file_name_of(file.filename)
        is_photo = fields["kind"] == "photo"
        signature = None if channel else signature_html(agent.name, rich=False)
        marker = not channel
        try:
            return await self._send_file(
                is_photo,
                target,
                caption_html(fields["caption"], fields["parse_mode"], agent.owner, signature, marker=marker),
                BufferedInputFile(file.content, filename=name),
            )
        except TelegramBadRequest as exc:
            if fields["parse_mode"] != "html" or not _is_markup_error(exc):
                raise
            reason = str(exc)
        logger.warning("agent caption markup rejected, sending plain text: agent={} error={}", agent.owner, reason)
        plain = caption_html(html.escape(visible_text(fields["caption"])), None, agent.owner, signature, marker=marker)
        return await self._send_file(is_photo, target, plain, BufferedInputFile(file.content, filename=name))

    async def _send_file(self, is_photo: bool, target: _Target, caption: str, upload: BufferedInputFile) -> Message:
        reply = (
            ReplyParameters(message_id=target.reply_to_message_id) if target.reply_to_message_id is not None else None
        )
        if is_photo:
            return await self.bot.send_photo(
                chat_id=target.chat_id,
                photo=upload,
                caption=caption,
                parse_mode="HTML",
                message_thread_id=target.thread_id,
                reply_parameters=reply,
            )
        return await self.bot.send_document(
            chat_id=target.chat_id,
            document=upload,
            caption=caption,
            parse_mode="HTML",
            message_thread_id=target.thread_id,
            reply_parameters=reply,
        )


def _no_reply_in_a_channel(fields: dict[str, Any]) -> None:
    """A channel takes a post, not an answer: no replied message and no topic."""
    if fields["reply_to_message_id"] is not None:
        raise _Invalid("reply_to_message_id must be null in a channel")
    if fields["thread_id"] is not None:
        raise _Invalid("thread_id must be null in a channel")


def _validate_upload(body: dict[str, Any], agent_name: str, channel: bool = False) -> dict[str, Any]:
    """The metadata of a file publication with their types and the caption length checked.

    The caption of Telegram holds 1024 visible characters; the signature line with
    the agent's name and the marker are added by Skynet and have to fit as well,
    unless the post goes to a channel, which gets neither.
    """
    kind = body.get("kind")
    if kind not in FILE_KINDS:
        raise _Invalid("kind must be document or photo")
    caption = body.get("caption")
    if not isinstance(caption, str) or not caption.strip():
        raise _Invalid("caption must be a non-empty string")
    parse_mode = body.get("parse_mode")
    if parse_mode not in (None, "html"):
        raise _Invalid("parse_mode must be null or html")
    shown = visible_text(caption) if parse_mode == "html" else caption
    room = (
        CAPTION_LIMIT if channel else CAPTION_LIMIT - len(signature_text(agent_name)) - 1
    )  # the marker is one character
    if len(shown) > room:
        raise _Invalid(f"caption leaves no room for the signature and the marker: {len(shown)} of at most {room}")
    fields = {
        "message_id": _required_id(body.get("message_id"), "message_id"),
        "request_id": _optional_id(body.get("request_id"), "request_id"),
        "thread_id": _optional_int(body.get("thread_id"), "thread_id"),
        "reply_to_message_id": _optional_int(body.get("reply_to_message_id"), "reply_to_message_id"),
        "kind": kind,
        "caption": caption,
        "parse_mode": parse_mode,
    }
    if channel:
        _no_reply_in_a_channel(fields)
    return fields


def _validate_publication(body: dict[str, Any], channel: bool = False) -> dict[str, Any]:
    """The publication fields of the contract with their types checked; a channel takes no reply."""
    text = body.get("text")
    if not isinstance(text, str) or not text:
        raise _Invalid("text must be a non-empty string")
    parse_mode = body.get("parse_mode")
    if parse_mode not in (None, "html"):
        raise _Invalid("parse_mode must be null or html")
    fields = {
        "message_id": _required_id(body.get("message_id"), "message_id"),
        "request_id": _optional_id(body.get("request_id"), "request_id"),
        "thread_id": _optional_int(body.get("thread_id"), "thread_id"),
        "reply_to_message_id": _optional_int(body.get("reply_to_message_id"), "reply_to_message_id"),
        "text": text,
        "parse_mode": parse_mode,
    }
    if channel:
        _no_reply_in_a_channel(fields)
    return fields


def _rich_html(text: str, parse_mode: str | None, owner: str, agent_name: str, *, signed: bool = True) -> str:
    """The text as the HTML of a rich message: the signature line, line breaks made explicit, the marker.

    Unsigned, for a channel: the line breaks made explicit and nothing else.
    """
    # Imported here: other.aiogram_tools pulls the LLM and Redis integrations.
    from other.aiogram_tools import html_for_rich_message

    html_text = text if parse_mode == "html" else html.escape(text)
    if not signed:
        return html_for_rich_message(html_text)
    return signature_html(agent_name, rich=True) + html_for_rich_message(html_text) + marker_html(owner)
