"""Agent API of the contract (``docs/contracts/skynet-agent-api.md``): ``services/agent_service.py``.

The server is the real aiohttp application of the service started on a test port;
Telegram and Harness are the mock servers of ``tests/conftest.py``.
"""

import asyncio
import datetime
import json

import aiohttp
import pytest
from pydantic import SecretStr
from aiohttp.test_utils import TestClient, TestServer
from aiogram import types

from other.config_reader import config
from other.constants import Agent
from other.message_reader import FetchedMessage, ReaderUnavailable, TelegramFloodWait
from other.talk_context import TalkContext
from db.repositories import AgentMessageRecord
from services.agent_history_service import AgentHistoryService, to_api
from services.agent_registry import AgentRegistry
from services.agent_file_service import FILE_LIMIT_BYTES, AgentFileService
from services.agent_service import TEXT_LIMIT, AgentService
from tests.conftest import AGENT_TOKEN
from tests.fakes import FakeDatabaseService

CHANNEL = -1003164895384
VASYA = Agent(name="Вася", owner="vasya", chat_ids=(456, 789), channel_ids=(CHANNEL,), url="http://harness:8000")
PETR = Agent(name="Пётр", owner="petr", chat_ids=(999,), url="http://harness:8000")
AUTH = {"Authorization": f"Bearer {AGENT_TOKEN}"}
MARKER = '<a href="https://skynet.eurmtl.me/a/vasya">\u200b</a>'


@pytest.fixture
def registry():
    """Two agents behind one Harness url and one token, as the list in force."""
    return AgentRegistry.fixed((VASYA, PETR))


@pytest.fixture
async def api(router_bot, memory_redis, agent_token, registry, agent_archive, message_reader):
    history = AgentHistoryService(agent_archive, registry)
    service = AgentService(
        router_bot,
        memory_redis,
        FakeDatabaseService(),
        history,
        AgentFileService(router_bot, history),
        message_reader,
        registry,
    )
    client = TestClient(TestServer(service.build_app()))
    await client.start_server()
    yield service, client
    await client.close()


async def _refused(response, status, code):
    """A refusal has the code of the contract; an invalid request also names its field."""
    assert response.status == status
    assert response.content_type == "application/json"
    body = await response.json()
    details = body.pop("details", None)
    assert body == {"ok": False, "error": code}
    return details


def _rich_requests(mock_telegram):
    return [r["data"] for r in mock_telegram.get_requests() if r["method"] == "sendRichMessage"]


def _html(data):
    """The HTML of a rich message request; aiogram sends the object as a JSON string."""
    return json.loads(data["rich_message"])["html"]


def _reply_to(data):
    return json.loads(data["reply_parameters"])["message_id"]


def _publication(**changes):
    body = {
        "agent": "vasya",
        "message_id": "1" * 32,
        "request_id": "2" * 32,
        "chat_id": 456,
        "thread_id": None,
        "reply_to_message_id": 101,
        "text": "<b>Проверил</b>. 30 × 5 = 150.",
        "parse_mode": "html",
    }
    body.update(changes)
    return body


# === Skynet -> Harness: a task ===


def _message(text="сделай транзакцию", chat_id=456, **kwargs):
    fields = {
        "from_user": types.User(id=123, is_bot=False, first_name="Иван", username="ivan"),
        "message_thread_id": None,
    }
    fields.update(kwargs)
    return types.Message(
        message_id=101,
        date=datetime.datetime.now(),
        chat=types.Chat(id=chat_id, type="supergroup", title="Group"),
        text=text,
        **fields,
    )


async def test_send_task_posts_the_contract_body(api, mock_agent, agent_server_config):
    service, _ = api
    agent = Agent(name="Вася", owner="vasya", chat_ids=(456,), url=agent_server_config["url"] + "/")
    context = TalkContext(
        quote="30 участников", reply_message_id=450, reply_text="30 участников по 5", reply_author="Пётр"
    )
    message = _message(
        reply_to_message=types.Message(
            message_id=450,
            date=datetime.datetime.now(),
            chat=types.Chat(id=456, type="supergroup"),
            from_user=types.User(id=5, is_bot=False, first_name="Пётр"),
            text="30 участников по 5",
        ),
    )

    assert await service.send_task(agent, message, "проверь расчёт", context) is True

    assert len(mock_agent.requests) == 1
    request = mock_agent.requests[0]
    assert request["path"] == "/v1/messages"
    assert request["authorization"] == f"Bearer {AGENT_TOKEN}"
    body = request["json"]
    assert len(body["request_id"]) == 32
    assert body == {
        "request_id": body["request_id"],
        "agent": "vasya",
        "chat_id": 456,
        "thread_id": None,
        "reply_to_message_id": 101,
        "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
        "text": "проверь расчёт",
        "media_group_id": None,
        "attachments": [],
        "context": {
            "quote": "30 участников",
            "reply_message_id": 450,
            "reply_text": "30 участников по 5",
            "reply_author": "Пётр",
            "media_group_id": None,
            "attachments": [],
        },
    }


async def test_send_task_of_a_channel_poster_carries_no_user_id(api, mock_agent, agent_server_config):
    service, _ = api
    agent = Agent(name="Вася", owner="vasya", chat_ids=(456,), url=agent_server_config["url"])
    message = _message(
        from_user=None, sender_chat=types.Chat(id=-1001, type="channel", title="Channel"), message_thread_id=12
    )

    assert await service.send_task(agent, message, "проверь") is True

    body = mock_agent.requests[0]["json"]
    assert body["author"] == {"user_id": None, "username": None, "full_name": None, "sender_chat_id": -1001}
    assert body["thread_id"] == 12


async def test_send_task_reports_a_rejected_or_slow_harness(api, mock_agent, agent_server_config):
    service, _ = api
    agent = Agent(name="Вася", owner="vasya", chat_ids=(456,), url=agent_server_config["url"])

    mock_agent.respond(500)
    assert await service.send_task(agent, _message(), "проверь") is False

    mock_agent.respond(202, delay=1.0)
    service.accept_timeout = 0.2
    assert await service.send_task(agent, _message(), "проверь") is False

    mock_agent.respond(403)
    assert await service.send_task(agent, _message(), "проверь") is False


