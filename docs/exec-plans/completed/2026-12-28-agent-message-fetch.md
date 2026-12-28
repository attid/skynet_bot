# 2026-12-28-agent-message-fetch: сообщение агенту по id через MTProto-сессию бота

## Контекст
- Агент читает старые сообщения группы через архив (`GET /agent/v1/history`), но архив начинается с включения группы; в сообщениях часто есть ссылки на другие сообщения того же чата — месячной и годичной давности. Загружать всю историю в базу ради нескольких ссылок смысла нет.
- «Pyrogram» в проекте — тот же бот через MTProto (`other/pyro_tools.py`, `Client(bot_token=…)`). Бот историю не листает, но читает сообщение супергруппы по id независимо от возраста (проверено живьём 2026-12-26 при backfill: читался id 1 USDM 2023 года, удалённые id приходят пустыми). В проде сессия уже поднята внутри процесса бота (`start.py`, `pyro_start()`).
- Решение владельца: отдельная ручка чтения одного сообщения по id, архив спросить первым, лимит 10 обращений к Telegram в час на агента, счётчик в памяти (сброс при рестарте не страшен), в ответ добавлять спрятанные за словом ссылки (`links`). B (конфиг агентов в Grist) и C (посты в каналы) — отдельными планами после.

## Область изменений
- Создать: `other/message_reader.py` (вызов MTProto + конвертация сообщения в запись архива и `links`), `tests/other/test_message_reader.py`.
- `services/agent_service.py` — `GET /agent/v1/history/{message_id}`: токен → агент → чат → id; архив первым; лимит; хранение прочитанного.
- `services/agent_history_service.py` — `find_message` (точечный поиск), публичный `store`.
- `db/repositories/agent_messages.py`, `services/repositories/agent_messages.py`, `services/interfaces/repositories.py` — `find_message(chat_id, message_id)`.
- `scripts/agent_history_backfill.py` — конвертация переезжает в `other/message_reader.py`, скрипт её импортирует, поведение без изменений.
- `services/app_context.py` — подключение читалки к `AgentService`.
- `docs/contracts/skynet-agent-api.md`, `docs/contracts/README.md` — этап 4.
- Тесты: `tests/conftest.py`, `tests/services/test_agent_service.py`, `tests/services/test_agent_history_service.py`, `tests/db/test_agent_messages.py`, `tests/scripts/test_agent_history_backfill.py`.
- Не менять: публикацию, файлы, роутер `routers/agents.py`, схему БД.

## План изменений
1. [x] Шаг 1 — `other/message_reader.py`: `read_message(client, chat_id, message_id)` → `FetchedMessage(record, links)` или `None` (удалённый, несуществующий, служебный id неразличимы); `ReaderUnavailable` (сессия не запущена), `TelegramFloodWait(retry_after)`; конвертация `record_from_mtproto`, `attachments_from_mtproto`, `author_type_from_mtproto`, `time_from_mtproto`, `exists` — переезжают из скрипта; `links_from_mtproto` — text_link/caption_link по UTF-16 offset/length; `session_reader` — читалка поверх `get_pyro_app()`, клиент берётся лениво.
2. [x] Шаг 2 — репозиторий и архив: `async_find_message` / `find_message` в трёх слоях и в протоколе; `AgentHistoryService.find_message`, `_store` → публичный `store`; дубль репозитория в `tests/conftest.py`.
3. [x] Шаг 3 — `services/agent_service.py`: маршрут `PATH_MESSAGE`, `handle_message`: архив первым (без Telegram и без лимита), при промахе — лимит (скользящее окно, `fetch_limit`/`fetch_window`, `time.monotonic()`), читалка, хранение через `store` (не рвёт ответ), ответ `{"chat_id", "message", "links"}`; ошибки `429 rate_limited` + `retry_after`, `404 message_unavailable`, `503 reader_unavailable`; `_error` получает `extra`. `services/app_context.py` — `session_reader` в `AgentService`.
4. [x] Шаг 4 — скрипт backfill: импорт переехавших функций, свои `is_content`, перебор id и паузы без изменений; тесты скрипта — новые имена.
5. [x] Шаг 5 — тесты: читалка (запись, пустой и служебный id, остановленная сессия, flood, ссылки с emoji перед ними); эндпоинт (из архива без читалки; промах → прочитано, сохранено, повтор — из архива; 404; отказы до любого чтения; лимит на агента, окно истекает, чужой агент не влияет; flood → 429; без сессии → 503; упавший архив не рвёт ответ; упавшая читалка → JSON 500); репозиторий (SQLite) и сервис архива — `find_message`.
6. [x] Шаг 6 — контракт: этап 4, таблица этапов, ошибки, примеры отказов, проверка реализации; `docs/contracts/README.md`.
7. [x] Шаг 7 — Проверка: `just lint`, `just types`, `just test`, `uv run ruff format --check .`
8. [x] Шаг 8 — Все пункты `[x]`, «Верификация» зелёная локально → перенести план в `docs/exec-plans/completed/` тем же коммитом, что и код (AGENTS.md «Commit Gate»). Push не делать — запушит владелец.

