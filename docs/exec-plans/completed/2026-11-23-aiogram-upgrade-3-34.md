# 2026-11-23: Обновление aiogram 3.33.0 → 3.34.0 (Bot API 10.5)

## Контекст
- Продолжение апгрейда aiogram (см. `completed/2026-11-20-aiogram-upgrade-3-33.md`, 3.31.0 → 3.33.0).
- 3.34.0 добавляет полную поддержку Bot API 10.5 и меняет контракт `getMe`.
- Ключевые изменения:
  - `getMe` / `Bot.get_me()` / `Bot.me()` возвращают `BotFullInfo` вместо `User`;
    13 полей (все `can_*`/`has_*`/`supports_*`) обязательны;
  - `Bot.usernames()` строится из кэшированного `me()` (`username` + `active_usernames`)
    и больше не делает `getChat`, константа `USERNAMES_RETRY_AFTER` удалена;
  - `CallbackQuery` может содержать `inline_message_id` вместо `message`;
  - `WriteAccessAllowed.inviter` — новое поле;
  - `RichBlockExpandableBlockQuotation.text` → `blocks` (старое поле deprecated).
- Следствие: `Dispatcher.start_polling` вызывает `bot.me()` для лога, поэтому
  **self-hosted Bot API-сервер должен быть 10.5+**, иначе падение валидации на старте.

## План изменений
1. [x] `uv.lock` — `uv lock --upgrade-package aiogram` (3.33.0 → 3.34.0), `uv sync`.
   `pyproject.toml` оставлен на `aiogram>=3.33.0`: нижняя граница уже содержит
   security-фиксы, конкретная версия фиксируется локом.
2. [x] `tests/conftest.py` — мок `getMe` дополнен обязательными полями Bot API 10.5
   (иначе `BotFullInfo` не валидируется → `ClientDecodeError` в двух тестах
   `test_admin_panel.py::test_cmd_admin_reload_in_group` и
   `test_polls.py::test_poll_recount_with_bot_mention`).
3. [x] `.env.example` — комментарий про `TELEGRAM_API_URL`: self-hosted bot-api должен быть 10.5+.
4. [x] Тесты — новые не требуются: поведение прод-кода не изменилось,
   правка только в тестовом mock-сервере.
5. [x] Проверка: `ruff format --check`, `ruff check`, `pyright`, `pytest -q`, smoke `import start`.

## Риски и открытые вопросы
- Прод-код: единственное использование `bot.me()` — `routers/admin_panel.py:694`,
  берётся `me.username`, поле в `BotFullInfo` присутствует → правок не нужно.
- `Bot.usernames()` и rich-блоки (`RichBlock*`) в прод-коде не используются.
- Деплой: если включён `TELEGRAM_API_URL`, образ `telegram-bot-api` нужно обновить до 10.5+
  одновременно с выкаткой этого релиза, иначе бот не стартует.
- Транзитивные зависимости не менялись (`uv lock --check` чистый).

## Верификация
- `uv run python -c "import aiogram; print(aiogram.__version__)"` → `3.34.0`.
- `uv run pytest -q` → 1090 passed.
- `uv run python -c "import start"` — без ошибок.
- В логе поллинга печатается `Run polling for bot @<username> id=<id> - <full_name>`
  (после 3.34 формат использует `BotFullInfo.full_name`).
