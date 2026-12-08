"""Dialogue history and model requests of ``other/open_ai_tools`` on an in-memory Redis."""

import datetime
import fnmatch
import json
from types import SimpleNamespace

import httpx
import openai
import pytest

import other.open_ai_tools as open_ai_tools
from other.talk_context import SEPARATOR, TalkContext

CHAT_ID = 456
SEARCH_BODY = {"tools": [open_ai_tools.WEB_SEARCH_TOOL]}


class FakeRedis:
    """Subset of ``redis.asyncio.Redis`` used by the dialogue history: bytes in, bytes out."""

    def __init__(self):
        self.values: dict[str, bytes] = {}
        self.ttl: dict[str, int] = {}
        self.vanishing: set[str] = set()  # keys that expire between KEYS and GET

    @staticmethod
    def _key(key) -> str:
        return key.decode() if isinstance(key, bytes) else key

    async def keys(self, pattern):
        return [key.encode() for key in self.values if fnmatch.fnmatchcase(key, self._key(pattern))]

    async def get(self, key):
        key = self._key(key)
        return None if key in self.vanishing else self.values.get(key)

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
        """A record written before authors and times were stored."""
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


def _cited(text: str, *pages: tuple[str, str]) -> SimpleNamespace:
    """A chat completion response whose message cites ``pages`` (title, url)."""
    annotations = [SimpleNamespace(url_citation=SimpleNamespace(title=title, url=url)) for title, url in pages]
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text, annotations=annotations))])


class FakeClient:
    """OpenAI client double: ``create`` raises or answers according to the given outcomes."""

    def __init__(self, *outcomes):
        self.calls: list[dict] = []
        self._outcomes = list(outcomes)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, model, messages, extra_headers, extra_body=None):
        self.calls.append(
            {"model": model, "messages": messages, "extra_headers": extra_headers, "extra_body": extra_body}
        )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, str):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))])
        return outcome


def _connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(message="boom", request=httpx.Request("POST", "https://llm.test"))


def _status_error(cls: type[openai.APIStatusError], status: int) -> openai.APIStatusError:
    request = httpx.Request("POST", "https://llm.test")
    return cls("failed", response=httpx.Response(status, request=request), body=None)


@pytest.fixture
def fake_redis(monkeypatch):
    FakeDatetime.current = datetime.datetime(2026, 12, 8, 12, 0, 0)
    redis = FakeRedis()
    monkeypatch.setattr(open_ai_tools, "redis", redis)
    monkeypatch.setattr(open_ai_tools, "datetime", FakeDatetime)
    return redis


@pytest.fixture
def model_calls(monkeypatch):
    """Replaces the model with a stub and records what the dialogue sends to it."""
    calls = []

    async def fake_model(model, messages, extra_body=None):
        calls.append({"model": model, "messages": messages, "extra_body": extra_body})
        return "Ответ модели", []

    monkeypatch.setattr(open_ai_tools, "_chat_completion", fake_model)
    return calls


def _last_user_text(call: dict) -> str:
    return call["messages"][-1]["content"]


def test_history_limits():
    assert open_ai_tools.save_time_long == 24 * 60 * 60
    assert open_ai_tools.MAX_TOKENS == 56000


