"""``/triggers`` — hidden menu with the hashtag triggers available in the chat.

The menu is an ephemeral Bot API message (visible only to the caller, like the
``/ban`` confirmation), the command message itself is deleted so nobody can
re-open it. A button press sends the trigger text to the chat as a separate
public message: a reply to an ephemeral message would have to be ephemeral too.
Once the text is sent, the menu is removed.
"""

from contextlib import suppress
from typing import Any, cast

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from loguru import logger

from services.app_context import AppContext
from services.command_registry_service import update_command_info
from services.trigger_service import TELEGRAM_MESSAGE_LIMIT, Trigger

router = Router()

MENU_TEXT = "Выберите триггер:"
EMPTY_TEXT = "В этом чате нет доступных триггеров."
NOT_FOUND_TEXT = "Триггер не найден, откройте меню заново: /triggers"
STALE_MENU_TEXT = "Меню устарело, вызовите /triggers заново."

#: Hashtag buttons per menu page. Telegram silently drops anything over 12 buttons
#: in a row and over 300 in a keyboard, so long lists are paged.
PAGE_SIZE = 10
#: Bot API limit for an inline button label.
BUTTON_TEXT_LIMIT = 64


class TriggerCallbackData(CallbackData, prefix="trg"):
    chat_id: int
    row_id: int


class TriggerPageCallbackData(CallbackData, prefix="trgp"):
    chat_id: int
    page: int


def button_label(trigger: Trigger) -> str:
    """All hashtags of the trigger, or the first one when they do not fit the button."""
    label = trigger.hashtag
    return label if len(label) <= BUTTON_TEXT_LIMIT else trigger.hashtags[0]


def build_menu(chat_id: int, triggers: list[Trigger], page: int = 0) -> InlineKeyboardMarkup | None:
    """One button per hashtag plus back/forward navigation when there are several pages."""
    if not triggers:
        return None

    last_page = (len(triggers) - 1) // PAGE_SIZE
    page = min(max(page, 0), last_page)
    rows = [
        [
            InlineKeyboardButton(
                text=button_label(trigger),
                callback_data=TriggerCallbackData(chat_id=chat_id, row_id=trigger.row_id).pack(),
            )
        ]
        for trigger in triggers[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    ]

    if last_page > 0:
        navigation = []
        if page > 0:
            navigation.append(
                InlineKeyboardButton(
                    text="◀ Назад", callback_data=TriggerPageCallbackData(chat_id=chat_id, page=page - 1).pack()
                )
            )
        if page < last_page:
            navigation.append(
                InlineKeyboardButton(
                    text="Вперёд ▶", callback_data=TriggerPageCallbackData(chat_id=chat_id, page=page + 1).pack()
                )
            )
        rows.append(navigation)

    return InlineKeyboardMarkup(inline_keyboard=rows)


@update_command_info(
    "/triggers",
    "Меню хештег-триггеров чата (видно только вызвавшему)",
    llm_help=(
        "Открывает меню хештег-триггеров чата — действий, которые бот выполняет, когда в сообщении "
        "есть хештег. Меню видно только тому, кто его вызвал.\n"
        "Синтаксис: /triggers\n"
        "Кому доступно: все, только в группах."
    ),
)
@router.message(Command(commands=["triggers"]), F.chat.type != ChatType.PRIVATE)
async def cmd_triggers(message: Message, app_context: AppContext) -> None:
    """Show the trigger menu only to the caller and remove the command message."""
    triggers = await app_context.trigger_service.list_for_chat(message.chat.id)
    await app_context.utils_service.reply_ephemeral(
        message, MENU_TEXT if triggers else EMPTY_TEXT, reply_markup=build_menu(message.chat.id, triggers)
    )
    await app_context.utils_service.delete_now(message)
    logger.info(
        "triggers menu shown chat_id={} user_id={} triggers={}",
        message.chat.id,
        message.from_user.id if message.from_user else None,
        len(triggers),
    )


async def dismiss_menu(query: CallbackQuery, bot: Bot) -> None:
    """Hide the menu after a button press.

    An ephemeral menu is deleted by its id; the public fallback (anonymous admins,
    channels) is deleted as a regular message. A menu that is already gone is fine.
    """
    message = query.message
    if message is None:
        return
    ephemeral_message_id = getattr(message, "ephemeral_message_id", None)
    with suppress(TelegramAPIError):
        if ephemeral_message_id is not None and query.from_user is not None:
            await bot.delete_ephemeral_message(
                chat_id=message.chat.id, receiver_user_id=query.from_user.id, ephemeral_message_id=ephemeral_message_id
            )
        elif message.message_id:
            await bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)


@router.callback_query(TriggerCallbackData.filter())
async def cq_trigger(
    query: CallbackQuery, callback_data: TriggerCallbackData, bot: Bot, app_context: AppContext
) -> None:
    """Send the trigger text to the chat as a regular public message."""
    trigger = await app_context.trigger_service.get_for_chat(callback_data.chat_id, callback_data.row_id)
    if trigger is None:
        await query.answer(NOT_FOUND_TEXT, show_alert=True)
        return

    await query.answer()

    from other.aiogram_tools import split_html

    thread_id = getattr(query.message, "message_thread_id", None)
    try:
        for chunk in split_html(trigger.text, TELEGRAM_MESSAGE_LIMIT) or [trigger.text]:
            await bot.send_message(chat_id=callback_data.chat_id, text=chunk, message_thread_id=thread_id)
    except TelegramAPIError as exc:
        logger.warning(
            "triggers menu send failed chat_id={} row_id={}: {}", callback_data.chat_id, callback_data.row_id, exc
        )
        return

    await dismiss_menu(query, bot)
    logger.info(
        "triggers menu sent chat_id={} user_id={} hashtag={} row_id={}",
        callback_data.chat_id,
        query.from_user.id if query.from_user else None,
        trigger.hashtag,
        trigger.row_id,
    )


@router.callback_query(TriggerPageCallbackData.filter())
async def cq_trigger_page(
    query: CallbackQuery, callback_data: TriggerPageCallbackData, bot: Bot, app_context: AppContext
) -> None:
    """Show another page of the same ephemeral menu."""
    ephemeral_message_id = getattr(query.message, "ephemeral_message_id", None)
    if ephemeral_message_id is None or query.from_user is None:
        await query.answer(STALE_MENU_TEXT, show_alert=True)
        return

    triggers = await app_context.trigger_service.list_for_chat(callback_data.chat_id)
    try:
        await bot.edit_ephemeral_message_reply_markup(
            chat_id=callback_data.chat_id,
            receiver_user_id=query.from_user.id,
            ephemeral_message_id=ephemeral_message_id,
            reply_markup=build_menu(callback_data.chat_id, triggers, callback_data.page),
        )
    except TelegramAPIError as exc:
        logger.warning(
            "triggers menu page failed chat_id={} page={}: {}", callback_data.chat_id, callback_data.page, exc
        )
        await query.answer(STALE_MENU_TEXT, show_alert=True)
        return

    await query.answer()
    logger.info(
        "triggers menu page chat_id={} user_id={} page={}",
        callback_data.chat_id,
        query.from_user.id,
        callback_data.page,
    )


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router triggers was loaded")


cast(Any, register_handlers).priority = 50
