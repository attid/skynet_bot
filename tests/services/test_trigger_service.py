"""Tests for services/trigger_service.py — hashtag triggers loaded from Grist.

Grist access goes through the local mock server (``mock_grist``) and the real
``GristService`` client, so URL building and record flattening are exercised too.
"""

import datetime
import json
import re

import pytest
from aiogram import types

from other.grist_tools import MTLGrist
from services.external_services import GristService
from services.trigger_service import (
    TriggerService,
    extract_hashtags,
    normalize_hashtag,
    reference_ids,
    split_hashtags,
)
from tests.conftest import get_free_port

CHAT_ID = -1001
OTHER_CHAT_ID = -1002
HASHTAG_RE = re.compile(r"#[^\s#]+")


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def grist_tables(monkeypatch, grist_server_config):
    """Point both trigger tables at the local mock Grist server."""
    base_url = f"{grist_server_config['url']}/api/docs"
    monkeypatch.setattr(MTLGrist.TRIGGERS, "base_url", base_url)
    monkeypatch.setattr(MTLGrist.MTL_ADMINS_MEDIA, "base_url", base_url)


@pytest.fixture(autouse=True)
async def reset_grist_session():
    """The shared Grist HTTP session belongs to one event loop: drop it around tests."""
    from other.grist_tools import grist_session_manager

    await grist_session_manager.close()
    yield
    await grist_session_manager.close()


def seed_media(mock_grist, rows):
    mock_grist.add_records(
        MTLGrist.MTL_ADMINS_MEDIA.table_name,
        [{"id": row_id, "fields": fields} for row_id, fields in rows],
    )


def seed_triggers(mock_grist, rows):
    mock_grist.add_records(
        MTLGrist.TRIGGERS.table_name,
        [{"id": row_id, "fields": fields} for row_id, fields in rows],
    )


def default_media(mock_grist):
    seed_media(
        mock_grist,
        [
            (1, {"Name": "Chat", "Platform": "Telegram", "TgId": CHAT_ID}),
            (2, {"Name": "Other", "Platform": "Telegram", "TgId": OTHER_CHAT_ID}),
            (3, {"Name": "No telegram id", "Platform": "Youtube"}),
        ],
    )


def make_service(clock=None, **kwargs) -> TriggerService:
    return TriggerService(GristService(), clock=clock or FakeClock(), **kwargs)


def entities_for(text: str) -> list[types.MessageEntity]:
    """Hashtag entities with Telegram (UTF-16) offsets."""
    return [
        types.MessageEntity(
            type="hashtag",
            offset=len(text[: match.start()].encode("utf-16-le")) // 2,
            length=len(match.group().encode("utf-16-le")) // 2,
        )
        for match in HASHTAG_RE.finditer(text)
    ]


def make_message(text: str, bot, chat_id: int = CHAT_ID, message_id: int = 5) -> types.Message:
    message = types.Message(
        message_id=message_id,
        date=datetime.datetime.now(),
        chat=types.Chat(id=chat_id, type="supergroup", title="Chat"),
        from_user=types.User(id=7, is_bot=False, first_name="User"),
        text=text,
        entities=entities_for(text),
    )
    return message.as_(bot)


# --- pure helpers ---


def test_normalize_hashtag():
    assert normalize_hashtag("#Новичкам") == "новичкам"
    assert normalize_hashtag("  #соседи ") == "соседи"
    assert normalize_hashtag("новичкам") == "новичкам"
    assert normalize_hashtag(None) == ""


def test_split_hashtags_accepts_space_and_comma_separated_values():
    assert split_hashtags("#новичкам #новичок #новым") == ["#новичкам", "#новичок", "#новым"]
    assert split_hashtags("#новичкам, #новичок;#новым") == ["#новичкам", "#новичок", "#новым"]
    assert split_hashtags("  #один  ") == ["#один"]
    assert split_hashtags(" , ; ") == []
    assert split_hashtags("") == []
    assert split_hashtags(None) == []


def test_reference_ids_accepts_grist_formats():
    assert reference_ids(["L", 1, 2]) == [1, 2]
    assert reference_ids([3, 4]) == [3, 4]
    assert reference_ids(5) == [5]
    assert reference_ids(["L"]) == []
    assert reference_ids(None) == []


def test_extract_hashtags_uses_entities_only():
    text = "Всем #Новичкам привет"
    assert extract_hashtags(text, entities_for(text)) == {"новичкам"}
    assert extract_hashtags(text, None) == set()
    assert extract_hashtags(None, entities_for("#новичкам")) == set()


def test_extract_hashtags_handles_emoji_before_hashtag():
    text = "🔥🔥 #соседи"
    assert extract_hashtags(text, entities_for(text)) == {"соседи"}


# --- loading ---


