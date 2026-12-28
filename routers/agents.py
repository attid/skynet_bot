"""External agents («Вася»): an explicit address or a reply to the agent's message.

Contract: ``docs/contracts/skynet-agent-api.md``. Skynet only hands the text to Harness
and shows that the task was taken; the answer arrives later through the agent API and
is published by ``services/agent_service.py``. Loaded before ``talk_handlers`` so that
an explicit name wins over the reply marker in both directions. The agents in force are
``app_context.agent_registry`` (Grist, read at start and by ``/reload``).
"""

import html
from contextlib import suppress
from typing import Any, cast

from aiogram import Bot, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Filter
from aiogram.types import Message, ReactionTypeEmoji
from loguru import logger

from other.aiogram_tools import ReplyToBot
from other.bot_marker import owner_of, skynet_addressed, split_address
from other.constants import Agent
from other.talk_context import talk_context_from_message
from services.agent_history_service import attachments_of
from services.app_context import AppContext

router = Router()

#: Reaction left on the user's message once Harness accepted the task.
ACCEPTED_REACTION = "👀"
UNAVAILABLE_TEXT = "{} сейчас недоступен"


def registry_of(app_context: AppContext | None) -> Any:
    """The agents in force, or ``None`` where there is nobody to serve: the routing then stays silent.

    Filters run before the middlewares that inject ``app_context`` into a handler's
    data, so a filter falls back to the process-wide context, as ``ChatInOption`` does.
    """
    if app_context is None:
        from services.app_context import app_context as singleton

        app_context = cast(AppContext | None, singleton)
    return getattr(app_context, "agent_registry", None)


def agent_by_address(text: str | None, chat_id: int, registry: Any) -> tuple[Agent | None, str | None]:
    """The agent named at the start of the text in this chat, with the task text."""
    for agent in registry.agents() if registry is not None else ():
        if chat_id not in agent.chat_ids:
            continue
        task_text = split_address(text, agent.name)
        if task_text is not None:
            return agent, task_text
    return None, None


def agent_by_owner(owner: str | None, registry: Any) -> Agent | None:
    return registry.by_owner(owner) if registry is not None else None


def _text_of(message: Message) -> str:
    """The text of a message, or its caption when it carries a file."""
    return message.text or message.caption or ""


class AgentAddress(Filter):
    """A text or a caption that starts with the name of an agent allowed in this chat.

    Groups only: an agent is never bound to a private chat, so in a private chat and
    in a foreign group the name starts nothing and the usual routing takes over.
    """

    async def __call__(self, message: Message, app_context: AppContext | None = None) -> bool | dict[str, Any]:
        agent, task_text = agent_by_address(_text_of(message), message.chat.id, registry_of(app_context))
        if agent is None:
            return False
        return {"agent": agent, "task_text": task_text}


class AgentReply(Filter):
    """A reply to a message of this bot that carries the marker of an agent allowed here.

    Skipped when the text names the general Skynet: the explicit address wins. A reply
    to a message without a marker, or with the marker of somebody else, is left alone.
    A file sent in reply with no text at all is a task too, as long as there is a file.
    """

    async def __call__(
        self, message: Message, bot: Bot, app_context: AppContext | None = None
    ) -> bool | dict[str, Any]:
        text = _text_of(message)
        if text and skynet_addressed(text):
            return False
        if not await ReplyToBot()(message, bot):
            return False
        agent = agent_by_owner(owner_of(message.reply_to_message), registry_of(app_context))
        if agent is None or message.chat.id not in agent.chat_ids:
            return False
        if not text and not attachments_of(message):
            return False
        return {"agent": agent}


async def _dispatch(message: Message, bot: Bot, app_context: AppContext, agent: Agent, text: str) -> None:
    """Hand the text to the agent and show that the task was taken."""
    if not app_context or not app_context.agent_service:
        raise ValueError("app_context with agent_service required")
    if not await app_context.agent_service.admit_task(message, agent):
        return  # another element of the same album already went to the agent
    accepted = await app_context.agent_service.send_task(agent, message, text, talk_context_from_message(message))
    if not accepted:
        await message.reply(UNAVAILABLE_TEXT.format(html.escape(agent.name)))
        return

    # The task is accepted; the indicators are a courtesy and never cancel it.
    with suppress(TelegramAPIError):
        await bot.set_message_reaction(
            chat_id=message.chat.id,
            message_id=message.message_id,
            reaction=[ReactionTypeEmoji(emoji=ACCEPTED_REACTION)],
        )
    with suppress(TelegramAPIError):
        await bot.send_chat_action(
            chat_id=message.chat.id, action=ChatAction.TYPING, message_thread_id=message.message_thread_id
        )
    logger.info(
        "agent task handed over: agent={} chat={} thread={} msg={}",
        agent.owner,
        message.chat.id,
        message.message_thread_id,
        message.message_id,
    )


@router.message(AgentAddress())
async def cmd_agent_call(message: Message, bot: Bot, app_context: AppContext, agent: Agent, task_text: str) -> None:
    await _dispatch(message, bot, app_context, agent, task_text)


@router.message(AgentReply())
async def cmd_agent_reply(message: Message, bot: Bot, app_context: AppContext, agent: Agent) -> None:
    await _dispatch(message, bot, app_context, agent, _text_of(message))


@router.edited_message()
async def edited_message_is_only_archived(message: Message) -> None:
    """An edit only reaches the archive (the history middleware); no handler reacts to it.

    The handler exists so that aiogram asks Telegram for ``edited_message`` updates
    at all: only the update types with a handler are requested.
    """


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router agents was loaded")


cast(Any, register_handlers).priority = 80
