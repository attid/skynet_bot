"""Widgets sent from ``assets/widgets/<slug>.html`` via a deep link (Bot API 10.4).

The payload is always ``game_<slug>``:
``https://t.me/<bot>?start=game_mtl_mountain`` sends ``assets/widgets/mtl_mountain.html``.
The prefix keeps widget links away from the other ``/start`` payloads of the project
(``eurmtl_*``, ``grist``, ``admin_*``), so no existing deep link changes behaviour.

aiogram does not support widgets yet, see :mod:`other.widgets_tools`.
"""

from typing import Any, cast

from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import Message
from loguru import logger

from other.widgets_tools import WidgetHtmlError, load_widget_html, send_widget

router = Router()

#: Prefix of every widget deep link payload. The prefix is exclusive to widgets,
#: so any matching payload belongs to this router and is never handed over.
PAYLOAD_PREFIX = "game_"

#: Fixed widget size anchor (the game canvas is 440 px tall).
WIDGET_HEIGHT = 440

#: Caption keeps the message readable in the chat list and in clients without widgets.
WIDGET_CAPTION = "⛰ Monte Libero — тест виджета"


@router.message(
    CommandStart(deep_link=True, magic=F.args.regexp(rf"^{PAYLOAD_PREFIX}[a-z0-9_-]{{1,32}}$")),
    F.chat.type == ChatType.PRIVATE,
)
async def cmd_widget(message: Message, command: CommandObject, bot: Bot) -> None:
    """Send the widget named in the deep link payload."""
    slug = (command.args or "").removeprefix(PAYLOAD_PREFIX)
    try:
        html_code = load_widget_html(slug)
        await send_widget(bot, message.chat.id, html_code, caption=WIDGET_CAPTION, height=WIDGET_HEIGHT)
    except KeyError:
        # The game_ namespace is ours: a broken link must be answered here, not by a chat handler.
        logger.info(f"Unknown widget requested: {slug!r}")
        await message.answer("Виджет не найден. Проверьте ссылку.")
    except (TelegramAPIError, WidgetHtmlError) as exc:
        logger.warning(f"Failed to send widget {slug!r} to chat {message.chat.id}: {exc}")
        # The user may be unreachable for the same reason the widget failed.
        with suppress(TelegramAPIError):
            await message.answer("Не удалось отправить виджет, попробуйте позже.")


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router widgets was loaded")


cast(Any, register_handlers).priority = 20
