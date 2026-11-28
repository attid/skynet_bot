"""Forward every post of the MTLA council channel to eurmtl.me.

The bot is only the transport: it sends each post as-is and the site decides
what to do with it (import into Grist or discard, including the bot's own
posts). Polls stay with ``routers/polls.py``; edits are not forwarded.
"""

from aiogram import F, Router
from aiogram.types import Message
from loguru import logger

from other.constants import MTLChats
from other.web_tools import post_eurmtl_channel_post

router = Router()


@router.channel_post(F.chat.id == MTLChats.MTLACouncilChannel, ~F.poll)
async def forward_mtla_council_post(message: Message) -> None:
    """Send the raw post to eurmtl.me.

    A final delivery failure raises ``EurmtlChannelPostError`` on purpose: it is
    reported by ``sentry_error_handler`` and the post is considered lost.
    """
    logger.info(
        "mtla_channel_forward: forwarding post message_id={} chat_id={}",
        message.message_id,
        message.chat.id,
    )
    await post_eurmtl_channel_post(message.model_dump(mode="json"))


def register_handlers(dp, bot):
    dp.include_router(router)
    logger.info("router mtla_channel_forward was loaded")
