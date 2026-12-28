"""Ownership of the bot's dialogue messages.

Every dialogue message the bot sends ends with an invisible marker: one U+200B wrapped
into a ``text_link`` whose url carries the owner (``skynet`` or an agent). A reply to
such a message is routed to its owner without any stored state. An explicit name at
the start of the text wins over the marker.

Kept apart from ``other.open_ai_tools`` so routers and tests can use it without the
LLM/Redis integration. The marker only tells who spoke: it grants no rights, the
author of the replied message is checked separately (``ReplyToBot``).
"""

import html
import re
from collections.abc import Sequence
from typing import Any

from aiogram.filters import Filter
from aiogram.types import Message

MARKER_BASE_URL = "https://skynet.eurmtl.me/a/"
MARKER_CHAR = "\u200b"
#: Telegram counts entity offsets and lengths in UTF-16 code units.
MARKER_TEXT_LINK = "text_link"
MARKER_RICH_ITEM = "url"

_SEPARATOR = re.compile(r"^\s*[,.!?;:…\-—]*\s*")


def marker_url(owner: str) -> str:
    """The url that carries the owner inside the marker."""
    return MARKER_BASE_URL + owner


def marker_html(owner: str) -> str:
    """The marker as HTML, to append to a message sent with the HTML parse mode."""
    return f'<a href="{marker_url(owner)}">{MARKER_CHAR}</a>'


def marker_markdown(owner: str) -> str:
    """The marker as legacy Markdown, to append to a Markdown message."""
    return f"[{MARKER_CHAR}]({marker_url(owner)})"


#: Caption limit of Telegram, in characters after parsing. The marker takes one of them.
CAPTION_LIMIT = 1024


def signature_html(name: str, *, rich: bool) -> str:
    """The first line of an agent's message: its name in bold, so a reader tells it from Skynet.

    The bot is one for everybody; the line says who answered. A rich message breaks
    the line with ``<br>``, the caption of a file with a newline.
    """
    return f"<b>{html.escape(name)}:</b>" + ("<br>" if rich else "\n")


def signature_text(name: str) -> str:
    """The same line as a reader sees it: its length is what a caption has to spare."""
    return f"{name}:\n"


def caption_html(
    caption: str, parse_mode: str | None, owner: str, signature: str | None = None, *, marker: bool = True
) -> str:
    """The caption as it is sent: always HTML, so that the marker can follow the text.

    ``parse_mode`` ``"html"`` keeps the markup of the caption as is; anything else is
    escaped. Line breaks stay what they are: a caption has no ``<br>``. The signature
    line, when given, goes first. ``marker`` false leaves the service character out:
    a post in a channel carries none.
    """
    body = caption if parse_mode == "html" else html.escape(caption)
    return (signature or "") + body + (marker_html(owner) if marker else "")


def strip_marker(text: str | None) -> str | None:
    """Drop the service character from a text copied out of a bot message."""
    if text is None:
        return None
    return text.replace(MARKER_CHAR, "")


def utf16_length(text: str) -> int:
    """Length of the text as Telegram counts it for entities."""
    return len(text.encode("utf-16-le")) // 2


def owner_from_url(url: str | None) -> str | None:
    """The owner encoded in a marker url, ``None`` for any other url."""
    if not url or not url.startswith(MARKER_BASE_URL):
        return None
    return url[len(MARKER_BASE_URL) :] or None


def _rich_owner(rich: Any) -> str | None:
    """The owner read from the last item of the last block of a rich message."""
    blocks = getattr(rich, "blocks", None) or []
    if not blocks:
        return None
    items = getattr(blocks[-1], "text", None)
    if not isinstance(items, list) or not items:
        return None
    item = items[-1]
    if getattr(item, "type", None) != MARKER_RICH_ITEM:
        return None
    text = getattr(item, "text", None)
    text = text if isinstance(text, str) else getattr(text, "text", None)
    if text != MARKER_CHAR:
        return None
    return owner_from_url(getattr(item, "url", None))


def owner_of(message: Message | None) -> str | None:
    """The marker owner of a bot message, or ``None`` when it carries no marker.

    A regular message keeps the marker as the trailing ``text_link`` entity in
    ``entities``. A rich message has neither ``text`` nor ``entities``: its marker is
    the last item of the last ``rich_message`` block.
    """
    if message is None:
        return None
    rich = getattr(message, "rich_message", None)
    if rich is not None:
        return _rich_owner(rich)
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    if not entities or not text.endswith(MARKER_CHAR):
        return None
    end = utf16_length(text)
    for entity in entities:
        if entity.type == MARKER_TEXT_LINK and entity.length == 1 and entity.offset == end - 1 and entity.url:
            return owner_from_url(entity.url)
    return None


def starts_with_prefix(text: str | None, prefixes: Sequence[str]) -> bool:
    """Whether the text starts with one of the prefixes, case-insensitive.

    Mirrors ``other.aiogram_tools.start_words`` so that a filter built on it agrees
    with the ``StartText`` handlers of the general Skynet.
    """
    if not text:
        return False
    return any(text.upper().startswith(prefix.upper()) for prefix in prefixes)


def skynet_addressed(text: str | None) -> bool:
    """Whether the text starts with a name of the general Skynet."""
    from other.constants import SKYNET_NAMES

    return starts_with_prefix(text, SKYNET_NAMES)


def split_address(text: str | None, name: str) -> str | None:
    """The task text of a message that starts with the explicit ``name``.

    ``None`` when the message is not addressed that way: the name is missing, or the
    text goes on with the same word (a longer word that merely starts with the name).
    The name and the separator right after it are dropped; the rest is kept as is.
    """
    if not text or not name:
        return None
    if not text.upper().startswith(name.upper()):
        return None
    rest = text[len(name) :]
    if rest and rest[0].isalnum():
        return None
    return _SEPARATOR.sub("", rest, count=1)


class NotAddressedTo(Filter):
    """Pass when the text does not start with any of the names.

    An explicit address beats the reply marker: a reply that names the general Skynet
    must reach its handlers instead of being swallowed by the reply continuation.
    """

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)

    async def __call__(self, message: Message) -> bool:
        return not starts_with_prefix(message.text, self.names)
