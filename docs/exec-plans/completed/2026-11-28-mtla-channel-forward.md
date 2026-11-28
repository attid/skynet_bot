# 2026-11-28-mtla-channel-forward: пересылка постов канала совета МТЛА на eurmtl.me

Статус: завершён 2026-11-28 — код, 2 круга agy-ревью (`docs/drafts/`), все проверки
зелёные (ruff, pyright, 1098 тестов, gitleaks). История: впервые закоммичен и
запушен с планом в `active/` (`1aac91e`) — ошибка, откат `e495f6e`; повторно
применён с планом в `completed/`. Порядок роутеров значения не имеет (решение
владельца: не трогать).

## Контекст
- В канале совета МТЛА вопросы часто постят руками мимо eurmtl.me, и они не
  попадают в Grist. Импорт делает сайт — вся логика там; бот только транспорт.
- Сайт принимает `POST /remote/d2_channel_post` (план eurmtl.me
  `docs/exec-plans/active/2026-11-28-d2-channel-import.md`; сторона сайта
  реализована 2026-11-28), auth — `Authorization: Bearer <EURMTL_KEY>` (тот
  же ключ, что у `/login/bot/confirm` и `/remote/get_new_pin_id`).
- Контракт тела и ответов сайта (проверено тестами сайта):
  - тело — ровно `message.model_dump(mode="json")`: ключи — имена полей
    aiogram (`from_user`, `date` — int, `poll: null` и т.п.); лишние ключи
    от aiogram 3.34 сайт принимает (`extra="allow"`);
  - 200 `imported` или `ignored` — бот ничего не делает;
  - 400 (неверный тип поля) и 413 (тело > 256 КБ) — не повторять;
  - 401 — ключ в `.env` не совпадает с сайтом;
  - 5xx — сайт не записал (Grist и т.п.), повторять.
- Решения владельца 2026-11-28: бот шлёт каждый пост канала подряд, свои не
  фильтрует (отбраковывает сайт); потеря поста при недоступном сайте после
  ретраев принята.

## План изменений
1. [x] `other/constants.py` — `MTLChats.MTLACouncilChannel = -1002042260878`.
2. [x] `other/web_tools.py` — `EurmtlChannelPostError(Exception)` и
       `post_eurmtl_channel_post(payload: dict[str, Any]) -> None`:
       URL из env `EURMTL_CHANNEL_POST_URL` (по умолчанию
       `https://eurmtl.me/remote/d2_channel_post`), заголовок Bearer
       (`config.eurmtl_key`). Своя `aiohttp.ClientSession` на вызов с
       `ClientTimeout(total=10)` (как `confirm_eurmtl_bot_login`); общий
       `http_session_manager.get_web_request` не подходит — без timeout и с
       голым `Exception`. 3 попытки, паузы из `CHANNEL_POST_RETRY_DELAYS =
       (2.0, 10.0)` через приватный алиас `_sleep = asyncio.sleep` (тесты патчат
       алиас, не глобальный `asyncio`). Повтор при `aiohttp.ClientError` /
       `TimeoutError` и 5xx; 2xx → норм (тело логируем на info); любой 4xx →
       `EurmtlChannelPostError` сразу без повтора (ключ, маршрут, payload —
       пост потерян, алерт в Sentry через `sentry_error_handler`); после третьей
       неудачи на 5xx/сети — `EurmtlChannelPostError` с `message_id`, `chat.id`
       и причиной (тело ответа до 300 символов). Возврата-признака нет: единственный
       тихий исход — 2xx. Изменено по ревью agy круг 1 (было «4xx → False»:
       401/404 уходили бы молча, без алерта).
3. [x] `routers/mtla_channel_forward.py` (новый) —
       `@router.channel_post(F.chat.id == MTLChats.MTLACouncilChannel, ~F.poll)`;
       обработчик шлёт `message.model_dump(mode="json")`. Финальный отказ —
       исключение: его ловит `sentry_error_handler` (Sentry); апдейты
       обрабатываются в отдельных задачах, поллинг не блокируется.
       `register_handlers(dp, bot)` включает роутер, приоритет по умолчанию.
       `~F.poll`: посты с опросом остаются за `routers/polls.py`
       (`WEIGHTED_POLL_CHANNELS` включает канал совета).
