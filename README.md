# mtl-tools

Инструменты и боты для экосистемы MTL (aiogram).

## Архитектура (текущая)

Проект следует принципам Clean Architecture с адаптацией под Telegram‑бота:

- **Delivery**: `routers/` (handlers) и `middlewares/` (db/app_context/throttling и т.п.).
- **Application**: `services/` — прикладные сервисы и use‑cases. Входная точка DI — `services/app_context.py`.
- **Domain**: `shared/domain/` — сущности и статусы (например, `SpamStatus`, `AdminStatus`).
- **Infrastructure**: `db/` (SQLAlchemy репозитории) и `shared/infrastructure/database/` (модели и Alembic).
- **Utilities/Integrations**: `other/` — утилиты, внешние сервисы, Telegram‑хелперы.

Важно: статус спама пользователя хранится в `BotUsers.user_type` и читается через `SpamStatusService`.

## Локальный запуск

1. Установите зависимости: `uv sync`.
2. Скопируйте `.env.example` в `.env` и заполните обязательные значения.
3. Запустите бота: `uv run python start.py`.

## Запуск через Docker Compose

1. Подготовьте конфигурацию окружения (`.env`). Его использует и приложение, и Alembic.
2. Соберите образы: `docker compose build`.
3. Запустите стек: `docker compose up -d`.
4. Бот при старте сам доводит схему базы до головы (`alembic upgrade head`) под advisory-блокировкой PostgreSQL — так же, как и в Swarm-стеке. При ошибке миграции бот не стартует и пишет причину в лог.
5. Стек поднимает `bot` и вспомогательные `postgres` и `redis`; `bot` ждёт готовности базы и применяет миграции при своём старте.
6. Для просмотра логов используйте `docker compose logs -f bot`.


## Запуск тестов

Для запуска тестов используется `uv`:

```bash
uv run pytest -q
```

Подробнее — `TESTING.md`.

## Documentation Map

- [AGENTS.md](AGENTS.md) — правила работы агента и intake-процесс.
- [AI_FIRST.md](AI_FIRST.md) — AI-first контракт и целевая operating model.
- [docs/architecture.md](docs/architecture.md) — текущая карта слоёв и границ.
- [docs/conventions.md](docs/conventions.md) — рабочие инженерные конвенции.
- [docs/glossary.md](docs/glossary.md) — единый словарь доменных терминов.
- [docs/exec-plans/](docs/exec-plans/) — execution plans (`active/` и `completed/`).
- [docs/tasks.md](docs/tasks.md) — backlog/заметки по задачам.

## Полезные команды

- Остановить стек: `docker compose down`.
- Перезапустить бота: `docker compose restart bot`.
- Ручной прогон миграций (при необходимости): `docker compose exec bot uv run --no-sync alembic -c shared/infrastructure/database/alembic/alembic.ini upgrade head`.

Перед запуском в production убедитесь, что значения в `.env` соответствуют боевой инфраструктуре и что доступ к PostgreSQL и Redis ограничен.
