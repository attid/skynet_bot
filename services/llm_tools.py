"""Local tools of the dialogue model: the commands of the bot and the settings of the chat.

Everything here is read-only. The model learns what a command does and whether a setting
is on, then names the command for the user to run it; the command checks the rights itself.
Telegram is never asked: chat titles come from what the bot has already stored.
"""

import json
import re
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from loguru import logger

from other.constants import BotValueTypes
from services.command_registry_service import CommandInfo
from services.feature_flags import FEATURE_TO_ENUM

if TYPE_CHECKING:
    from other.open_ai_tools import LlmTool

FIND_COMMAND_RESULTS = 3
# A query word scores by the command name first, then by the name stem, then by the description stem.
NAME_MATCH = 5
NAME_STEM = 3
TEXT_STEM = 1
# Russian words change their endings: the first letters are what survives.
STEM_LENGTH = 4
# Commands with these ``cmd_type`` values switch a chat setting kept under ``cmd_list``.
TOGGLE_TYPES = (1, 2)

FIND_COMMAND_DESCRIPTION = (
    "Поиск по командам бота Скайнет. Вызывай, когда спрашивают, что умеет бот, как работает команда, "
    "или когда человек описывает проблему, которую может решить команда (спам, уведомления, вход в чат). "
    "В ответе назови команду и объясни по данным инструмента; ничего не исполняй."
)
FIND_COMMAND_PARAMETERS = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "Имя команды или ключевые слова"}},
    "required": ["query"],
}
LIST_ADMIN_CHATS_DESCRIPTION = (
    "Список чатов, где этот пользователь — администратор, с их id. Вызывай в личке, когда "
    "спрашивают про настройки или команды в его чатах: по chat_id из списка можно запросить "
    "настройки через get_chat_settings. Ничего не исполняй."
)
GET_CHAT_SETTINGS_DESCRIPTION = (
    "Настройки бота в чате: что включено и выключено и какой командой это переключается. "
    "Вызывай, когда спрашивают про настройки чата или что можно включить. "
    "В группе chat_id не нужен — настройки берутся текущего чата. "
    "Ничего не переключай, только называй команды."
)
GET_CHAT_SETTINGS_PARAMETERS = {
    "type": "object",
    "properties": {"chat_id": {"type": "integer", "description": "ID чата из list_admin_chats; в группе не нужен"}},
}
NO_ARGUMENTS = {"type": "object", "properties": {}}
ANSWER_REVIEW_PROMPT = (
    "В твоём ответе есть несуществующие команды: {unknown}. Таких команд у бота нет. "
    "Напиши ответ заново, заменив их настоящими командами (найди их через инструменты) или убрав. "
    "Больше ничего не меняй."
)
# A command the answer names: "/name" or "/name@bot" standing alone, not a path, url or date.
_COMMAND_MENTION = re.compile(r"(?<![\w/@])/([a-z][a-z0-9_]{2,})(?:@[a-z0-9_]+)?(?![\w/])", re.IGNORECASE)

_WORD = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)


def dialogue_tools(app_context: Any, chat_id: int) -> "list[LlmTool]":
    """The tools of one dialogue turn in ``chat_id``; empty until the registry and feature flags exist.

    A private chat is the user's own: there the user may also ask about the chats they administer.
    """
    registry = getattr(app_context, "command_registry", None)
    feature_flags = getattr(app_context, "feature_flags", None)
    if registry is None or feature_flags is None:
        return []
    from other.open_ai_tools import LlmTool

    config_service = getattr(app_context, "config_service", None)
    db_service = getattr(app_context, "db_service", None)
    user_id = chat_id if chat_id > 0 else None
    tools = [
        LlmTool(
            name="find_command",
            description=FIND_COMMAND_DESCRIPTION,
            parameters=FIND_COMMAND_PARAMETERS,
            handler=partial(find_command, registry, feature_flags, config_service, chat_id),
        ),
        LlmTool(
            name="get_chat_settings",
            description=GET_CHAT_SETTINGS_DESCRIPTION,
            parameters=GET_CHAT_SETTINGS_PARAMETERS,
            handler=partial(get_chat_settings, registry, feature_flags, config_service, db_service, chat_id, user_id),
        ),
    ]
    if user_id is not None and db_service is not None:
        tools.append(
            LlmTool(
                name="list_admin_chats",
                description=LIST_ADMIN_CHATS_DESCRIPTION,
                parameters=NO_ARGUMENTS,
                handler=partial(list_admin_chats, db_service, user_id),
            )
        )
    return tools