@pytest.mark.asyncio
async def test_reply_to_the_latest_answer_is_not_inlined(fake_redis, model_calls):
    fake_redis.seed(1000, "user", "первый вопрос")
    fake_redis.seed(1001, "assistant", "Последний ответ", message_id=115)
    context = TalkContext(reply_message_id=115, reply_text="Последний ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert _last_user_text(model_calls[0]) == "объясни подробнее"
    # Only role and content are sent, stored message ids never reach the model
    assert model_calls[0]["messages"][1:] == [
        {"role": "user", "content": "первый вопрос"},
        {"role": "assistant", "content": "Последний ответ"},
        {"role": "user", "content": "объясни подробнее"},
    ]


@pytest.mark.asyncio
async def test_reply_to_an_older_answer_inlines_its_text(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Старый ответ", message_id=115)
    fake_redis.seed(1001, "assistant", "Новый ответ", message_id=135)
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни подробнее", context=context)

    assert _last_user_text(model_calls[0]).endswith(f"Ответ на сообщение:\nСтарый ответ{SEPARATOR}объясни подробнее")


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
    await open_ai_tools.talk(CHAT_ID, "объясни", context=TalkContext(author="Ancaro", quote="фрагмент"))

    stored = [record for record in fake_redis.records() if record["role"] == "user"]
    assert len(stored) == 1
    assert stored[0]["content"] == f"Цитата:\nфрагмент{SEPARATOR}объясни"
    assert stored[0]["author"] == "Ancaro"
    assert stored[0]["ts"] == "2026-12-08T12:00:01"


@pytest.mark.asyncio
async def test_history_is_labelled_with_time_and_author(fake_redis, model_calls):
    await open_ai_tools.talk(CHAT_ID, "вопрос", context=TalkContext(author="Ancaro"))
    await open_ai_tools.talk(CHAT_ID, "ещё", context=TalkContext(author="Bob"))

    first, second = model_calls
    assert first["messages"][1:] == [{"role": "user", "content": "[08.12 12:00] Ancaro: вопрос"}]
    assert second["messages"][1:] == [
        {"role": "user", "content": "[08.12 12:00] Ancaro: вопрос"},
        {"role": "assistant", "content": "[08.12 12:00] Скайнет: Ответ модели"},
        {"role": "user", "content": "[08.12 12:00] Bob: ещё"},
    ]


@pytest.mark.asyncio
async def test_records_without_time_and_author_stay_unlabelled(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Старая запись", message_id=115)
    context = TalkContext(author="Ancaro", reply_message_id=115, reply_text="Старая запись")

    await open_ai_tools.talk(CHAT_ID, "объясни", context=context)

    assert [message["content"] for message in model_calls[0]["messages"][1:]] == [
        "Старая запись",
        "[08.12 12:00] Ancaro: объясни",
    ]


@pytest.mark.asyncio
async def test_system_prompt_carries_the_current_date(fake_redis, model_calls):
    await open_ai_tools.talk(CHAT_ID, "какой сегодня день?")

    system = model_calls[0]["messages"][0]
    assert system["role"] == "system"
    assert "Сегодня 08.12.2026, вторник, сейчас 12:00 (время сервера бота)." in system["content"]


@pytest.mark.asyncio
async def test_gpt_maxi_mode_keeps_no_history_and_inlines_the_reply(fake_redis, model_calls):
    fake_redis.seed(1000, "assistant", "Старый ответ", message_id=115)
    context = TalkContext(reply_message_id=115, reply_text="Старый ответ")

    await open_ai_tools.talk(CHAT_ID, "объясни", gpt_maxi=True, context=context)

    call = model_calls[0]
    assert call["model"] == open_ai_tools.TALK_MAXI_MODEL
    assert len(call["messages"]) == 1
    assert "Сегодня 08.12.2026" in call["messages"][0]["content"]
    assert "Старый ответ" in call["messages"][0]["content"]


@pytest.mark.asyncio
async def test_web_search_is_switched_on_for_every_turn(fake_redis, model_calls):
    """The model decides whether to search: the server tool travels with each dialogue request."""
    await open_ai_tools.talk(CHAT_ID, "какой курс евро?")
    await open_ai_tools.talk(CHAT_ID, "а сейчас?", gpt_maxi=True)

    first, second = model_calls
    assert first["model"] == open_ai_tools.TALK_MODEL
    assert first["extra_body"] == SEARCH_BODY
    assert second["model"] == open_ai_tools.TALK_MAXI_MODEL
    assert second["extra_body"] == SEARCH_BODY


@pytest.mark.asyncio
async def test_web_search_only_on_request_when_switched_off(fake_redis, model_calls, monkeypatch):
    monkeypatch.setattr(open_ai_tools, "WEB_SEARCH_ON_EVERY_TURN", False)

    await open_ai_tools.talk(CHAT_ID, "какой курс евро?")
    await open_ai_tools.talk(CHAT_ID, "загугли курс евро", googleit=True)

    plain, asked = model_calls
    assert plain["extra_body"] == {}
    assert asked["extra_body"] == SEARCH_BODY
    assert asked["messages"][0]["content"].endswith(open_ai_tools.WEB_SEARCH_HINT)


@pytest.mark.asyncio
async def test_asking_to_search_adds_a_hint(fake_redis, model_calls):
    await open_ai_tools.talk(CHAT_ID, "привет")
    await open_ai_tools.talk(CHAT_ID, "загугли курс евро", googleit=True)

    assert open_ai_tools.WEB_SEARCH_HINT not in model_calls[0]["messages"][0]["content"]
    assert model_calls[1]["messages"][0]["content"].endswith(open_ai_tools.WEB_SEARCH_HINT)


@pytest.mark.asyncio
async def test_talk_returns_the_answer_with_its_history_key(fake_redis, model_calls):
    answer = await open_ai_tools.talk(CHAT_ID, "привет")

    assert isinstance(answer, str)
    assert answer == "Ответ модели"
    record = json.loads(fake_redis.values[answer.answer_key])
    assert record["role"] == "assistant"
    assert record["content"] == "Ответ модели"
    assert record["author"] == open_ai_tools.BOT_AUTHOR


@pytest.mark.asyncio
async def test_talk_returns_the_cited_pages(fake_redis, monkeypatch):
    client = FakeClient(
        _cited("Ответ", ("A", "https://a.test/x"), ("B", "https://b.test"), ("A again", "https://a.test/x"))
    )
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    answer = await open_ai_tools.talk(CHAT_ID, "вопрос")

    assert answer == "Ответ"
    assert answer.sources == [{"title": "A", "url": "https://a.test/x"}, {"title": "B", "url": "https://b.test"}]
    # The history keeps the answer text only
    assert [record["content"] for record in fake_redis.records() if record["role"] == "assistant"] == ["Ответ"]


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
async def test_record_expired_between_keys_and_get_is_skipped(fake_redis, model_calls):
    fake_redis.seed(1000, "user", "уже истекло")
    fake_redis.seed(1001, "assistant", "ещё жив", message_id=135)
    fake_redis.vanishing.add(f"{CHAT_ID}:1000")
    context = TalkContext(author="Ancaro", reply_message_id=135, reply_text="ещё жив")

    await open_ai_tools.talk(CHAT_ID, "объясни", context=context)

    contents = [message["content"] for message in model_calls[0]["messages"][1:]]
    assert contents == ["ещё жив", "[08.12 12:00] Ancaro: объясни"]


@pytest.mark.asyncio
async def test_model_failure_reports_the_error(fake_redis, monkeypatch):
    async def failing_model(*args, **kwargs):
        return None, []

    monkeypatch.setattr(open_ai_tools, "_chat_completion", failing_model)

    answer = await open_ai_tools.talk(CHAT_ID, "привет")

    assert answer == "=( connection error, retry again )="
    assert answer.answer_key is None
    assert answer.sources == []
    assert fake_redis.records() == []


@pytest.mark.asyncio
async def test_model_failure_drops_only_the_question_of_this_turn(fake_redis, monkeypatch):
    async def failing_model(*args, **kwargs):
        # Another participant of the chat asks while the model is busy
        fake_redis.seed(2_000_000_000, "user", "чужой вопрос")
        return None, []

    monkeypatch.setattr(open_ai_tools, "_chat_completion", failing_model)

    await open_ai_tools.talk(CHAT_ID, "мой вопрос", context=TalkContext(author="Ancaro"))

    assert [record["content"] for record in fake_redis.records()] == ["чужой вопрос"]


def test_trim_counts_tokens_once_per_record_and_drops_the_oldest(monkeypatch):
    messages = [
        {"role": "user", "content": "старый вопрос " * 200},
        {"role": "assistant", "content": "ответ"},
        {"role": "user", "content": "новый вопрос"},
    ]
    counted = []
    real = open_ai_tools.num_tokens_from_messages

    def counting(msgs, model="gpt-3.5-turbo"):
        counted.append(len(msgs))
        return real(msgs, model=model)

    monkeypatch.setattr(open_ai_tools, "num_tokens_from_messages", counting)
    # Room for exactly the last two messages
    monkeypatch.setattr(open_ai_tools, "MAX_TOKENS", real(messages[1:]))

    kept = open_ai_tools._trim_history(messages)

    assert kept == messages[1:]
    assert counted == [1, 1, 1]


def test_trim_keeps_everything_that_fits():
    messages = [{"role": "user", "content": "привет"}, {"role": "assistant", "content": "ответ"}]

    assert open_ai_tools._trim_history(list(messages)) == messages


@pytest.mark.asyncio
async def test_stateless_requests_use_the_talk_model_without_web_search(monkeypatch):
    client = FakeClient("перевод", "перевод")
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    assert await open_ai_tools.talk_open_ai_async(msg="привет") == "перевод"
    assert await open_ai_tools.talk_open_ai_async(msg_data=[{"role": "user", "content": "hello"}]) == "перевод"

    assert [call["model"] for call in client.calls] == [open_ai_tools.TALK_MODEL] * 2
    assert [call["extra_body"] for call in client.calls] == [{}, {}]


@pytest.mark.asyncio
async def test_chat_completion_is_repeated_once_on_a_transient_failure(monkeypatch):
    monkeypatch.setattr(open_ai_tools, "LLM_RETRY_PAUSE_SECONDS", 0)
    client = FakeClient(_connection_error(), "повторился")
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    assert await open_ai_tools.talk_open_ai_async(msg="привет") == "повторился"
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_chat_completion_gives_up_after_the_second_failure(monkeypatch):
    monkeypatch.setattr(open_ai_tools, "LLM_RETRY_PAUSE_SECONDS", 0)
    client = FakeClient(_connection_error(), _status_error(openai.RateLimitError, 429))
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    assert await open_ai_tools._chat_completion(open_ai_tools.TALK_MODEL, [{"role": "user", "content": "x"}]) == (
        None,
        [],
    )
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_chat_completion_does_not_repeat_a_rejected_request(monkeypatch):
    client = FakeClient(_status_error(openai.BadRequestError, 400))
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    assert await open_ai_tools.talk_open_ai_async(msg="привет") is None
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_chat_completion_sends_the_web_search_tool_and_collects_citations(monkeypatch):
    client = FakeClient(
        _cited("Ответ", ("A", "https://a.test/x"), ("B", "https://b.test"), ("A again", "https://a.test/x"))
    )
    monkeypatch.setattr(open_ai_tools, "aclient", client)

    text, sources = await open_ai_tools._chat_completion(
        open_ai_tools.TALK_MODEL, [{"role": "user", "content": "вопрос"}], open_ai_tools._web_search_body(True)
    )

    assert text == "Ответ"
    assert sources == [{"title": "A", "url": "https://a.test/x"}, {"title": "B", "url": "https://b.test"}]
    call = client.calls[0]
    assert call["model"] == open_ai_tools.TALK_MODEL
    assert call["extra_body"] == SEARCH_BODY
    assert call["extra_headers"] == open_ai_tools.extra_headers
