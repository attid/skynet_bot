"""External agents (Harness): handing over tasks and publishing their texts.

Contract: ``docs/contracts/skynet-agent-api.md``. Skynet is a thin client here. It hands
a task to Harness and waits only for the acceptance; the result arrives later as a
publication on the inbound server. Skynet keeps no task registry: Harness repeats the
chat, topic and replied message of the task in every publication, and a delivery is
deduplicated by ``(agent, message_id)`` in Redis for a day.
"""

import asyncio
import html
import re
import uuid
from typing import Any

import aiohttp
from aiohttp import web
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InputRichMessage, Message, ReplyParameters
from loguru import logger

from other import constants
from other.bot_marker import marker_html
from other.config_reader import config
from other.constants import Agent
from other.talk_context import TalkContext
from services.agent_history_service import (
    AgentHistoryService,
    HistoryQueryError,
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

_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_INT = re.compile(r"-?\d+")
_TAG = re.compile(r"<[^>]+>")
#: What Telegram says when it cannot parse the markup we sent.
_MARKUP_ERROR_HINTS = ("entit", "parse", "tag", "reserved", "unsupported")


class _Invalid(Exception):
    """A publication field of the wrong type or value."""


def _error(status: int, code: str) -> web.Response:
    return web.json_response({"ok": False, "error": code}, status=status)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if _is_int(value):
        return value
    raise _Invalid


def _optional_id(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and _ID_PATTERN.fullmatch(value):
        return value
    raise _Invalid


def _query_int(value: Any) -> int:
    if isinstance(value, str) and _INT.fullmatch(value):
        return int(value)
    raise _Invalid


def _find_agent(name: Any) -> Agent | None:
    if not isinstance(name, str):
        return None
    return next((agent for agent in constants.AGENTS if agent.owner == name), None)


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


class AgentService:
    """Tasks to Harness and publications from Harness."""

    def __init__(self, bot: Bot, redis: Any, db_service: Any, history: AgentHistoryService | None = None) -> None:
        self.bot = bot
        self.redis = redis
        self.db_service = db_service
        #: The archive of the agent groups; its publications are kept there.
        self.history = history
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
        """The task body of the contract: who wrote what and where, plus the reply context."""
        return {
            "request_id": uuid.uuid4().hex,
            "agent": agent.owner,
            "chat_id": message.chat.id,
            "thread_id": message.message_thread_id,
            "reply_to_message_id": message.message_id,
            "author": _author(message),
            "text": text,
            "context": {
                "quote": context.quote if context is not None else None,
                "reply_message_id": context.reply_message_id if context is not None else None,
                "reply_text": context.reply_text if context is not None else None,
                "reply_author": context.reply_author if context is not None else None,
            },
        }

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
        app = web.Application()
        app.add_routes(
            [
                web.post(PATH_PUBLISH, self.handle_publish),
                web.get(PATH_CHATS, self.handle_chats),
                web.get(PATH_HISTORY, self.handle_history),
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

    async def handle_chats(self, request: web.Request) -> web.Response:
        """``GET /agent/v1/chats``: the groups the agent is allowed to work with."""
        if not self._check_token(request):
            return _error(401, "unauthorized")
        agent = _find_agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        chats = [{"chat_id": chat_id, "title": await self._stored_title(chat_id)} for chat_id in agent.chat_ids]
        return web.json_response({"chats": chats})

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
        agent = _find_agent(request.query.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        try:
            chat_id = _query_int(request.query.get("chat_id"))
        except _Invalid:
            return _error(400, "invalid_request")
        if chat_id not in agent.chat_ids:
            return _error(403, "chat_forbidden")
        if self.history is None:
            return _error(500, "internal_error")
        try:
            history_filter = parse_history_filter(request.query)
            size = parse_page_size(request.query)
            page = await self.history.page(chat_id, history_filter, request.query.get("cursor"), size)
        except HistoryQueryError:
            return _error(400, "invalid_request")
        return web.json_response(
            {
                "chat_id": chat_id,
                "messages": [to_api(record) for record in page.messages],
                "next_cursor": page.next_cursor,
            }
        )

    async def handle_publish(self, request: web.Request) -> web.Response:
        """``POST /agent/v1/messages``: publish a text of an agent in one of its groups.

        The order is fixed by the contract: token, agent, chat, the other fields, and
        only then the delivery key is reserved and Telegram is called.
        """
        if not self._check_token(request):
            return _error(401, "unauthorized")
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _error(400, "invalid_request")
        if not isinstance(body, dict):
            return _error(400, "invalid_request")
        agent = _find_agent(body.get("agent"))
        if agent is None:
            return _error(403, "agent_forbidden")
        chat_id = body.get("chat_id")
        if not _is_int(chat_id):
            return _error(400, "invalid_request")
        if chat_id not in agent.chat_ids:
            return _error(403, "chat_forbidden")
        try:
            fields = _validate_publication(body)
        except _Invalid:
            return _error(400, "invalid_request")
        if len(fields["text"]) > TEXT_LIMIT:
            return _error(400, "text_too_long")

        key = f"agent_inbound:{agent.owner}:{fields['message_id']}"
        reserved = await self.redis.set(key, "1", nx=True, ex=DEDUPE_TTL_SECONDS)
        if not reserved:
            return web.json_response({"ok": False, "duplicate": True})

        try:
            sent = await self._publish(agent, chat_id, fields)
        except TelegramAPIError as exc:
            logger.warning(
                "agent publication failed: agent={} message_id={} error={}",
                agent.owner,
                fields["message_id"],
                exc,
            )
            return _error(500, "delivery_failed")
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
                text=visible_text(fields["text"]) if fields["parse_mode"] == "html" else fields["text"],
                reply_to_message_id=fields["reply_to_message_id"],
                thread_id=fields["thread_id"] if fields["thread_id"] is not None else sent.message_thread_id,
            )
        return web.json_response({"ok": True, "message_id": sent.message_id, "chat_id": chat_id})

    async def _publish(self, agent: Agent, chat_id: int, fields: dict[str, Any]) -> Message:
        """One rich message; when the markup is rejected, the same text as safe plain."""
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "rich_message": InputRichMessage(html=_rich_html(fields["text"], fields["parse_mode"], agent.owner)),
            "message_thread_id": fields["thread_id"],
        }
        if fields["reply_to_message_id"] is not None:
            kwargs["reply_parameters"] = ReplyParameters(message_id=fields["reply_to_message_id"])
        try:
            return await self.bot.send_rich_message(**kwargs)
        except TelegramBadRequest as exc:
            if fields["parse_mode"] != "html" or not _is_markup_error(exc):
                raise
            reason = str(exc)
        logger.warning("agent markup rejected, sending plain text: agent={} error={}", agent.owner, reason)
        plain = html.escape(_TAG.sub("", fields["text"]))
        kwargs["rich_message"] = InputRichMessage(html=_rich_html(plain, None, agent.owner))
        return await self.bot.send_rich_message(**kwargs)


def _validate_publication(body: dict[str, Any]) -> dict[str, Any]:
    """The publication fields of the contract with their types checked."""
    text = body.get("text")
    if not isinstance(text, str) or not text:
        raise _Invalid
    parse_mode = body.get("parse_mode")
    if parse_mode not in (None, "html"):
        raise _Invalid
    message_id = _optional_id(body.get("message_id"))
    if message_id is None:
        raise _Invalid
    return {
        "message_id": message_id,
        "request_id": _optional_id(body.get("request_id")),
        "thread_id": _optional_int(body.get("thread_id")),
        "reply_to_message_id": _optional_int(body.get("reply_to_message_id")),
        "text": text,
        "parse_mode": parse_mode,
    }


def _rich_html(text: str, parse_mode: str | None, owner: str) -> str:
    """The text as the HTML of a rich message: line breaks made explicit, the marker appended."""
    # Imported here: other.aiogram_tools pulls the LLM and Redis integrations.
    from other.aiogram_tools import html_for_rich_message

    html_text = text if parse_mode == "html" else html.escape(text)
    return html_for_rich_message(html_text) + marker_html(owner)
