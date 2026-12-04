### Проверка фиксов предыдущего раунда
- **P1 (сообщения ботов и хештег-триггеры)**: [routers/last_handler.py](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L317-L353) — добавлен хелпер `_handle_triggers(message, app_context)` и вызывается в двух разрешённых ветках `_check_bot_message` (`caller is None` и `SpamStatus.GOOD` у `caller`) и в конце `cmd_last_check` ([routers/last_handler.py](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L759)). Ветка `guest_bot_spam` не затронута. Регрессий нет: `uv run pytest tests/services/test_trigger_service.py tests/routers/test_triggers.py -q` — `22 passed`, `uv run ruff format --check .`, `just lint`, `just types` — зелёные.
- **P3 (устаревшее упоминание `Trigger_Chats` в плане)**: в [2026-12-03-triggers.md](file:///home/itolstov/Projects/mtl/skynet_bot/docs/exec-plans/active/2026-12-03-triggers.md) ссылка убрана.

---

### Новые находки

Новых проблем уровня **P1** и **P2** не найдено.

- **P3** | [routers/last_handler.py](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L765) (и [routers/last_handler.py](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L317-L321))
  - **Суть**: `cmd_last_check_other` (обработчик не-текстовых сообщений) тоже вызывает `_check_bot_message`, а значит и `_handle_triggers` для сообщений ботов без текста.
  - **Почему это проблема**: сейчас это безвредно (`extract_hashtags(None, ...)` сразу возвращает `set()` без запроса в Grist), но при случайном расширении `_handle_triggers` в будущем оно сработает и из не-текстового роутера.
  - **Как чинить**: добавить `if not message.text: return` в начале `_handle_triggers` (или передавать флаг из `cmd_last_check_other`).

- **P3** | [services/trigger_service.py](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L157)
  - **Суть**: `reload()` пишет `logger.info(...)` каждые 30 секунд при истечении TTL (если в чатах появляется любой хештег или вызывается `/triggers`).
  - **Почему это проблема**: лишний шум в `INFO`-логах на каждый цикл кэша, даже когда данные в Grist не менялись.
  - **Как чинить**: перевести на `logger.debug` (или логировать `INFO` только при изменении количества/состава триггеров).

---

### Что упростить
Новых пунктов сверх уже зафиксированных в `BACKLOG` нет.

---

### Чего не хватает в тестах
- [tests/routers/test_triggers.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/routers/test_triggers.py):
  - Ветки `_check_bot_message` для guest-ботов: `SpamStatus.GOOD` у вызывающего (триггер срабатывает) и спам-ветка (сообщение удаляется, триггер **не** срабатывает).
  - Сообщение от канала / анонимного админа (`sender_chat`) с хештегом в `cmd_last_check`.
  - Раннее удаление сообщения в `cmd_last_check` (например, `no_first_link` удалил спам с хештегом) → триггер не срабатывает.
  - Сохранение `message_thread_id` (форум-топики) в `cmd_triggers` и `cq_trigger`.
- [tests/services/test_trigger_service.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/services/test_trigger_service.py) и [tests/routers/test_triggers.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/routers/test_triggers.py):
  - Длинный текст триггера (`> 4096` символов) — разбиение на несколько сообщений через `split_html` в `TriggerService.handle` и `cq_trigger`.
  - Перехват `TelegramAPIError` в `TriggerService.handle` и `cq_trigger` (невалидный HTML из Grist / удалённое исходное сообщение).

---

### Вердикт
**Коммитить** (с учётом согласованного бэклога и после переноса [2026-12-03-triggers.md](file:///home/itolstov/Projects/mtl/skynet_bot/docs/exec-plans/active/2026-12-03-triggers.md) в `docs/exec-plans/completed/` тем же коммитом).