async def test_send_task_needs_the_token(api, mock_agent, agent_server_config, monkeypatch):
    service, _ = api
    agent = Agent(name="Вася", owner="vasya", chat_ids=(456,), url=agent_server_config["url"])
    monkeypatch.setattr(config, "agents_auth_token", None)

    assert await service.send_task(agent, _message(), "проверь") is False
    assert mock_agent.requests == []


async def test_server_opens_only_with_a_token(router_bot, memory_redis, monkeypatch):
    service = AgentService(router_bot, memory_redis, FakeDatabaseService())
    monkeypatch.setattr(config, "agents_auth_token", None)
    assert await service.start_server(0) is False

    monkeypatch.setattr(config, "agents_auth_token", SecretStr(AGENT_TOKEN))
    assert await service.start_server(0) is True
    await service.stop_server()


# === Harness -> Skynet: the list of groups ===


async def test_chats_lists_the_groups_of_the_agent_with_stored_titles(api, mock_telegram):
    service, client = api
    service.db_service.set_chat(456, "USDM")

    response = await client.get("/agent/v1/chats", params={"agent": "vasya"}, headers=AUTH)

    assert response.status == 200
    assert await response.json() == {
        "chats": [
            {"chat_id": 456, "title": "USDM", "kind": "group"},
            {"chat_id": 789, "title": None, "kind": "group"},
            {"chat_id": CHANNEL, "title": None, "kind": "channel"},
        ]
    }

    response = await client.get("/agent/v1/chats", params={"agent": "petr"}, headers=AUTH)
    assert await response.json() == {"chats": [{"chat_id": 999, "title": None, "kind": "group"}]}
    # The titles come from the store; Telegram is not asked
    assert mock_telegram.get_requests() == []


async def test_chats_needs_the_token_and_a_known_agent(api):
    _, client = api

    response = await client.get("/agent/v1/chats", params={"agent": "vasya"})
    assert response.status == 401
    assert await response.json() == {"ok": False, "error": "unauthorized"}

    response = await client.get("/agent/v1/chats", params={"agent": "nobody"}, headers=AUTH)
    assert response.status == 403
    assert await response.json() == {"ok": False, "error": "agent_forbidden"}

    response = await client.get("/agent/v1/chats", headers=AUTH)
    assert response.status == 403


# === Harness -> Skynet: a publication ===


async def test_publish_sends_one_rich_message_with_the_marker(api, mock_telegram):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="Отчёт\n<b>готов</b>", reply_to_message_id=None), headers=AUTH
    )

    assert response.status == 200
    assert await response.json() == {"ok": True, "message_id": 1001, "chat_id": 456}
    sent = _rich_requests(mock_telegram)
    assert len(sent) == 1
    assert _html(sent[0]) == "<b>Вася:</b><br>Отчёт<br><b>готов</b>" + MARKER  # the signature line goes first
    assert sent[0]["chat_id"] == "456"
    assert "message_thread_id" not in sent[0]
    assert "reply_parameters" not in sent[0]


async def test_publish_answers_in_the_topic_of_the_task(api, mock_telegram):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(thread_id=77, reply_to_message_id=555), headers=AUTH
    )

    assert response.status == 200
    sent = _rich_requests(mock_telegram)[0]
    assert sent["message_thread_id"] == "77"
    assert _reply_to(sent) == 555


async def test_publish_escapes_plain_text_and_keeps_line_breaks(api, mock_telegram):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="a < b\nи & c", parse_mode=None), headers=AUTH
    )

    assert response.status == 200
    assert _html(_rich_requests(mock_telegram)[0]) == "<b>Вася:</b><br>a &lt; b<br>и &amp; c" + MARKER


async def test_publish_accepts_text_up_to_the_limit(api, mock_telegram):
    _, client = api

    response = await client.post("/agent/v1/messages", json=_publication(text="x" * TEXT_LIMIT), headers=AUTH)

    assert response.status == 200
    assert len(_rich_requests(mock_telegram)) == 1


async def test_publish_needs_the_token(api, mock_telegram):
    _, client = api

    response = await client.post("/agent/v1/messages", json=_publication())
    assert response.status == 401
    assert await response.json() == {"ok": False, "error": "unauthorized"}

    response = await client.post("/agent/v1/messages", json=_publication(), headers={"Authorization": "Bearer other"})
    assert response.status == 401
    assert mock_telegram.get_requests() == []


async def test_publish_refuses_a_foreign_chat_and_an_unknown_agent(api, mock_telegram, memory_redis):
    _, client = api

    response = await client.post("/agent/v1/messages", json=_publication(agent="petr"), headers=AUTH)
    assert response.status == 403
    assert await response.json() == {"ok": False, "error": "chat_forbidden"}

    response = await client.post("/agent/v1/messages", json=_publication(agent="nobody"), headers=AUTH)
    assert response.status == 403
    assert await response.json() == {"ok": False, "error": "agent_forbidden"}

    # A refusal has no side effects: nothing is sent, no key is reserved
    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


@pytest.mark.parametrize(
    "changes, error",
    [
        ({"message_id": None}, "invalid_request"),
        ({"message_id": "has space"}, "invalid_request"),
        ({"text": ""}, "invalid_request"),
        ({"text": 5}, "invalid_request"),
        ({"parse_mode": "markdown"}, "invalid_request"),
        ({"chat_id": "456"}, "invalid_request"),
        ({"chat_id": True}, "invalid_request"),
        ({"thread_id": "x"}, "invalid_request"),
        ({"reply_to_message_id": 1.5}, "invalid_request"),
        ({"request_id": ["2"] * 32}, "invalid_request"),
        ({"text": "x" * (TEXT_LIMIT + 1)}, "text_too_long"),
    ],
)
async def test_publish_rejects_invalid_fields(api, mock_telegram, memory_redis, changes, error):
    _, client = api

    response = await client.post("/agent/v1/messages", json=_publication(**changes), headers=AUTH)

    assert response.status == 400
    body = await response.json()
    details = body.pop("details", None)
    assert body == {"ok": False, "error": error}
    if error == "invalid_request":
        assert details  # the field that failed is named
    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


@pytest.mark.parametrize("body", ["[1, 2]", "not json", ""])
async def test_publish_rejects_a_body_that_is_not_a_json_object(api, mock_telegram, body):
    _, client = api

    response = await client.post("/agent/v1/messages", data=body, headers={**AUTH, "Content-Type": "application/json"})

    assert response.status == 400
    details = await _refused(response, 400, "invalid_request")
    assert details  # the field that failed is named
    assert mock_telegram.get_requests() == []


