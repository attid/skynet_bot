"""``/reload``: re-read what Skynet keeps in memory instead of asking for it on every update.

Today it is the list of agents, the ``AGENTS`` table of Grist (``services/agent_registry.py``).
The command is for Skynet admins; other settings kept in memory join the same handler.
"""

import html
from typing import Any

from aiogram import Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import Message
from loguru import logger

from services.agent_registry import ReloadResult
from services.app_context import AppContext
from services.skyuser import SkyUser

router = Router()

DENIED_TEXT = "You are not my admin."
NOTHING_TEXT = "Перечитывать нечего."


def _listing(agents: tuple[Any, ...]) -> str:
    """The agents of a list as one reads them at a glance; HTML-escaped."""
    if not agents:
        return "нет"
    return "; ".join(
        f"{html.escape(agent.name)} ({html.escape(agent.owner)}), чатов: {len(agent.chat_ids)}" for agent in agents
    )


def agents_line(result: ReloadResult) -> str:
    """What a reload of the agents came to: the list in force, and what was left out or why nothing changed."""
    if result.ok:
        line = "Агенты перечитаны из Grist: " + _listing(result.agents)
    else:
        line = (
            f"Агенты не перечитаны: {html.escape(result.error or 'неизвестная ошибка')}. "
            "Прежний список действует: " + _listing(result.agents)
        )
    if result.skipped:
        line += "\nПропущены строки таблицы: " + "; ".join(html.escape(problem) for problem in result.skipped)
    return line


@router.message(Command(commands=["reload"]))
async def cmd_reload(message: Message, app_context: AppContext, skyuser: SkyUser) -> None:
    """Reload the settings Skynet caches; answers with what is in force now, or why nothing changed."""
    if not app_context or not app_context.admin_service:
        raise ValueError("app_context with admin_service required")
    if not skyuser.is_skynet_admin():
        await message.reply(DENIED_TEXT)
        return
    lines: list[str] = []
    if app_context.agent_registry is not None:
        result = await app_context.agent_registry.reload()
        logger.info("/reload by {}: agents ok={} error={}", skyuser.username, result.ok, result.error)
        lines.append(agents_line(result))
    await message.reply("\n".join(lines) or NOTHING_TEXT, parse_mode=ParseMode.HTML)
