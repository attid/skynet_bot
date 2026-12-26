"""Pure helpers of the dialogue reply context: ``other/talk_context.py``."""

import datetime

from aiogram import types

from other.talk_context import SEPARATOR, TalkContext, compose_talk_message, talk_context_from_message

CHAT = types.Chat(id=456, type="supergroup", title="Group")
USER = types.User(id=123, is_bot=False, first_name="User", username="user")


def _message(**kwargs):
    return types.Message(message_id=101, date=datetime.datetime.now(), chat=CHAT, from_user=USER, **kwargs)


def _reply(text="Previous message", author="Bot"):
    return types.Message(
        message_id=100,
        date=datetime.datetime.now(),
        chat=CHAT,
        from_user=types.User(id=42, is_bot=True, first_name=author),
        text=text,
    )


def test_compose_without_context_keeps_text():
    assert compose_talk_message("привет") == "привет"
    assert compose_talk_message("привет", TalkContext()) == "привет"


def test_compose_quote_wins_over_the_replied_message():
    context = TalkContext(quote="фрагмент", reply_message_id=115, reply_text="Весь ответ", reply_author="Скайнет")

    assert compose_talk_message("объясни", context, last_answer_id=115) == (
        f"Цитата (Скайнет):\nфрагмент{SEPARATOR}объясни"
    )


def test_compose_reply_to_the_latest_answer_is_not_inlined():
    context = TalkContext(reply_message_id=115, reply_text="Последний ответ", reply_author="Скайнет")

    assert compose_talk_message("объясни", context, last_answer_id=115) == "объясни"


def test_compose_reply_to_another_message_is_inlined():
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ", reply_author="Скайнет")

    assert compose_talk_message("объясни", context, last_answer_id=135) == (
        f"Ответ на сообщение от Скайнет:\nСтарый ответ{SEPARATOR}объясни"
    )


def test_compose_reply_is_inlined_when_history_is_unknown():
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ")

    assert compose_talk_message("объясни", context) == f"Ответ на сообщение:\nСтарый ответ{SEPARATOR}объясни"


def test_context_without_reply_carries_only_the_author():
    assert talk_context_from_message(_message(text="привет")) == TalkContext(author="User")


def test_context_is_none_when_there_is_nothing_to_pass():
    channel_post = types.Message(
        message_id=101,
        date=datetime.datetime.now(),
        chat=CHAT,
        from_user=None,
        sender_chat=types.Chat(id=-1001, type="channel", title="Channel"),
        text="пост канала",
    )

    assert talk_context_from_message(channel_post) is None


def test_context_takes_the_selected_quote():
    message = _message(text="объясни", reply_to_message=_reply(), quote=types.TextQuote(text="Previous", position=0))

    assert talk_context_from_message(message) == TalkContext(
        author="User",
        quote="Previous",
        reply_message_id=100,
        reply_text="Previous message",
        reply_author="Bot",
    )


def test_context_reads_caption_when_the_reply_has_no_text():
    photo = types.PhotoSize(file_id="a", file_unique_id="b", width=1, height=1)
    reply = types.Message(
        message_id=100,
        date=datetime.datetime.now(),
        chat=CHAT,
        from_user=types.User(id=42, is_bot=True, first_name="Bot"),
        photo=[photo],
        caption="Подпись",
    )

    context = talk_context_from_message(_message(text="что это?", reply_to_message=reply))

    assert context is not None
    assert context.reply_text == "Подпись"
    assert context.quote is None


def test_context_strips_the_service_marker():
    marked = "фрагмент" + "\u200b"
    reply = _reply(text="Весь ответ" + "\u200b")

    message = _message(text="объясни", reply_to_message=reply, quote=types.TextQuote(text=marked, position=0))

    context = talk_context_from_message(message)
    assert context is not None
    assert context.quote == "фрагмент"
    assert context.reply_text == "Весь ответ"


def test_context_treats_a_marker_only_quote_as_no_quote():
    message = _message(text="объясни", quote=types.TextQuote(text="\u200b", position=0))

    assert talk_context_from_message(message) == TalkContext(author="User", quote=None)