async def test_publish_deduplicates_by_agent_and_message_id(api, mock_telegram):
    _, client = api

    first = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)
    repeat = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)

    assert await first.json() == {"ok": True, "message_id": 1001, "chat_id": 456}
    assert repeat.status == 200
    assert await repeat.json() == {"ok": False, "duplicate": True}
    assert len(_rich_requests(mock_telegram)) == 1

    # The same message_id of another agent is another publication
    other = await client.post("/agent/v1/messages", json=_publication(agent="petr", chat_id=999), headers=AUTH)
    assert await other.json() == {"ok": True, "message_id": 1002, "chat_id": 999}
    assert len(_rich_requests(mock_telegram)) == 2


async def test_two_results_of_one_task_are_both_published(api, mock_telegram):
    _, client = api

    first = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)
    second = await client.post("/agent/v1/messages", json=_publication(message_id="3" * 32), headers=AUTH)

    assert await first.json() == {"ok": True, "message_id": 1001, "chat_id": 456}
    assert await second.json() == {"ok": True, "message_id": 1002, "chat_id": 456}
    assert len(_rich_requests(mock_telegram)) == 2


async def test_proactive_publication_needs_no_request_or_reply(api, mock_telegram):
    _, client = api

    response = await client.post(
        "/agent/v1/messages",
        json=_publication(
            message_id="4" * 32,
            request_id=None,
            reply_to_message_id=None,
            thread_id=12,
            text="Отчёт за неделю готов.",
            parse_mode=None,
        ),
        headers=AUTH,
    )

    assert response.status == 200
    sent = _rich_requests(mock_telegram)[0]
    assert sent["message_thread_id"] == "12"
    assert "reply_parameters" not in sent
    assert _html(sent) == "<b>Вася:</b><br>Отчёт за неделю готов." + MARKER


async def test_markup_error_falls_back_to_plain_text(api, mock_telegram):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities: Unsupported start tag")

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="Итог: <custom>150</custom>"), headers=AUTH
    )

    assert response.status == 200
    sent = _rich_requests(mock_telegram)
    assert [_html(request) for request in sent] == [
        "<b>Вася:</b><br>Итог: <custom>150</custom>" + MARKER,
        "<b>Вася:</b><br>Итог: 150" + MARKER,  # the signature survives the plain fallback
    ]


async def test_a_rejected_plain_text_is_not_retried(api, mock_telegram):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities")

    response = await client.post("/agent/v1/messages", json=_publication(parse_mode=None), headers=AUTH)

    assert response.status == 500
    assert await response.json() == {"ok": False, "error": "delivery_failed"}
    assert len(_rich_requests(mock_telegram)) == 1


async def test_delivery_failure_is_reported_and_the_repeat_stays_silent(api, mock_telegram):
    _, client = api
    # Not a markup problem: the addressee is wrong, a plain retry would not help
    mock_telegram.add_response(
        "sendRichMessage", {"ok": False, "description": "Bad Request: message to reply not found"}, status=400
    )

    response = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)

    assert response.status == 500
    assert await response.json() == {"ok": False, "error": "delivery_failed"}
    assert len(_rich_requests(mock_telegram)) == 1

    # The key stays reserved: a repeat does not publish a second time
    mock_telegram.custom_responses.pop("sendRichMessage")
    repeat = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)
    assert await repeat.json() == {"ok": False, "duplicate": True}
    assert len(_rich_requests(mock_telegram)) == 1


# === Harness -> Skynet: the history of a group ===

HISTORY = "/agent/v1/history"
UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 12, 26, 12, 0, 0, tzinfo=UTC)
DOCUMENT = {"type": "document", "file_id": "x", "file_unique_id": "ux", "name": None, "mime_type": None, "size": 1}


def _stored(chat_id, message_id, minutes=0, **changes):
    fields = dict(
        chat_id=chat_id,
        message_id=message_id,
        date=T0 + datetime.timedelta(minutes=minutes),
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=123,
        username="ivan",
        full_name="Иван",
        sender_chat_id=None,
        text=f"сообщение {message_id}",
        reply_to_message_id=None,
        media_group_id=None,
        attachments=[],
    )
    fields.update(changes)
    return AgentMessageRecord(**fields)


def _seed(archive, *records):
    for record in records:
        archive.records[(record.chat_id, record.message_id)] = record


async def test_history_is_refused_before_anything_is_read(api, agent_archive):
    _, client = api
    mine = {"agent": "vasya", "chat_id": "456"}

    assert (await client.get(HISTORY, params=mine)).status == 401
    assert (await client.get(HISTORY, params={"agent": "nobody", "chat_id": "456"}, headers=AUTH)).status == 403
    assert (await client.get(HISTORY, params={"agent": "vasya"}, headers=AUTH)).status == 400
    assert (await client.get(HISTORY, params={"agent": "vasya", "chat_id": "abc"}, headers=AUTH)).status == 400
    foreign = await client.get(HISTORY, params={"agent": "vasya", "chat_id": "999"}, headers=AUTH)
    assert foreign.status == 403
    assert await foreign.json() == {"ok": False, "error": "chat_forbidden"}

    assert agent_archive.calls == []


async def test_history_pages_through_one_chat_oldest_first(api, agent_archive):
    _, client = api
    _seed(
        agent_archive,
        _stored(456, 3, minutes=3),
        _stored(456, 1),
        _stored(456, 2, minutes=1),
        _stored(789, 9),
    )
    mine = {"agent": "vasya", "chat_id": "456", "limit": "2"}

    first = await (await client.get(HISTORY, params=mine, headers=AUTH)).json()
    second = await (await client.get(HISTORY, params={**mine, "cursor": first["next_cursor"]}, headers=AUTH)).json()

    assert [message["message_id"] for message in first["messages"]] == [1, 2]
    assert first["chat_id"] == 456 and first["next_cursor"]
    assert [message["message_id"] for message in second["messages"]] == [3]
    assert second["next_cursor"] is None

    # The other group of the same agent is a separate archive
    other = await (await client.get(HISTORY, params={"agent": "vasya", "chat_id": "789"}, headers=AUTH)).json()
    assert [message["message_id"] for message in other["messages"]] == [9]


