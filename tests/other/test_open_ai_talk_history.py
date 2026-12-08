"""Dialogue history of ``other.open_ai_tools.talk`` on an in-memory Redis."""

import datetime
import fnmatch
import json

import pytest

import other.open_ai_tools as open_ai_tools
from other.talk_context import SEPARATOR, TalkContext

CHAT_ID = 456


class FakeRedis:
    """Subset of ``redis.asyncio.Redis`` used by the dialogue history: bytes in, bytes out."""

    def __init__(self):
        self.values: dict[str, bytes] = {}
        self.ttl: dict[str, int] = {}

    @staticmethod
    def _key(key) -> str:
        return key.decode() if isinstance(key, bytes) else key

    async def keys(self, pattern):
        return [key.encode() for key in self.values if fnmatch.fnmatchcase(key, self._key(pattern))]

    async def get(self, key):
        return self.values.get(self._key(key))

    async def set(self, key, value, keepttl=False):
        key = self._key(key)
        self.values[key] = value.encode() if isinstance(value, str) else value
        if not keepttl:
            self.ttl.pop(key, None)

    async def expire(self, key, seconds):
        self.ttl[self._key(key)] = seconds

    async def delete(self, *keys):
        for key in keys:
            self.values.pop(self._key(key), None)
            self.ttl.pop(self._key(key), None)

    def seed(self, timestamp: int, role: str, content: str, message_id: int | None = None) -> None:
        record = {"role": role, "content": content}
        if message_id is not None:
            record["message_id"] = message_id
        self.values[f"{CHAT_ID}:{timestamp}"] = json.dumps(record).encode()

    def records(self) -> list[dict]:
        return [json.loads(value) for value in self.values.values()]


class FakeDatetime(datetime.datetime):
    """Every ``now()`` returns a new second, so each stored record gets its own key."""

    current = datetime.datetime(2026, 12, 8, 12, 0, 0)

    @classmethod
    def now(cls, tz=None):
        cls.current = cls.current + datetime.timedelta(seconds=1)
        return cls.current


@pytest.fixture
def fake_redis(monkeypatch):
    FakeDatetime.current = datetime.datetime(2026, 12, 8, 12, 0, 0)
    redis = FakeRedis()
    monkeypatch.setattr(open_ai_tools, "redis", redis)
    monkeypatch.setattr(open_ai_tools, "datetime", FakeDatetime)
    return redis


@pytest.fixture
def model_calls(monkeypatch):
    calls = []

    async def fake_model(msg=None, msg_data=None, user_name=None, gpt_maxi=False, googleit=False):
        calls.append({"msg": msg, "msg_data": msg_data, "gpt_maxi": gpt_maxi, "googleit": googleit})
        return "Ответ модели"

    monkeypatch.setattr(open_ai_tools, "talk_open_ai_async", fake_model)
    return calls


def _last_user_text(call: dict) -> str:
    if call["msg"] is not None:
        return call["msg"]
    return call["msg_data"][-1]["content"]


@pytest.mark.asyncio
async def test_reply_to_the_latest_answer_is_not_inlined(fake_redis, model_calls):
    fake_redis.seed(1000, "user", "первый вопрос")
    fake_redis.seed(1001, "assistant", "Последний ответ", message_id=115)
    context = TalkContext(reply_message_id=115, reply_text="Последний ответ", reply_author="Скайнет")

    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert _last_user_text(model_calls[0]) == "объясни подробнее"
    # Stored message ids never reach the model: only role and content are sent
    assert model_calls[0]["msg_data"][1:] == [
        {"role": "user", "content": "первый вопрос"},
        {"role": "assistant", "content": "Последний ответ"},
        {"role": "user", "content": "объясни подробнее"},
    ]


@pytest.mark.asyncio
async def test_reply_to_an_older_answer_inlines_its_text(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Старый ответ", message_id=115)
    fake_redis.seed(1001, "assistant", "Новый ответ", message_id=135)
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ", reply_author="Скайнет")

    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert _last_user_text(model_calls[0]) == (
        f"Ответ на сообщение от Скайнет:\nСтарый ответ{SEPARATOR}объясни подробнее"
    )


@pytest.mark.asyncio
async def test_reply_without_history_inlines_its_text(fake_redis, model_calls):
    """The history expired or was written before answers carried message ids."""
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert "Старый ответ" in _last_user_text(model_calls[0])


@pytest.mark.asyncio
async def test_untagged_latest_answer_is_inlined(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Ответ без номера")

    context = TalkContext(reply_message_id=115, reply_text="Ответ без номера")
    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert "Ответ без номера" in _last_user_text(model_calls[0])


@pytest.mark.asyncio
async def test_quote_wins_over_the_replied_message(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Последний ответ", message_id=115)
    context = TalkContext(quote="фрагмент", reply_message_id=115, reply_text="Последний ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни", context=context)

    assert _last_user_text(model_calls[0]) == f"Цитата:\nфрагмент{SEPARATOR}объясни"


@pytest.mark.asyncio
async def test_stored_question_holds_the_inlined_context(fake_redis, model_calls):
    await open_ai_tools.talk(CHAT_ID, "объясни", context=TalkContext(quote="фрагмент"))

    assert {"role": "user", "content": f"Цитата:\nфрагмент{SEPARATOR}объясни"} in fake_redis.records()


@pytest.mark.asyncio
async def test_gpt_maxi_mode_keeps_no_history_and_inlines_the_reply(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Старый ответ", message_id=115)
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни", gpt_maxi=True, context=context)

    call = model_calls[0]
    assert call["gpt_maxi"] is True
    assert call["msg_data"] is None
    assert "Старый ответ" in call["msg"]


@pytest.mark.asyncio
async def test_talk_returns_the_answer_with_its_history_key(fake_redis, model_calls):
    answer = await open_ai_tools.talk(CHAT_ID, "привет")

    assert isinstance(answer, str)
    assert answer == "Ответ модели"
    assert json.loads(fake_redis.values[answer.answer_key]) == {"content": "Ответ модели", "role": "assistant"}


@pytest.mark.asyncio
async def test_tag_answer_stores_the_message_id_and_keeps_the_ttl(fake_redis):
    key = await open_ai_tools.save_to_redis(CHAT_ID, "ответ", is_answer=True)

    await open_ai_tools.tag_answer(key, 777)

    assert json.loads(fake_redis.values[key])["message_id"] == 777
    assert fake_redis.ttl[key] == open_ai_tools.save_time_long


@pytest.mark.asyncio
async def test_tag_answer_ignores_a_missing_key_or_an_expired_record(fake_redis):
    await open_ai_tools.tag_answer(None, 1)
    await open_ai_tools.tag_answer(f"{CHAT_ID}:1", 1)

    assert fake_redis.records() == []


@pytest.mark.asyncio
async def test_model_failure_reports_the_error_and_drops_the_question(fake_redis, monkeypatch):
    async def failing_model(*args, **kwargs):
        return None

    monkeypatch.setattr(open_ai_tools, "talk_open_ai_async", failing_model)

    answer = await open_ai_tools.talk(CHAT_ID, "привет")

    assert answer == "=( connection error, retry again )="
    assert answer.answer_key is None
    assert fake_redis.records() == []