async def test_reload_maps_reference_list_to_chat_ids(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(
        mock_grist,
        [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1, 2], "Text": "Правила чата"})],
    )
    service = make_service()

    assert await service.reload() is True

    for chat_id in (CHAT_ID, OTHER_CHAT_ID):
        trigger = await service.find(chat_id, "привет #новичкам", entities_for("привет #новичкам"))
        assert trigger is not None
        assert trigger.text == "Правила чата"
        assert trigger.row_id == 1

    # Media is requested only for the rows the trigger references, not the whole table
    media_requests = [
        request for request in mock_grist.requests if request["table"] == MTLGrist.MTL_ADMINS_MEDIA.table_name
    ]
    assert [request["filter"] for request in media_requests] == [{"id": [1, 2]}]

    # Media row without a numeric TgId is not a chat
    assert await service.list_for_chat(0) == []


async def test_media_is_requested_only_for_referenced_rows(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1, 3], "Text": "ок"})])
    service = make_service()

    assert await service.reload() is True

    media_requests = [
        request for request in mock_grist.requests if request["table"] == MTLGrist.MTL_ADMINS_MEDIA.table_name
    ]
    assert len(media_requests) == 1
    assert media_requests[0]["filter"] == {"id": [1, 3]}  # sorted, Media 2 is not referenced
    text = "#новичкам"
    assert (await service.find(CHAT_ID, text, entities_for(text))).text == "ок"
    assert await service.find(OTHER_CHAT_ID, text, entities_for(text)) is None


async def test_without_enabled_triggers_media_is_not_requested(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": False, "Hashtag": "#выключен", "Chats": ["L", 1], "Text": "нет"})])
    service = make_service()

    assert await service.reload() is True

    assert [(request["table"], request["method"]) for request in mock_grist.requests] == [
        (MTLGrist.TRIGGERS.table_name, "GET")
    ]
    assert await service.list_for_chat(CHAT_ID) == []


async def test_grist_service_fetch_data_passes_filter_as_filter(mock_grist, grist_tables):
    default_media(mock_grist)

    rows = await GristService().fetch_data(MTLGrist.MTL_ADMINS_MEDIA, {"id": [2]})

    assert [row["id"] for row in rows] == [2]
    assert mock_grist.requests[-1]["filter"] == {"id": [2]}


async def test_disabled_and_invalid_rows_are_skipped(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(
        mock_grist,
        [
            (1, {"Enabled": False, "Hashtag": "#выключен", "Chats": ["L", 1], "Text": "нельзя"}),
            (2, {"Enabled": True, "Hashtag": "", "Chats": ["L", 1], "Text": "нет хештега"}),
            (3, {"Enabled": True, "Hashtag": "#неттекста", "Chats": ["L", 1], "Text": ""}),
            (4, {"Enabled": True, "Hashtag": "#нетчата", "Chats": ["L", 3], "Text": "чат без TgId"}),
            (5, {"Enabled": True, "Hashtag": "#рабочий", "Chats": ["L", 1], "Text": "ок"}),
            (6, {"Enabled": True, "Hashtag": " , ;", "Chats": ["L", 1], "Text": "только разделители"}),
        ],
    )
    service = make_service()
    await service.reload()

    triggers = await service.list_for_chat(CHAT_ID)
    assert [trigger.hashtag for trigger in triggers] == ["#рабочий"]


async def test_find_is_case_insensitive_and_ignores_lookalikes(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "ок"})])
    service = make_service()

    assert await service.find(CHAT_ID, "Всем #Новичкам привет", entities_for("Всем #Новичкам привет")) is not None
    # Telegram does not mark "#новичкам2" as the "#новичкам" hashtag
    assert await service.find(CHAT_ID, "#новичкам2", entities_for("#новичкам2")) is None
    assert await service.find(CHAT_ID, "просто текст", None) is None
    # captions are not supported
    assert await service.find(CHAT_ID, None, entities_for("#новичкам")) is None


async def test_find_returns_first_row_and_only_for_its_chats(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(
        mock_grist,
        [
            (2, {"Enabled": True, "Hashtag": "#соседи", "Chats": ["L", 2], "Text": "для другого чата"}),
            (1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "первый"}),
            (3, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "второй"}),
        ],
    )
    service = make_service()
    await service.reload()

    text = "#новичкам и #соседи"
    trigger = await service.find(CHAT_ID, text, entities_for(text))
    assert trigger is not None
    assert (trigger.row_id, trigger.text) == (1, "первый")

    other = await service.find(OTHER_CHAT_ID, text, entities_for(text))
    assert other is not None
    assert (other.row_id, other.text) == (2, "для другого чата")

    assert await service.find(-9999, text, entities_for(text)) is None


