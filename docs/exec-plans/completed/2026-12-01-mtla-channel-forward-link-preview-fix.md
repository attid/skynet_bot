# 2026-12-01-mtla-channel-forward-link-preview-fix: пересылка постов с ссылками падает на PydanticSerializationError

Статус: завершён 2026-12-01 — код, все проверки зелёные (ruff, ruff format, pyright,
1103 теста, gitleaks).

## Контекст
- Прод (образ `66736bc`, aiogram 3.34.0): 2026-11-30 21:15:47Z пост `message_id=921`
  канала совета («Вопрос 348», две ссылки `eurmtl.me/sign_tools/…`) дошёл до
  `routers/mtla_channel_forward.py` и упал до вызова `post_eurmtl_channel_post`:
  `PydanticSerializationError: Unable to serialize unknown type: <class 'aiogram.client.default.Default'>`.
  Пост потерян; успешных пересылок за 42 часа нет.
- Корневая причина (воспроизведено локально): `Message.link_preview_options` — вложенная
  модель `LinkPreviewOptions`, у которой поля `is_disabled`, `show_above_text`,
  `prefer_small_media`, `prefer_large_media` имеют дефолт `Default(...)`. Это плейсхолдеры
  для *исходящих* методов (резолвятся через настройки бота в `session.prepare_value`),
  но тот же класс используется для *входящего* сообщения, где резолва нет. Любой пост,
  где Telegram прислал `link_preview_options` (только `url`; `url`+`is_disabled: false`;
  даже `is_disabled: true`), роняет `message.model_dump(mode="json")` и `model_dump_json()`.
  Практически: любой пост с ссылкой. Посты без ссылок проходят — поэтому 8 тестов
  `test_mtla_channel_forward.py` (фикстура без ссылок) зелёные, а прод упал на первом
  посте с ссылками.
