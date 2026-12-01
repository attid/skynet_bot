import datetime

import pytest
from aiohttp import web
from aiogram import types

from other import web_tools
from other.constants import MTLChats
from routers.mtla_channel_forward import router as forward_router
from tests.conftest import get_free_port

POST_TEXT = "✅ #done #decision\nВопрос 347: тема вопроса"


@pytest.fixture
async def mock_eurmtl_channel_post(monkeypatch):
    """Local eurmtl.me stand for `POST /remote/d2_channel_post` (pattern of mock_eurmtl_bot_confirm)."""

    class EurmtlMockState:
        def __init__(self):
            self.requests = []
            self.status = 200
            self.statuses = []  # when non-empty, each request pops the next status
            self.response = {"status": "imported", "action": "new_question", "uuid": "abc", "number": 347, "reading": 1}

    state = EurmtlMockState()
    port = get_free_port()
    routes = web.RouteTableDef()

    @routes.post("/remote/d2_channel_post")
    async def channel_post(request):
        body = await request.json()
        state.requests.append(
            {
                "method": "POST",
                "path": request.path,
                "headers": dict(request.headers),
                "json": body,
            }
        )
        status = state.statuses.pop(0) if state.statuses else state.status
        return web.json_response(state.response, status=status)

    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "localhost", port)
    await site.start()
    monkeypatch.setenv("EURMTL_CHANNEL_POST_URL", f"http://localhost:{port}/remote/d2_channel_post")

    yield state

    await runner.cleanup()


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    """Replace retry pauses with a recorder so retry tests do not sleep."""
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(web_tools, "_sleep", fake_sleep)
    return sleeps


@pytest.fixture(autouse=True)
async def cleanup_router():
    yield
    if forward_router.parent_router:
        forward_router._parent_router = None


def make_channel_post(chat_id: int, text: str | None = POST_TEXT, **extra) -> types.Update:
    """Channel post update; ``extra`` are the fields Telegram sent (only those are forwarded)."""
    return types.Update(
        update_id=1,
        channel_post=types.Message(
            message_id=5,
            date=datetime.datetime.fromtimestamp(1760000000),
            chat=types.Chat(id=chat_id, type="channel"),
            text=text,
            **extra,
        ),
    )


@pytest.mark.asyncio
async def test_council_post_is_forwarded_with_bearer_and_dump(
    mock_telegram, router_app_context, mock_eurmtl_channel_post
):
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert len(mock_eurmtl_channel_post.requests) == 1
    request = mock_eurmtl_channel_post.requests[0]
    assert request["method"] == "POST"
    assert request["path"] == "/remote/d2_channel_post"
    assert request["headers"]["Authorization"] == "Bearer test-eurmtl-key"
    body = request["json"]
    assert body["message_id"] == 5
    assert body["chat"]["id"] == MTLChats.MTLACouncilChannel
    assert body["chat"]["type"] == "channel"
    assert body["text"] == POST_TEXT
    assert body["date"] == 1760000000
    assert "poll" not in body


@pytest.mark.parametrize(
    "link_preview_options",
    [
        {"url": "https://eurmtl.me/sign_tools/abc"},
        {"url": "https://eurmtl.me/sign_tools/abc", "is_disabled": False},
        {"is_disabled": True},
    ],
    ids=["url", "url-and-enabled", "disabled"],
)
@pytest.mark.asyncio
async def test_post_with_link_preview_is_forwarded(
    mock_telegram, router_app_context, mock_eurmtl_channel_post, link_preview_options
):
    # Regression: a received LinkPreviewOptions carries aiogram Default placeholders, so a full
    # model_dump(mode="json") raised PydanticSerializationError for every post with a link.
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)
    text = "Вопрос 348: О верификации по рекомендациям\nhttps://eurmtl.me/sign_tools/abc"

    await dp.feed_update(
        bot=router_app_context.bot,
        update=make_channel_post(
            MTLChats.MTLACouncilChannel,
            text=text,
            author_signature="xalvara",
            entities=[types.MessageEntity(type="url", offset=43, length=33)],
            link_preview_options=link_preview_options,
        ),
    )

    assert len(mock_eurmtl_channel_post.requests) == 1
    body = mock_eurmtl_channel_post.requests[0]["json"]
    assert body["text"] == text
    assert body["author_signature"] == "xalvara"
    assert body["link_preview_options"] == link_preview_options
    assert "poll" not in body


