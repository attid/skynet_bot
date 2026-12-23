"""Local tools of the dialogue model over the real registry, feature flags and a fake database."""

import json
from types import SimpleNamespace

import pytest

from other.constants import BotValueTypes
from services.command_registry_service import CommandRegistryService, get_pending_commands
from services.config_service import ConfigService
from services.feature_flags import FEATURE_TO_ENUM, FeatureFlagsService
from services.llm_tools import answer_review, dialogue_tools, find_command, get_chat_settings
from tests.fakes import FakeConfigRepositoryProtocol, FakeDatabaseService

CHAT_ID = -100123
OTHER_CHAT = -100999
USER_ID = 900
MY_CHAT = -100200
COMMANDS = {
    "/set_captcha": {
        "info": "Включает капчу",
        "cmd_type": 1,
        "cmd_list": "captcha",
        "llm_help": "Капча новым участникам.",
    },
    "/notify_join_request": {"info": "Оповещать о заявках на вступление", "cmd_type": 2, "cmd_list": "notify_join"},
    "/set_hidden": {"info": "Секретная настройка", "cmd_type": 1, "cmd_list": "moderate", "hidden": True},
    "/balance": {"info": "Показать баланс", "llm_help": "Деньги и мульки чата."},
    "/fee": {"info": "показать комиссию"},
    "/admin": {"info": "Admin panel"},
}


def _context(commands=COMMANDS) -> SimpleNamespace:
    """The registry and the feature flags of a chat, over an in-memory store."""
    config_service = ConfigService(FakeConfigRepositoryProtocol())
    registry = CommandRegistryService()
    registry.load_commands(commands)
    return SimpleNamespace(
        command_registry=registry,
        feature_flags=FeatureFlagsService(config_service),
        config_service=config_service,
    )


def _private_context() -> SimpleNamespace:
    """The context of a private chat: the same services plus the database."""
    context = _context()
    context.db_service = FakeDatabaseService()
    return context


async def _seed_admins(db_service) -> None:
    """The user administers MY_CHAT; somebody else administers OTHER_CHAT."""
    await db_service.save_bot_value(MY_CHAT, BotValueTypes.Admins, json.dumps([USER_ID, 777]))
    await db_service.save_bot_value(OTHER_CHAT, BotValueTypes.Admins, json.dumps([777]))
    db_service.set_chat(MY_CHAT, "Monte Libero")


def _find(context: SimpleNamespace, query: str, chat_id: int = CHAT_ID) -> dict:
    return find_command(
        context.command_registry, context.feature_flags, context.config_service, chat_id, {"query": query}
    )


def _names(result: dict) -> list[str]:
    assert result["found"] is True
    return [command["name"] for command in result["commands"]]


async def _settings(context: SimpleNamespace, chat_id: int = CHAT_ID, arguments: dict | None = None) -> dict:
    return await get_chat_settings(
        context.command_registry,
        context.feature_flags,
        context.config_service,
        None,
        chat_id,
        None,
        arguments or {},
    )


def test_the_name_outranks_the_text():
    context = _context()
    context.command_registry.register_command(
        name="/history", description="История", llm_help="Shows the balance history"
    )

    assert _names(_find(context, "balance")) == ["/balance", "/history"]


def test_words_of_the_description_and_help_match_by_stem():
    assert _names(_find(_context(), "капчу новыми участниками")) == ["/set_captcha"]


def test_russian_endings_do_not_hide_a_command():
    assert _names(_find(_context(), "заявки")) == ["/notify_join_request"]


def test_short_words_count_for_the_name_only():
    context = _context()

    assert _names(_find(context, "fee")) == ["/fee"]
    assert _find(context, "как дела") == {"found": False}


def test_hidden_commands_never_show_up():
    context = _context()

    assert _find(context, "секретная настройка") == {"found": False}
    assert _find(context, "hidden") == {"found": False}


def test_at_most_three_matches_strongest_first():
    context = _context()
    for name in ("/spam_b", "/spam_c", "/spam_d"):
        context.command_registry.register_command(name=name, description="Защита от спама")

    assert _names(_find(context, "спам")) == ["/spam_b", "/spam_c", "/spam_d"]


def test_without_a_long_description_the_short_one_is_returned():
    command = _find(_context(), "комиссию")["commands"][0]

    assert command == {"name": "/fee", "info": "показать комиссию", "llm_help": "показать комиссию"}