async def test_history_applies_the_filters_together(api, agent_archive):
    _, client = api
    _seed(
        agent_archive,
        _stored(456, 1, user_id=123),
        _stored(456, 2, user_id=456),
        _stored(456, 3, user_id=123, attachments=[DOCUMENT], media_group_id="55"),
        _stored(456, 4, minutes=10_000, user_id=777),  # the next day
    )

    async def ids(**extra):
        response = await client.get(HISTORY, params={"agent": "vasya", "chat_id": "456", **extra}, headers=AUTH)
        assert response.status == 200
        return [message["message_id"] for message in (await response.json())["messages"]]

    assert await ids() == [1, 2, 3, 4]
    assert await ids(date="2026-12-26") == [1, 2, 3]
    assert await ids(**{"from": "2026-12-27"}) == [4]
    assert await ids(**{"from": "2026-12-20", "to": "2026-12-27"}) == [1, 2, 3]
    assert await ids(user_id="123") == [1, 3]
    assert await ids(files_only="true") == [3]
    assert await ids(media_group_id="55") == [3]
    assert await ids(date="2026-12-26", user_id="456") == [2]
    assert await ids(user_id="999") == []


@pytest.mark.parametrize(
    "extra",
    [
        {"date": "2026-13-40"},
        {"date": "2026-12-26", "from": "2026-12-20"},
        {"from": "soon"},
        {"limit": "0"},
        {"limit": "501"},
        {"limit": "abc"},
        {"cursor": "%%%"},
        {"cursor": "eyJub3RpbmciOiAxfQ"},
        {"user_id": "ivan"},
        {"files_only": "maybe"},
    ],
)
async def test_history_rejects_what_it_cannot_read(api, agent_archive, extra):
    _, client = api

    response = await client.get(HISTORY, params={"agent": "vasya", "chat_id": "456", **extra}, headers=AUTH)

    assert response.status == 400
    details = await _refused(response, 400, "invalid_request")
    assert details  # the field that failed is named
    assert agent_archive.calls == []


async def test_history_answer_has_the_shape_of_the_contract(api, agent_archive):
    _, client = api
    document = {
        "type": "document",
        "file_id": "BQACAg_example",
        "file_unique_id": "AgAD_example",
        "name": "register.xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "size": 145236,
    }
    _seed(
        agent_archive,
        _stored(
            456,
            501,
            date=datetime.datetime(2026, 12, 26, 15, 32, tzinfo=UTC),
            text="Реестр за декабрь",
            media_group_id="987654321",
            attachments=[document],
        ),
    )

    response = await client.get(
        HISTORY,
        params={"agent": "vasya", "chat_id": "456", "from": "2026-12-20", "to": "2026-12-27", "files_only": "true"},
        headers=AUTH,
    )

    assert response.status == 200
    assert await response.json() == {
        "chat_id": 456,
        "messages": [
            {
                "message_id": 501,
                "date": "2026-12-26T15:32:00Z",
                "edited_at": None,
                "thread_id": None,
                "author": {"user_id": 123, "username": "ivan", "full_name": "Иван"},
                "text": "Реестр за декабрь",
                "reply_to_message_id": None,
                "media_group_id": "987654321",
                "attachments": [document],
            }
        ],
        "next_cursor": None,
    }


# === Harness -> Skynet: one message by its id ===

MESSAGE = "/agent/v1/history/{}"
LINK = {"text": "регламент", "url": "https://t.me/c/1800264199/12"}


def _fetched(message_id, chat_id=456, **changes):
    """What the bot's session gives for a message the archive lacks."""
    return FetchedMessage(record=_stored(chat_id, message_id, **changes), links=[LINK])


async def _get(client, message_id, agent="vasya", chat_id=456):
    return await client.get(MESSAGE.format(message_id), params={"agent": agent, "chat_id": str(chat_id)}, headers=AUTH)


async def test_a_message_of_the_archive_is_returned_without_telegram(api, agent_archive, message_reader):
    _, client = api
    kept = _stored(456, 501, text="Инструкция")
    _seed(agent_archive, kept)

    response = await _get(client, 501)

    assert response.status == 200
    assert await response.json() == {"chat_id": 456, "message": to_api(kept), "links": []}
    assert message_reader.calls == []
    assert agent_archive.calls == [("find_message", 456, 501)]


async def test_a_message_the_archive_lacks_is_read_and_kept(api, agent_archive, message_reader):
    _, client = api
    message_reader.messages[(456, 777)] = _fetched(777, text="Старый регламент", attachments=[DOCUMENT])

    response = await _get(client, 777)

    assert response.status == 200
    body = await response.json()
    assert body["chat_id"] == 456
    assert body["message"] == to_api(_stored(456, 777, text="Старый регламент", attachments=[DOCUMENT]))
    assert body["links"] == [LINK]
    assert message_reader.calls == [(456, 777)]
    kept = agent_archive.of(777)
    assert kept.text == "Старый регламент" and kept.attachments == [DOCUMENT]
    assert agent_archive.calls == [("find_message", 456, 777), ("upsert", 456, 777)]

    # The next ask is served from the archive: Telegram is not asked again, and the
    # links are gone with it, as the archive keeps plain text.
    again = await _get(client, 777)
    assert again.status == 200
    body = await again.json()
    assert body["message"]["message_id"] == 777 and body["links"] == []
    assert message_reader.calls == [(456, 777)]


async def test_a_message_nobody_has_is_unavailable(api, agent_archive, message_reader):
    _, client = api

    response = await _get(client, 555)

    await _refused(response, 404, "message_unavailable")
    assert message_reader.calls == [(456, 555)]
    assert agent_archive.records == {}


async def test_a_message_is_refused_before_anything_is_read(api, agent_archive, message_reader):
    _, client = api

    no_token = await client.get(MESSAGE.format(501), params={"agent": "vasya", "chat_id": "456"})
    assert no_token.status == 401
    assert (await _get(client, 501, agent="nobody")).status == 403
    missing_chat = await client.get(MESSAGE.format(501), params={"agent": "vasya"}, headers=AUTH)
    assert missing_chat.status == 400
    foreign = await _get(client, 501, chat_id=999)
    await _refused(foreign, 403, "chat_forbidden")
    for bad in ("abc", "0", "-5", "12x"):
        response = await client.get(MESSAGE.format(bad), params={"agent": "vasya", "chat_id": "456"}, headers=AUTH)
        await _refused(response, 400, "invalid_request")

    assert message_reader.calls == []
    assert agent_archive.calls == []


