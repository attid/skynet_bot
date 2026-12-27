import re

from aiogram import F, Bot, Router
from aiogram.enums import ChatType, ParseMode, ChatAction
from aiogram.utils.text_decorations import html_decoration
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, URLInputFile
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Any, cast

from middlewares.throttling import rate_limit
from other.aiogram_tools import (
    HasText,
    ReplyToBot,
    StartText,
    describe_reply_dump,
    extract_reply_url,
    has_words,
    message_full_text,
)
from other.bot_marker import NotAddressedTo, marker_html, marker_markdown, owner_of
from other.constants import MTLChats, BotValueTypes, SKYNET_NAMES, SKYNET_OWNER
from services.command_registry_service import update_command_info
from other.pyro_tools import extract_telegram_info, pyro_update_msg_info
from other.miniapps_tools import miniapps
from other.talk_context import talk_context_from_message
from services.app_context import AppContext
from services.skyuser import SkyUser

router = Router()

MAX_SOURCES_IN_REPLY = 3
_MARKDOWN_SPECIAL = re.compile(r"([_*\[`])")
_INLINE_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
# An underscore between letters or digits belongs to a name, /set_captcha or file_2; legacy Markdown
# reads every pair of them as italics.
_INSIDE_WORD = re.compile(r"(?<=\w)_(?=\w)")
# A code span and an inline link go to Telegram whole: a backslash inside them could show up as is.
_LITERAL = re.compile(r"(`+[^`]*`+|\[[^\]]*\]\([^)\s]+\))")


