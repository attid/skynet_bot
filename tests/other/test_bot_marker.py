"""Ownership marker of the bot's dialogue messages: ``other/bot_marker.py``."""

import datetime

import pytest
from aiogram import types

from other import bot_marker
from other.aiogram_tools import start_words
from other.bot_marker import (
    MARKER_CHAR,
    NotAddressedTo,
    marker_html,
    marker_markdown,
    marker_url,
    owner_of,
    skynet_addressed,
    split_address,
    starts_with_prefix,
    strip_marker,
    utf16_length,
)

CHAT = types.Chat(id=456, type="supergroup", title="Group")
BOT = types.User(id=42, is_bot=True, first_name="Bot", username="bot")


def _message(text=None, entities=None, **kwargs):
    return types.Message(
        message_id=100,
        date=datetime.datetime.now(),
        chat=CHAT,
        from_user=BOT,
        text=text,
        entities=entities,
        **kwargs,
    )


def _marked(text, owner="skynet"):
    """A bot message as Telegram returns it after the marker was appended."""
    entity = types.MessageEntity(type="text_link", offset=utf16_length(text), length=1, url=marker_url(owner))
    return _message(text + MARKER_CHAR, [entity])


def _rich(*items, block_type="paragraph"):
    return _message(rich_message={"blocks": [{"type": block_type, "text": list(items)}]})


def _url_item(text, url):
    return {"type": "url", "text": text, "url": url}


def test_marker_forms_carry_the_owner():
    assert marker_url("vasya") == "https://skynet.eurmtl.me/a/vasya"
    assert marker_html("vasya") == f'<a href="https://skynet.eurmtl.me/a/vasya">{MARKER_CHAR}</a>'
    assert marker_markdown("skynet") == f"[{MARKER_CHAR}](https://skynet.eurmtl.me/a/skynet)"
    assert bot_marker.owner_from_url("https://skynet.eurmtl.me/a/vasya") == "vasya"
    assert bot_marker.owner_from_url("https://skynet.eurmtl.me/a/") is None
    assert bot_marker.owner_from_url("https://example.com/") is None
    assert bot_marker.owner_from_url(None) is None


def test_owner_of_regular_message_reads_the_trailing_link():
    assert owner_of(_marked("Ответ")) == "skynet"
    assert owner_of(_marked("Ответ", "vasya")) == "vasya"


def test_owner_of_counts_utf16_units():
    text = "Привет 😀"
    message = _marked(text, "vasya")

    assert utf16_length(text) == len(text) + 1
    assert owner_of(message) == "vasya"


def test_owner_of_ignores_a_link_in_the_middle():
    text = "Смотри "
    entity = types.MessageEntity(type="text_link", offset=utf16_length(text), length=6, url=marker_url("vasya"))
    message = _message(text + "документ и ещё текст", [entity])

    assert owner_of(message) is None


def test_owner_of_requires_a_single_character_link_at_the_end():
    text = "Ответ"
    two_chars = types.MessageEntity(type="text_link", offset=utf16_length(text), length=2, url=marker_url("skynet"))
    assert owner_of(_message(text + MARKER_CHAR + "x", [two_chars])) is None

    shifted = types.MessageEntity(type="text_link", offset=utf16_length(text) - 1, length=1, url=marker_url("skynet"))
    assert owner_of(_message(text + MARKER_CHAR, [shifted])) is None

    foreign = types.MessageEntity(type="text_link", offset=utf16_length(text), length=1, url="https://example.com/")
    assert owner_of(_message(text + MARKER_CHAR, [foreign])) is None


def test_owner_of_regular_message_without_marker():
    assert owner_of(None) is None
    assert owner_of(_message("Просто ответ")) is None
    link = types.MessageEntity(type="text_link", offset=0, length=5, url=marker_url("skynet"))
    assert owner_of(_message("Ответ без служебного символа", [link])) is None
    caption_entity = types.MessageEntity(type="text_link", offset=5, length=1, url=marker_url("skynet"))
    caption = types.Message(
        message_id=100,
        date=datetime.datetime.now(),
        chat=CHAT,
        from_user=BOT,
        caption="Ответ" + MARKER_CHAR,
        caption_entities=[caption_entity],
    )
    assert owner_of(caption) == "skynet"


def test_owner_of_rich_message_reads_the_last_item_of_the_last_block():
    message = _rich(
        "Ответ, вот документ: ",
        _url_item("документ", "https://example.com/"),
        _url_item(MARKER_CHAR, marker_url("vasya")),
    )
    assert owner_of(message) == "vasya"

    quote = _rich("вторая строка" + MARKER_CHAR, _url_item(MARKER_CHAR, marker_url("skynet")), block_type="paragraph")
    assert owner_of(quote) == "skynet"