@pytest.mark.asyncio
async def test_other_channel_post_is_not_forwarded(mock_telegram, router_app_context, mock_eurmtl_channel_post):
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.BotsChanel))

    assert mock_eurmtl_channel_post.requests == []


@pytest.mark.asyncio
async def test_poll_post_is_not_forwarded(mock_telegram, router_app_context, mock_eurmtl_channel_post):
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)
    poll = types.Poll(
        id="poll-1",
        question="Вопрос?",
        options=[types.PollOption(persistent_id="pid_A", text="Да", voter_count=0)],
        total_voter_count=0,
        is_closed=False,
        is_anonymous=True,
        type="regular",
        allows_multiple_answers=False,
        allows_revoting=False,
        members_only=False,
    )

    await dp.feed_update(
        bot=router_app_context.bot,
        update=make_channel_post(MTLChats.MTLACouncilChannel, text=None, poll=poll),
    )

    assert mock_eurmtl_channel_post.requests == []


@pytest.mark.asyncio
async def test_server_error_is_retried_three_times_then_raises(
    mock_telegram, router_app_context, mock_eurmtl_channel_post, no_retry_sleep
):
    mock_eurmtl_channel_post.status = 500
    mock_eurmtl_channel_post.response = {"status": "error", "message": "grist down"}
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    with pytest.raises(web_tools.EurmtlChannelPostError) as exc_info:
        await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert len(mock_eurmtl_channel_post.requests) == 3
    assert no_retry_sleep == [2.0, 10.0]
    assert "message_id=5" in str(exc_info.value)
    assert f"chat_id={MTLChats.MTLACouncilChannel}" in str(exc_info.value)
    assert "status 500" in str(exc_info.value)


@pytest.mark.asyncio
async def test_rejected_payload_raises_without_retry(
    mock_telegram, router_app_context, mock_eurmtl_channel_post, no_retry_sleep
):
    mock_eurmtl_channel_post.status = 400
    mock_eurmtl_channel_post.response = {"status": "error", "message": "message_id: expected int (got str)"}
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    with pytest.raises(web_tools.EurmtlChannelPostError) as exc_info:
        await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert len(mock_eurmtl_channel_post.requests) == 1
    assert no_retry_sleep == []
    assert "status 400" in str(exc_info.value)
    assert "expected int" in str(exc_info.value)


@pytest.mark.asyncio
async def test_unauthorized_raises_without_retry(
    mock_telegram, router_app_context, mock_eurmtl_channel_post, no_retry_sleep
):
    mock_eurmtl_channel_post.status = 401
    mock_eurmtl_channel_post.response = {"status": "error", "message": "unauthorized"}
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    with pytest.raises(web_tools.EurmtlChannelPostError) as exc_info:
        await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert len(mock_eurmtl_channel_post.requests) == 1
    assert no_retry_sleep == []
    assert "status 401" in str(exc_info.value)


@pytest.mark.asyncio
async def test_transient_server_error_is_retried_until_success(
    mock_telegram, router_app_context, mock_eurmtl_channel_post, no_retry_sleep
):
    mock_eurmtl_channel_post.statuses = [500, 502]
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert len(mock_eurmtl_channel_post.requests) == 3
    assert no_retry_sleep == [2.0, 10.0]


@pytest.mark.asyncio
async def test_connection_refused_is_retried_then_raises(
    mock_telegram, router_app_context, monkeypatch, no_retry_sleep
):
    # Nothing listens on this port: every attempt fails with ClientConnectorError before a request is made.
    closed_port = get_free_port()
    monkeypatch.setenv("EURMTL_CHANNEL_POST_URL", f"http://localhost:{closed_port}/remote/d2_channel_post")
    dp = router_app_context.dispatcher
    dp.include_router(forward_router)

    with pytest.raises(web_tools.EurmtlChannelPostError) as exc_info:
        await dp.feed_update(bot=router_app_context.bot, update=make_channel_post(MTLChats.MTLACouncilChannel))

    assert no_retry_sleep == [2.0, 10.0]
    assert "ClientConnectorError" in str(exc_info.value)