def _escape_markdown(value: str) -> str:
    """Escape the characters that break the legacy Markdown in a plain text line."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", value)


def _protect_underscores(text: str) -> str:
    """Escape the underscores inside the words of a Markdown answer; the italics of the model stay.

    Code spans and inline links are left as they are.
    """
    parts = _LITERAL.split(text)
    for index in range(0, len(parts), 2):
        parts[index] = _INSIDE_WORD.sub(r"\\_", parts[index])
    return "".join(parts)


def _reply_text(answer: str, markdown: bool) -> str:
    """The answer followed by the pages the model cited; escaped when it goes out in Markdown.

    With cited pages the inline links go away: legacy Markdown breaks on urls with special
    characters, and the list below already carries every url.
    """
    sources = getattr(answer, "sources", None) or []
    text = _INLINE_LINK.sub(r"\1", str(answer)) if sources else str(answer)
    if markdown:
        text = _protect_underscores(text)
    if not sources:
        return text
    escape = _escape_markdown if markdown else lambda value: value
    lines = [text, "", "Источники:"]
    lines += [
        f"{number}. {escape(str(source['title']))} — {escape(source['url'])}"
        for number, source in enumerate(sources[:MAX_SOURCES_IN_REPLY], 1)
    ]
    return "\n".join(lines)


async def _archive_answer(app_context: AppContext, answer: Message) -> None:
    """Keep a dialogue answer of the bot in the archive of the agent groups; it is already sent."""
    history = app_context.agent_history_service if app_context is not None else None
    if history is not None:
        await history.archive_outgoing(answer)


def _is_skynet_img_user(username: str | None, app_context: AppContext) -> bool:
    """Check if user is allowed to use /img command."""
    if not app_context or not app_context.admin_service:
        raise ValueError("app_context with admin_service required")
    if not username:
        return False
    admin_service = cast(Any, app_context.admin_service)
    return admin_service.is_skynet_img_user(username)


@router.message(Command(commands=["img"]))
async def cmd_img(message: Message, bot: Bot, app_context: AppContext):
    if not app_context or not app_context.ai_service or not app_context.admin_service:
        raise ValueError("app_context with ai_service and admin_service required")
    ai_service = cast(Any, app_context.ai_service)
    username = message.from_user.username if message.from_user else None
    if message.chat.id in (MTLChats.CyberGroup,) or _is_skynet_img_user(username, app_context):
        actor_username = message.from_user.username if message.from_user and message.from_user.username else "unknown"
        message_text = message.text or ""
        await bot.send_chat_action(message.chat.id, ChatAction.UPLOAD_PHOTO)
        await bot.send_message(chat_id=MTLChats.ITolstov, text=f"{actor_username}:{message_text}")
        text = message_text[5:]

        image_urls = await ai_service.generate_image(text)

        for url in image_urls:
            image_file = URLInputFile(url, filename="image.png")
            await message.reply_photo(image_file)
    else:
        await message.reply("Только в канале фракции Киберократии")
        return False


@router.message(Command(commands=["comment"]))
async def cmd_comment(message: Message, app_context: AppContext):
    if not app_context or not app_context.ai_service:
        raise ValueError("app_context with ai_service required")
    ai_service = cast(Any, app_context.ai_service)
    if message.reply_to_message is None:
        await message.reply("А чего комментировать то?")
        return
    if message.reply_to_message.text:
        msg = message.reply_to_message.text
    else:
        msg = message.reply_to_message.caption
    try:
        await message.delete()
    except Exception:
        pass

    msg = await ai_service.talk_get_comment(message.chat.id, msg)

    answer = await message.reply_to_message.reply(msg + marker_html(SKYNET_OWNER), parse_mode=ParseMode.HTML)
    await _archive_answer(app_context, answer)


@router.message(F.text, F.reply_to_message, ReplyToBot(), F.chat.type != ChatType.PRIVATE, NotAddressedTo(SKYNET_NAMES))
async def cmd_last_check_reply_to_bot(message: Message, app_context: AppContext):
    """Continue the general dialogue by a reply to its own answer.

    A reply that names the general Skynet does not land here (``NotAddressedTo``): it
    reaches the ``StartText`` handlers like a fresh address. Service replies keep their
    notification handling below.
    """
    if not app_context or not app_context.ai_service or not app_context.talk_service:
        raise ValueError("app_context with ai_service and talk_service required")
    ai_service = cast(Any, app_context.ai_service)
    talk_service = cast(Any, app_context.talk_service)
    reply = message.reply_to_message
    if reply is not None and owner_of(reply) == SKYNET_OWNER:
        # answer on bot message
        text = message.text or ""
        answer = await ai_service.talk(
            message.chat.id,
            text,
            googleit="загугли" in text.lower(),
            context=talk_context_from_message(message),
        )

        try:
            msg = await message.reply(
                _reply_text(answer, markdown=True) + marker_markdown(SKYNET_OWNER), parse_mode=ParseMode.MARKDOWN
            )
        except Exception:
            msg = await message.reply(_reply_text(answer, markdown=False) + marker_html(SKYNET_OWNER))
        await _archive_answer(app_context, msg)
        await ai_service.tag_answer(getattr(answer, "answer_key", None), msg.message_id)

    await talk_service.answer_notify_message(message, app_context)


@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("УБИТЬ", "убей", "kill")))
async def cmd_last_check_nap(message: Message):
    await message.answer("Нельзя убивать. NAP NAP NAP")


@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("ДЕКОДИРУЙ", "decode")))
async def cmd_last_check_decode(message: Message, bot: Bot, app_context: AppContext):
    if (
        not app_context
        or not app_context.stellar_service
        or not app_context.utils_service
        or not app_context.config_service
    ):
        raise ValueError("app_context with stellar_service, utils_service, and config_service required")
    stellar_service = cast(Any, app_context.stellar_service)
    utils_service = cast(Any, app_context.utils_service)

    reply = message.reply_to_message
    url = extract_reply_url(message) if reply else None
    logger.debug(
        "skynet decode: chat={} thread={} topic={} msg={} reply_msg={} reply_text={!r} url={!r}",
        message.chat.id if message.chat else None,
        message.message_thread_id,
        message.is_topic_message,
        message.message_id,
        reply.message_id if reply else None,
        message_full_text(reply) if reply else None,
        url,
    )

    if reply is not None:
        if not url:
            logger.info(
                "skynet decode: no eurmtl url in replied message (reply_msg={}), chat={} | {}",
                reply.message_id,
                message.chat.id if message.chat else None,
                describe_reply_dump(message),
            )
            await message.reply("Ссылка не найдена")
            return
        await _decode_url(message, url, stellar_service, utils_service)
        return

    if not app_context.db_service:
        raise ValueError("app_context with db_service required")
    pinned_url = await app_context.db_service.load_bot_value(message.chat.id, BotValueTypes.PinnedUrl, "") or ""
    logger.debug("skynet decode: no reply, pinned_url={!r}", pinned_url)
    if not pinned_url:
        await message.reply("Ссылка не найдена")
        return
    await _decode_url(message, pinned_url, stellar_service, utils_service)


async def _decode_url(message: Message, url: str, stellar_service: Any, utils_service: Any):
    """Decode a sign_tools URL and answer in chat, showing the real failure reason."""
    try:
        msg = "\n".join(await stellar_service.check_url_xdr(url))
    except Exception as e:
        logger.exception(
            "skynet decode failed: chat={} thread={} msg={} url={!r}",
            message.chat.id if message.chat else None,
            message.message_thread_id,
            message.message_id,
            url,
        )
        await message.reply(f"Не смог декодировать: {type(e).__name__}: {e}"[:4000])
        return
    if not msg:
        await message.reply("Декодировать нечего — пустой результат.")
        return
    await utils_service.multi_reply(message, msg)


@update_command_info("Скайнет напомни", "Попросить Скайнет напомнить про подпись транзакции. Только в рабочем чате.")
@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("НАПОМНИ",)))
async def cmd_last_check_remind(
    message: Message, session: AsyncSession, bot: Bot, app_context: AppContext, skyuser: SkyUser
):
    if not app_context or not app_context.talk_service:
        raise ValueError("app_context with talk_service required")
    talk_service = cast(Any, app_context.talk_service)
    await talk_service.remind(message, session, app_context, skyuser=skyuser)


@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("задач",)))
async def cmd_last_check_task(message: Message, session: AsyncSession, bot: Bot, app_context: AppContext):
    if not app_context or not app_context.ai_service:
        raise ValueError("app_context with ai_service required")
    ai_service = cast(Any, app_context.ai_service)
    tmp_msg = await message.reply("Анализирую задачу...")
    msg = ""
    if message.reply_to_message:
        reply_username = (
            message.reply_to_message.from_user.username
            if message.reply_to_message.from_user and message.reply_to_message.from_user.username
            else "unknown"
        )
        msg += f"сообщение от: {reply_username} \nссылка: {message.reply_to_message.get_url()}\n"
        msg += f'текст: """{message.reply_to_message.text}"""\n\n\n'

    sender_username = message.from_user.username if message.from_user and message.from_user.username else "unknown"
    msg += f"сообщение от: {sender_username} \n"
    msg += f"ссылка: {message.get_url()}\n"
    msg += f'текст: """{(message.text or "")[7:]}"""\n\n\n'

    msg = await ai_service.add_task_to_google(msg)

    await message.reply(msg)
    await tmp_msg.delete()


@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("гороскоп",)))
async def cmd_last_check_horoscope(message: Message, session: AsyncSession, bot: Bot, app_context: AppContext):
    if not app_context or not app_context.ai_service:
        raise ValueError("app_context with ai_service required")
    ai_service = cast(Any, app_context.ai_service)
    horoscope = ai_service.get_horoscope()
    await message.answer("\n".join(horoscope), parse_mode=ParseMode.MARKDOWN)


@update_command_info("Скайнет обнови отчёт", "Попросить Скайнет обновить файл отчета. Только в рабочем чате.")
@update_command_info("Скайнет обнови гарантов", "Попросить Скайнет обновить файл гарантов. Только в рабочем чате.")
@router.message(StartText(("SKYNET", "СКАЙНЕТ")), HasText(("ОБНОВИ",)))
async def cmd_last_check_update(
    message: Message, session: AsyncSession, bot: Bot, app_context: AppContext, skyuser: SkyUser
):
    if not app_context or not app_context.admin_service or not app_context.report_service:
        raise ValueError("app_context with admin_service and report_service required")
    if not skyuser.is_skynet_admin():
        await message.reply("You are not my admin.")
        return False

    report_service = cast(Any, app_context.report_service)
    message_text = message.text or ""

    if has_words(message_text, ["MM", "ММ"]):
        msg = await message.reply("Зай, я запустила обновление")
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        await report_service.update_mmwb_report(session)
        await msg.reply("Обновление завершено")
    if has_words(message_text, ["БДМ", "BIM"]):
        msg = await message.reply("Зай, я запустила обновление")
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        await report_service.update_bim_data(session)
        await msg.reply("Обновление завершено")
    if has_words(message_text, ["ГАРАНТОВ"]):
        msg = await message.reply("Зай, я запустила обновление")
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        await report_service.update_guarantors_report()
        await msg.reply("Обновление завершено")
    if has_words(message_text, ["ОТЧЕТ", "отчёт", "report"]):
        msg = await message.reply("Зай, я запустила обновление")
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        await report_service.update_main_report(session)
        await msg.reply("Обновление завершено")
    if has_words(message_text, ["donate", "donates", "donated"]):
        msg = await message.reply("Зай, я запустила обновление")
        await bot.send_chat_action(message.chat.id, ChatAction.TYPING)
        await report_service.update_donate_report(session)
        await msg.reply("Обновление завершено")


@rate_limit(5, "private_links")
@router.message(F.chat.type == ChatType.PRIVATE, F.entities)
async def handle_private_message_links(message: Message, bot: Bot):
    telegram_links = []
    buttons = []
    entities = message.entities or []
    base_text = message.text or ""
    if not message.from_user:
        return

    for entity in entities:
        if entity.type in ["url", "text_link"]:
            url = entity.url if entity.type == "text_link" else entity.extract_from(base_text)
            if url and "t.me/" in url:
                msg_info = extract_telegram_info(url)
                if msg_info:
                    try:
                        chat = await bot.get_chat(msg_info.chat_id)
                        telegram_links.append(f'{url} Группа "{chat.title}"')

                        chat_member = await bot.get_chat_member(msg_info.chat_id, message.from_user.id)
                        if chat_member and chat_member.status not in ["left", "kicked"]:
                            await pyro_update_msg_info(msg_info)
                            if msg_info.thread_name:
                                thread_link = "/".join(url.split("/")[:-1])
                                telegram_links.append(f'Топик <a href="{thread_link}"> "{msg_info.thread_name}"</a>')

                            if msg_info.message_text:
                                telegraph_link = await miniapps.create_uuid_page(msg_info)
                                chat_name = msg_info.chat_name or ""
                                buttons.append(
                                    [InlineKeyboardButton(text=f"ПП {chat_name[:30]}", url=telegraph_link.url)]
                                )
                    except TelegramBadRequest as e:
                        logger.error(f"Ошибка TelegramBadRequest при обработке {url}: {e}")
                        telegram_links.append(f'{url} группа "не определена"')
                    except Exception as e:
                        logger.error(f"Неожиданная ошибка при обработке {url}: {e}")

                    telegram_links.append(" ")

    if telegram_links:
        response = "Найдены ссылки:\n" + "\n".join(telegram_links)
        if buttons:
            response += "\n\n предпросмотр сообщений : "
        await message.reply(
            response,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )


@router.message(F.chat.type == ChatType.PRIVATE, F.text)
@router.message(StartText(("SKYNET", "СКАЙНЕТ", "SKYNET4", "СКАЙНЕТ4")), F.text)
@router.message(Command(commands=["skynet"]))
async def cmd_last_check_p(message: Message, session: AsyncSession, bot: Bot, app_context: AppContext):
    if not app_context or not app_context.ai_service:
        raise ValueError("app_context with ai_service required")
    ai_service = cast(Any, app_context.ai_service)
    message_text = message.text or ""
    gpt4 = False
    if len(message_text) > 7 and message_text[7] == "4":
        if message.chat.id != MTLChats.CyberGroup:
            await message.reply("Только в канале фракции Киберократии")
            return False
        gpt4 = True

    # The replied message or its selected quote is inlined by the service (other/talk_context.py).
    googleit = "загугли" in message_text.lower()

    answer = await ai_service.talk(
        message.chat.id, message_text, gpt4, googleit=googleit, context=talk_context_from_message(message)
    )

    if answer is None:
        answer = "=( connection error, retry again )="
    try:
        msg = await message.reply(
            _reply_text(answer, markdown=True) + marker_markdown(SKYNET_OWNER), parse_mode=ParseMode.MARKDOWN
        )
    except TelegramBadRequest:
        try:
            msg = await message.reply(
                html_decoration.quote(_reply_text(answer, markdown=False)) + marker_html(SKYNET_OWNER),
                parse_mode=ParseMode.HTML,
            )
        except TelegramBadRequest:
            msg = await message.reply(
                html_decoration.quote(_reply_text(answer, markdown=False)) + marker_html(SKYNET_OWNER)
            )
    await _archive_answer(app_context, msg)
    await ai_service.tag_answer(getattr(answer, "answer_key", None), msg.message_id)


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router talk_handlers was loaded")


cast(Any, register_handlers).priority = 90
