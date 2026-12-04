Ниже — ревью незакоммиченных изменений по хештег-триггерам. Изменений в репозиторий не вносилось; локально проверены только линтер, форматтер, `pyright` и новые тесты (`21 passed`).

### P1

- [routers/last_handler.py:672](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L672) (см. также [routers/last_handler.py:317-359](file:///home/itolstov/Projects/mtl/skynet_bot/routers/last_handler.py#L317-L359))
  - **Суть:** `cmd_last_check` в самом начале делает `if await _check_bot_message(message, app_context): return`, а `_check_bot_message` возвращает `True` для всех сообщений от ботов без `sender_chat` (и для обычных ботов-участников на строке 339, и для разрешённых guest-ботов на строке 343, и для заблокированных на строке 359).
  - **Почему проблема:** Нарушается согласованное решение «хештеги в сообщениях ботов, анонимных админов и каналов тоже срабатывают». Сейчас до `trigger_service.handle(message)` в строке 751 доходят только сообщения от `sender_chat` (анонимные админы и каналы), а сообщения обычных ботов и guest-ботов отсекаются на строке 673.
  - **Как чинить:** Перед возвратом в `_check_bot_message` (для разрешённых ветвей, где сообщение не удалено, то есть строки 339 и 343) или в `cmd_last_check` (если `_check_bot_message` вернул `True`, но сообщение не было удалено как спам) вызывать `trigger_service.handle(message)`.

### P2

- [services/trigger_service.py:282-299](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L282-L299)
  - **Суть:** `self.mark_fired(message.chat.id, trigger.row_id)` вызывается до `await message.reply(chunks[0])`.
  - **Почему проблема:** В `cmd_last_check` строка 714 (`await check_mute(...)`) может удалить сообщение, не прерывая обработчик; также сообщение может быть удалено конкурентно или Telegram вернёт временный `TelegramAPIError`. В этом случае `message.reply` падает, бот ничего не отправляет и возвращает `False`, но кулдаун на 60 с уже записан и блокирует следующие валидные сообщения.
  - **Как чинить:** Ставить кулдаун после успешной отправки первого чанка (либо запоминать прежнее значение `_cooldown_until.get(key)`, выставлять блокировку на время `await message.reply(chunks[0])` от гонок и откатывать её в `except TelegramAPIError:` до отправки второго чанка).

- [routers/triggers.py:76-88](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L76-L88)
  - **Суть:** В `cq_trigger` вызов `await query.answer()` стоит до `bot.send_message(...)` и не обёрнут в обработку `TelegramAPIError`, а при ошибке `bot.send_message` обработчик молча возвращается.
  - **Почему проблема:** 1) Если `bot.send_message` падает (например, невалидный HTML в Grist или нет прав в топике), пользователь уже получил пустой `answerCallbackQuery` и не видит никакого сообщения об ошибке. 2) Если `get_for_chat` на строке 71 вызвал обновление кэша Grist и оно заняло >10 с, `await query.answer()` на строке 76 упадёт с `TelegramBadRequest` (`query is too old`) и сорвёт отправку триггера в чат.
  - **Как чинить:** Сначала отправлять сообщение, при `TelegramAPIError` показывать пользователю `query.answer(..., show_alert=True)` (в `suppress(TelegramAPIError)`), а при успехе закрывать коллбек через `suppress(TelegramAPIError): await query.answer()`. То же `suppress(TelegramAPIError)` добавить для вызова на строке 73.

