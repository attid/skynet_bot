# Ревью незакоммиченных изменений (Bot API 10.4 HTML Widgets)

Проведено ревью файлов:
- [assets/widgets/mtl_mountain.html](file:///home/itolstov/Projects/mtl/skynet_bot/assets/widgets/mtl_mountain.html)
- [other/widgets_tools.py](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py)
- [routers/widgets.py](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py)
- [tests/other/test_widgets_tools.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/other/test_widgets_tools.py)
- [tests/routers/test_widgets.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/routers/test_widgets.py)
- [docs/exec-plans/completed/2026-11-09-test-widget-mountain-game.md](file:///home/itolstov/Projects/mtl/skynet_bot/docs/exec-plans/completed/2026-11-09-test-widget-mountain-game.md)

---

## 1. Замечания (P1 / P2 / P3)

### P1 (Критические дефекты)
*Критических дефектов, блокирующих запуск или нарушающих безопасность (path traversal, XSS, утечка токенов, коллизия существующих `/start`), не обнаружено.*

---

### P2 (Важные дефекты и риски надежности)

#### 1. [routers/widgets.py:46-50](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py#L46-L50) — Каскадное необработанное исключение при блокировке бота пользователем и пропуск `WidgetHtmlError`
- **Суть**: В [`cmd_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py#L39-L51) блок отправки сообщения об ошибке сам не защищен от ошибок API:
  ```python
  except TelegramAPIError as exc:
      logger.warning(f"Failed to send widget {slug!r} to chat {message.chat.id}: {exc}")
      await message.answer("Не удалось отправить виджет, попробуйте позже.")
  ```
- **Почему это проблема**:
  1. Если пользователь перешёл по deep link, но заблокировал бота или деактивировал аккаунт, [`send_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L136-L145) выбросит `TelegramForbiddenError` (наследник `TelegramAPIError`). В секции `except` вызывается `await message.answer(...)`, который немедленно выбросит точно такой же `TelegramForbiddenError`. Этот вызов не обёрнут в `suppress`, поэтому исключение упадёт в диспетчер / Sentry как необработанный сбой хендлера.
  2. Если файл виджета на диске окажется повреждён, пуст или превысит лимиты Telegram, [`load_widget_html`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L100-L112) выбросит [`WidgetHtmlError`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L32-L33) (наследник `ValueError`). Он вообще не перехватывается блоком `except TelegramAPIError:` и приведёт к необработанному 500/крашу хендлера.
- **Как чинить**:
  Использовать принятый в проекте паттерн с `with suppress(TelegramAPIError):` и добавить перехват [`WidgetHtmlError`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L32-L33):
  ```python
  from contextlib import suppress
  from other.widgets_tools import WidgetHtmlError, has_widget, send_widget_file

  ...
  try:
      await send_widget_file(bot, message.chat.id, slug, caption=WIDGET_CAPTION, height=WIDGET_HEIGHT)
  except (TelegramAPIError, WidgetHtmlError) as exc:
      logger.warning(f"Failed to send widget {slug!r} to chat {message.chat.id}: {exc}")
      with suppress(TelegramAPIError):
          await message.answer("Не удалось отправить виджет, попробуйте позже.")
  ```

#### 2. [other/widgets_tools.py:115-145](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L115-L145) — Невозможность управлять `parse_mode` подписи виджета при глобальном HTML-режиме бота
- **Суть**: Класс [`SendWidget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L36-L58) объявляет поле `parse_mode: str | Default | None = Default("parse_mode")`, однако функции [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L115-L133) и [`send_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L136-L145) параметр `parse_mode` не принимают и не передают в вызов.
- **Почему это проблема**: В [start.py:174, 180](file:///home/itolstov/Projects/mtl/skynet_bot/start.py#L174) бот инициализируется с `DefaultBotProperties(parse_mode="HTML")`. Так как `SendWidget` берет дефолт от бота, Telegram API парсит `caption` строго как HTML. Если вызывающий код передаст подпись с символами `<` или `>` (или динамический текст), Telegram отклонит запрос с `TelegramBadRequest: can't parse entities`. При этом у вызывающего кода нет возможности отключить парсинг (`parse_mode=None`) или передать иной режим.
- **Как чинить**: Добавить параметр `parse_mode: str | Default | None = Default("parse_mode")` в сигнатуры [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L115-L133) и [`send_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L136-L145) и пробросить его в конструктор [`SendWidget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L36-L58).

---

### P3 (Минорные замечания, краевые случаи и оптимизация)

#### 1. [other/widgets_tools.py:83-112, 124](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L83-L124) — Двойной листинг директории и двойная zlib-компрессия на каждый запрос
- **Суть**: На каждый запрос виджета выполняются избыточные синхронные операции:
  1. [`has_widget(slug)`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L90-L92) вызывает [`available_widgets()`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L83-L87) → делает `glob("*.html")` на диске и сортировку.
  2. Следом [`send_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L136-L145) вызывает [`load_widget_html(slug)`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L100-L112) → тот повторно вызывает `available_widgets()` и повторно сканирует диск.
  3. [`load_widget_html`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L111) запускает [`validate_widget_html`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L60-L81) (сжатие `zlib.compress(raw, 9)`).
  4. Следом [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L124) вызывает `validate_widget_html` второй раз подряд над тем же HTML.
- **Почему это проблема**: Два вызова `glob()` и два тяжелых вызова `zlib.compress(..., 9)` блокируют event loop на каждый запрос виджета, в то время как закеширован только низкоуровневый `_read_widget_file`.
- **Как чинить**: Закешировать [`load_widget_html(slug)`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L100-L112) через `@lru_cache(maxsize=32)`. Тогда и чтение, и валидация, и zlib-компрессия выполнятся один раз на slug, а повторная валидация в [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L124) при вызове из `send_widget_file` станет не нужна.

#### 2. [other/widgets_tools.py:95-97](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L95-L97) — Архитектурная рассинхронизация кешей
- **Суть**: Функция [`_read_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L95-L97) закеширована через `@lru_cache`, а [`available_widgets`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L83-L87) — нет.
- **Почему это проблема**: Если файл отредактировать на диске без перезапуска бота (или во время тестов), `_read_widget_file` вернет устаревший контент навсегда. Напротив, если файл удалить, `available_widgets` его не увидит.
- **Как чинить**: Либо кешировать `load_widget_html` целиком с функцией сброса кеша (`load_widget_html.cache_clear()`), либо отказаться от `lru_cache` (файлы виджетов весят 2–4 КБ, чтение из ОС-буфера занимает микросекунды).

#### 3. [routers/widgets.py:36](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py#L36) — Регулярное выражение payload запрещает дефис (`-`)
- **Суть**: Фильтр `magic=F.args.regexp(rf"^{PAYLOAD_PREFIX}[a-z0-9_]{{1,32}}$")` разрешает только латиницу, цифры и подчеркивание.
- **Почему это проблема**: Telegram API в start payload поддерживает дефис (`[A-Za-z0-9_-]`). Если в `assets/widgets/` появится файл с общепринятым kebab-case именем (например, `mtl-mountain.html`), каталог [`available_widgets`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L83-L87) его увидит, но deep link `/start game_mtl-mountain` будет тихо проигнорирован роутером.
- **Как чинить**: Разрешить дефис в регулярке: `rf"^{PAYLOAD_PREFIX}[a-z0-9_-]{{1,32}}$"` (или явно задокументировать соглашение о snake_case для файлов виджетов).

#### 4. [assets/widgets/mtl_mountain.html:17](file:///home/itolstov/Projects/mtl/skynet_bot/assets/widgets/mtl_mountain.html#L17) — `env(safe-area-inset-bottom)` не работает без `viewport-fit=cover`
- **Суть**: В стилях используется `#status{position:absolute;bottom:calc(9px + env(safe-area-inset-bottom));...}`, но в документе нет тега `<meta name="viewport">`.
- **Почему это проблема**: В движках WebKit (iOS) переменные `safe-area-inset-*` раскрываются в `0px`, если в viewport не выставлен флаг `viewport-fit=cover`. Кроме того, без базового `meta viewport` некоторые мобильные webview могут масштабировать верстку как десктопную.
- **Как чинить**: Добавить в `<head>`:
  ```html
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  ```

---

## 2. Что упростить

1. **Объединить проверку и загрузку в `cmd_widget`**:
   Вместо цепочки:
   ```python
   if not has_widget(slug):
       raise SkipHandler(f"unknown widget: {slug}")
   await send_widget_file(...)
   ```
   где `has_widget` и `send_widget_file` независимо дергают листинг директории, в [`cmd_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py#L39-L51) можно сделать:
   ```python
   try:
       html = load_widget_html(slug)
   except KeyError:
       raise SkipHandler(f"unknown widget: {slug}")
   await send_widget(bot, message.chat.id, html, caption=WIDGET_CAPTION, height=WIDGET_HEIGHT)
   ```
   Это избавляет от дублирования логики и лишнего вызова `available_widgets()`.

2. **Закешировать `load_widget_html(slug)` целиком**:
   Убрать промежуточную функцию [`_read_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L95-L97) и повесить `@lru_cache(maxsize=32)` на [`load_widget_html`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L100-L112). Это устранит повторные обращения к диску и повторную валидацию/сжатие при каждом вызове.

3. **Устранить двойной вызов `validate_widget_html`**:
   Сейчас `validate_widget_html` вызывается внутри [`load_widget_html`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L111) и повторно внутри [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L124). Достаточно валидации на входе в `send_widget` (или при кешировании в `load_widget_html`).

4. **Неиспользуемые поля в `SendWidget`**:
   В [`SendWidget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L36-L58) объявлены поля `public_data`, `chat_data`, `allow_queries`, `is_shared`, `message_thread_id`, `reply_markup`, но функции [`send_widget`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L115-L133) и [`send_widget_file`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L136-L145) их не пробрасывают. Либо пробросить `**kwargs` / нужные поля (`reply_markup`, `parse_mode`), либо оставить только используемые параметры.

---

## 3. Чего не хватает в тестах

1. **Тестирование с боевым `DefaultBotProperties(parse_mode="HTML")`**:
   В фикстуре `router_bot` из [tests/conftest.py:526](file:///home/itolstov/Projects/mtl/skynet_bot/tests/conftest.py#L526) бот создается без `DefaultBotProperties(parse_mode="HTML")`, в то время как в проде ([start.py:174, 180](file:///home/itolstov/Projects/mtl/skynet_bot/start.py#L174)) бот инициализирован именно с HTML parse_mode. Из-за этого тесты проверяют тело запроса без поля `parse_mode`. Нужен тест с ботом, имеющим `DefaultBotProperties(parse_mode="HTML")`, проверяющий корректность сборки multipart-формы.

2. **Сквозной интеграционный тест диспетчера со всеми `/start`-роутерами**:
   В [tests/routers/test_widgets.py](file:///home/itolstov/Projects/mtl/skynet_bot/tests/routers/test_widgets.py) роутер тестируется в изоляции на пустом диспетчере. Тест `test_other_start_payloads_are_not_touched` проверяет лишь то, что `widgets_router` не отправил виджет. Не хватает сквозного теста с диспетчером, куда включены:
   - [`start_router`](file:///home/itolstov/Projects/mtl/skynet_bot/routers/start_router.py) (priority 10)
   - [`widgets_router`](file:///home/itolstov/Projects/mtl/skynet_bot/routers/widgets.py) (priority 20)
   - `admin_system` (priority 50)
   - `admin_panel` (priority 50)
   - [`talk_handlers`](file:///home/itolstov/Projects/mtl/skynet_bot/routers/talk_handlers.py) (priority 90)
   с проверкой реальной сквозной маршрутизации для `/start`, `/start eurmtl_*`, `/start grist`, `/start admin_*` и `/start game_mtl_mountain`.

3. **Тест на ошибку 403 Forbidden и сбой fallback-сообщения**:
   В `test_telegram_error_is_reported_to_user` проверяется только ответ `400 Bad Request`. Нет теста на ошибку отправки сообщения пользователю при заблокированном боте (`TelegramForbiddenError`).

4. **Тест на повреждённый/невалидный HTML виджета на диске**:
   Нет теста для ситуации, когда файл виджета найден в каталоге, но не проходит валидацию по размеру или NUL-байту (проверка того, что хендлер не падает с необработанным `WidgetHtmlError`).

5. **Тест точных границ лимитов в `validate_widget_html`**:
   Нет тестов на граничные значения: ровно 32768 байт raw UTF-8 (должно проходить) и ровно 4096 байт после `zlib.compress` (должно проходить), а 4097 байт сжатия — падать.

6. **Тест отсутствия каталога `assets/widgets`**:
   В [`available_widgets`](file:///home/itolstov/Projects/mtl/skynet_bot/other/widgets_tools.py#L85) есть ветка `if not WIDGETS_DIR.is_dir(): return {}`, но она не покрыта тестами.

---

## 4. Вопросы владельцу (на будущее)

1. **Поведение при неизвестном слага виджета (`/start game_unknown`)**:
   Сейчас срабатывает `raise SkipHandler`, и апдейт спускается в [routers/talk_handlers.py:322](file:///home/itolstov/Projects/mtl/skynet_bot/routers/talk_handlers.py#L322), где любой текст из личного чата уходит в GPT/нейросеть. Ожидаемо ли, что при переходе по битой ссылке на игру бот будет отвечать текстом от нейросети вместо сообщения «Виджет не найден» или вызова стартового меню?

---

## Вердикт одной строкой

**Чинить и коммитить:** критических дыр в безопасности нет, но необходимо устранить риск падения при блокировке бота (P2), добавить `parse_mode` в сигнатуры хелперов (P2) и расширить тесты проверкой боевого `parse_mode`.