## Заметки по реализации
- Читалка — injectable-зависимость `AgentService` (как `client_factory` у backfill): в тестах подставляется дубль, MTProto-сервера в мок-стенде проекта нет.
- Попадание в архив и отказы 400/401/403 лимит не расходуют; удалённый id и flood от Telegram — расходуют (обращение было).
- «Сессия запущена» определяется по `client.session is not None`: у этой сборки Pyrogram 2.2.17 нет `Client.is_started`, а `session` держится только между `start()` и `stop()`.
- `MessageEntityType.TEXT_LINK.value` — это raw-класс, а не строка, поэтому тип сущности сравнивается с самой константой перечисления; текст сущности вырезается по UTF-16 offset/length.
- «Мутационная» проверка тестов: без лимита падает тест лимита, без обращения к архиву — тесты «из архива» и «прочитано и сохранено»; после восстановления зелёные.
- У записи, прочитанной по id, `thread_id` пуст (Pyrogram 2.2.17 не отдаёт топик) — как у backfill. Сообщения ботов читаются и хранятся наравне с остальными: агент просил именно этот id.
- Архив хранит plain text без entities, поэтому для сообщения из архива `links` пуст; видимая ссылка остаётся в `text`.

## Риски и открытые вопросы
- Читалка ходит в Telegram только по id в чате, который уже разрешён агенту: узнать что-либо о чужом чате через неё нельзя (403 до любого чтения).
- Счётчик лимита в памяти: при рестарте агент получает ещё 10 чтений — принято владельцем.
- Если сессия не поднялась (`PYRO_API_ID` не задан), метод отвечает `503 reader_unavailable`; архив и публикация работают как прежде.
- flood-ожидание Telegram на серию `channels.getMessages` (~25 с) передаётся агенту как `429` с `retry_after`.

## Верификация
- `uv run pytest -q tests/other/test_message_reader.py tests/services/test_agent_service.py tests/services/test_agent_history_service.py tests/db/test_agent_messages.py tests/scripts/test_agent_history_backfill.py` — зелёные, включая новые тесты.
- `uv run ruff format --check .` — «N files already formatted», без изменённых.
- `just lint` — ruff без замечаний.
- `just types` — pyright, 0 errors.
- `just test` — полный набор зелёный (не меньше прошедших до правки).

## Результат
- 2026-12-28: целевой набор — 175 passed; `ruff format --check` — 246 файлов; `just lint` — чисто; `just types` — 0 errors; `just test` — 1525 passed, 1 skipped (до правки 1506 passed, 1 skipped). Добавлено 19 тестов: читалка — 9, эндпоинт — 8, репозиторий — 1, сервис архива — 1.

## Послеплойная проверка (владелец)
- В «Тестовой группе» попросить агента прочитать сообщение трёхлетней давности по ссылке: `GET /agent/v1/history/<id>?agent=…&chat_id=…` отвечает 200, запись появляется в `GET /agent/v1/history`, её вложение (если есть) скачивается через `GET /agent/v1/files/{file_id}`.
- Удалённый id даёт `404 message_unavailable`; 11-й запрос за час — `429 rate_limited` с `retry_after`.
- Убедиться, что в проде задан `PYRO_API_ID` (иначе метод отвечает `503 reader_unavailable`, в логе старта — «pyro_api_id is disabled»).