async def test_telegram_reads_are_limited_per_agent_and_the_window_passes(api, message_reader):
    service, client = api
    service.fetch_limit = 2
    service.fetch_window = 0.05

    # A deleted id counts as well: Telegram was asked.
    assert (await _get(client, 5)).status == 404
    assert (await _get(client, 6)).status == 404
    refused = await _get(client, 7)
    assert refused.status == 429
    body = await refused.json()
    assert body["ok"] is False and body["error"] == "rate_limited" and 1 <= body["retry_after"] <= 3600
    assert message_reader.calls == [(456, 5), (456, 6)]  # the refused ask never reached Telegram

    # Another agent has a count of its own
    assert (await _get(client, 5, agent="petr", chat_id=999)).status == 404
    assert message_reader.calls[-1] == (999, 5)

    # Once the window has passed, the reads fit again
    await asyncio.sleep(0.1)
    assert (await _get(client, 7)).status == 404


async def test_a_flood_wait_of_telegram_is_passed_on(api, message_reader):
    _, client = api
    message_reader.fail = TelegramFloodWait(25)

    response = await _get(client, 5)

    assert response.status == 429
    assert await response.json() == {"ok": False, "error": "rate_limited", "retry_after": 25}


async def test_without_a_running_session_the_reader_is_unavailable(api, message_reader):
    service, client = api
    service.reader = None

    await _refused(await _get(client, 5), 503, "reader_unavailable")

    service.reader = message_reader
    message_reader.fail = ReaderUnavailable("down")
    await _refused(await _get(client, 5), 503, "reader_unavailable")

    # Any other failure of the session is the JSON internal error, never a bare 500
    message_reader.fail = RuntimeError("boom")
    await _refused(await _get(client, 5), 500, "internal_error")


async def test_a_failing_archive_does_not_fail_the_read(api, agent_archive, message_reader):
    _, client = api
    agent_archive.fail = RuntimeError("archive is down")
    message_reader.messages[(456, 9)] = _fetched(9, text="Прочитано")

    response = await _get(client, 9)

    assert response.status == 200
    assert (await response.json())["message"]["text"] == "Прочитано"
    assert agent_archive.calls == [("find_message", 456, 9), ("upsert", 456, 9)]


# === What the bot publishes lands in the archive ===


async def test_the_publication_is_archived_as_the_bot_published_it(api, mock_telegram, agent_archive):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="<b>Проверил</b>.<br>30", thread_id=77), headers=AUTH
    )

    assert response.status == 200
    record = agent_archive.of(1001, 456)
    assert record is not None
    assert record.author_type == "bot" and record.chat_id == 456
    assert record.text == "Вася:\nПроверил.\n30"  # what a reader sees, the signature included, without the marker
    assert record.reply_to_message_id == 101 and record.thread_id == 77


async def test_a_plain_publication_is_archived_verbatim(api, agent_archive):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="a < b\nи & c", parse_mode=None), headers=AUTH
    )

    assert response.status == 200
    assert agent_archive.of(1001, 456).text == "Вася:\na < b\nи & c"


async def test_the_markup_fallback_is_archived_as_plain_text(api, mock_telegram, agent_archive):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities: Unsupported start tag")

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="Итог: <custom>150</custom>"), headers=AUTH
    )

    assert response.status == 200
    assert agent_archive.of(1001, 456).text == "Вася:\nИтог: 150"


async def test_a_failing_archive_does_not_fail_the_publication(api, agent_archive):
    _, client = api
    agent_archive.fail = RuntimeError("database is gone")

    response = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)

    assert response.status == 200
    assert await response.json() == {"ok": True, "message_id": 1001, "chat_id": 456}


# === Stage 3: files ===

FILES = "/agent/v1/files/{file_id}"
MARKER_HTML = '<a href="https://skynet.eurmtl.me/a/vasya">\u200b</a>'
PDF = b"%PDF-1.4 bytes"


def _carrier(message_id, file_id, size=3, mime_type="text/plain", chat_id=456, text=""):
    return AgentMessageRecord(
        chat_id=chat_id,
        message_id=message_id,
        date=T0,
        edited_at=None,
        thread_id=None,
        author_type="user",
        user_id=123,
        username="ivan",
        full_name="Иван",
        sender_chat_id=None,
        text=text,
        reply_to_message_id=None,
        media_group_id=None,
        attachments=[
            {
                "type": "document",
                "file_id": file_id,
                "file_unique_id": f"u-{file_id}",
                "name": "reg.xlsx",
                "mime_type": mime_type,
                "size": size,
            }
        ],
    )


def _upload(**changes):
    metadata = {
        "agent": "vasya",
        "message_id": "5" * 32,
        "request_id": None,
        "chat_id": 456,
        "thread_id": None,
        "reply_to_message_id": None,
        "kind": "document",
        "caption": "Отчёт за декабрь",
    }
    metadata.update(changes)
    return metadata


async def _post_file(client, metadata, content=PDF, filename="report.pdf", content_type="application/pdf"):
    form = aiohttp.FormData()
    form.add_field("metadata", json.dumps(metadata))
    form.add_field("file", content, filename=filename, content_type=content_type)
    return await client.post("/agent/v1/messages", data=form, headers=AUTH)


def _sends(mock_telegram, method):
    return [r["data"] for r in mock_telegram.get_requests() if r["method"] == method]