4. [x] Тесты `tests/routers/test_mtla_channel_forward.py` (новый): копия фикстуры
       `mock_eurmtl_bot_confirm` из `tests/routers/test_admin_system.py` под
       маршрут `/remote/d2_channel_post` (env `EURMTL_CHANNEL_POST_URL`), апдейты
       через `dp.feed_update` (паттерн `tests/routers/test_monitoring.py`), паузы
       ретрая отключены `monkeypatch.setattr(web_tools, "_sleep", fake_sleep)`:
       - пост канала → один запрос: путь, `Authorization: Bearer test-eurmtl-key`,
         в JSON `message_id`, `chat.id`, `text` (payload в тесте строить так же:
         `types.Message(...).model_dump(mode="json")`);
       - чужой канал → запроса нет; пост с опросом → запроса нет;
       - 500 три раза → 3 попытки и `pytest.raises(EurmtlChannelPostError)`;
         400 и 401 → одна попытка и исключение; 500, 502, 200 → доставлено
         с третьей попытки;
       - соединение отброшено → URL на закрытый порт (`ClientConnectorError`),
         3 попытки, `EurmtlChannelPostError`.
5. [x] Docs: только этот план — внешние контракты бота не меняются. `.env.example`
       не трогаем: `EURMTL_CHANNEL_POST_URL` — тестовый оверрайд, как
       `EURMTL_BOT_CONFIRM_URL`.
6. [x] Проверка: `just lint`, `uv run --group dev ruff format --check .`,
       `just types`, `just test`, `just secrets`.
7. [x] Инцидент: запушен с планом в `active/` → revert `e495f6e`. Правило
       «Commit Gate» (не коммитить/не пушить, пока план в `active/`; завершение
       проверяется агентом локально, послеплойные шаги владельца не блокируют)
       записано в `AGENTS.md`, `docs/exec-plans/TEMPLATE.md`, `docs/conventions.md`
       (`97984f4`). План перенесён в `completed/` тем же коммитом, что и код.

## Риски и открытые вопросы
- Внеочередность постов при ретрае принята (решение владельца 2026-11-28):
  апдейты идут отдельными задачами, пост N+1 может уйти раньше N, но сайт берёт
  номер из текста поста, а не по порядку прихода. Замок не ставим.
- Посты, сделанные пока бот не работал, теряются: `start.py` стартует с
  `delete_webhook(drop_pending_updates=True)` — существующее поведение,
  вне этой задачи.
- Модуль сортируется раньше `polls`; `~F.poll` сохраняет обработку опросов,
  `monitoring` слушает другой чат.
- `message.model_dump` от aiogram 3.34 разбирается на сайте с aiogram 3.31
  (`extra="allow"`); неразбираемый дамп сайт сохраняет простым текстом.

## Верификация
Все команды запущены локально 2026-11-28, зелёные:
- `uv run --group dev pytest tests/routers/test_mtla_channel_forward.py -q` — 9 тестов
  (доставка с Bearer и дампом, чужой канал и опрос не уходят, 500×3 → исключение,
  400/401 → одна попытка и исключение, 500/502/200 → доставлено с третьей попытки,
  закрытый порт → 3 попытки и исключение).
- `just lint`, `uv run --group dev ruff format --check .`, `just types` (0 ошибок),
  `just test` (1098 passed), `just secrets` (gitleaks, чисто).
- Сверка со стороной сайта — по контракту сайт-плана
  `eurmtl.me/docs/exec-plans/active/2026-11-28-d2-channel-import.md` (сайт-часть на
  2026-11-28 ещё не реализована; бот-часть проверена на локальном мок-сервере).

## Послеплойная проверка (владелец)
Не блокирует завершение плана. Порядок деплоя: сначала eurmtl.me, потом бот — иначе
404 и потерянные посты.
- Пост руками в канале совета → в Grist появляются строки `D2_QUESTIONS`/
  `D2_QUESTION_DATA` со ссылкой на пост (`EXTRA = "import"`).
- В логах бота `post_eurmtl_channel_post: delivered … status=200`, ошибок
  `post_eurmtl_channel_post` нет.
