"""``/reload``: ``routers/reload.py`` — the agents re-read from Grist by a Skynet admin.

Grist is the local mock server; the registry in force is the real one, reading the
``AGENTS`` table through ``GristService`` the way the production one does.
"""

import datetime

import pytest
from aiogram import types

from other.constants import Agent
from other.grist_tools import MTLGrist
from routers.reload import DENIED_TEXT, agents_line
from routers.reload import router as reload_router
from services.agent_registry import AgentRegistry, ReloadResult
from services.external_services import GristService
from tests.conftest import RouterTestMiddleware

GROUP = -1001800264199
OTHER = -1001767165598
ADMIN = types.User(id=123, is_bot=False, first_name="User", username="user")
GUEST = types.User(id=124, is_bot=False, first_name="Guest", username="guest")


@pytest.fixture(autouse=True)
async def cleanup_router():
    yield
    if reload_router.parent_router:
        reload_router._parent_router = None


@pytest.fixture
def grist_table(monkeypatch, grist_server_config):
    """Point the agents table at the local mock Grist server."""
    monkeypatch.setattr(MTLGrist.AGENTS, "base_url", f"{grist_server_config['url']}/api/docs")


@pytest.fixture(autouse=True)
async def reset_grist_session():
    """The shared Grist HTTP session belongs to one event loop: drop it around tests."""
    from other.grist_tools import grist_session_manager

    await grist_session_manager.close()
    yield
    await grist_session_manager.close()


def seed(mock_grist, rows):
    """Replace what the table holds; the mock server only appends."""
    mock_grist.records.pop(MTLGrist.AGENTS.table_name, None)
    mock_grist.add_records(
        MTLGrist.AGENTS.table_name, [{"id": number, "fields": fields} for number, fields in enumerate(rows, 1)]
    )


def row(owner, name, chat_ids=str(GROUP)):
    return {"owner": owner, "name": name, "chat_ids": chat_ids, "channel_ids": "", "enabled": True}


@pytest.fixture
def registry(router_app_context, grist_table):
    """The registry in force now reads the mock Grist."""
    registry = AgentRegistry(GristService(), url="http://harness:8000")
    router_app_context.agent_registry = registry
    return registry


@pytest.fixture
def dispatcher(router_app_context):
    dp = router_app_context.dispatcher
    dp.message.middleware(RouterTestMiddleware(router_app_context))
    dp.include_router(reload_router)
    return dp


def _sent_texts(mock_telegram):
    return [r["data"].get("text", "") for r in mock_telegram.get_requests() if r["method"] == "sendMessage"]


async def _reload(dispatcher, router_app_context, user=ADMIN):
    update = types.Update(
        update_id=1,
        message=types.Message(
            message_id=1,
            date=datetime.datetime.now(),
            chat=types.Chat(id=user.id, type="private"),
            from_user=user,
            text="/reload",
        ),
    )
    await dispatcher.feed_update(bot=router_app_context.bot, update=update)


async def test_an_admin_gets_the_agents_read_from_grist(
    dispatcher, router_app_context, mock_grist, mock_telegram, registry
):
    router_app_context.admin_service.set_skynet_admins(["@user"])
    seed(mock_grist, [row("vasya", "Вася"), row("asya", "Ася", f"{GROUP}, {OTHER}"), row("petr", "Пётр", "oops")])

    await _reload(dispatcher, router_app_context)

    assert [agent.owner for agent in registry.agents()] == ["vasya", "asya"]
    assert mock_grist.requests == [{"table": MTLGrist.AGENTS.table_name, "method": "GET", "filter": None}]
    assert _sent_texts(mock_telegram) == [
        "Агенты перечитаны из Grist: Вася (vasya), чатов: 1; Ася (asya), чатов: 2\n"
        "Пропущены строки таблицы: petr: chat_ids holds something that is not an id"
    ]


async def test_not_a_skynet_admin_is_refused_and_nothing_is_read(
    dispatcher, router_app_context, mock_grist, mock_telegram, registry
):
    router_app_context.admin_service.set_skynet_admins(["@user"])
    seed(mock_grist, [row("vasya", "Вася")])

    await _reload(dispatcher, router_app_context, user=GUEST)

    assert _sent_texts(mock_telegram) == [DENIED_TEXT]
    assert registry.agents() == ()
    assert mock_grist.requests == []


async def test_an_unreadable_grist_keeps_the_list_and_says_so(
    dispatcher, router_app_context, mock_grist, mock_telegram, registry, monkeypatch, grist_server_config
):
    router_app_context.admin_service.set_skynet_admins(["@user"])
    seed(mock_grist, [row("vasya", "Вася")])
    await registry.reload()
    port = grist_server_config["port"]
    monkeypatch.setattr(MTLGrist.AGENTS, "base_url", f"http://localhost:{port + 1}/api/docs")  # nothing listens there

    await _reload(dispatcher, router_app_context)

    (text,) = _sent_texts(mock_telegram)
    assert text.startswith("Агенты не перечитаны: Grist: ")
    assert text.endswith("Прежний список действует: Вася (vasya), чатов: 1")
    assert [agent.owner for agent in registry.agents()] == ["vasya"]


def test_the_line_escaping_the_names_and_naming_the_reason():
    vasya = Agent(name="<b>Вася</b>", owner="vasya", chat_ids=(GROUP,), url="http://harness:8000")
    assert agents_line(ReloadResult(ok=True, agents=(vasya,), skipped=())) == (
        "Агенты перечитаны из Grist: &lt;b&gt;Вася&lt;/b&gt; (vasya), чатов: 1"
    )
    assert agents_line(ReloadResult(ok=False, agents=(), skipped=(), error="дубль <имени>")) == (
        "Агенты не перечитаны: дубль &lt;имени&gt;. Прежний список действует: нет"
    )
