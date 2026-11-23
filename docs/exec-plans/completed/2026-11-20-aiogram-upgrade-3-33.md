# 2026-11-20: Обновление aiogram 3.31.0 → 3.33.0

## Контекст
- В `pyproject.toml` зависимость задана как `aiogram>=3.20.0`, в `uv.lock` зафиксирована 3.31.0.
- Актуальный релиз — 3.33.0, он закрывает три security-advisory:
  - GHSA-52j5-qrwv-2vf2 — токен бота попадал в текст сетевых ошибок
    (`TelegramNetworkError`, ошибки `aiohttp` из `Bot.download_file()` / `Bot.download()`);
  - GHSA-fvpw-9jw8-rj3h — обходы фильтров: `CallbackData.pack()` с самоперекрывающимся
    разделителем, `and_f(...)` не пробрасывал данные дальше, фильтр, вернувший awaitable,
    молча проходил для каждого апдейта, `StateFilter`/`Group` для `StatesGroup` глубже 3 уровней,
    фильтры на входе в Scene;
  - GHSA-hv98-r5fx-wc83 — недекодируемые апдейты на webhook-пути, экспоненциальная валидация
    вложенных union'ов, `Update.event_type` держал последние 128 апдейтов в кэше процесса.
- Дополнительно 3.33.0 удаляет `aiogram.utils.mypy_hacks` и меняет поведение
  `dp.update.filter(...)` (ранее игнорировались — теперь применяются).

## План изменений
1. [ ] `pyproject.toml` — поднять нижнюю границу до `aiogram>=3.33.0`.
2. [ ] `uv.lock` — `uv lock --upgrade-package aiogram`, пересчёт транзитивных
   (`aiohttp`, `pydantic`, `magic-filter`, `typing-extensions`), `uv sync`.
3. [ ] Проверить совместимость внутренних импортов `middlewares/retry.py`
   (`DEFAULT_BACKOFF_CONFIG`, `aiogram.methods.base`, `aiogram.utils.backoff`)
   и `aiogram.client.session.middlewares.base`.
4. [ ] Проверить отсутствие затронутых API: `mypy_hacks`, кастомные `sep` в `CallbackData`,
   `and_f`/`or_f`, `dp.update.filter(...)`, `functools.partial` над `Filter`,
   `StatesGroup` глубже 1 уровня.
5. [ ] Тесты: прогон существующего набора (`tests/`) — регрессий не ожидается,
   новые тесты добавляются только если поведение реально изменилось.
6. [ ] Проверка: `uv run ruff format --check .`, `uv run ruff check .`, `uv run pyright`,
   `uv run pytest -q`, smoke-импорт `start.py`.

## Риски и открытые вопросы
- `dp.update.filter(...)` теперь исполняется (у нас таких регистраций нет — проверено grep'ом).
- Фильтры, возвращающие awaitable, теперь дают `TypeError` вместо «пропустить всё»
  (у нас нет sync-фильтров, возвращающих корутину — проверено grep'ом).
- `CallbackData.pack()` запрещает самоперекрывающиеся многорзрядные разделители
  (у нас везде дефолтный односимвольный `:`) — влияния нет.
- Возможен апдейт Bot API-моделей в 3.32–3.33; на наш код влияет только если мы
  сериализуем/валидируем «живые» апдейты вручную (проверяется тестами).
- Экспериментальный `aiogram.test` (extra `test`) в 3.33 не подключаем:
  у нас свои mock-серверы в `tests/conftest.py`, см. `docs/conventions.md#tests`.

## Верификация
- `uv run python -c "import aiogram; print(aiogram.__version__)"` → `3.33.0`.
- `uv lock --check` не вносит изменений после апдейта.
- `uv run pytest -q` — зелёный (в первую очередь `tests/middlewares/*`,
  `tests/routers/*`, `tests/system/test_app_lifecycle.py`).
- `uv run python -c "import start"` — без ошибок импорта/инициализации фильтров.