def test_an_empty_query_finds_nothing():
    context = _context()

    assert _find(context, "") == {"found": False}
    assert find_command(context.command_registry, None, None, CHAT_ID, {}) == {"found": False}


def test_toggle_state_belongs_to_the_chat_itself():
    context = _context()
    context.feature_flags.enable(CHAT_ID, "captcha")

    assert _find(context, "капчу")["commands"][0]["state"] == {"feature": "captcha", "enabled": True}
    assert _find(context, "капчу", chat_id=OTHER_CHAT)["commands"][0]["state"] == {
        "feature": "captcha",
        "enabled": False,
    }


def test_enabled_setting_carries_its_parameter():
    context = _context()
    context.config_service.save_value(CHAT_ID, BotValueTypes.NotifyJoin, "-100555")

    assert _find(context, "заявки")["commands"][0]["state"] == {
        "feature": "notify_join",
        "enabled": True,
        "value": "-100555",
    }


def test_plain_commands_have_no_state():
    assert "state" not in _find(_context(), "balance")["commands"][0]


def test_an_unreadable_parameter_does_not_hide_the_setting():
    context = _context()
    context.feature_flags.enable(CHAT_ID, "captcha")

    def broken(*args, **kwargs):
        raise RuntimeError("storage is down")

    context.config_service = SimpleNamespace(load_value=broken)

    assert _find(context, "капчу")["commands"][0]["state"] == {"feature": "captcha", "enabled": True}


@pytest.mark.asyncio
async def test_settings_table_lists_every_setting_with_its_command():
    context = _context()
    context.feature_flags.enable(CHAT_ID, "captcha")

    result = await _settings(context)

    assert result["full_settings_command"] == "/admin"
    assert [entry["feature"] for entry in result["settings"]] == list(FEATURE_TO_ENUM)
    by_feature = {entry["feature"]: entry for entry in result["settings"]}
    assert by_feature["captcha"] == {
        "feature": "captcha",
        "enabled": True,
        "command": "/set_captcha",
        "info": "Включает капчу",
    }
    assert by_feature["notify_join"] == {
        "feature": "notify_join",
        "enabled": False,
        "command": "/notify_join_request",
        "info": "Оповещать о заявках на вступление",
    }
    # A setting whose command is hidden, and one without a command, are shown bare
    assert by_feature["moderate"] == {"feature": "moderate", "enabled": False}
    assert by_feature["selfmod"] == {"feature": "selfmod", "enabled": False}


@pytest.mark.asyncio
async def test_enabled_setting_shows_its_parameter_in_the_table():
    context = _context()
    context.config_service.save_value(CHAT_ID, BotValueTypes.NotifyJoin, "-100555")

    by_feature = {entry["feature"]: entry for entry in (await _settings(context))["settings"]}

    assert by_feature["notify_join"]["value"] == "-100555"


@pytest.mark.asyncio
async def test_no_admin_panel_no_hint():
    commands = {name: data for name, data in COMMANDS.items() if name != "/admin"}

    assert "full_settings_command" not in await _settings(_context(commands))


def test_no_tools_until_the_registry_and_the_flags_exist():
    assert dialogue_tools(SimpleNamespace(), CHAT_ID) == []
    assert dialogue_tools(SimpleNamespace(command_registry=CommandRegistryService()), CHAT_ID) == []


@pytest.mark.asyncio
async def test_the_tools_of_a_chat_answer_through_their_handlers():
    tools = dialogue_tools(_context(), CHAT_ID)
    by_name = {tool.name: tool for tool in tools}

    assert [tool.name for tool in tools] == ["find_command", "get_chat_settings"]
    assert [tool.schema()["type"] for tool in tools] == ["function", "function"]
    assert by_name["find_command"].handler({"query": "капчу"})["commands"][0]["name"] == "/set_captcha"
    assert len((await by_name["get_chat_settings"].handler({}))["settings"]) == len(FEATURE_TO_ENUM)


def test_tools_work_without_a_config_service():
    context = _context()
    context.feature_flags.enable(CHAT_ID, "captcha")
    tools = dialogue_tools(
        SimpleNamespace(command_registry=context.command_registry, feature_flags=context.feature_flags), CHAT_ID
    )

    assert tools[0].handler({"query": "капчу"})["commands"][0]["state"] == {"feature": "captcha", "enabled": True}


