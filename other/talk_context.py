"""Reply context of a dialogue message that goes to the model along with the user text.

Kept apart from ``other.open_ai_tools`` so routers and tests can build the context
without importing the LLM/Redis integration.
"""

from dataclasses import dataclass
from typing import Optional

from aiogram.types import Message

from other.bot_marker import strip_marker

SEPARATOR = "\n================\n"


@dataclass(frozen=True)
class TalkContext:
    """Who writes the message and what it refers to."""

    # Display name of the author of the message.
    author: Optional[str] = None
    # Selected fragment of the replied message (``Message.quote``).
    quote: Optional[str] = None
    # Telegram message_id of the replied message.
    reply_message_id: Optional[int] = None
    # Plain text or caption of the replied message.
    reply_text: Optional[str] = None
    reply_author: Optional[str] = None


def talk_context_from_message(message: Message) -> Optional[TalkContext]:
    """Build the talk context of a message; ``None`` when it carries nothing worth passing."""
    reply = message.reply_to_message
    quote = getattr(message, "quote", None)
    quote_text = strip_marker((quote.text if quote else None) or None) or None
    author = message.from_user.full_name if message.from_user else None
    if reply is None and not quote_text and not author:
        return None

    reply_author = reply.from_user.full_name if reply is not None and reply.from_user else None
    return TalkContext(
        author=author,
        quote=quote_text,
        reply_message_id=reply.message_id if reply is not None else None,
        reply_text=strip_marker((reply.text or reply.caption or None) if reply is not None else None) or None,
        reply_author=reply_author,
    )


def compose_talk_message(text: str, context: Optional[TalkContext] = None, last_answer_id: Optional[int] = None) -> str:
    """Return the user text the model receives.

    The selected quote wins over the whole replied message. The replied message is
    skipped only when it is the bot's latest answer (``last_answer_id``): it is already
    the last entry of the history sent to the model.
    """
    if context is None:
        return text
    if context.quote:
        label = f"Цитата ({context.reply_author}):" if context.reply_author else "Цитата:"
        return f"{label}\n{context.quote}{SEPARATOR}{text}"
    is_latest_answer = last_answer_id is not None and context.reply_message_id == last_answer_id
    if context.reply_text and not is_latest_answer:
        label = "Ответ на сообщение"
        if context.reply_author:
            label += f" от {context.reply_author}"
        return f"{label}:\n{context.reply_text}{SEPARATOR}{text}"
    return text