async def test_a_file_is_given_out_only_to_its_own_chat(api, mock_telegram, agent_archive):
    _, client = api
    mock_telegram.add_file("doc", PDF, file_path="documents/doc.pdf")
    _seed(agent_archive, _carrier(501, "doc", size=14, mime_type="application/pdf"))
    mine = {"agent": "vasya", "chat_id": "456"}
    url = FILES.format(file_id="doc")

    assert (await client.get(url, params=mine)).status == 401
    assert (await client.get(url, params={"agent": "nobody", "chat_id": "456"}, headers=AUTH)).status == 403
    assert (await client.get(url, params={"agent": "vasya"}, headers=AUTH)).status == 400
    assert (await client.get(url, params={"agent": "vasya", "chat_id": "999"}, headers=AUTH)).status == 403
    assert mock_telegram.get_requests() == []

    # A file of another chat and an unknown file are refused the same way: Telegram is asked
    # what the id is, and nothing is downloaded
    other = await client.get(FILES.format(file_id="other"), params={"agent": "petr", "chat_id": "999"}, headers=AUTH)
    assert other.status == 403 and await other.json() == {"ok": False, "error": "file_forbidden"}
    unknown = await client.get(FILES.format(file_id="never-seen"), params=mine, headers=AUTH)
    assert unknown.status == 403 and await unknown.json() == {"ok": False, "error": "file_forbidden"}
    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile", "getFile"]

    response = await client.get(url, params=mine, headers=AUTH)

    assert response.status == 200
    assert await response.read() == PDF
    assert response.content_type == "application/pdf"
    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile", "getFile", "getFile"]


async def test_a_file_the_reply_brought_under_another_id_is_given_out(api, mock_telegram, agent_archive):
    """A reply carries the photo under a new file_id: the archive knows the file by its unique id."""
    _, client = api
    mock_telegram.add_file("AgAC_fresh", PDF, file_unique_id="u-AgAC_old")
    _seed(agent_archive, _carrier(4285, "AgAC_old", size=len(PDF), mime_type=None))

    response = await client.get(
        FILES.format(file_id="AgAC_fresh"), params={"agent": "vasya", "chat_id": "456"}, headers=AUTH
    )

    assert response.status == 200
    assert await response.read() == PDF
    assert response.content_type == "application/octet-stream"
    assert [r["method"] for r in mock_telegram.get_requests()] == ["getFile"]


async def test_a_file_telegram_cannot_give_out_is_unavailable(api, mock_telegram, agent_archive):
    _, client = api
    _seed(agent_archive, _carrier(501, "gone", size=None))
    mock_telegram.fail_next_call("getFile", "Bad Request: file is too big")

    response = await client.get(FILES.format(file_id="gone"), params={"agent": "vasya", "chat_id": "456"}, headers=AUTH)

    assert response.status == 404
    assert await response.json() == {"ok": False, "error": "file_unavailable"}


async def test_an_oversized_file_is_refused_by_what_the_archive_knows(api, mock_telegram, agent_archive):
    _, client = api
    _seed(agent_archive, _carrier(501, "big", size=FILE_LIMIT_BYTES + 1))

    response = await client.get(FILES.format(file_id="big"), params={"agent": "vasya", "chat_id": "456"}, headers=AUTH)

    assert response.status == 413
    assert await response.json() == {"ok": False, "error": "file_too_large"}
    assert mock_telegram.get_requests() == []


async def test_a_file_is_published_as_a_document_and_archived_with_its_telegram_file_id(
    api, mock_telegram, agent_archive
):
    _, client = api

    response = await _post_file(client, _upload())

    assert response.status == 200
    assert await response.json() == {"ok": True, "message_id": 1001, "chat_id": 456}
    sent = _sends(mock_telegram, "sendDocument")
    assert len(sent) == 1
    assert sent[0]["chat_id"] == "456" and sent[0]["parse_mode"] == "HTML"
    assert sent[0]["caption"] == "<b>Вася:</b>\nОтчёт за декабрь" + MARKER_HTML  # signature, then the marker
    assert sent[0]["document"]["filename"] == "report.pdf" and sent[0]["document"]["size"] == len(PDF)
    assert mock_telegram.files_by_id["up1"]["content"] == PDF
    record = agent_archive.of(1001, 456)
    assert record.author_type == "bot" and record.text == "Вася:\nОтчёт за декабрь"
    # Telegram answers with the file_id of the upload and the type of the part it received
    assert record.attachments[0] == {
        "type": "document",
        "file_id": "up1",
        "file_unique_id": "u-up1",
        "name": "report.pdf",
        "mime_type": sent[0]["document"]["content_type"],
        "size": len(PDF),
    }


async def test_a_photo_is_published_as_a_photo(api, mock_telegram, agent_archive):
    _, client = api

    response = await _post_file(
        client,
        _upload(kind="photo", caption="<b>Фото</b>", parse_mode="html"),
        content=b"\xff\xd8jpeg",
        filename="shot.jpg",
        content_type="image/jpeg",
    )

    assert response.status == 200
    assert len(_sends(mock_telegram, "sendPhoto")) == 1
    assert _sends(mock_telegram, "sendPhoto")[0]["caption"] == f"<b>Вася:</b>\n<b>Фото</b>{MARKER_HTML}"
    record = agent_archive.of(1001, 456)
    assert record.attachments[0]["type"] == "photo" and record.attachments[0]["file_id"] == "up1"
    assert record.text == "Вася:\nФото"


async def test_a_file_publication_answers_in_the_topic_of_the_task(api, mock_telegram, agent_archive):
    _, client = api

    response = await _post_file(client, _upload(thread_id=77, reply_to_message_id=555))

    assert response.status == 200
    sent = _sends(mock_telegram, "sendDocument")[0]
    assert sent["message_thread_id"] == "77"
    assert json.loads(sent["reply_parameters"])["message_id"] == 555
    record = agent_archive.of(1001, 456)
    assert record.thread_id == 77 and record.reply_to_message_id == 555


async def test_a_file_publication_is_deduplicated_like_a_text(api, mock_telegram):
    _, client = api

    first = await _post_file(client, _upload())
    repeat = await _post_file(client, _upload())

    assert first.status == 200
    assert repeat.status == 200 and await repeat.json() == {"ok": False, "duplicate": True}
    assert len(_sends(mock_telegram, "sendDocument")) == 1


async def test_a_file_publication_for_a_foreign_chat_is_refused_before_anything_is_sent(
    api, mock_telegram, agent_archive, memory_redis
):
    _, client = api

    response = await _post_file(client, _upload(agent="petr", chat_id=456))
    assert response.status == 403 and await response.json() == {"ok": False, "error": "chat_forbidden"}

    response = await _post_file(client, _upload(agent="nobody"))
    assert response.status == 403 and await response.json() == {"ok": False, "error": "agent_forbidden"}

    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}
    assert agent_archive.calls == []


