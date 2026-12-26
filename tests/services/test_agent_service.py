"""Agent API of the contract (``docs/contracts/skynet-agent-api.md``): ``services/agent_service.py``.

The server is the real aiohttp application of the service started on a test port;
Telegram and Harness are the mock servers of ``tests/conftest.py``.
"""

import datetime
import json

import pytest
from pydantic import SecretStr
from aiohttp.test_utils import TestClient, TestServer
from aiogram import types

from other import constants
from other.config_reader import config
from other.constants import Agent
from other.talk_context import TalkContext
from db.repositories import AgentMessageRecord
from services.agent_history_service import AgentHistoryService
from services.agent_service import TEXT_LIMIT, AgentService
from tests.conftest import AGENT_TOKEN
from tests.fakes import FakeDatabaseService

VASYA = Agent(name="Вася", owner="vasya", chat_ids=(456, 789), url="http://harness:8000")
PETR = Agent(name="Пётр", owner="petr", chat_ids=(999,), url="http://harness:8000")
AUTH = {"Authorization": f"Bearer {AGENT_TOKEN}"}
MARKER = '<a href="https://skynet.eurmtl.me/a/vasya">\u200b</a>'


@pytest.fixture
def agents(monkeypatch):
    """Two agents behind one Harness url and one token."""
    monkeypatch.setattr(constants, "AGENTS", (VASYA, PETR))


@pytest.fixture
async def api(router_bot, memory_redis, agent_token, agents, agent_archive):
    service = AgentService(router_bot, memory_redis, FakeDatabaseService(), AgentHistoryService(agent_archive))
    client = TestClient(TestServer(service.build_app()))
    await client.start_server()
    yield service, client
    await client.close()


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
        "context": {
            "quote": "30 участников",
            "reply_message_id": 450,
            "reply_text": "30 участников по 5",
            "reply_author": "Пётр",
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
    assert await response.json() == {"chats": [{"chat_id": 456, "title": "USDM"}, {"chat_id": 789, "title": None}]}

    response = await client.get("/agent/v1/chats", params={"agent": "petr"}, headers=AUTH)
    assert await response.json() == {"chats": [{"chat_id": 999, "title": None}]}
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
    assert _html(sent[0]) == "Отчёт<br><b>готов</b>" + MARKER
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
    assert _html(_rich_requests(mock_telegram)[0]) == "a &lt; b<br>и &amp; c" + MARKER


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
    assert await response.json() == {"ok": False, "error": error}
    assert mock_telegram.get_requests() == []
    assert memory_redis.values == {}


@pytest.mark.parametrize("body", ["[1, 2]", "not json", ""])
async def test_publish_rejects_a_body_that_is_not_a_json_object(api, mock_telegram, body):
    _, client = api

    response = await client.post("/agent/v1/messages", data=body, headers={**AUTH, "Content-Type": "application/json"})

    assert response.status == 400
    assert await response.json() == {"ok": False, "error": "invalid_request"}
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
    assert _html(sent) == "Отчёт за неделю готов." + MARKER


async def test_markup_error_falls_back_to_plain_text(api, mock_telegram):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities: Unsupported start tag")

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="Итог: <custom>150</custom>"), headers=AUTH
    )

    assert response.status == 200
    sent = _rich_requests(mock_telegram)
    assert [_html(request) for request in sent] == [
        "Итог: <custom>150</custom>" + MARKER,
        "Итог: 150" + MARKER,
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
    assert await response.json() == {"ok": False, "error": "invalid_request"}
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
    assert record.text == "Проверил.\n30"  # what a reader sees, without the marker
    assert record.reply_to_message_id == 101 and record.thread_id == 77


async def test_a_plain_publication_is_archived_verbatim(api, agent_archive):
    _, client = api

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="a < b\nи & c", parse_mode=None), headers=AUTH
    )

    assert response.status == 200
    assert agent_archive.of(1001, 456).text == "a < b\nи & c"


async def test_the_markup_fallback_is_archived_as_plain_text(api, mock_telegram, agent_archive):
    _, client = api
    mock_telegram.fail_next_call("sendRichMessage", "Bad Request: can't parse entities: Unsupported start tag")

    response = await client.post(
        "/agent/v1/messages", json=_publication(text="Итог: <custom>150</custom>"), headers=AUTH
    )

    assert response.status == 200
    assert agent_archive.of(1001, 456).text == "Итог: 150"


async def test_a_failing_archive_does_not_fail_the_publication(api, agent_archive):
    _, client = api
    agent_archive.fail = RuntimeError("database is gone")

    response = await client.post("/agent/v1/messages", json=_publication(), headers=AUTH)

    assert response.status == 200
    assert await response.json() == {"ok": True, "message_id": 1001, "chat_id": 456}