- [services/trigger_service.py:138-165](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L138-L165)
  - **Суть:** В `ensure_fresh` / `reload` нет `asyncio.Lock`, нет backoff при ошибке Grist, а запросы к `MTL_ADMINS_MEDIA` и `TRIGGERS` выполняются последовательно.
  - **Почему проблема:** Если Grist недоступен или возвращает 401/500, `_loaded_at` не обновляется, и **каждое** сообщение с любым `#хештегом` в **любом** чате (даже где нет триггеров) будет заново блокировать `cmd_last_check` на 2 последовательных HTTP-запроса (причём `HTTPSessionManager` в [other/web_tools.py:40](file:///home/itolstov/Projects/mtl/skynet_bot/other/web_tools.py#L40) не задаёт таймаут меньше дефолтных 300 с `aiohttp`). А при истечении TTL параллельные сообщения запускают stampede одинаковых `reload()`.
  - **Как чинить:** Добавить `asyncio.Lock` с повторной проверкой TTL внутри `ensure_fresh`, загружать обе таблицы параллельно через `asyncio.gather`, и хранить короткий backoff/timestamp неудачной попытки (например, 15–30 с до следующей попытки при ошибке), сохраняя прежний кэш.

- [routers/triggers.py:49-63](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L49-L63)
  - **Суть:** В `cmd_triggers` вызов `reply_ephemeral` не защищён от `TelegramAPIError`, а сама команда и `cq_trigger` не имеют защиты от флуда.
  - **Почему проблема:** 1) Если бот не может писать в чат/топик или Telegram отклонит `ephemeral_message_parameters`, команда упадёт с необработанным исключением (Sentry) и не удалит сообщение `/triggers`. 2) `cmd_triggers` без `@rate_limit`, а на `CallbackQuery` `ThrottlingMiddleware` не действует ([middlewares/throttling.py:71-72](file:///home/itolstov/Projects/mtl/skynet_bot/middlewares/throttling.py#L71-L72)): любой участник может спамить `/triggers` (причём для анонимного админа/канала ответ уйдёт публично) или многократно кликать по кнопке в открытом меню, заливая чат публичными сообщениями (даже без расхода 60-секундного авто-кулдауна).
  - **Как чинить:** Обернуть `reply_ephemeral` в `try/except TelegramAPIError` (логировать предупреждение и всё равно выполнять `delete_now`), повесить `@rate_limit(...)` на `cmd_triggers` и/или короткий per-user дебаунс на клик в `cq_trigger`.

- [services/trigger_service.py:26,286](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L26) и [routers/triggers.py:82](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L82) (через [other/aiogram_tools.py:331-348](file:///home/itolstov/Projects/mtl/skynet_bot/other/aiogram_tools.py#L331-L348))
  - **Суть:** Длинный текст режется через `split_html(trigger.text, 4096)`.
  - **Почему проблема:** `split_html` режет только по `\n` (или жёстко по `limit`) и не закрывает/не переоткрывает открытые HTML-теги (`<b>`, `<i>`, `<pre>`, `<blockquote>`, `<a>`). Многострочный тег на границе 4096 символов сломает оба чанка (`can't parse entities`). Дополнительно `4096` по `len(str)` впритык без запаса на UTF-16 (эмодзи) — в `other/aiogram_tools.py:314` для этого используется `PLAIN_MESSAGE_LIMIT = 4000`.
  - **Как чинить:** Использовать лимит с запасом (например `PLAIN_MESSAGE_LIMIT = 4000`) и либо закрывать/открывать незакрытые HTML-теги на границе чанков, либо резать по закрытым блокам/ограничивать длину текста в Grist.

### P3

- [routers/triggers.py:71,83](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L71) — `cq_trigger` доверяет `callback_data.chat_id`, не проверяя соответствие `query.message.chat.id` (если `query.message` присутствует). Лучше явно отклонять несовпадающий `chat_id` или брать `query.message.chat.id`.
- [services/trigger_service.py:174-178](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L174-L178) — `_parse_media` пропускает `TgId == 0` как валидный `chat_id` (`_int_or_none(0)` возвращает `0`); стоит проверять `if not chat_id:`.
- [services/trigger_service.py:193-198](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L193-L198) — `_parse_triggers` принимает `Hashtag` с пробелами внутри (например, `#два слова`): в Telegram такой хештег никогда не сматчится, но появится неработающей кнопкой в `/triggers`.
- [routers/triggers.py:34-46](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L34-L46) — `build_menu` не ограничивает количество кнопок лимитом Telegram Bot API (100 кнопок на `InlineKeyboardMarkup`).
- [docs/exec-plans/active/2026-12-03-triggers.md:41,115](file:///home/itolstov/Projects/mtl/skynet_bot/docs/exec-plans/active/2026-12-03-triggers.md#L41) — в «Область изменений» осталась ссылка на несуществующую `Trigger_Chats` (ниже по тексту уже исправлено на `MTL_ADMINS_MEDIA`), и не забыть перенести план из `active/` в `completed/` тем же коммитом (Commit Gate из `AGENTS.md`).

### Что упростить

- **Дублирование отправки чанков:** ленивый импорт `split_html` и `split_html(trigger.text, TELEGRAM_MESSAGE_LIMIT) or [trigger.text]` продублированы в [services/trigger_service.py:284-290](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L284-L290) и [routers/triggers.py:78-83](file:///home/itolstov/Projects/mtl/skynet_bot/routers/triggers.py#L78-L83). Стоит вынести отправку в метод `TriggerService`, а fallback `or [trigger.text]` убрать (пустой `Text` уже отфильтрован при парсинге).
- **Неиспользуемое поле `self._triggers`:** в [services/trigger_service.py:131,154](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L131) список `self._triggers` заполняется, но нигде не читается — везде используется только `self._by_chat`.
- **Лишний параметр `filter_dict` в протоколе:** в [services/trigger_service.py:34-36](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L34-L36) `TriggerGristProtocol.fetch_data` объявляет `filter_dict`, который не используется сервисом (и в реальном `GristService.fetch_data` вообще уходит в `sort`).
- **Избыточные ветки в `reference_ids` и `_int_or_none`:** в [services/trigger_service.py:85](file:///home/itolstov/Projects/mtl/skynet_bot/services/trigger_service.py#L85) проверка `if isinstance(item, str) and not item.strip().lstrip("-").isdigit(): continue` дублирует парсинг внутри `_int_or_none(item)`.

### Чего не хватает в тестах

- **Боты, анонимные админы и каналы в `cmd_last_check`:** в [tests/routers/test_triggers.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/routers/test_triggers.py) проверяется только обычный пользователь (`is_bot=False`, без `sender_chat`); тест с `is_bot=True` сразу бы поймал P1 в `_check_bot_message`.
- **Ошибки Telegram API:** нет тестов на `TelegramAPIError` в `TriggerService.handle()` (включая сохранение/непотраченность кулдауна при удалённом сообщении и невалидном HTML), в `cmd_triggers()` (`reply_ephemeral` падает) и в `cq_trigger()` (ошибка `sendMessage` и протухший `query.answer`).
- **Длинные тексты (>4096 символов):** не проверяется разбиение ответа на чанки ни в `handle()`, ни в `cq_trigger()`.
- **Форумные топики (`message_thread_id`):** нет теста на `/triggers` и клик по кнопке в топике супергруппы.
- **Отказ Grist на холодном старте и конкурентные запросы:** не проверяется поведение `find` / `list_for_chat` при пустом кэше и недоступном Grist, а также отсутствие дублирующих запросов при одновременных вызовах.
- **Сценарий «клик из `/triggers` не тратит кулдаун» и `reply_only`:** нет сквозного теста, что клик в меню не блокирует последующий авто-ответ на хештег (и наоборот), а также нет заявленного в шаге 7 плана теста на сохранение поведения `reply_only` через `cmd_last_check`.

### Вердикт

Чинить и коммитить.
