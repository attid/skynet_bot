"""Tests for routers/widgets.py — widget deep links (Bot API 10.4)."""

import datetime

import pytest
from aiogram import Router, types
from aiogram.types import Message

from other import widgets_tools
from other.widgets_tools import WIDGET_HTML_MAX_BYTES, load_widget_html
from routers.start_router import router as start_router
from routers.widgets import WIDGET_CAPTION, WIDGET_HEIGHT
from routers.widgets import router as widgets_router
from tests.conftest import RouterTestMiddleware, create_message_update

USER_ID = 12345
WIDGET_SLUG = "mtl_mountain"

SEND_WIDGET_RESPONSE = {
    "ok": True,
    "result": {
        "message_id": 42,
        "date": 1234567890,
        "chat": {"id": USER_ID, "type": "private"},
        "caption": WIDGET_CAPTION,
    },
}

SEND_WIDGET_ERROR = {"ok": False, "error_code": 400, "description": "Bad Request: INPUT_MEDIA_WIDGET_HTML_INVALID"}


@pytest.fixture(autouse=True)
def detach_router():
    """A module-level router can be attached to one dispatcher only, widget cache is global too."""
    load_widget_html.cache_clear()
    yield
    if widgets_router.parent_router is not None:
        widgets_router._parent_router = None
    if start_router.parent_router is not None:
        start_router._parent_router = None
    load_widget_html.cache_clear()


def make_start_update(payload: str | None, chat_type: str = "private", chat_id: int = USER_ID) -> types.Update:
    text = "/start" if payload is None else f"/start {payload}"
    return types.Update(
        update_id=1,
        message=types.Message(
            message_id=1,
            date=datetime.datetime.now(),
            chat=types.Chat(id=chat_id, type=chat_type),
            from_user=types.User(id=USER_ID, is_bot=False, first_name="Tester"),
            text=text,
        ),
    )


def sent_widget_requests(mock_telegram) -> list[dict]:
    return [request for request in mock_telegram.get_requests() if request["method"] == "sendWidget"]


@pytest.mark.asyncio
async def test_deep_link_sends_static_widget(mock_telegram, router_bot, dp):
    """t.me/<bot>?start=game_mtl_mountain sends assets/widgets/mtl_mountain.html."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update(f"game_{WIDGET_SLUG}"))

    requests = sent_widget_requests(mock_telegram)
    assert len(requests) == 1

    data = requests[0]["data"]
    assert data["html"] == load_widget_html(WIDGET_SLUG)
    assert str(data["chat_id"]) == str(USER_ID)
    assert data["caption"] == WIDGET_CAPTION
    assert str(data["height"]) == str(WIDGET_HEIGHT)
    # No feedback loop: the widget cannot query the bot.
    assert "allow_queries" not in data


@pytest.mark.asyncio
async def test_unknown_widget_is_reported(mock_telegram, router_bot, dp):
    """A known prefix with no matching file is answered here, not sent as a widget."""
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update("game_no_such_widget"))

    assert not sent_widget_requests(mock_telegram)
    answers = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert len(answers) == 1
    assert "Виджет не найден" in answers[0]["data"]["text"]


@pytest.mark.asyncio
async def test_widget_is_not_sent_to_groups(mock_telegram, router_bot, dp):
    """In production widgets live in private chats only."""
    dp.include_router(widgets_router)

    await dp.feed_update(
        bot=router_bot,
        update=make_start_update(f"game_{WIDGET_SLUG}", chat_type="supergroup", chat_id=-100777),
    )

    assert not sent_widget_requests(mock_telegram)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        None,  # plain /start
        "",  # /start without payload
        "grist",
        "eurmtl",
        "eurmtl_2c1e4c3e-1111-2222-3333-444444444444",
        "admin_-100777",
        "admin_100777",
        "game_",  # prefix only
        "game_../etc/passwd",  # no path traversal
        "game_Mtl_Mountain",  # uppercase is not allowed
        "GAME_mtl_mountain",
    ],
)
async def test_other_start_payloads_are_not_touched(mock_telegram, router_bot, dp, payload):
    """Existing /start deep links (eurmtl, grist, admin) must keep working."""
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update(payload))

    assert not sent_widget_requests(mock_telegram)


@pytest.mark.asyncio
async def test_telegram_error_is_reported_to_user(mock_telegram, router_bot, dp):
    """A rejected widget does not crash the handler: the user gets a message."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_ERROR, status=400)
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update(f"game_{WIDGET_SLUG}"))

    assert len(sent_widget_requests(mock_telegram)) == 1
    answers = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert len(answers) == 1
    assert "Не удалось отправить виджет" in answers[0]["data"]["text"]


