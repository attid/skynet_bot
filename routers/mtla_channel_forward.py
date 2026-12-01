"""Forward every post of the MTLA council channel to eurmtl.me.

The bot is only the transport: it sends each post as-is and the site decides
what to do with it (import into Grist or discard, including the bot's own
posts). Polls stay with ``routers/polls.py``; edits are not forwarded.
"""

from aiogram import F, Router
from aiogram.types import Message
from aiogram.utils.serialization import deserialize_telegram_object_to_python
from loguru import logger

from other.constants import MTLChats
from other.web_tools import post_eurmtl_channel_post

router = Router()


@router.channel_post(F.chat.id == MTLChats.MTLACouncilChannel, ~F.poll)
async def forward_mtla_council_post(message: Message) -> None:
    """Send the raw post to eurmtl.me.

    The payload is built with aiogram's ``deserialize_telegram_object_to_python``:
    a plain ``model_dump(mode="json")`` raises ``PydanticSerializationError`` for
    every post with a link, because the received ``link_preview_options`` carries
    ``Default`` placeholders meant for outgoing methods. The utility resolves the
    placeholders and drops ``None`` fields, so only what Telegram sent goes to the
    site. It is the documented way to dump incoming objects (aiogram docs,
    utils/serialization) and, unlike ``exclude_unset``, also works after
    ``feed_update`` re-creates an update and marks the placeholders as set.

    A final delivery failure raises ``EurmtlChannelPostError`` on purpose: it is
    reported by ``sentry_error_handler`` and the post is considered lost.
    """
    logger.info(
        "mtla_channel_forward: forwarding post message_id={} chat_id={}",
        message.message_id,
        message.chat.id,
    )
    await post_eurmtl_channel_post(deserialize_telegram_object_to_python(message))


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router mtla_channel_forward was loaded")