- Это не регрессия образа и не регрессия aiogram 3.34: `Default`-дефолты в
  `LinkPreviewOptions` есть с aiogram 3.3 (Bot API 7.0). Upstream считает поведение
  «не багом»: `model_dump` на объектах с `Default` не поддерживается, штатный путь —
  `aiogram.utils.serialization.deserialize_telegram_object_to_python`
  (issues aiogram#1450, #1593, #1643; docs `utils/serialization`).
- Почему не `exclude_unset=True`: на смонтированном на боте апдейте (прод,
  `Dispatcher` монтирует бота при получении) он даёт тот же результат, что утилита,
  но `Dispatcher.feed_update` для несмонтированного апдейта делает roundtrip
  `model_dump()` → `model_validate()` и превращает плейсхолдеры из дефолтов в
  *явно установленные* значения — после чего `exclude_unset` уже не исключает их и
  сериализация снова падает (так ведёт себя паттерн тестов репо `dp.feed_update`).
  Утилита резолвит `Default` независимо от set/unset и даёт идентичный вывод в обоих
  сценариях (проверено: `S1 == S2`). Проверено также: ключ — `from_user` (имя поля,
  не алиас), `date` — int, неизвестные поля (`extra="allow"`) сохраняются, `None`
  отбрасываются; фейковый бот утилиты `aiohttp`-сессию не открывает.
- Сайт (`eurmtl.me@a86cfc2`, `routers/d2_channel_import.py`, aiogram 3.31) толерантен
  к отсутствующим ключам: `data.get("text"/"caption")`, `data.get("poll")`,
  `types.Message.model_validate(data)` с `extra="allow"`; обязательны только
  `message_id`, `chat`, `date` — Telegram шлёт их всегда. Изменение формы тела
  (было «все ключи с `null`», стало «только присланные») для сайта прозрачно.
- Тот же класс ошибки без падения: `other/aiogram_tools.py` `describe_reply_dump` —
  диагностический дамп сообщения, на которое ответил юзер, когда decode не нашёл в нём
  ссылку `eurmtl.me` (`routers/stellar.py` `/decode`, `routers/talk_handlers.py`
  «skynet decode»). `reply.model_dump_json` бросал то же исключение → `except` →
  «cannot dump replied message» + `repr`: дамп терялся ровно на сообщениях со ссылками
  (воспроизведено).
- Отчёт с сервера: `sessions/2026-12-01-skynet-log-question-348-forward-error.md`
  (в репо сервера), использован как наводка, каждое утверждение перепроверено локально.

## План изменений
1. [x] `routers/mtla_channel_forward.py` — `forward_mtla_council_post` строит тело через
       `deserialize_telegram_object_to_python(message)`; docstring объясняет, почему
       (`Default` во входящих объектах, roundtrip в `feed_update`).
2. [x] `other/web_tools.py` — только docstring `post_eurmtl_channel_post` (Args:
       форма тела = только присланные Telegram поля).
3. [x] `tests/routers/test_mtla_channel_forward.py`:
       - фикстура `make_channel_post` принимает `**extra` (поля, присланные Telegram)
         и больше не передаёт `poll=None` явно; в тесте доставки вместо
         `body["poll"] is None` — `"poll" not in body`;
       - новый параметризованный тест: пост с `link_preview_options` трёх видов
         (`{"url": …}`, `{"url": …, "is_disabled": False}`, `{"is_disabled": True}`)
         + `author_signature` + `entities` → доставлен одним запросом, в теле
         `link_preview_options` и `text`; против старого роутера все три падают с
         `PydanticSerializationError` (проверено).
4. [x] `other/aiogram_tools.py` — `describe_reply_dump` строит дамп той же утилитой
       (`json.dumps(…, ensure_ascii=False)`), `reply_keys` — из её ключей; `try/except`
       с `repr`-fallback оставлен.
5. [x] `tests/other/test_aiogram_tools.py` — `test_describe_reply_dump_keeps_reply_with_link_preview`
       (ответ с превью ссылки → `reply_dump=` с `link_preview_options`, без `reply_repr`;
       против старой функции красный) и `test_describe_reply_dump_without_reply`.
6. [x] Docs: только этот план. Завершённый план `2026-11-28-mtla-channel-forward.md`
       не редактируем (история; в нём «9 тестов» — фактически 8). Строка «ровно
       `model_dump(mode="json")`, `poll: null`» в планах сайта — владельцу eurmtl.me
       на усмотрение, код сайта менять не нужно.
7. [x] Проверка: `just lint`, `uv run --group dev ruff format --check .`, `just types`,
       `just test`, `just secrets` — все зелёные 2026-12-01.
8. [x] Все пункты `[x]`, «Верификация» зелёная локально → план перенесён в
       `docs/exec-plans/completed/` тем же коммитом, что и код (AGENTS.md «Commit Gate»).

## Риски и открытые вопросы
- Форма тела меняется для *всех* постов, не только с ссылками: сайт получит только
  присланные Telegram поля. Проверено по коду сайта — все чтения через `.get`,
  обязательные ключи приходят всегда. Риск низкий.
- Утилита создаёт фейкового `Bot("42:Fake")` на вызов — без сети, для нескольких постов
  и decode-запросов в сутки пренебрежимо.
- Потерянный пост 921 эта правка не восстанавливает. Решение владельца (2026-12-01):
  не занимаемся, работаем только с кодом.
- `.env.example` не трогаем: `EURMTL_CHANNEL_POST_URL` — тестовый оверрайд.

## Верификация
Запущены локально 2026-12-01, все зелёные:
- `uv run --group dev pytest tests/routers/test_mtla_channel_forward.py -q` —
  11 passed (8 прежних + 3 параметризованных на `link_preview_options`).
- `uv run --group dev pytest tests/other/test_aiogram_tools.py -q` — 11 passed
  (9 прежних + 2 новых).
- Контроль регрессии: тесты пересылки против старого роутера — 3 новых красные с
  `PydanticSerializationError`; тест `describe_reply_dump` против старой функции —
  красный (`reply_repr=` fallback).
- Локальная сверка формы тела: на посте с ссылкой утилита == `exclude_unset` для
  смонтированного апдейта; после roundtrip `feed_update` утилита даёт тот же вывод,
  `exclude_unset` падает.
- `just lint` (All checks passed), `uv run --group dev ruff format --check .`
  (215 files already formatted), `just types` (0 errors), `just test` (1103 passed),
  `just secrets` (gitleaks, no leaks found).

## Послеплойная проверка (владелец)
Не блокирует завершение плана.
- Пост с ссылкой в канале совета → в логах бота `post_eurmtl_channel_post: delivered … status=200`,
  в Sentry нет новых `PydanticSerializationError` из `mtla_channel_forward`.
- В Grist появляется строка `D2_QUESTIONS`/`D2_QUESTION_DATA` со ссылкой на пост.
- `/decode` ответом на сообщение со ссылкой без тулзы → в логе `reply_dump={…}` вместо
  «cannot dump replied message».
