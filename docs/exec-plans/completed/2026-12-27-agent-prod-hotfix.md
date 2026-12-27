# 2026-12-27-agent-prod-hotfix: прод без таблицы архива, text/plain 500, отклонённая публикация файла

## Контекст
- Прод docker3 (Swarm-стек `skynet`: `bot`, `skydb`, `redis`): таблицы `agent_messages` нет, `alembic current` = `fdbd5d0bbfcb`, не применена одна аддитивная миграция `a15c6868b362`. Причина: в прод-стеке нет one-shot сервиса `migrations` из compose, а `start.py` миграций не запускает. Последствия: каждая запись архива падает (`ProgrammingError`), `GET /agent/v1/history` — `text/plain 500`, `GET /agent/v1/files/{id}` — 500 (архив недоступен).
- Публикация файла от навеса отклонялась как `invalid_request`: httpx навеса ставит части `metadata` заголовок `Content-Type: application/json`, и aiohttp отдаёт её `bytearray`, а не `str`; проверка `isinstance(metadata, str)` падала. Воспроизведено локально байт-в-байт формой навеса (`skynet_agents/skynet.py`, `publish_file`).
- Решение владельца: миграции применяются при каждом старте бота, fail-fast при ошибке, защита от одновременного старта реплик, один механизм вместо compose-сервиса `migrations`; тест на «старт применяет неприменённые миграции».

## Область изменений
- Миграции при старте — `start.py`, `shared/infrastructure/database/alembic/env.py`, `docker-compose.yml`, `README.md`, `tests/system/test_db_migrations.py` (новый).
- Agent API — `services/agent_service.py`, `docs/contracts/skynet-agent-api.md`, `tests/services/test_agent_service.py`.
- Не менять: репозиторий архива, middleware, роутеры, навес.

## План изменений
1. [x] Шаг 1 — `start.py`: `apply_db_migrations()`: при каждом старте первым делом берёт advisory-lock PostgreSQL (с таймаутом ожидания), читает текущую ревизию, логирует неприменённые, выполняет `alembic upgrade head` в потоке, логирует результат; при ошибке — лог с причиной и стоп бота. `env.py`: `fileConfig(..., disable_existing_loggers=False)`, чтобы логгеры бота не глохли.
2. [x] Шаг 2 — Один механизм: убрать one-shot сервис `migrations` из `docker-compose.yml` (бот зависит только от `postgres`/`redis`), обновить `README.md`.
3. [x] Шаг 3 — `services/agent_service.py`: любая непредусмотренная ошибка Agent API — JSON `500 internal_error` (middleware приложения), а не `text/plain`; `invalid_request` получает `details` с полем, которое не прошло проверку; часть `metadata` принимается и как `str`, и как `bytes`.
4. [x] Шаг 4 — Контракт: поле `details` у ошибок, форма части `metadata`.
5. [x] Шаг 5 — Тесты: старт применяет миграции (юнит: вызов под блокировкой, fail-fast, список неприменённых; интеграция на настоящем PostgreSQL при `SKYNET_TEST_DATABASE_URL`: база на `fdbd5d0bbfcb` → старт → таблица есть, версия head; повторный старт — no-op); публикация файла формой навеса (httpx); JSON-ошибки history/files при упавшем хранилище; `details`.
6. [x] Шаг 6 — верификация зелёная (см. «Верификация»), перенести план в `docs/exec-plans/completed/` тем же коммитом, что и код.

## Риски и открытые вопросы
- Advisory-lock держится на отдельном соединении бота на время миграции; при недоступной БД бот не стартует (так и задумано: schema без гарантий хуже).
- `lock_timeout` сбрасывается после взятия блокировки, чтобы не влиять на остальные запросы этого соединения.
- Семантика файла не в архиве — `403 file_forbidden` по контракту (не `404`, чтобы не раскрывать существование файлов в чужих чатах); `403 agent_forbidden` — только неизвестный параметр `agent`.
- Навес интерпретирует `invalid_request` как проблему подписи и делает plain-повтор; после правки форма навеса проходит, `details` упростит разбор следующих случаев.

## Верификация
- `uv run pytest -q tests/system/test_db_migrations.py tests/services/test_agent_service.py`
- Интеграция на настоящем PostgreSQL: `SKYNET_TEST_DATABASE_URL=postgresql+asyncpg://… uv run pytest -q tests/system/test_db_migrations.py` (локально — одноразовый контейнер)
- `uv run ruff format --check .`
- `just lint`
- `just types`
- `just test`

## Результат
- Результат 2026-12-27: целевой набор `tests/system/test_db_migrations.py` + `tests/services/test_agent_service.py` — 88 passed, 1 skipped (интеграция без `SKYNET_TEST_DATABASE_URL`); `ruff format --check` — 244 файла; `just lint` — чисто; `just types` — 0 errors; `just test` — 1496 passed, 1 skipped.
- Интеграция на настоящем PostgreSQL 16 (одноразовый контейнер, удалён): пустая база → миграции до `fdbd5d0bbfcb` (состояние прода) → `apply_db_migrations()` двумя «репликами» одновременно → обе приходят к `a15c6868b362`, таблица `agent_messages` есть, миграция выполнена один раз; повторный старт — no-op. Тест поймал ошибку реализации: `SET lock_timeout = $1` с параметром PostgreSQL не принимает — заменено на `set_config()`.
- Публикация файла формой навеса воспроизведена локально (httpx, `metadata` с `Content-Type: application/json`): до правки — `400 invalid_request`, после — `200`, документ ушёл в Telegram и в архив.
- Семантика отказов файла оставлена по контракту: файла нет в архиве этого чата — `403 file_forbidden` (включая чужие и неизвестные, без раскрытия существования); `403 agent_forbidden` — только неизвестный параметр `agent`; `404 file_unavailable` — файл в архиве есть, но Telegram его не отдаёт.

## Послеплойная проверка (владелец)
- В логе старта бота: `database schema is up to date: a15c6868b362` (после ручного применения) либо `database migrations applied: …`.
- `GET /agent/v1/history` и `GET /agent/v1/files/{id}` — 200 JSON; при отключённой БД — JSON `500 internal_error`.
- Backfill «Тестовой группы»: `docker exec skynet_bot uv run --no-sync python -m scripts.agent_history_backfill --chat -1001767165598 --days 30 --dry-run`, затем без `--dry-run`.
- Агент получает файл из «Тестовой группы» (`GET /agent/v1/files/{id}` → 200) и отправляет файл с подписью (`POST /agent/v1/messages` multipart → 200).