def find_command(registry: Any, feature_flags: Any, config_service: Any, chat_id: int, arguments: dict) -> dict:
    """Up to ``FIND_COMMAND_RESULTS`` visible commands that match the query; hidden ones never come."""
    words = _words(str(arguments.get("query") or ""))
    if not words:
        return {"found": False}
    scored: list[tuple[int, CommandInfo]] = []
    for command in registry.get_all_commands().values():
        if command.hidden:
            continue
        score = _score(command, words)
        if score:
            scored.append((score, command))
    best = sorted(scored, key=lambda item: -item[0])[:FIND_COMMAND_RESULTS]
    if not best:
        return {"found": False}
    return {
        "found": True,
        "commands": [_describe(command, feature_flags, config_service, chat_id) for _, command in best],
    }


async def get_chat_settings(
    registry: Any,
    feature_flags: Any,
    config_service: Any,
    db_service: Any,
    chat_id: int,
    user_id: int | None,
    arguments: dict,
) -> dict:
    """Every setting of the chat, on or off, with the command that switches it.

    Asked in private, the chat may be one of the user's admin chats (``chat_id`` of the
    arguments); anywhere else it is the chat of the dialogue.
    """
    target = await _requested_chat(db_service, user_id, chat_id, arguments)
    if "error" in target:
        return target
    chat_id = target["chat_id"]
    features = feature_flags.get_features(chat_id)
    toggles = _toggle_commands(registry)
    settings = []
    for feature in FEATURE_TO_ENUM:
        entry: dict = {"feature": feature, "enabled": bool(getattr(features, feature, False))}
        command = toggles.get(feature)
        if command is not None:
            entry["command"] = command.name
            entry["info"] = command.description
        if entry["enabled"]:
            value = _setting_value(config_service, chat_id, feature)
            if value is not None:
                entry["value"] = value
        settings.append(entry)
    result = {"chat_id": chat_id, "settings": settings}
    admin = registry.get_command("/admin")
    if admin is not None and not admin.hidden:
        result["full_settings_command"] = admin.name
    return result


async def list_admin_chats(db_service: Any, user_id: int, arguments: dict) -> dict:
    """Chats where the user is an administrator: the same data the admin panel starts from.

    The titles are what the bot has stored; a chat without a stored title comes by id only.
    """
    inaccessible = await _inaccessible_chats(db_service)
    chats = []
    for chat_id in await _admin_chat_ids(db_service, user_id):
        if chat_id in inaccessible:
            continue
        chats.append({"chat_id": chat_id, "title": await _stored_title(db_service, chat_id)})
    return {"chats": chats}


def answer_review(registry: Any) -> Callable[[str], str | None] | None:
    """A review of the final answer: the correction the model gets when it names a command the bot lacks.

    ``None`` until the registry exists.
    """
    if registry is None:
        return None

    def review(text: str | None) -> str | None:
        known = {command.name.lstrip("/").lower() for command in registry.get_all_commands().values()}
        unknown = sorted({name.lower() for name in _COMMAND_MENTION.findall(text or "")} - known)
        if not unknown:
            return None
        return ANSWER_REVIEW_PROMPT.format(unknown=", ".join(f"/{name}" for name in unknown))

    return review


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _stem(word: str) -> str:
    return word[:STEM_LENGTH] if len(word) >= STEM_LENGTH else word


def _name_words(name: str) -> set[str]:
    """``/set_no_first_link`` → ``set_no_first_link``, ``set``, ``no``, ``first``, ``link``."""
    bare = name.lstrip("/").lower()
    return {bare, *bare.split("_")}


