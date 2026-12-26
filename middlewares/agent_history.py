"""Archives the messages of the agent groups before any handler sees them.

Registered on the ``update`` observer, so it runs for every update — also for the
messages no handler handles (stickers, captions, edits). The write is a short
transaction of its own and completes before the handlers run: by the time a handler
hands a task to Harness, the archive already holds the request. A failed write is
logged and never stops the bot.
"""

from typing import Any, Awaitable, Callable, Dict

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update

from services.agent_history_service import AgentHistoryService


class AgentHistoryMiddleware(BaseMiddleware):
    def __init__(self, history: AgentHistoryService) -> None:
        self.history = history

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, Update):
            message = event.message or event.edited_message
            if message is not None:
                await self.history.archive_incoming(message)
        return await handler(event, data)