@pytest.mark.asyncio
async def test_join_request_captcha_is_registered_as_the_switch_of_its_setting():
    """The decorator links the command to its flag: the settings table names it, inline shows its state."""
    import routers.multi_handler  # noqa: F401  (the decorators register the commands at import)

    pending = get_pending_commands()["/join_request_captcha"]
    assert (pending["cmd_type"], pending["cmd_list"]) == (1, "join_request_captcha")

    settings = (await _settings(_context({"/join_request_captcha": pending})))["settings"]
    by_feature = {entry["feature"]: entry for entry in settings}
    assert by_feature["join_request_captcha"]["command"] == "/join_request_captcha"


@pytest.mark.asyncio
async def test_private_chat_gets_the_admin_chats_of_the_user_with_stored_titles():
    context = _private_context()
    await _seed_admins(context.db_service)
    context.db_service.set_chat(OTHER_CHAT, "Чужой чат")

    tools = {tool.name: tool for tool in dialogue_tools(context, USER_ID)}

    assert list(tools) == ["find_command", "get_chat_settings", "list_admin_chats"]
    assert await tools["list_admin_chats"].handler({}) == {"chats": [{"chat_id": MY_CHAT, "title": "Monte Libero"}]}


@pytest.mark.asyncio
async def test_a_chat_without_a_stored_title_comes_by_id_and_inaccessible_chats_are_skipped():
    context = _private_context()
    untitled, lost = -100300, -100400
    for chat_id in (MY_CHAT, untitled, lost):
        await context.db_service.save_bot_value(chat_id, BotValueTypes.Admins, json.dumps([USER_ID]))
    await context.db_service.save_bot_value(0, BotValueTypes.Inaccessible, json.dumps([lost]))

    tools = {tool.name: tool for tool in dialogue_tools(context, USER_ID)}

    assert await tools["list_admin_chats"].handler({}) == {
        "chats": [{"chat_id": untitled, "title": None}, {"chat_id": MY_CHAT, "title": None}]
    }


@pytest.mark.asyncio
async def test_settings_of_another_chat_come_only_from_the_users_admin_chats():
    context = _private_context()
    await _seed_admins(context.db_service)
    context.feature_flags.enable(MY_CHAT, "captcha")
    tools = {tool.name: tool for tool in dialogue_tools(context, USER_ID)}

    mine = await tools["get_chat_settings"].handler({"chat_id": str(MY_CHAT)})
    assert mine["chat_id"] == MY_CHAT
    assert {entry["feature"]: entry for entry in mine["settings"]}["captcha"]["enabled"] is True
    assert "error" in await tools["get_chat_settings"].handler({"chat_id": OTHER_CHAT})
    assert "error" in await tools["get_chat_settings"].handler({"chat_id": "Monte Libero"})
    # Without the argument the private chat itself is meant
    assert (await tools["get_chat_settings"].handler({}))["chat_id"] == USER_ID


@pytest.mark.asyncio
async def test_group_chat_keeps_two_tools_and_its_own_settings_only():
    context = _private_context()
    await _seed_admins(context.db_service)
    tools = {tool.name: tool for tool in dialogue_tools(context, MY_CHAT)}

    assert list(tools) == ["find_command", "get_chat_settings"]
    assert "error" in await tools["get_chat_settings"].handler({"chat_id": OTHER_CHAT})
    assert (await tools["get_chat_settings"].handler({}))["chat_id"] == MY_CHAT


@pytest.mark.asyncio
async def test_private_chat_without_a_database_gets_no_admin_chats():
    tools = {tool.name: tool for tool in dialogue_tools(_context(), USER_ID)}

    assert list(tools) == ["find_command", "get_chat_settings"]
    assert "error" in await tools["get_chat_settings"].handler({"chat_id": MY_CHAT})


def test_answer_review_asks_to_correct_the_commands_the_bot_lacks():
    review = answer_review(_context().command_registry)

    assert review("Включите /set_captcha, /fee или /balance@myMTLbot.") is None
    assert review("Включите /set_join_request_captcha, /Set_Captcha и /no_such_command@bot") == (
        "В твоём ответе есть несуществующие команды: /no_such_command, /set_join_request_captcha. "
        "Таких команд у бота нет. Напиши ответ заново, заменив их настоящими командами "
        "(найди их через инструменты) или убрав. Больше ничего не меняй."
    )


def test_answer_review_ignores_what_is_not_a_command():
    review = answer_review(_context().command_registry)

    assert review("https://t.me/c/1234567890/42, дата 22/12/2026, путь /usr/bin, команда /tr") is None
    assert review(None) is None
    assert answer_review(None) is None