def test_owner_of_rich_message_without_marker():
    assert owner_of(_rich("Просто ответ")) is None
    assert owner_of(_rich("Ссылка: ", _url_item("документ", marker_url("vasya")))) is None
    assert owner_of(_rich("Ссылка: ", _url_item("документ", "https://example.com/"))) is None
    assert owner_of(_message(rich_message={"blocks": []})) is None
    assert owner_of(_message(rich_message={"blocks": [{"type": "divider"}]})) is None


def test_strip_marker_removes_only_the_service_character():
    assert strip_marker("фрагмент" + MARKER_CHAR + " текст") == "фрагмент текст"
    assert strip_marker(MARKER_CHAR) == ""
    assert strip_marker("") == ""
    assert strip_marker(None) is None


@pytest.mark.parametrize(
    "text, prefixes",
    [
        ("Скайнет, проверь", ("SKYNET", "СКАЙНЕТ")),
        ("skynet4 проверь", ("SKYNET", "СКАЙНЕТ")),
        ("СКАЙНЕТ", ("SKYNET",)),
        ("проверь", ("SKYNET", "СКАЙНЕТ")),
        ("Наскайнет", ("SKYNET",)),
        (None, ("SKYNET",)),
        ("", ("SKYNET",)),
    ],
)
def test_starts_with_prefix_mirrors_start_words(text, prefixes):
    assert starts_with_prefix(text, prefixes) == start_words(text, prefixes)


def test_skynet_addressed():
    assert skynet_addressed("Скайнет, проверь")
    assert skynet_addressed("skynet4 проверь")
    assert not skynet_addressed("Вася, проверь")
    assert not skynet_addressed(None)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Вася, сделай", "сделай"),
        ("вася сделай", "сделай"),
        ("ВАСЯ! сделай", "сделай"),
        ("Вася? сколько", "сколько"),
        ("Вася — сделай", "сделай"),
        ("Вася 5 штук", "5 штук"),
        ("Вася", ""),
        ("Василий, привет", None),
        ("Привет Вася", None),
        ("", None),
        (None, None),
    ],
)
def test_split_address_drops_the_name_and_the_separator(text, expected):
    assert split_address(text, "Вася") == expected


async def test_not_addressed_to_filter():
    flt = NotAddressedTo(("SKYNET", "СКАЙНЕТ"))
    user = types.User(id=123, is_bot=False, first_name="User")

    def message(text):
        return types.Message(message_id=1, date=datetime.datetime.now(), chat=CHAT, from_user=user, text=text)

    assert not await flt(message("Скайнет, проверь"))
    assert not await flt(message("SKYNET4 проверь"))
    assert await flt(message("Вася, проверь"))
    assert await flt(message("проверь"))
    assert await flt(message(None))


def test_caption_html_keeps_markup_or_escapes_and_ends_with_the_marker():
    from other.bot_marker import CAPTION_LIMIT, caption_html

    assert CAPTION_LIMIT == 1024
    html_caption = caption_html("<b>Отчёт</b> готов", "html", "vasya")
    assert html_caption == f'<b>Отчёт</b> готов<a href="https://skynet.eurmtl.me/a/vasya">{MARKER_CHAR}</a>'
    plain_caption = caption_html("a < b\nи & c", None, "skynet")
    assert plain_caption == f'a &lt; b\nи &amp; c<a href="https://skynet.eurmtl.me/a/skynet">{MARKER_CHAR}</a>'


def test_signature_line_and_caption_with_it():
    from other.bot_marker import caption_html, signature_html, signature_text

    assert signature_html("Вася", rich=True) == "<b>Вася:</b><br>"
    assert signature_html("Вася", rich=False) == "<b>Вася:</b>\n"
    assert signature_html("<b>&", rich=False) == "<b>&lt;b&gt;&amp;:</b>\n"  # the name is escaped
    assert signature_text("Вася") == "Вася:\n"
    assert caption_html("Отчёт", None, "vasya", signature_html("Вася", rich=False)) == (
        f"<b>Вася:</b>\nОтчёт{marker_html('vasya')}"
    )
    assert caption_html("<b>Да</b>", "html", "vasya") == f"<b>Да</b>{marker_html('vasya')}"  # no signature: as before


def test_a_caption_of_a_channel_post_carries_no_marker():
    from other.bot_marker import caption_html

    assert caption_html("Отчёт", None, "vasya", marker=False) == "Отчёт"
    assert caption_html("<b>Да</b>", "html", "vasya", "<b>Вася:</b>\n", marker=False) == "<b>Вася:</b>\n<b>Да</b>"
