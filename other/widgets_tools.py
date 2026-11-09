"""Helpers for Telegram Bot API 10.4 HTML widgets.

aiogram 3.31.0 implements Bot API 10.3 and knows nothing about widgets, so the only
method this project needs (``sendWidget``) is declared here by hand and sent through
the regular aiogram session. Everything else stays untouched: incoming
``widget_query`` updates are not handled yet.

Docs:
    https://core.telegram.org/bots/api#sendwidget
    https://core.telegram.org/bots/widgets
"""

from __future__ import annotations

import zlib
from functools import lru_cache
from pathlib import Path

from aiogram import Bot
from aiogram.client.default import Default
from aiogram.methods.base import TelegramMethod
from aiogram.types import ChatIdUnion, Message, ReplyMarkupUnion
from loguru import logger

# Server-side limits, see https://core.telegram.org/bots/widgets#limits
WIDGET_HTML_MAX_BYTES = 32_768
WIDGET_HTML_MAX_COMPRESSED_BYTES = 4_096

#: Directory with widget sources: one ``<slug>.html`` file per widget.
WIDGETS_DIR = Path(__file__).resolve().parent.parent / "assets" / "widgets"

#: Whether the missing-directory warning was already logged.
_warned_missing_widgets_dir = False


class WidgetHtmlError(ValueError):
    """Raised when widget HTML does not pass the checks the Telegram server applies."""


class SendWidget(TelegramMethod[Message]):
    """Use this method to send a message with an HTML widget.

    Source: https://core.telegram.org/bots/api#sendwidget
    """

    __returning__ = Message
    __api_method__ = "sendWidget"

    chat_id: ChatIdUnion
    html: str
    caption: str | None = None
    parse_mode: str | Default | None = Default("parse_mode")
    width: int | None = None
    height: int | None = None
    # Fields below are not used yet: the widget is sent as a static one without queries.
    # They mirror the Bot API signature, so state/query support can be added without edits here.
    public_data: str | None = None
    chat_data: str | None = None
    allow_queries: bool | None = None
    is_shared: bool | None = None
    disable_notification: bool | None = None
    message_thread_id: int | None = None
    reply_markup: ReplyMarkupUnion | None = None


def validate_widget_html(html_code: str) -> None:
    """Validate widget HTML against the limits the server enforces.

    Raises:
        WidgetHtmlError: if the code is empty, has too many bytes, contains a NUL
            character or is too large after compression.
    """
    if "\x00" in html_code:
        raise WidgetHtmlError("Widget HTML must not contain the NUL character")

    raw = html_code.encode("utf-8")
    if not raw:
        raise WidgetHtmlError("Widget HTML must not be empty")
    if len(raw) > WIDGET_HTML_MAX_BYTES:
        raise WidgetHtmlError(f"Widget HTML is {len(raw)} bytes, the limit is {WIDGET_HTML_MAX_BYTES}")

    compressed = len(zlib.compress(raw, 9))
    if compressed > WIDGET_HTML_MAX_COMPRESSED_BYTES:
        raise WidgetHtmlError(
            f"Compressed widget HTML is {compressed} bytes, the limit is {WIDGET_HTML_MAX_COMPRESSED_BYTES}"
        )


def available_widgets() -> dict[str, Path]:
    """Return ``{slug: path}`` for every widget file in :data:`WIDGETS_DIR`."""
    global _warned_missing_widgets_dir

    if not WIDGETS_DIR.is_dir():
        if not _warned_missing_widgets_dir:
            logger.warning(f"Widgets directory {WIDGETS_DIR} does not exist, widget deep links will be ignored")
            _warned_missing_widgets_dir = True
        return {}
    return {path.stem: path for path in sorted(WIDGETS_DIR.glob("*.html")) if path.is_file()}


def has_widget(slug: str) -> bool:
    """Check that a widget with this slug exists (slug is the file name without ``.html``)."""
    return slug in available_widgets()


@lru_cache(maxsize=32)
def load_widget_html(slug: str) -> str:
    """Load and validate the HTML of the widget with this slug.

    The result is cached per slug: editing a widget file on disk requires a bot restart
    (or ``load_widget_html.cache_clear()``). Widgets change only with the code anyway.

    Raises:
        KeyError: if there is no such widget file.
        WidgetHtmlError: if the file cannot be read or the HTML does not pass the
            server-side limits.
    """
    widgets = available_widgets()
    if slug not in widgets:
        raise KeyError(f"Unknown widget: {slug!r}")
    try:
        html_code = widgets[slug].read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WidgetHtmlError(f"Cannot read widget file {slug!r}: {exc}") from exc
    validate_widget_html(html_code)
    return html_code


async def send_widget(
    bot: Bot,
    chat_id: ChatIdUnion,
    html_code: str,
    caption: str | None = None,
    height: int | None = None,
    width: int | None = None,
    parse_mode: str | Default | None = Default("parse_mode"),
) -> Message:
    """Send a static widget without queries allowed (the widget cannot talk back)."""
    validate_widget_html(html_code)
    return await bot(
        SendWidget(
            chat_id=chat_id,
            html=html_code,
            caption=caption,
            height=height,
            width=width,
            parse_mode=parse_mode,
        )
    )


async def send_widget_file(
    bot: Bot,
    chat_id: ChatIdUnion,
    slug: str,
    caption: str | None = None,
    height: int | None = None,
    width: int | None = None,
    parse_mode: str | Default | None = Default("parse_mode"),
) -> Message:
    """Send the widget stored in ``assets/widgets/<slug>.html``."""
    return await send_widget(
        bot,
        chat_id,
        load_widget_html(slug),
        caption=caption,
        height=height,
        width=width,
        parse_mode=parse_mode,
    )