@pytest.mark.asyncio
async def test_blocked_bot_does_not_crash_handler(mock_telegram, router_bot, dp):
    """If the chat is unreachable for the widget, the fallback message is unreachable too."""
    forbidden = {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}
    mock_telegram.add_response("sendWidget", forbidden, status=403)
    mock_telegram.add_response("sendMessage", forbidden, status=403)
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update(f"game_{WIDGET_SLUG}"))

    assert len(sent_widget_requests(mock_telegram)) == 1
    # The fallback was attempted; its own 403 is suppressed instead of bubbling up.
    fallbacks = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert len(fallbacks) == 1
    assert "Не удалось отправить виджет" in fallbacks[0]["data"]["text"]


@pytest.mark.asyncio
async def test_unknown_widget_is_not_handed_to_a_chat_handler(mock_telegram, router_bot, dp):
    """The game_ namespace is ours: a chat catch-all must not see the update (it would call GPT)."""
    fallback_router = Router()
    seen: list[str] = []

    @fallback_router.message()
    async def catch_all(message: Message) -> None:
        seen.append(message.text or "")

    dp.include_router(widgets_router)
    dp.include_router(fallback_router)

    await dp.feed_update(bot=router_bot, update=make_start_update("game_no_such_widget"))

    assert seen == []
    assert not sent_widget_requests(mock_telegram)


@pytest.mark.asyncio
async def test_invalid_widget_file_is_reported(mock_telegram, router_bot, dp, monkeypatch, tmp_path):
    """A broken widget file on disk must not raise an unhandled exception."""
    monkeypatch.setattr(widgets_tools, "WIDGETS_DIR", tmp_path)
    (tmp_path / "broken.html").write_text("a" * (WIDGET_HTML_MAX_BYTES + 1), encoding="utf-8")
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update("game_broken"))

    assert not sent_widget_requests(mock_telegram)
    answers = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert len(answers) == 1
    assert "Не удалось отправить виджет" in answers[0]["data"]["text"]


@pytest.mark.asyncio
async def test_dashed_widget_slug(mock_telegram, router_bot, dp, monkeypatch, tmp_path):
    """Kebab-case widget files are reachable: start=game_my-widget."""
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)
    monkeypatch.setattr(widgets_tools, "WIDGETS_DIR", tmp_path)
    (tmp_path / "my-widget.html").write_text("<p>hi</p>", encoding="utf-8")
    dp.include_router(widgets_router)

    await dp.feed_update(bot=router_bot, update=make_start_update("game_my-widget"))

    requests = sent_widget_requests(mock_telegram)
    assert len(requests) == 1
    assert requests[0]["data"]["html"] == "<p>hi</p>"


@pytest.mark.asyncio
async def test_routing_order_with_start_router(mock_telegram, router_app_context):
    """Plain /start goes to start_router (priority 10), the widget link goes to ours (20)."""
    dp = router_app_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(router_app_context))
    mock_telegram.add_response("sendWidget", SEND_WIDGET_RESPONSE)
    dp.include_router(start_router)
    dp.include_router(widgets_router)

    await dp.feed_update(router_app_context.bot, create_message_update(USER_ID, "/start"))

    assert not sent_widget_requests(mock_telegram)
    answers = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert any("Привет, я бот из" in answer["data"]["text"] for answer in answers)

    await dp.feed_update(
        router_app_context.bot,
        create_message_update(USER_ID, f"/start game_{WIDGET_SLUG}"),
    )

    assert len(sent_widget_requests(mock_telegram)) == 1
