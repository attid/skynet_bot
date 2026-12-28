# 2026-12-28-agents-in-grist: агенты в таблице Grist и команда /reload

## Контекст
- Конфиг агентов — кортеж в коде (`other/constants.py`, `AGENTS`), валидация на импорте. Добавить агенту чат — правка исходников, коммит, сборка. Владелец хочет менять список в Grist: читается при старте и по команде `/reload` (без TTL).
- Решения владельца (тред, ответы на вопросы 9.1–9.3): таблица `AGENTS` в документе Grist `nq7XcSsszkiM6KJHW4TaSn` с колонками `owner` (Text), `name` (Text), `chat_ids` (Text), `channel_ids` (Text), `enabled` (Bool); URL Harness один на всех — в env; команда называется `/reload`, доступна администраторам Скайнета и в будущем будет перегружать не только агентов. При недоступном Grist на старте — стартовать без агентов и сообщить владельцу (простой вариант; Redis-копия не делается).
- Вопрос о подсказке команды (`@update_command_info`, `/help` и inline mode) владельцем не отвечён — команда пока без подсказки, вопрос задан заново.
- A (чтение сообщения по id) уже сделано и завершено отдельным планом; C (посты в каналы) пойдёт следом и возьмёт `channel_ids` отсюда.

## Область изменений
- Создать: `services/agent_registry.py`, `routers/reload.py`, `tests/services/test_agent_registry.py`, `tests/routers/test_reload.py`.
- `other/constants.py` — убрать `AGENTS`; остаются `Agent` (с новым полем `channel_ids`, по умолчанию пусто) и `validate_agents`.
- `other/config_reader.py`, `.env.example` — `agents_url` (`AGENTS_URL`, по умолчанию `http://skynet_agents:8090`).
- `other/grist_tools.py` — `MTLGrist.AGENTS`.
- `services/agent_history_service.py` — реестр вместо `constants.AGENTS`; `archived_chats()` — метод экземпляра.
- `services/agent_service.py`, `routers/agents.py` — поиск агента через реестр; фильтры получают `app_context`.
- `services/app_context.py`, `start.py` — инициализация реестра, чтение при старте с повторами, сообщение владельцу при неудаче.
- `scripts/agent_history_backfill.py` — реестр вместо `constants.AGENTS`.
- `docs/contracts/skynet-agent-api.md` — откуда берётся список агентов, `/reload`.
- Тесты: `tests/conftest.py`, `tests/routers/test_agents.py`, `tests/services/test_agent_service.py`, `tests/services/test_agent_history_service.py`, `tests/services/test_agent_file_service.py`, `tests/middlewares/test_agent_history.py`, `tests/scripts/test_agent_history_backfill.py`.
- Не менять: механику чтения по id, публикацию, файлы, `Agent.url` в задаче.

## План изменений
1. [x] Шаг 1 — конфиг и Grist: `agents_url` в `config_reader`, строка в `.env.example`; `MTLGrist.AGENTS = GristTableConfig("nq7XcSsszkiM6KJHW4TaSn", "AGENTS")`; `Agent.channel_ids`.
2. [x] Шаг 2 — `services/agent_registry.py`: `AgentRegistry.reload()` читает таблицу через `GristService.fetch_data`, строит записи (`chat_ids`/`channel_ids` — текст с id через запятую/пробел/перенос), пропускает выключенные и битые строки с описанием причины, прогоняет `validate_agents`; при ошибке списка целиком или недоступном Grist прежний список сохраняется. `agents()`, `by_owner()`, `archived_chats()`, `AgentRegistry.fixed()` для тестов.
3. [x] Шаг 3 — потребители: `AgentHistoryService(repository, registry)`, `AgentService(..., registry)`, `routers/agents.py` (фильтры принимают `app_context`), `app_context` (`agent_registry`, `init_agent_registry`), `start.py` (реестр до архива, чтение при старте фоновым таском — до 3 попыток с паузой 10 с, при неудаче — ошибка в лог и сообщение в личку владельцу), backfill-скрипт.
4. [x] Шаг 4 — `routers/reload.py`: `/reload` для администраторов Скайнета (`skyuser.is_skynet_admin()`), перечитывает агентов и отвечает списком («Ася (asya) — 2 чата») либо причиной неудачи («действующий список сохранён»); без подсказки команды — пока владелец не ответит.
5. [x] Шаг 5 — тесты: реестр через `mock_grist` (читает строки; выключенные пропущены; битый id — строка пропущена с причиной; дубль имени в чате — список отклонён, прежний сохранён; Grist недоступен — прежний сохранён; `fixed()`); `/reload` (админ получает список, не-админ — отказ, неудача Grist — причина и прежний список); фикстуры всех агентских тестов — реестр вместо `constants.AGENTS`.
6. [x] Шаг 6 — контракт: источник списка, `/reload`, права.
7. [x] Шаг 7 — Проверка: `just lint`, `just types`, `just test`, `uv run ruff format --check .`
8. [x] Шаг 8 — Все пункты `[x]`, «Верификация» зелёная локально → перенести план в `docs/exec-plans/completed/` тем же коммитом, что и код (AGENTS.md «Commit Gate»). Push не делать — запушит владелец.