async def test_a_file_publication_needs_the_token(api, mock_telegram):
    _, client = api
    form = aiohttp.FormData()
    form.add_field("metadata", json.dumps(_upload()))
    form.add_field("file", PDF, filename="report.pdf", content_type="application/pdf")

    response = await client.post("/agent/v1/messages", data=form)

    assert response.status == 401
    assert mock_telegram.get_requests() == []


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "video"},
        {"kind": None},
        {"caption": ""},
        {"caption": "   "},
        {"caption": None},
        {"message_id": None},
        {"parse_mode": "markdown"},
        {"caption": "x" * 1018},  # 1024 minus the marker and the "Вася:" line
        {"caption": "<b>" + "x" * 1023 + "</b>"},  # 1023 visible characters leave no room for the marker
    ],
)
async def test_a_file_publication_with_bad_metadata_is_refused(api, mock_telegram, memory_redis, changes):
    _, client = api

    response = await _post_file(client, _upload(**changes))

    assert response.status == 400
    details = await _refused(response, 400, "invalid_request")
    assert details  # the field that failed is named
    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


async def test_a_caption_that_leaves_room_for_the_signature_and_the_marker_fits(api, mock_telegram):
    _, client = api

    response = await _post_file(client, _upload(caption="x" * 1017))  # 1017 + "Вася:" + newline + marker = 1024

    assert response.status == 200
    assert len(_sends(mock_telegram, "sendDocument")) == 1


async def test_a_request_without_the_file_part_is_refused(api, mock_telegram):
    _, client = api
    form = aiohttp.FormData()
    form.add_field("metadata", json.dumps(_upload()))

    response = await client.post("/agent/v1/messages", data=form, headers=AUTH)

    assert response.status == 400
    assert mock_telegram.get_requests() == []


async def test_metadata_that_is_not_a_json_object_is_refused(api, mock_telegram):
    _, client = api
    for raw in ("not json", "[1, 2]"):
        form = aiohttp.FormData()
        form.add_field("metadata", raw)
        form.add_field("file", PDF, filename="report.pdf", content_type="application/pdf")

        response = await client.post("/agent/v1/messages", data=form, headers=AUTH)

        assert response.status == 400
    assert mock_telegram.get_requests() == []


@pytest.mark.parametrize("extra", [1, 200 * 1024])
async def test_an_oversized_upload_is_refused(api, mock_telegram, memory_redis, extra):
    """A byte over the limit is caught as it is read; a body far over it is cut by the server itself."""
    _, client = api

    response = await _post_file(client, _upload(), content=b"x" * (FILE_LIMIT_BYTES + extra))

    assert response.status == 413
    assert await response.json() == {"ok": False, "error": "file_too_large"}
    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


async def test_the_file_is_sent_under_a_bare_name(api, mock_telegram):
    _, client = api

    response = await _post_file(client, _upload(), filename="../../etc/passwd")

    assert response.status == 200
    assert _sends(mock_telegram, "sendDocument")[0]["document"]["filename"] == "passwd"


async def test_a_rejected_caption_markup_falls_back_to_plain_text(api, mock_telegram, agent_archive):
    _, client = api
    mock_telegram.fail_next_call("sendDocument", "Bad Request: can't parse entities: Unsupported start tag")

    response = await _post_file(client, _upload(caption="Итог: <custom>150</custom>", parse_mode="html"))

    assert response.status == 200
    captions = [request["caption"] for request in _sends(mock_telegram, "sendDocument")]
    assert captions == [
        "<b>Вася:</b>\nИтог: <custom>150</custom>" + MARKER_HTML,
        "<b>Вася:</b>\nИтог: 150" + MARKER_HTML,
    ]
    assert agent_archive.of(1001, 456).text == "Вася:\nИтог: 150"


async def test_a_failed_file_delivery_is_reported(api, mock_telegram):
    _, client = api
    mock_telegram.add_response("sendDocument", {"ok": False, "description": "Bad Request: chat not found"}, status=400)

    response = await _post_file(client, _upload())

    assert response.status == 500
    assert await response.json() == {"ok": False, "error": "delivery_failed"}
    assert len(_sends(mock_telegram, "sendDocument")) == 1


# === An album is one task ===


def _album_element(media_group_id):
    return types.Message(
        message_id=101,
        date=T0,
        chat=types.Chat(id=456, type="supergroup", title="Group"),
        from_user=types.User(id=123, is_bot=False, first_name="Иван"),
        media_group_id=media_group_id,
        photo=[types.PhotoSize(file_id="p", file_unique_id="up", width=1, height=1)],
    )


async def test_an_album_is_handed_over_once_and_single_files_always(api, memory_redis):
    service, _ = api

    assert await service.admit_task(_album_element("900"), VASYA) is True
    assert await service.admit_task(_album_element("900"), VASYA) is False  # a sibling element of the same album
    assert await service.admit_task(_album_element("901"), VASYA) is True  # another album
    assert await service.admit_task(_album_element(None), VASYA) is True  # a single file has no album
    assert await service.admit_task(_album_element("900"), PETR) is True  # another agent, another task
    assert sorted(memory_redis.values) == [
        "agent_album:456:petr:900",
        "agent_album:456:vasya:900",
        "agent_album:456:vasya:901",
    ]


async def test_without_redis_an_album_element_still_goes_to_the_agent(api):
    service, _ = api

    class NoRedis:
        async def set(self, *args, **kwargs):
            raise RuntimeError("redis is gone")

    service.redis = NoRedis()

    assert await service.admit_task(_album_element("900"), VASYA) is True
    assert await service.admit_task(_album_element("900"), VASYA) is True


# === Production lessons of 2026-12-27 ===


async def test_a_file_published_the_way_harness_does_it_is_accepted(api, mock_telegram, agent_archive):
    """httpx sends the metadata part with a content type, and aiohttp then hands it over as bytes."""
    _, client = api
    metadata = {
        "agent": "vasya",
        "message_id": "4bbb7e7d6b0a4d4e9a1b2c3d4e5f6071",
        "chat_id": 456,
        "kind": "document",
        "caption": "Вот файл",
    }
    files = {
        "metadata": (None, json.dumps(metadata, ensure_ascii=False), "application/json"),
        "file": ("test.csv", b"a,b\n1,2\n", "text/csv"),
    }

    async with aiohttp.ClientSession(base_url=str(client.make_url("")).rstrip("/")) as http:
        async with http.post("/agent/v1/messages", data=_multipart(files), headers=AUTH) as response:
            assert response.status == 200
            assert await response.json() == {"ok": True, "message_id": 1001, "chat_id": 456}

    sent = _sends(mock_telegram, "sendDocument")[0]
    assert sent["document"]["filename"] == "test.csv" and sent["document"]["size"] == len(b"a,b\n1,2\n")
    assert agent_archive.of(1001, 456).text == "Вася:\nВот файл"