def _score(command: CommandInfo, words: list[str]) -> int:
    names = _name_words(command.name)
    name_stems = {_stem(word) for word in names}
    text_stems = {_stem(word) for word in _words(f"{command.description} {command.llm_help}")}
    score = 0
    for word in words:
        stem = _stem(word)
        if word in names:
            score += NAME_MATCH
        elif len(word) >= STEM_LENGTH and stem in name_stems:
            score += NAME_STEM
        elif len(word) >= STEM_LENGTH and stem in text_stems:
            score += TEXT_STEM
    return score


def _describe(command: CommandInfo, feature_flags: Any, config_service: Any, chat_id: int) -> dict:
    described: dict = {
        "name": command.name,
        "info": command.description,
        "llm_help": command.llm_help or command.description,
    }
    state = _toggle_state(command, feature_flags, config_service, chat_id)
    if state is not None:
        described["state"] = state
    return described


def _toggle_state(command: CommandInfo, feature_flags: Any, config_service: Any, chat_id: int) -> dict | None:
    """On or off in this chat for a command that switches a setting; ``None`` for any other command."""
    feature = command.cmd_list[0] if command.cmd_list else ""
    if feature_flags is None or command.cmd_type not in TOGGLE_TYPES or feature not in FEATURE_TO_ENUM:
        return None
    state: dict = {"feature": feature, "enabled": bool(feature_flags.is_enabled(chat_id, feature))}
    value = _setting_value(config_service, chat_id, feature) if state["enabled"] else None
    if value is not None:
        state["value"] = value
    return state


def _setting_value(config_service: Any, chat_id: int, feature: str) -> Any:
    """The parameter a setting was enabled with (the chat the notifications go to); ``None`` when it has none."""
    if config_service is None:
        return None
    try:
        value = config_service.load_value(chat_id, FEATURE_TO_ENUM[feature], None)
    except Exception as exc:
        # The settings table is worth showing without one value
        logger.warning(f"setting {feature} of chat {chat_id} could not be read: {type(exc).__name__}: {exc}")
        return None
    # "1" only marks the setting as on
    return None if value in (None, 1, "1", True) else value


def _toggle_commands(registry: Any) -> dict[str, CommandInfo]:
    """Settings and the command that switches each of them; hidden commands are left out."""
    toggles: dict[str, CommandInfo] = {}
    for command in registry.get_all_commands().values():
        if command.hidden or command.cmd_type not in TOGGLE_TYPES or not command.cmd_list:
            continue
        toggles.setdefault(command.cmd_list[0], command)
    return toggles


async def _requested_chat(db_service: Any, user_id: int | None, chat_id: int, arguments: dict) -> dict:
    """The chat to show: the current one, or one of the user's admin chats when asked in private."""
    requested = arguments.get("chat_id")
    if requested is None or str(requested) == str(chat_id):
        return {"chat_id": chat_id}
    if user_id is None:
        return {"error": "Настройки другого чата можно запросить только в личке с ботом"}
    try:
        requested = int(requested)
    except (TypeError, ValueError):
        return {"error": "chat_id должен быть числом"}
    if db_service is None or requested not in await _admin_chat_ids(db_service, user_id):
        return {"error": f"Чат {requested} не входит в список чатов, где вы админ"}
    return {"chat_id": requested}


async def _admin_chat_ids(db_service: Any, user_id: int) -> list[int]:
    """Chats whose stored admin list holds the user; the admin cache of the bot is loaded from the same data."""
    admins_by_chat = await db_service.get_chat_dict_by_key(BotValueTypes.Admins, True)
    mine = []
    for chat_id, admins in admins_by_chat.items():
        if isinstance(admins, list) and user_id in admins:
            mine.append(int(chat_id))
    return sorted(mine)


async def _inaccessible_chats(db_service: Any) -> set[int]:
    """Chats the bot failed to reach; the admin panel leaves them out too."""
    stored = await db_service.load_bot_value(0, BotValueTypes.Inaccessible, [])
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            stored = []
    if not isinstance(stored, list):
        return set()
    return {int(chat_id) for chat_id in stored if str(chat_id).lstrip("-").isdigit()}


async def _stored_title(db_service: Any, chat_id: int) -> str | None:
    """The title the bot has stored for the chat; ``None`` when there is none."""
    chat = await db_service.get_chat_by_id(chat_id)
    if chat is None:
        return None
    return chat.title or chat.username or None