## Риски и открытые вопросы
- Таблица в живом Grist не проверена: локальный `.env` даёт 401 на этот документ. Имя таблицы `AGENTS` взято из присланного класса; при расхождении старт сообщит владельцу, а правка — одна строка в `MTLGrist.AGENTS`.
- Строки в таблице пока не заполнены: до их появления (или записи через API) агентов нет — бот отвечает «имя ничего не запускает», API отвечает `403 agent_forbidden`.
- Права администратора Скайнета проверяются по username (`admin_service.is_skynet_admin`) — так уже делают остальные команды владельца (`Скайнет обнови гарантов`); на username-подмены опора прежняя.
- Без TTL список живёт до следующего `/reload` или рестарта — принято владельцем.

## Заметки по реализации
- Фильтры роутера в aiogram 3.34 выполняются до middlewares наблюдателя, поэтому `app_context` в них попадает не из middleware, а из workflow data (`dp["app_context"]`, start.py) либо из глобального синглтона — как `ChatInOption`; в тестах синглтон подменяет `router_app_context`.
- `AgentRegistry.fixed(...)` — список как есть, без источника (тесты, разовые запуски); `replace(...)` — открытая замена списка без чтения и валидации; `load_with_retries` — повторы только при недоступном Grist, таблица с ошибкой не повторяется.
- Тесты Grist: `mock_grist` только дописывает записи, поэтому `seed` в тестах сначала очищает таблицу; `MTLGrist.AGENTS.base_url` подменяется на мок-сервер, как в тестах триггеров.
- `/reload` без `@update_command_info` — решение владельца: команда скрытая, в подсказки (`/help`, inline mode) не попадает.
- Чтение Grist при старте идёт фоновым таском (`global_tasks`, как `load_globals`): реестр создаётся сразу пустым, архив и API строятся на нём, до прочтения таблицы агенты молчат; решение владельца — не задерживать запуск.

## Верификация
- `uv run pytest -q tests/services/test_agent_registry.py tests/routers/test_reload.py tests/routers/test_agents.py tests/services/test_agent_service.py tests/services/test_agent_history_service.py tests/services/test_agent_file_service.py tests/middlewares/test_agent_history.py tests/scripts/test_agent_history_backfill.py` — зелёные, включая новые тесты.
- `uv run ruff format --check .` — «N files already formatted», без изменённых.
- `just lint` — ruff без замечаний.
- `just types` — pyright, 0 errors.
- `just test` — полный набор зелёный (не меньше прошедших до правки).

## Результат
- 2026-12-28: целевой набор — 240 passed; `ruff format --check` — 250 файлов; `just lint` — чисто; `just types` — 0 errors; `just test` — 1546 passed, 1 skipped (после A было 1525). Добавлено 21 тест: реестр — 15, `/reload` — 4, чтение при старте — 2.

## Послеплойная проверка (владелец)
- Заполнить в Grist `AGENTS` три строки (Ася, Вася, Лета — те же чаты, что были в коде), `enabled = true`; в env продa при необходимости задать `AGENTS_URL` (по умолчанию уже `http://skynet_agents:8090`).
- После деплоя: в логе старта — «agents loaded: 3»; если нет — в личку придёт сообщение с причиной. `/reload` от администратора Скайнета отвечает списком агентов; правка чата в Grist и снова `/reload` — агент отвечает в новом чате без деплоя.