def _multipart(files):
    """The multipart body httpx builds for ``files``: a data part with a content type, a file part."""
    form = aiohttp.FormData()
    for name, (filename, content, content_type) in files.items():
        form.add_field(name, content, filename=filename, content_type=content_type)
    return form


async def test_the_same_form_sent_by_httpx_itself(api, mock_telegram, agent_archive):
    import httpx

    _, client = api
    files = {
        "metadata": (None, json.dumps(_upload(caption="Отчёт"), ensure_ascii=False), "application/json"),
        "file": ("report.csv", b"x\n", "text/csv"),
    }

    async with httpx.AsyncClient(base_url=str(client.make_url("")).rstrip("/")) as http:
        response = await http.post("/agent/v1/messages", files=files, headers=AUTH)

    assert response.status_code == 200
    assert len(_sends(mock_telegram, "sendDocument")) == 1


async def test_an_invalid_field_is_named_in_the_refusal(api, mock_telegram):
    _, client = api

    response = await client.post("/agent/v1/messages", json=_publication(text="x", parse_mode="markdown"), headers=AUTH)

    assert await _refused(response, 400, "invalid_request") == "parse_mode must be null or html"

    response = await client.get(HISTORY, params={"agent": "vasya", "chat_id": "abc"}, headers=AUTH)
    assert await _refused(response, 400, "invalid_request") == "chat_id must be an integer"


async def test_a_storage_that_is_down_is_a_json_error_not_a_bare_500(api, agent_archive, memory_redis):
    _, client = api
    mine = {"agent": "vasya", "chat_id": "456"}
    down = RuntimeError('relation "agent_messages" does not exist')

    async def failing(*args, **kwargs):
        raise down

    agent_archive.list_messages = failing
    history = await client.get(HISTORY, params=mine, headers=AUTH)
    assert await _refused(history, 500, "internal_error") is None

    agent_archive.find_file = failing
    file = await client.get(FILES.format(file_id="doc"), params=mine, headers=AUTH)
    assert await _refused(file, 500, "internal_error") is None

    original_set = memory_redis.set

    async def redis_down(*args, **kwargs):
        raise down

    memory_redis.set = redis_down
    publish = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)
    assert await _refused(publish, 500, "internal_error") is None
    memory_redis.set = original_set


async def test_an_unknown_route_stays_a_plain_404(api):
    """Only the agent API answers in JSON; a wrong path is still aiohttp's own 404."""
    _, client = api

    response = await client.get("/agent/v1/nothing", headers=AUTH)

    assert response.status == 404


# === Posts to a channel: no signature, no marker, no archive ===


async def test_a_post_to_a_channel_carries_no_signature_and_no_marker(api, mock_telegram, agent_archive):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(chat_id=CHANNEL, reply_to_message_id=None), headers=AUTH
    )

    assert response.status == 200
    (sent,) = _rich_requests(mock_telegram)
    assert _html(sent) == "<b>Проверил</b>. 30 × 5 = 150."
    assert "reply_parameters" not in sent
    assert agent_archive.records == {}


async def test_a_channel_post_with_a_reply_or_a_topic_is_refused(api, mock_telegram, memory_redis):
    _, client = api

    reply = await client.post("/agent/v1/messages", json=_publication(chat_id=CHANNEL), headers=AUTH)
    assert await _refused(reply, 400, "invalid_request") == "reply_to_message_id must be null in a channel"
    topic = await client.post(
        "/agent/v1/messages", json=_publication(chat_id=CHANNEL, reply_to_message_id=None, thread_id=5), headers=AUTH
    )
    assert await _refused(topic, 400, "invalid_request") == "thread_id must be null in a channel"
    upload = await _post_file(client, _upload(chat_id=CHANNEL, reply_to_message_id=9))
    assert await _refused(upload, 400, "invalid_request") == "reply_to_message_id must be null in a channel"

    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


async def test_a_channel_that_refuses_a_rich_message_gets_the_text_as_html(api, mock_telegram):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: method is not available in channels")

    response = await client.post(
        "/agent/v1/messages", json=_publication(chat_id=CHANNEL, reply_to_message_id=None), headers=AUTH
    )

    assert response.status == 200
    (sent,) = _sends(mock_telegram, "sendMessage")
    assert sent["text"] == "<b>Проверил</b>. 30 × 5 = 150." and sent["parse_mode"] == "HTML"
    assert "reply_parameters" not in sent


async def test_a_rejected_channel_markup_falls_back_to_plain_text_without_a_signature(api, mock_telegram):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities: Unsupported start tag")

    response = await client.post(
        "/agent/v1/messages",
        json=_publication(chat_id=CHANNEL, reply_to_message_id=None, text="Итог: <custom>150</custom>"),
        headers=AUTH,
    )

    assert response.status == 200
    first, second = _rich_requests(mock_telegram)
    assert _html(second) == "Итог: 150"


async def test_a_file_posted_to_a_channel_carries_a_bare_caption(api, mock_telegram):
    _, client = api

    full = await _post_file(client, _upload(chat_id=CHANNEL, caption="x" * 1024))
    assert full.status == 200
    (sent,) = _sends(mock_telegram, "sendDocument")
    assert sent["caption"] == "x" * 1024 and "reply_parameters" not in sent

    # In a group the same caption leaves no room for the signature line and the marker
    too_long = await _post_file(client, _upload(chat_id=456, message_id="6" * 32, caption="x" * 1024))
    assert too_long.status == 400


async def test_a_channel_is_served_for_posts_only(api, agent_archive):
    _, client = api
    params = {"agent": "vasya", "chat_id": str(CHANNEL)}

    assert (await client.get(HISTORY, params=params, headers=AUTH)).status == 403
    assert (await client.get(FILES.format(file_id="x"), params=params, headers=AUTH)).status == 403
    assert (await _get(client, 501, chat_id=CHANNEL)).status == 403
    assert agent_archive.calls == []