async def test_find_matches_any_hashtag_of_a_trigger(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(
        mock_grist,
        [(1, {"Enabled": True, "Hashtag": "#новичкам #Новичок, #новым", "Chats": ["L", 1], "Text": "Правила"})],
    )
    service = make_service()

    for text in ("#новичкам", "Всем #НоВиЧок", "вопрос #новым"):
        trigger = await service.find(CHAT_ID, text, entities_for(text))
        assert trigger is not None
        assert (trigger.row_id, trigger.text) == (1, "Правила")
        assert trigger.keys == {"новичкам", "новичок", "новым"}
        # One spelling per key, in the order written
        assert trigger.hashtags == ("#новичкам", "#Новичок", "#новым")
        assert trigger.hashtag == "#новичкам #Новичок #новым"

    # Look-alikes and other chats still do not match
    assert await service.find(CHAT_ID, "#новичок2", entities_for("#новичок2")) is None
    assert await service.find(OTHER_CHAT_ID, "#новичкам", entities_for("#новичкам")) is None


async def test_list_for_chat_shows_one_button_per_trigger(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(
        mock_grist,
        [
            (1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "первый"}),
            (2, {"Enabled": True, "Hashtag": "#новичкам #помощь", "Chats": ["L", 1], "Text": "второй"}),
            (3, {"Enabled": True, "Hashtag": "#соседи", "Chats": ["L", 1], "Text": "третий"}),
        ],
    )
    service = make_service()

    # Rows sharing a hashtag keep their own buttons; only the first one auto-answers
    triggers = await service.list_for_chat(CHAT_ID)
    assert [(trigger.row_id, trigger.hashtag) for trigger in triggers] == [
        (1, "#новичкам"),
        (2, "#новичкам #помощь"),
        (3, "#соседи"),
    ]
    text = "#помощь"
    assert (await service.find(CHAT_ID, text, entities_for(text))).text == "второй"
    assert (await service.get_for_chat(CHAT_ID, 2)).text == "второй"
    assert await service.get_for_chat(CHAT_ID, 99) is None


# --- cache and cooldown ---


async def test_cache_ttl_avoids_extra_grist_requests(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "ок"})])
    clock = FakeClock()
    service = make_service(clock=clock, ttl_seconds=30.0)
    text = "#новичкам"

    assert await service.find(CHAT_ID, text, entities_for(text)) is not None
    assert await service.find(CHAT_ID, text, entities_for(text)) is not None
    assert len(mock_grist.requests) == 2  # Media + Triggers, loaded once

    clock.advance(31)
    assert await service.find(CHAT_ID, text, entities_for(text)) is not None
    assert len(mock_grist.requests) == 4


async def test_failed_reload_keeps_cached_triggers(mock_grist, grist_tables, monkeypatch):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "ок"})])
    clock = FakeClock()
    service = make_service(clock=clock, ttl_seconds=30.0)
    text = "#новичкам"
    assert await service.find(CHAT_ID, text, entities_for(text)) is not None

    # Grist becomes unreachable: the cache must survive
    monkeypatch.setattr(MTLGrist.TRIGGERS, "base_url", f"http://localhost:{get_free_port()}/api/docs")
    monkeypatch.setattr(MTLGrist.MTL_ADMINS_MEDIA, "base_url", f"http://localhost:{get_free_port()}/api/docs")
    clock.advance(31)

    assert await service.reload() is False
    trigger = await service.find(CHAT_ID, text, entities_for(text))
    assert trigger is not None
    assert trigger.text == "ок"


async def test_cooldown_expires(mock_grist, grist_tables):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "ок"})])
    clock = FakeClock()
    service = make_service(clock=clock, cooldown_seconds=60)

    assert service.is_cooling_down(CHAT_ID, 1) is False
    service.mark_fired(CHAT_ID, 1)
    assert service.is_cooling_down(CHAT_ID, 1) is True
    assert service.is_cooling_down(OTHER_CHAT_ID, 1) is False

    clock.advance(61)
    assert service.is_cooling_down(CHAT_ID, 1) is False


# --- answering ---


async def test_handle_replies_once_per_cooldown(mock_grist, grist_tables, mock_telegram, router_bot):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "Правила"})])
    service = make_service(cooldown_seconds=60)
    message = make_message("привет #новичкам", router_bot)

    assert await service.handle(message) is True

    sent = [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]
    assert len(sent) == 1
    assert sent[0]["data"]["text"] == "Правила"
    assert str(sent[0]["data"]["chat_id"]) == str(CHAT_ID)
    reply_parameters = sent[0]["data"]["reply_parameters"]
    if isinstance(reply_parameters, str):
        reply_parameters = json.loads(reply_parameters)
    assert reply_parameters["message_id"] == 5

    assert await service.handle(message) is False
    assert len([request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"]) == 1


async def test_handle_ignores_unknown_hashtag(mock_grist, grist_tables, mock_telegram, router_bot):
    default_media(mock_grist)
    seed_triggers(mock_grist, [(1, {"Enabled": True, "Hashtag": "#новичкам", "Chats": ["L", 1], "Text": "Правила"})])
    service = make_service()

    assert await service.handle(make_message("привет #соседи", router_bot)) is False
    assert [request for request in mock_telegram.get_requests() if request["method"] == "sendMessage"] == []
