# 2026-12-06-triggers-media-filter: Media только по id строк триггеров и починка filter_dict

## Контекст
- Смоктест владельца: в логе на каждую перезагрузку 65 DEBUG-строк
  `Media row N has no numeric TgId, skipped` — в `Media` сотни строк и там заведомо не только
  Telegram (владелец это знает, шум не нужен). Запросов к Grist при этом ровно 2 на
  перезагрузку: `Media` целиком + `Triggers` целиком.
- Решение владельца: шум убрать; второй запрос облегчить — читать `Media` только для строк,
  на которые ссылаются триггеры (`filter={"id": [...]}`), и починить передачу фильтра.
- Баг: `GristService.fetch_data(table, filter_dict)` передаёт `filter_dict` позиционно, то есть
  в параметр `sort` метода `grist_manager.fetch_data` (отмечен в плане 2026-12-03, вне области).
  Других вызывающих с фильтром нет (`routers/rely_router.py` зовёт менеджер напрямую с keyword),
  починка безопасна.

## Область изменений
- Изменить:
  - `services/external_services.py` — `GristService.fetch_data` передаёт `filter_dict` keyword;
  - `services/trigger_service.py` — сначала `Triggers`, потом `Media` с фильтром по id строк
    из `Chats` включённых триггеров (без ссылок — запроса к `Media` нет вообще); без построчного
    DEBUG о `Media` без `TgId`;
  - `tests/conftest.py` — mock Grist `GET /records` понимает `filter` (по `id` и по колонкам
    `fields`) и пишет его в `state.requests`;
  - `tests/services/test_trigger_service.py` — фильтр в запросе к `Media`, одна строка `Media`
    без ссылок не приходит, без включённых триггеров — 1 запрос, регрессия починки обёртки.
- Не менять: `other/grist_tools.py` (формирование URL с `filter` уже есть), роутеры, кэш, кулдаун.

## План изменений
1. [x] Шаг 1 — `services/external_services.py`: `grist_manager.fetch_data(table, filter_dict=filter_dict)`.
2. [x] Шаг 2 — `services/trigger_service.py`:
   - `reload()`: `Triggers` → собрать id строк `Media` из `Chats` включённых строк →
     `Media` с `{"id": sorted(ids)}` (пусто → без запроса) → разбор как раньше;
   - `_parse_media`: убрать построчный `logger.debug`, строки без числового `TgId` пропускаются молча;
   - предупреждение о строке триггера, ссылающейся на `Media` без `TgId`, остаётся — это ошибка конфигурации.
3. [x] Шаг 3 — `tests/conftest.py`: mock Grist фильтрует `records` по `filter` из query string.
4. [x] Шаг 4 — тесты сервиса: фильтр в запросе, только указанные строки `Media`, один запрос без
   включённых триггеров, `GristService.fetch_data(..., filter_dict=)` фильтрует (а не сортирует).
5. [x] Шаг 5 — верификация зелёная (см. «Верификация»).
6. [x] Шаг 6 — все пункты `[x]`, «Верификация» зелёная локально → перенести план в
   `docs/exec-plans/completed/` тем же коммитом, что и код (AGENTS.md «Commit Gate»).

## Риски и открытые вопросы
- Фильтр Grist по служебной колонке `id` (`filter={"id": [1, 2]}`) на живом сервере отсюда не
  проверен (токен в `.env` — плейсхолдер, 401). Если Grist такой фильтр не примет, запрос упадёт
  → `reload()` вернёт `False`, кэш сохранится, в логе будет warning; если молча вернёт всё —
  просто без оптимизации. Проверяется в послеплойной проверке по логу
  `triggers: loaded N triggers for M chats` и отсутствию warnings.
- Строка `Triggers`, ссылающаяся на `Media` без числового `TgId`, теперь не попадёт в ответ
  `Media` (её id в фильтре есть, но `TgId` пуст) — предупреждение в логе остаётся, как раньше.

## Верификация
- Команды (все обязаны быть зелёными до переноса плана в `completed/`):
  - `uv run ruff format --check .`
  - `just lint`
  - `just types`
  - `just test`
- Ожидаемые артефакты: `All checks passed!`, `0 errors` от pyright, `N passed` без failed/error.

## Послеплойная проверка (владелец)
- В чате с триггерами отправить любой хештег из списка → пришёл текст.
- В логе: `triggers: loaded N triggers for M chats` без warning и без строк про `Media row … TgId`.
- При желании — в Grist (Access rules / Activity) убедиться, что запрос к `Media` идёт с `filter={"id":[…]}`.
